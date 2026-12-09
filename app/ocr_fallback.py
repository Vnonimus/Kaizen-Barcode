"""
Etapa 3: identificación del producto por texto impreso (OCR).

Se activa solo cuando la Etapa 2 ve una etiqueta candidata (DL_SEARCHING) pero
no consigue decodificar el código de barras. Lee el texto de la imagen y lo
compara con las palabras clave de cada producto del catálogo (columna
OCR_KEYWORDS de orders.csv; si está vacía se usa PRODUCT_NAME).

    frame ──► RapidOCR (hilo propio, ~1 vez por segundo) ──► líneas de texto
                                                                │
                      ProductMatcher (palabras clave del catálogo) ◄┘
                                                                │
                      coincidencia única ──► EAN del producto (engine = OCR_FALLBACK)

Reglas de coincidencia (pensadas para SKUs muy parecidos):
  * Una frase de texto ("CeraVe Crema Hidratante") coincide solo si aparecen
    TODAS sus palabras; las palabras largas admiten errores leves de OCR, las
    cortas y las que llevan números deben coincidir exactas ("01" ≠ "02").
  * Un código numérico (p. ej. "3612624747718") coincide si aparece entre los
    dígitos leídos, con como mucho 1 dígito distinto si tiene 10 o más.
  * Si dos productos distintos empatan, no se devuelve nada (ambiguo).

El OCR es opcional: si `rapidocr` no está instalado, la Etapa 3 queda desactivada
y el resto del sistema funciona igual.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from collections.abc import Iterable, Mapping
from typing import Protocol

import numpy as np

log = logging.getLogger(__name__)

MIN_PHRASE_CHARS = 4      # frases más cortas generan demasiados falsos positivos
FUZZY_WORD_RATIO = 0.8    # similitud mínima para palabras largas
FUZZY_MIN_WORD_LEN = 4    # palabras de menos letras deben coincidir exactas


# ---------------------------------------------------------------------------
# Normalización
# ---------------------------------------------------------------------------
def normalize(text: str) -> str:
    """Mayúsculas, sin tildes y solo letras/dígitos separados por un espacio."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).upper()
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", text).split())


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


# ---------------------------------------------------------------------------
# Coincidencia texto ↔ catálogo
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OcrLine:
    text: str
    box: tuple[int, int, int, int]  # x, y, w, h en coordenadas del frame
    score: float


@dataclass(frozen=True)
class ProductMatch:
    ean: str
    keyword: str          # frase del catálogo que coincidió
    score: int            # nº de caracteres de la frase (más larga = más específica)
    box: tuple[int, int, int, int]


class ProductMatcher:
    def __init__(self, catalog: Mapping[str, Iterable[str]]):
        """`catalog`: EAN -> frases que identifican el producto."""
        self._phrases: list[tuple[str, str, str]] = []  # (ean, frase original, normalizada)
        for ean, phrases in catalog.items():
            for phrase in phrases:
                norm = normalize(phrase)
                if len(norm.replace(" ", "")) >= MIN_PHRASE_CHARS:
                    self._phrases.append((ean, phrase.strip(), norm))

    def match(self, lines: list[OcrLine]) -> ProductMatch | None:
        if not lines or not self._phrases:
            return None
        norm_lines = [normalize(l.text) for l in lines]
        words = [(w, i) for i, nl in enumerate(norm_lines) for w in nl.split()]
        best: dict[str, ProductMatch] = {}
        for ean, original, norm in self._phrases:
            hit = self._match_phrase(norm, norm_lines, words)
            if hit is None:
                continue
            score = len(norm.replace(" ", ""))
            if ean not in best or score > best[ean].score:
                best[ean] = ProductMatch(ean, original, score, _union([lines[i].box for i in hit]))
        if not best:
            return None
        ranked = sorted(best.values(), key=lambda m: m.score, reverse=True)
        if len(ranked) > 1 and ranked[1].score == ranked[0].score:
            log.info("OCR ambiguo entre %s y %s: se descarta.", ranked[0].ean, ranked[1].ean)
            return None
        return ranked[0]

    @staticmethod
    def _match_phrase(norm: str, norm_lines: list[str], words: list[tuple[str, int]]) -> set[int] | None:
        """Devuelve los índices de línea que sostienen la coincidencia, o None."""
        compact = norm.replace(" ", "")
        if compact.isdigit():
            for i, nl in enumerate(norm_lines):
                if _digits_match(compact, _digits(nl)):
                    return {i}
            return None
        used: set[int] = set()
        for kw in norm.split():
            found = None
            for w, i in words:
                if w == kw or (len(kw) >= FUZZY_MIN_WORD_LEN and not any(c.isdigit() for c in kw)
                               and SequenceMatcher(None, w, kw).ratio() >= FUZZY_WORD_RATIO):
                    found = i
                    break
            if found is None:
                return None
            used.add(found)
        return used


