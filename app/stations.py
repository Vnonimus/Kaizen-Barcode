"""
Estaciones de packing de un mismo PC central.

Un `Hub` reúne todas las estaciones (`STATIONS` en .env) y lo que comparten:

  * órdenes (`orders.csv`): una orden solo puede estar abierta en una estación;
  * audit log con cadena de hashes (uno solo: cada entrada lleva su `station_id`);
  * eventos recientes para las vistas en vivo (secuencia global);
  * modelo de Etapa 2 (YOLOv8) y motor OCR: se cargan una vez y se usan con un
    candado, en lugar de cargar uno por estación.

Cada `Station` tiene su cámara, su hilo de visión, su antirrebote y su orden
activa. Produce un frame anotado para su vista y una miniatura para la
cuadrícula del supervisor.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
import cv2
import numpy as np

from .android_bridge import (AndroidBridgeError, DroidCamUsbBridge, ScrcpyCameraBridge, is_scrcpy_url,
                             is_usb_url, resolve_adb)
from .camera import CameraError, CameraSource, SimulatedSource, VideoSource
from .config import Settings
from .ocr_fallback import OcrWorker, ProductMatcher, build_ocr_engine
from .orders import OrderSession, OrdersFileError, ScanEvent, ScanGate, load_orders
from .security import AuditLog
from .vision_pipeline import (ENGINE_DL_SEARCHING, ENGINE_OCR_FALLBACK, Barcode, BBox, DetectionResult,
                              HybridBarcodeDetector, annotate_frame, build_roi_locator)

log = logging.getLogger("packing")

STREAM_MAX_WIDTH = 960
THUMB_WIDTH = 420
THUMB_EVERY = 3  # miniatura para la cuadrícula cada N frames
CLOSE_EVENTS = ("BOX_CLOSED", "BOX_CLOSED_SUPERVISOR_OVERRIDE")


# ---------------------------------------------------------------------------
# Configuración de estaciones
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StationSpec:
    station_id: str
    camera_index: int | None = None
    camera_url: str = ""

    @property
    def has_camera(self) -> bool:
        return bool(self.camera_url) or self.camera_index is not None

    @property
    def camera_label(self) -> str:
        if self.camera_url.lower().startswith("scrcpy://"):
            return "celular USB (directo)"
        if self.camera_url:
            return "cámara de red"
        return f"cámara USB {self.camera_index}" if self.camera_index is not None else "sin cámara"


def parse_stations(cfg: Settings) -> list[StationSpec]:
    """`STATIONS=PACK-01=http://IP:4747/video;PACK-02=1;PACK-03=`
    Valor: URL (cámara de red), número (cámara USB) o vacío (solo simulación).
    Sin `STATIONS`: una única estación `STATION_ID` con CAMERA_URL / CAMERA_INDEX."""
    raw = (cfg.stations or "").strip()
    if not raw:
        return [StationSpec(cfg.station_id, cfg.camera_index, cfg.camera_url)]
    specs: list[StationSpec] = []
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        sid, _, value = part.partition("=")
        sid, value = sid.strip().upper(), value.strip()
        if not sid or any(s.station_id == sid for s in specs):
            raise ValueError(f"STATIONS: estación vacía o repetida en {part!r}")
        if value.isdigit():
            specs.append(StationSpec(sid, int(value)))
        else:
            specs.append(StationSpec(sid, None, value))
    if not specs:
        raise ValueError("STATIONS no define ninguna estación")
    return specs


# ---------------------------------------------------------------------------
# Recursos compartidos con candado
# ---------------------------------------------------------------------------
class SharedRoiLocator:
    """Un único localizador de Etapa 2 para todas las estaciones."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self._lock = threading.Lock()

    def locate(self, frame: np.ndarray):
        with self._lock:
            return self.inner.locate(frame)


class SharedOcrEngine:
    def __init__(self, inner):
        self.inner = inner
        self._lock = threading.Lock()

    def read(self, frame: np.ndarray):
        with self._lock:
            return self.inner.read(frame)


