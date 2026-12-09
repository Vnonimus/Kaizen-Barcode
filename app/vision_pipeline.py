"""
Pipeline híbrido de lectura de códigos de barras (EAN-13 / Code 128).

Cascada de 2 etapas con fallback inteligente:

    frame ──► ETAPA 1: pyzbar directo sobre el frame en gris (rápido, ~ms)
               │
               ├─ lee ──► engine = FAST            (badge azul en la UI)
               │
               └─ falla N frames seguidos
                     │
                     ▼
              ETAPA 2: localizador de ROI (YOLOv8 best.pt  |  fallback OpenCV)
                     │   por cada bounding box:
                     │     crop + padding → gris → upscale → CLAHE → sharpening
                     │     → re-decodificar (variantes: CLAHE, Otsu, adaptativo, rot. 90°)
                     │
                     ├─ lee ──────────► engine = DL_FALLBACK   (badge púrpura/ámbar)
                     ├─ ROI sin leer ─► engine = DL_SEARCHING  (badge púrpura/ámbar)
                     └─ sin ROI ──────► engine = IDLE          (estación vacía)

Hook del modelo:
    - Si existe `models/best.pt` y `ultralytics` está instalado → `YoloRoiLocator`.
    - Si no → `GradientRoiLocator`, localizador clásico por gradientes de OpenCV
      que permite probar todo el flujo hoy sin modelo entrenado.

Parte de la lógica proviene del antiguo `src/scanner.py`
(decode + obj.rect + overlay verde/rojo).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

import cv2
import numpy as np
from pyzbar.pyzbar import ZBarSymbol, decode

log = logging.getLogger(__name__)

# Solo nos interesan las simbologías usadas en cosmética / logística.
SYMBOLOGIES = [ZBarSymbol.EAN13, ZBarSymbol.CODE128]

# Estados del motor que se envían a la UI.
ENGINE_FAST = "FAST"                  # Etapa 1 leyendo
ENGINE_IDLE = "IDLE"                  # Sin lectura y sin etiqueta candidata (p. ej. estación vacía)
ENGINE_DL_SEARCHING = "DL_SEARCHING"  # Etapa 2 ve una ROI candidata pero aún no la decodifica
ENGINE_DL_FALLBACK = "DL_FALLBACK"    # Etapa 2 ha decodificado el código
ENGINE_OCR_FALLBACK = "OCR_FALLBACK"  # Etapa 3: producto identificado por texto impreso (OCR)


# ---------------------------------------------------------------------------
# Estructuras de datos
# ---------------------------------------------------------------------------
@dataclass
class BBox:
    x: int
    y: int
    w: int
    h: int
    conf: float = 1.0
    label: str = ""


@dataclass
class Barcode:
    data: str
    symbology: str
    bbox: BBox
    stage: int  # 1 = lectura directa, 2 = fallback ROI


@dataclass
class DetectionResult:
    codes: list[Barcode] = field(default_factory=list)
    engine: str = ENGINE_IDLE
    stage2_active: bool = False
    miss_streak: int = 0
    roi_boxes: list[BBox] = field(default_factory=list)
    roi_backend: str = ""
    latency_ms: float = 0.0
    # False cuando `codes` reutiliza la inferencia de Etapa 2 de un frame
    # anterior: no es una lectura nueva y no debe contar para confirmar.
    fresh: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Localizadores de ROI (hook para YOLOv8)
# ---------------------------------------------------------------------------
class RoiLocator(Protocol):
    name: str

    def locate(self, frame: np.ndarray) -> list[BBox]:
        ...


class YoloRoiLocator:
    """Detección de la etiqueta/código con un modelo YOLOv8 personalizado.

    Entrena el modelo con una clase `barcode` (o `label`) y copia el peso
    resultante en `models/best.pt`. Ejemplo de entrenamiento:

        yolo detect train data=barcodes.yaml model=yolov8n.pt imgsz=640 epochs=80
    """

    def __init__(self, model_path: Path, conf: float = 0.35, imgsz: int = 640,
                 classes: Iterable[str] | None = None, max_boxes: int = 5):
        from ultralytics import YOLO  # import perezoso: dependencia pesada

        self.model = YOLO(str(model_path))
        self.conf = conf
        self.imgsz = imgsz
        self.max_boxes = max_boxes
        names = self.model.names  # {id: nombre}
        wanted = {c.lower() for c in classes} if classes else None
        self.class_ids = (
            [i for i, n in names.items() if n.lower() in wanted] if wanted else None
        ) or None
        self.name = f"yolov8:{Path(model_path).name}"
        # Calentamiento: la primera inferencia tarda ~2 s (carga de kernels);
        # mejor pagarlo al arrancar que cuando el operario espera una lectura.
        self.model.predict(np.zeros((imgsz, imgsz, 3), np.uint8), imgsz=imgsz, verbose=False)

    def locate(self, frame: np.ndarray) -> list[BBox]:
        # Any: ultralytics anota predict() con una unión de tipos que no refleja
        # lo que devuelve en la práctica (una lista de Results).
        results: Any = self.model.predict(frame, conf=self.conf, imgsz=self.imgsz,
                                          classes=self.class_ids, verbose=False)
        result = results[0]
        boxes: list[BBox] = []
        for xyxy, conf, cls in zip(result.boxes.xyxy.tolist(),
                                   result.boxes.conf.tolist(),
                                   result.boxes.cls.tolist()):
            x1, y1, x2, y2 = map(int, xyxy)
            boxes.append(BBox(x1, y1, x2 - x1, y2 - y1, float(conf),
                              self.model.names.get(int(cls), "obj")))
        boxes.sort(key=lambda b: b.conf, reverse=True)
        return boxes[: self.max_boxes]


class GradientRoiLocator:
    """Localizador clásico (sin deep learning) para usar mientras no exista best.pt.

    Un código de barras es una zona con gradiente *muy orientado*: fuerte en
    el eje perpendicular a las barras y casi nulo en el otro. Se calcula una
    "coherencia" local  (|Gx| - |Gy|) / (|Gx| + |Gy|)  en una ventana:
      * ruido de sensor / fondo liso  -> coherencia ~ 0
      * texto, bordes cruzados        -> coherencia baja o blobs finos
      * barras                        -> coherencia alta en un bloque compacto
    Al ser un cociente, funciona igual con etiquetas de bajo contraste
    (celofán), donde un umbral absoluto de gradiente fallaría. Se prueban ambas
    orientaciones (código horizontal y girado 90°).
    """

    name = "opencv-gradient (simulado, sin best.pt)"

    def __init__(self, max_boxes: int = 3, work_width: int = 640, coherence: float = 0.35,
                 energy_floor: float = 0.9, window: int = 15):
        self.max_boxes = max_boxes
        self.work_width = work_width
        self.coherence = coherence        # umbral de orientación (0..1)
        self.energy_floor = energy_floor  # × mediana de la energía de gradiente del frame
        self.window = window

    def locate(self, frame: np.ndarray) -> list[BBox]:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        scale = min(1.0, self.work_width / gray.shape[1])
        small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else gray

        ax = np.abs(cv2.Scharr(small, cv2.CV_32F, 1, 0))
        ay = np.abs(cv2.Scharr(small, cv2.CV_32F, 0, 1))
        k = (self.window, self.window)
        energy = cv2.blur(ax + ay, k) + 1e-3
        energy_ok = energy > self.energy_floor * float(np.median(energy))

        candidates: list[BBox] = []
        for horizontal, oriented, close_kernel in (
            (True, cv2.blur(ax - ay, k), (21, 7)),   # barras verticales (código horizontal)
            (False, cv2.blur(ay - ax, k), (7, 21)),  # código girado 90°
        ):
            coherence = oriented / energy
            mask = ((coherence > self.coherence) & energy_ok).astype(np.uint8) * 255
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, close_kernel))
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for c in contours:
                x, y, w, h = cv2.boundingRect(c)
                area = w * h
                # Descarta blobs diminutos o casi del tamaño del frame.
                if area < 0.003 * small.size or area > 0.5 * small.size:
                    continue
                # Un código es más largo que alto en el sentido perpendicular a
                # las barras (elimina bordes finos de cajas y líneas).
                if (w / max(h, 1) if horizontal else h / max(w, 1)) < 1.1:
                    continue
                conf = float(np.clip(coherence[y:y + h, x:x + w].mean(), 0, 1))
                candidates.append(BBox(int(x / scale), int(y / scale), int(w / scale), int(h / scale),
                                       round(conf, 2), "barcode?"))
        candidates.sort(key=lambda b: (b.conf * b.w * b.h), reverse=True)
        return candidates[: self.max_boxes]


def build_roi_locator(model_path: Path | None) -> RoiLocator:
    """Elige YOLOv8 si hay modelo + ultralytics; si no, el fallback OpenCV."""
    if model_path and Path(model_path).exists():
        try:
            locator = YoloRoiLocator(Path(model_path), classes=("barcode", "label", "etiqueta"))
            log.info("Etapa 2: YOLOv8 cargado desde %s", model_path)
            return locator
        except ImportError:
            log.warning("ultralytics no está instalado: se usa el localizador OpenCV.")
        except Exception as exc:  # modelo corrupto, versión incompatible, etc.
            log.error("No se pudo cargar %s (%s): se usa el localizador OpenCV.", model_path, exc)
    else:
        log.warning("No se encontró %s: Etapa 2 usará el localizador OpenCV simulado.", model_path)
    return GradientRoiLocator()


# ---------------------------------------------------------------------------
# Preprocesado del recorte (Etapa 2)
# ---------------------------------------------------------------------------
_CLAHE = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))


def enhance_crop(crop: np.ndarray, min_scale: float = 2.0, max_width: int = 1400
                 ) -> tuple[list[np.ndarray], float]:
    """Genera variantes mejoradas del recorte y devuelve (variantes, escala).

    1. Escala de grises.
    2. Upscale x2 (INTER_CUBIC): más píxeles por módulo para el decodificador.
    3. CLAHE: ecualización local que neutraliza reflejos de celofán y
       amplifica barras de bajo contraste.
    4. Sharpening (unsharp mask) para recuperar los bordes de las barras.
    Variantes extra (se prueban en orden, se para en la primera que lea):
       - suavizado a lo largo de las barras (eje vertical) + CLAHE: promedia el
         ruido del sensor sin desdibujar el ancho de las barras,
       - binarización Otsu.
    """
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    scale = float(min(min_scale, max_width / max(gray.shape[1], 1)))
    scale = max(scale, 1.0)
    if scale > 1.0:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    clahe = _CLAHE.apply(gray)
    sharp = cv2.addWeighted(clahe, 1.8, cv2.GaussianBlur(clahe, (0, 0), 2.0), -0.8, 0)
    along_bars = _CLAHE.apply(cv2.blur(gray, (1, 9)))
    _, otsu = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return [clahe, sharp, along_bars, otsu], scale


def _zbar(img: np.ndarray):
    return decode(img, symbols=SYMBOLOGIES)


# ---------------------------------------------------------------------------
# Unidades idénticas: ZBar fusiona códigos iguales en un solo resultado
# ---------------------------------------------------------------------------
_SPLIT_LOCATOR = GradientRoiLocator(max_boxes=12)


def _iou(a: BBox, b: BBox) -> float:
    iw = max(0, min(a.x + a.w, b.x + b.w) - max(a.x, b.x))
    ih = max(0, min(a.y + a.h, b.y + b.h) - max(a.y, b.y))
    inter = iw * ih
    return inter / float(a.w * a.h + b.w * b.h - inter + 1e-6)


def split_identical(gray: np.ndarray, code: "Barcode") -> list["Barcode"]:
    """ZBar devuelve UN solo resultado cuando ve varias copias del mismo código
    (dos cajas iguales), con un recuadro que las abarca a todas. Aquí se buscan
    las zonas con barras dentro de ese recuadro y se decodifica cada una por
    separado: si al menos dos leen el mismo dato, se devuelve una instancia por
    unidad, cada una con su propio recuadro. Si no, se deja la lectura original."""
    H, W = gray.shape[:2]
    b = code.bbox
    pad = int(0.1 * max(b.w, b.h))
    x0, y0 = max(0, b.x - pad), max(0, b.y - pad)
    x1, y1 = min(W, b.x + b.w + pad), min(H, b.y + b.h + pad)
    crop = gray[y0:y1, x0:x1]
    if crop.size == 0:
        return [code]
    _SPLIT_LOCATOR.work_width = max(crop.shape[1], 64)
    found: list[BBox] = []
    for roi in _SPLIT_LOCATOR.locate(crop):
        q = int(0.15 * max(roi.w, roi.h))
        cx0, cy0 = max(0, roi.x - q), max(0, roi.y - q)
        sub = crop[cy0:roi.y + roi.h + q, cx0:roi.x + roi.w + q]
        for obj in _zbar(sub):
            if obj.data.decode("utf-8", "replace") != code.data:
                continue
            r = obj.rect
            box = BBox(x0 + cx0 + r.left, y0 + cy0 + r.top, r.width, r.height)
            if not any(_iou(box, f) > 0.2 for f in found):
                found.append(box)
    if len(found) < 2:
        return [code]
    return [Barcode(code.data, code.symbology, box, code.stage) for box in found]


# ---------------------------------------------------------------------------
# Detector híbrido
# ---------------------------------------------------------------------------
class HybridBarcodeDetector:
    """Cascada Etapa 1 (pyzbar directo) -> Etapa 2 (ROI YOLOv8 + crop + mejora)."""

    def __init__(self, model_path: Path | None = None, fallback_after_n_frames: int = 8,
                 stage2_every_k: int = 2, roi_locator: RoiLocator | None = None,
                 crop_padding: float = 0.12, split_identical: bool = True):
        self.fallback_after_n_frames = max(1, fallback_after_n_frames)
        # Separar unidades iguales visibles a la vez (2 cajas = 2 lecturas).
        self.split_identical = split_identical
        self.stage2_every_k = max(1, stage2_every_k)
        self.crop_padding = crop_padding
        self.roi_locator: RoiLocator = roi_locator or build_roi_locator(model_path)
        self.force_stage2 = False  # depuración: saltar Etapa 1
        self._miss_streak = 0
        self._last_rois: list[BBox] = []
        self._last_stage2_codes: list[Barcode] = []

    @property
    def roi_backend(self) -> str:
        return self.roi_locator.name

    def reset(self) -> None:
        self._miss_streak = 0
        self._last_rois = []
        self._last_stage2_codes = []

    # ---- Etapa 1 -----------------------------------------------------------
    def _stage1_fast(self, frame: np.ndarray) -> list[Barcode]:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        codes = []
        for obj in _zbar(gray):
            x, y, w, h = obj.rect  # igual que en el antiguo scanner.py
            codes.append(Barcode(obj.data.decode("utf-8", "replace"), obj.type,
                                 BBox(x, y, w, h), stage=1))
        if self.split_identical:
            codes = [inst for c in codes for inst in split_identical(gray, c)]
        return codes

    # ---- Etapa 2 -----------------------------------------------------------
    def _stage2_deep(self, frame: np.ndarray) -> tuple[list[Barcode], list[BBox]]:
        H, W = frame.shape[:2]
        rois = self.roi_locator.locate(frame)
        found: list[Barcode] = []
        for roi in rois:
            # Recorte con padding (el bbox del modelo suele ser ajustado).
            px, py = int(roi.w * self.crop_padding), int(roi.h * self.crop_padding)
            x0, y0 = max(0, roi.x - px), max(0, roi.y - py)
            x1, y1 = min(W, roi.x + roi.w + px), min(H, roi.y + roi.h + py)
            crop = frame[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            variants, scale = enhance_crop(crop)
            before = len(found)
            for rot in (None, cv2.ROTATE_90_CLOCKWISE):
                for img in variants:
                    probe = img if rot is None else cv2.rotate(img, rot)
                    objs = _zbar(probe)
                    for obj in objs:
                        data = obj.data.decode("utf-8", "replace")
                        rx, ry, rw, rh = obj.rect
                        if rot is not None:  # deshacer rotación: bbox aproximado = ROI
                            rx, ry, rw, rh = 0, 0, img.shape[1], img.shape[0]
                        # Re-proyección a coordenadas del frame original.
                        box = BBox(x0 + int(rx / scale), y0 + int(ry / scale),
                                   int(rw / scale), int(rh / scale))
                        # El mismo código en otra ROI es otra unidad (dos cajas
                        # iguales); solo se descarta si es la misma zona.
                        if any(f.data == data and _iou(f.bbox, box) > 0.2 for f in found):
                            continue
                        found.append(Barcode(data, obj.type, box, stage=2))
                    if objs:
                        break  # esta variante ya leyó; no gastar más CPU
                if len(found) > before:
                    break  # esta ROI ya leyó: no probar la rotación, pasar a la siguiente
        return found, rois

    # ---- API pública -------------------------------------------------------
    def process(self, frame: np.ndarray) -> DetectionResult:
        t0 = time.perf_counter()
        res = DetectionResult(roi_backend=self.roi_backend)

        codes = [] if self.force_stage2 else self._stage1_fast(frame)
        if codes:
            # Etapa 1 OK: se apaga el fallback.
            self.reset()
            res.codes, res.engine = codes, ENGINE_FAST
        else:
            self._miss_streak += 1
            n = self.fallback_after_n_frames
            if self.force_stage2 or self._miss_streak >= n:
                res.stage2_active = True
                steps = self._miss_streak - n
                if self.force_stage2 or steps % self.stage2_every_k == 0:
                    self._last_stage2_codes, self._last_rois = self._stage2_deep(frame)
                else:
                    res.fresh = False
                # En frames intermedios se reutiliza la última inferencia.
                res.codes = list(self._last_stage2_codes)
                res.roi_boxes = list(self._last_rois)
                if res.codes:
                    res.engine = ENGINE_DL_FALLBACK
                elif res.roi_boxes:
                    # Hay etiqueta candidata pero aún no se lee: "le cuesta leer".
                    res.engine = ENGINE_DL_SEARCHING
                else:
                    # Etapa 2 activa pero sin ninguna ROI: estación vacía.
                    res.engine = ENGINE_IDLE
            else:
                res.engine = ENGINE_IDLE

        res.miss_streak = self._miss_streak
        res.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return res


# ---------------------------------------------------------------------------
# Overlay (heredado de scanner.py)
# ---------------------------------------------------------------------------
GREEN, RED, AMBER, BLUE, PURPLE = (60, 220, 60), (60, 60, 240), (0, 190, 255), (255, 150, 40), (220, 80, 180)

# verdict_fn(ean) -> (ok: bool, linea_superior, linea_inferior)
VerdictFn = Callable[[str], tuple[bool, str, str]]


def annotate_frame(frame: np.ndarray, result: DetectionResult, verdict_fn: VerdictFn | None,
                   header: str = "") -> np.ndarray:
    out = frame.copy()
    H, W = out.shape[:2]

    # ROIs propuestas por la Etapa 2 (ámbar, línea fina). La etiqueta va
    # debajo de la caja para no pisar el texto del veredicto, que va encima.
    for roi in result.roi_boxes:
        cv2.rectangle(out, (roi.x, roi.y), (roi.x + roi.w, roi.y + roi.h), AMBER, 1)
        cv2.putText(out, f"ROI {roi.label} {roi.conf:.2f}", (roi.x, min(roi.y + roi.h + 16, H - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, AMBER, 1, cv2.LINE_AA)

    for code in result.codes:
        ok, top, bottom = verdict_fn(code.data) if verdict_fn else (True, code.data, code.symbology)
        color = GREEN if ok else RED
        b = code.bbox
        cv2.rectangle(out, (b.x, b.y), (b.x + b.w, b.y + b.h), color, 3)
        cv2.putText(out, top, (b.x, max(b.y - 25, 25)), cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 2, cv2.LINE_AA)
        cv2.putText(out, bottom, (b.x, max(b.y - 8, 42)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)

    # Barra superior con estado general + motor activo.
    cv2.rectangle(out, (0, 0), (W, 40), (25, 25, 25), -1)
    if result.engine == ENGINE_OCR_FALLBACK:
        tag, tag_color = "ETAPA 3: OCR TEXTO", AMBER
    elif result.engine in (ENGINE_DL_FALLBACK, ENGINE_DL_SEARCHING):
        tag, tag_color = "ETAPA 2: YOLOv8 ROI + CROP", PURPLE
    else:
        tag, tag_color = "ETAPA 1: PYZBAR DIRECTO", BLUE
    cv2.putText(out, header, (12, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (240, 240, 240), 1, cv2.LINE_AA)
    (tw, _), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
    cv2.putText(out, tag, (W - tw - 12, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.6, tag_color, 2, cv2.LINE_AA)
    return out