def _digits_match(code: str, digits: str) -> bool:
    if code in digits:
        return True
    n = len(code)
    if n < 10 or len(digits) < n:
        return False
    # OCR suele confundir un dígito por otro (8↔3, 1↔7): se tolera 1 sustitución.
    return any(sum(a != b for a, b in zip(code, digits[s:s + n])) <= 1
               for s in range(len(digits) - n + 1))


def _union(boxes: list[tuple[int, int, int, int]]) -> tuple[int, int, int, int]:
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    return x0, y0, x1 - x0, y1 - y0


# ---------------------------------------------------------------------------
# Motor OCR
# ---------------------------------------------------------------------------
class OcrEngine(Protocol):
    def read(self, frame: np.ndarray) -> list[OcrLine]: ...


class RapidOcrEngine:
    """RapidOCR (PaddleOCR exportado a ONNX): sin dependencias de sistema,
    detecta texto girado y funciona en CPU. La primera ejecución descarga
    los modelos (~15 MB)."""

    def __init__(self, min_score: float = 0.5):
        # pyrefly: ignore[missing-import]  # dependencia opcional: sin ella la Etapa 3 se desactiva
        from rapidocr import RapidOCR  # import diferido
        self._engine = RapidOCR()
        self.min_score = min_score

    def read(self, frame: np.ndarray) -> list[OcrLine]:
        out = self._engine(frame)
        if out is None or getattr(out, "txts", None) is None:
            return []
        lines = []
        for box, txt, score in zip(out.boxes, out.txts, out.scores):
            if score < self.min_score or not txt.strip():
                continue
            pts = np.asarray(box)
            x0, y0 = pts.min(axis=0)
            x1, y1 = pts.max(axis=0)
            lines.append(OcrLine(txt, (int(x0), int(y0), int(x1 - x0), int(y1 - y0)), float(score)))
        return lines


def build_ocr_engine(min_score: float = 0.5) -> OcrEngine | None:
    try:
        return RapidOcrEngine(min_score)
    except ImportError:
        log.warning("rapidocr no está instalado: Etapa 3 (OCR de texto) desactivada. "
                    "Instalar con: pip install --no-deps rapidocr && pip install onnxruntime "
                    "pyclipper shapely omegaconf colorlog")
    except Exception:
        log.exception("No se pudo iniciar el motor OCR: Etapa 3 desactivada.")
    return None


# ---------------------------------------------------------------------------
# Trabajador en segundo plano
# ---------------------------------------------------------------------------
@dataclass
class OcrResult:
    match: ProductMatch | None
    lines: list[OcrLine] = field(default_factory=list)
    latency_ms: float = 0.0


class OcrWorker:
    """Ejecuta el OCR en un hilo aparte para no congelar el vídeo.

    `submit()` entrega un frame si el hilo está libre y ha pasado el intervalo
    mínimo; `poll()` devuelve cada resultado una sola vez (lectura "fresca").
    """

    def __init__(self, engine: OcrEngine, matcher: ProductMatcher, min_interval_s: float = 0.7):
        self.engine = engine
        self.matcher = matcher
        self.min_interval_s = min_interval_s
        self._cond = threading.Condition()
        self._pending: np.ndarray | None = None
        self._result: OcrResult | None = None
        self._busy = False
        self._last_submit = 0.0
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="ocr-worker", daemon=True)
        self._thread.start()

    def submit(self, frame: np.ndarray) -> bool:
        now = time.monotonic()
        with self._cond:
            if self._busy or self._pending is not None or now - self._last_submit < self.min_interval_s:
                return False
            self._pending = frame.copy()
            self._last_submit = now
            self._cond.notify()
            return True

    def poll(self) -> OcrResult | None:
        with self._cond:
            res, self._result = self._result, None
            return res

    def reset(self) -> None:
        with self._cond:
            self._pending = None
            self._result = None

    def close(self) -> None:
        with self._cond:
            self._running = False
            self._cond.notify()
        self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while True:
            with self._cond:
                while self._running and self._pending is None:
                    self._cond.wait()
                if not self._running:
                    return
                frame = self._pending
                if frame is None:
                    continue
                self._pending, self._busy = None, True
            t0 = time.perf_counter()
            try:
                lines = self.engine.read(frame)
                match = self.matcher.match(lines)
            except Exception:
                log.exception("Error en OCR")
                lines, match = [], None
            res = OcrResult(match, lines, round((time.perf_counter() - t0) * 1000, 1))
            if match:
                log.info("OCR: '%s' -> EAN %s (%.0f ms)", match.keyword, match.ean, res.latency_ms)
            with self._cond:
                self._result, self._busy = res, False