class StationNotFound(KeyError):
    pass


class OrderInUse(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Hub
# ---------------------------------------------------------------------------
class Hub:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.specs = parse_stations(cfg)
        self.orders = load_orders(cfg.orders_csv)
        self.audit = AuditLog(cfg.audit_log_path, cfg.evidence_dir, self.specs[0].station_id)
        # `lock` protege eventos, órdenes y cierres; `session_lock` serializa la
        # asignación de órdenes a estaciones. Orden de candados: session_lock →
        # Station.lock → lock (el hilo de visión toma Station.lock → lock).
        self.lock = threading.RLock()
        self.session_lock = threading.Lock()
        self._events: deque[dict] = deque(maxlen=60)
        self._event_seq = 0
        self.roi_locator = SharedRoiLocator(build_roi_locator(cfg.model_path))
        self.ocr_engine: SharedOcrEngine | None = None
        self.closed_orders: dict[str, dict] = self._closed_from_log()
        self.stations: dict[str, Station] = {s.station_id: Station(self, s) for s in self.specs}

    # -- Estaciones -------------------------------------------------------------
    def station(self, station_id: str) -> "Station":
        st = self.stations.get((station_id or "").upper())
        if st is None:
            raise StationNotFound(station_id)
        return st

    @property
    def default(self) -> "Station":
        return next(iter(self.stations.values()))

    def start(self) -> None:
        if self.cfg.ocr_enabled:
            engine = build_ocr_engine(self.cfg.ocr_min_score)
            if engine is not None:
                self.ocr_engine = SharedOcrEngine(engine)
                log.info("Etapa 3 (OCR de texto) activa para %d estaciones.", len(self.stations))
        for st in self.stations.values():
            st.start()

    def stop(self) -> None:
        for st in self.stations.values():
            st.stop()

    # -- Audit log + eventos en vivo ----------------------------------------------
    def log(self, station_id: str | None, event: str, payload: dict, evidence_sha256: str | None = None,
            extra: dict | None = None) -> dict:
        entry = self.audit.append(event, payload, evidence_sha256=evidence_sha256, extra=extra,
                                  station_id=station_id)
        with self.lock:
            self._event_seq += 1
            self._events.appendleft({**entry, "seq": self._event_seq})
            if event in CLOSE_EVENTS:
                self.closed_orders[payload.get("order_id", "")] = {
                    "station_id": entry["station_id"], "operator": (extra or {}).get("operator", ""),
                    "ts": entry["ts"]}
        return entry

    def events(self, n: int = 10) -> tuple[int, list[dict]]:
        with self.lock:
            return self._event_seq, list(self._events)[:n]

    def _closed_from_log(self) -> dict[str, dict]:
        closed: dict[str, dict] = {}
        for e in self.audit.search(lambda e: e.get("event") in CLOSE_EVENTS, 100_000):
            oid = (e.get("payload") or {}).get("order_id", "")
            closed.setdefault(oid, {"station_id": e.get("station_id", ""), "operator": e.get("operator", ""),
                                    "ts": e["ts"]})
        return closed

    # -- Órdenes ----------------------------------------------------------------
    def order_summaries(self) -> list[dict]:
        active = {st.session.order.order_id: st.station_id
                  for st in self.stations.values() if st.session and not st.session.closed}
        with self.lock:
            closed = dict(self.closed_orders)
        return [{**o.summary(), "active_at": active.get(o.order_id),
                 "closed": o.order_id in closed, "closed_by": closed.get(o.order_id, {}).get("operator", "")}
                for o in self.orders.values()]

    def order_in_use(self, order_id: str, except_station: str) -> str | None:
        for st in self.stations.values():
            s = st.session
            if st.station_id != except_station and s and not s.closed and s.order.order_id == order_id:
                return st.station_id
        return None

    def ocr_matcher(self) -> ProductMatcher:
        # Catálogo completo (todas las órdenes): así el OCR también detecta un
        # producto conocido que no pertenece a la orden activa.
        catalog = {ean: item.ocr_phrases for o in self.orders.values() for ean, item in o.items.items()}
        return ProductMatcher(catalog)

    def reload_orders(self, csv_text: str | None = None) -> int:
        """Vuelve a leer las órdenes (vista Admin). Con `csv_text` primero lo valida
        en un archivo temporal y solo si es correcto sustituye `orders.csv`.
        Las órdenes en curso no se tocan: conservan sus líneas hasta cerrarlas."""
        path = self.cfg.orders_csv
        if csv_text is not None:
            tmp = path.with_suffix(".upload.tmp")
            tmp.write_text(csv_text, encoding="utf-8")
            try:
                orders = load_orders(tmp)
            except OrdersFileError:
                tmp.unlink(missing_ok=True)
                raise
            tmp.replace(path)
        else:
            orders = load_orders(path)
        with self.lock:
            self.orders = orders
        matcher = self.ocr_matcher()
        for st in self.stations.values():
            if st.ocr:
                st.ocr.matcher = matcher
        return len(orders)

    # -- Cuadrícula del supervisor ------------------------------------------------
    def grid(self) -> list[dict]:
        return [st.tile() for st in self.stations.values()]


# ---------------------------------------------------------------------------
# Estación
# ---------------------------------------------------------------------------
class Station:
    def __init__(self, hub: Hub, spec: StationSpec):
        cfg = hub.cfg
        self.hub = hub
        self.cfg = cfg
        self.spec = spec
        self.station_id = spec.station_id
        self.detector = HybridBarcodeDetector(fallback_after_n_frames=cfg.fallback_after_n_frames,
                                              stage2_every_k=cfg.stage2_every_k, roi_locator=hub.roi_locator,
                                              split_identical=cfg.count_identical)
        self.gate = ScanGate(confirm_frames=2, rearm_frames=cfg.rearm_frames)
        self.sim = SimulatedSource()
        self.source: VideoSource = self.sim
        self.session: OrderSession | None = None
        self.lock = threading.RLock()
        self._snapshot: dict = {}
        self._thumb: str | None = None
        self._frame_seq = 0
        self._fps = 0.0
        self._running = False
        self._thread: threading.Thread | None = None
        self.ocr: OcrWorker | None = None
        self._ocr_codes: list[Barcode] = []

    @property
    def audit(self) -> AuditLog:
        return self.hub.audit

    def log(self, event: str, payload: dict, evidence_sha256: str | None = None,
            extra: dict | None = None) -> dict:
        return self.hub.log(self.station_id, event, payload, evidence_sha256, extra)

    # -- Ciclo de vida --------------------------------------------------------
    def start(self) -> None:
        if self.cfg.default_source == "camera" and self.spec.has_camera:
            try:
                self.set_source("camera")
            except CameraError as exc:
                log.error("%s: %s Se arranca en modo simulación.", self.station_id, exc)
        if self.hub.ocr_engine is not None:
            self.ocr = OcrWorker(self.hub.ocr_engine, self.hub.ocr_matcher(), self.cfg.ocr_interval_ms / 1000)
        self._running = True
        self._thread = threading.Thread(target=self._loop, name=f"vision-{self.station_id}", daemon=True)
        self._thread.start()
        log.info("Estación %s lista (%s). Motor de Etapa 2: %s", self.station_id, self.spec.camera_label,
                 self.detector.roi_backend)

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
        if self.ocr:
            self.ocr.close()
        self.source.close()

    # -- Fuente de vídeo ------------------------------------------------------
    def set_source(self, mode: str) -> None:
        with self.lock:
            if mode == self.source.mode:
                return
            if mode == "camera":
                if not self.spec.has_camera:
                    raise CameraError(f"La estación {self.station_id} no tiene cámara configurada (STATIONS).")
                new: VideoSource = self._open_camera()
            else:
                new = self.sim
            old, self.source = self.source, new
            if old is not self.sim:
                old.close()
            self.detector.reset()
            self.gate.reset()
            self._reset_ocr()

    def _open_camera(self) -> CameraSource:
        url, cfg = self.spec.camera_url, self.cfg
        bridge = None
        if url and is_scrcpy_url(url):
            # Cámara del celular en directo por USB (scrcpy-server), sin apps.
            try:
                bridge = ScrcpyCameraBridge(url, cfg.adb_path, cfg.scrcpy_server, cfg.scrcpy_version)
            except AndroidBridgeError as exc:
                raise CameraError(str(exc)) from exc
        elif url and is_usb_url(url) and resolve_adb(cfg.adb_path):
            # DroidCam por USB: adb redirige el puerto y abre la app antes de conectar.
            bridge = DroidCamUsbBridge(url, cfg.adb_path, cfg.android_camera_app)
        return CameraSource(self.spec.camera_index or 0, backend=cfg.camera_backend, url=url, bridge=bridge)

    def _reset_ocr(self) -> None:
        self._ocr_codes = []
        if self.ocr:
            self.ocr.reset()

    # -- Sesión ---------------------------------------------------------------
    def start_session(self, order_id: str, operator: str = "") -> OrderSession:
        order = self.hub.orders.get(order_id)
        if order is None:
            raise KeyError(order_id)
        with self.hub.session_lock:  # dos estaciones no pueden abrir la misma orden a la vez
            other = self.hub.order_in_use(order_id, self.station_id)
            if other:
                raise OrderInUse(f"La orden {order_id} está abierta en la estación {other}")
            with self.lock:
                self.session = OrderSession(order, operator)
                self.gate.reset()
        self.log("SESSION_START", {"order_id": order_id}, extra={"operator": operator})
        return self.session

    def _verdict(self, ean: str) -> tuple[bool, str, str]:
        """Etiquetas del overlay (lógica heredada de scanner.py)."""
        s = self.session
        if s is None:
            return True, f"EAN {ean}", "Sin orden activa"
        item = s.order.items.get(ean)
        if item is None:
            return False, "ERROR: NO PERTENECE A LA ORDEN", f"EAN: {ean}"
        got = s.scanned[ean]
        if got > item.expected_qty:
            return False, f"EXCESO: {item.sku}", f"{item.name} ({got}/{item.expected_qty})"
        return True, f"OK: {item.sku}", f"{item.name} ({got}/{item.expected_qty})"

    # -- Bucle de visión ------------------------------------------------------
    def _loop(self) -> None:
        period = 1.0 / max(1, self.cfg.target_fps)
        last = time.perf_counter()
        while self._running:
            t0 = time.perf_counter()
            try:
                self._tick()
            except Exception:  # el bucle nunca debe morir por un frame raro
                log.exception("%s: error procesando frame", self.station_id)
                time.sleep(0.2)
            now = time.perf_counter()
            self._fps = 0.9 * self._fps + 0.1 * (1.0 / max(now - last, 1e-3))
            last = now
            time.sleep(max(0.0, period - (now - t0)))

    def _tick(self) -> None:
        with self.lock:
            source = self.source
        frame = source.read()
        if frame is None:
            time.sleep(0.05)
            return
        result: DetectionResult = self.detector.process(frame)
        self._apply_ocr(frame, result)
        # Solo las lecturas nuevas alimentan el antirrebote: si un frame reutiliza
        # la última inferencia de Etapa 2, contarlo haría que una única lectura
        # errónea se "confirmara" a sí misma.
        # Unidades por código: dos cajas iguales a la vez cuentan como 2.
        units = Counter(c.data for c in result.codes)
        confirmed = self.gate.update(dict(units)) if result.fresh else []

        with self.lock:
            session = self.session
            # Con la caja ya cerrada los escaneos se ignoran (no se registran).
            events: list[ScanEvent] = ([session.register_scan(ean, result.engine) for ean in confirmed]
                                       if session is not None and not session.closed else [])
            operator = session.operator if session is not None else ""
            header = (f"{self.station_id} | Orden {session.order.order_id} | LPN {session.order.lpn} | {session.status}"
                      if session else f"{self.station_id} | Sin orden activa")
            annotated = annotate_frame(frame, result, self._verdict, header)

        if annotated.shape[1] > STREAM_MAX_WIDTH:
            scale = STREAM_MAX_WIDTH / annotated.shape[1]
            annotated = cv2.resize(annotated, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 78])
        if not ok:
            return
        jpeg = buf.tobytes()
        thumb = None
        if self._frame_seq % THUMB_EVERY == 0:
            scale = THUMB_WIDTH / annotated.shape[1]
            small = cv2.resize(annotated, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            ok_t, tbuf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 60])
            if ok_t:
                thumb = base64.b64encode(tbuf.tobytes()).decode("ascii")

        with self.lock:
            for ev in events:
                digest = self.audit.save_evidence(jpeg)
                self.log(f"SCAN_{ev.verdict.value}",
                         {"order_id": ev.order_id, "sku": ev.sku, "ean": ev.ean, "cantidad": ev.scanned_qty},
                         evidence_sha256=digest,
                         extra={"verdict": ev.verdict.value, "engine": ev.engine,
                                "expected_qty": ev.expected_qty, "operator": operator})
            self._frame_seq += 1
            if thumb:
                self._thumb = thumb
            self._snapshot = {
                "type": "frame",
                "station_id": self.station_id,
                "seq": self._frame_seq,
                "frame": base64.b64encode(jpeg).decode("ascii"),
                "engine": result.engine,
                "stage2_active": result.stage2_active,
                "miss_streak": result.miss_streak,
                "fallback_after": self.detector.fallback_after_n_frames,
                "latency_ms": result.latency_ms,
                "roi_backend": result.roi_backend,
                "codes": [{"data": c.data, "symbology": c.symbology, "stage": c.stage} for c in result.codes],
                "fps": round(self._fps, 1),
                "source": source.mode,
                "has_camera": self.spec.has_camera,
                "sim": self.sim.state() if source is self.sim else None,
                "session": self.session.to_dict() if self.session else None,
            }

    def _apply_ocr(self, frame, result: DetectionResult) -> None:
        """Etapa 3: si hay etiqueta candidata pero el EAN no se lee, identificar
        el producto por el texto impreso. El OCR corre en otro hilo; solo cuenta
        como lectura nueva (`fresh`) el frame en que llega su resultado."""
        if self.ocr is None:
            return
        if result.engine != ENGINE_DL_SEARCHING:
            # Se leyó el EAN (o la estación está vacía): el OCR no interviene.
            self._reset_ocr()
            return
        self.ocr.submit(frame)
        res = self.ocr.poll()
        if res is not None:
            m = res.match
            self._ocr_codes = [Barcode(m.ean, "OCR", BBox(*m.box, label=m.keyword), stage=3)] if m else []
        result.fresh = res is not None
        if self._ocr_codes:
            result.codes = list(self._ocr_codes)
            result.engine = ENGINE_OCR_FALLBACK

    def snapshot(self) -> dict:
        with self.lock:
            return self._snapshot

    def tile(self) -> dict:
        """Resumen ligero para la cuadrícula del supervisor (miniatura, no el frame)."""
        with self.lock:
            snap = self._snapshot
            s = self.session
            return {
                "station_id": self.station_id,
                "seq": snap.get("seq", 0),
                "thumb": self._thumb,
                "engine": snap.get("engine"),
                "fps": snap.get("fps", 0.0),
                "source": self.source.mode,
                "has_camera": self.spec.has_camera,
                "camera": self.spec.camera_label,
                "session": None if s is None else {
                    "order_id": s.order.order_id, "lpn": s.order.lpn, "operator": s.operator,
                    "status": "CLOSED" if s.closed else s.status, "closed": s.closed,
                    "has_errors": s.has_errors, "progress": s.to_dict()["progress"],
                },
            }

    def status(self) -> dict:
        t = self.tile()
        t.pop("thumb")
        return t

