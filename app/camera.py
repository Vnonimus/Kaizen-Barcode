"""
Fuentes de vídeo intercambiables: cámara física (OpenCV) y simulador.

`CameraSource` conserva la configuración y las validaciones del antiguo
`scanner.py` (índice de cámara, `isOpened()`, comprobación de `ret`), pero lee
en un hilo propio y expone solo el último frame (sin acumular latencia).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Protocol

import cv2
import numpy as np

from . import simulator

log = logging.getLogger(__name__)


class VideoSource(Protocol):
    mode: str

    def read(self) -> np.ndarray | None: ...
    def close(self) -> None: ...


class CameraError(RuntimeError):
    pass


class StreamBridge(Protocol):
    """Prepara una fuente antes de conectar (p. ej. un celular por USB).
    `start()` devuelve la URL que debe abrir OpenCV."""

    def start(self) -> str: ...
    def stop(self) -> None: ...
    def hint(self) -> str: ...
    def retryable(self) -> bool: ...


class CameraSource:
    mode = "camera"

    def __init__(self, index: int = 0, width: int = 1280, height: int = 720, backend: str = "auto",
                 url: str = "", bridge: StreamBridge | None = None):
        # `url`: cámara de red (DroidCam, IP Webcam, RTSP...) o scrcpy://. Si se
        # indica, tiene prioridad sobre el índice de cámara local.
        # `bridge`: prepara la fuente antes de conectar (celular por USB).
        self.url = url.strip()
        self._bridge = bridge
        if self.url:
            self.cap, self.backend = self._connect()
            log.info("Cámara %s abierta con backend %s.", self.url, self.backend)
        else:
            self.cap, self.backend = _open_capture(index, width, height, backend)
            log.info("Cámara %d abierta con backend %s.", index, self.backend)
        self._frame: np.ndarray | None = None
        self._lock = threading.Lock()
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="camera-reader", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        failures = 0
        while self._running:
            ret, frame = self.cap.read()
            if not ret:  # caso borde heredado de scanner.py
                failures += 1
                if failures in (1, 30):
                    log.error("Fallo al recibir cuadro de vídeo (x%d).", failures)
                if self.url and failures >= 60:  # WiFi caído: reintentar conexión
                    self._reconnect()
                    failures = 0
                time.sleep(0.05)
                continue
            failures = 0
            with self._lock:
                self._frame = frame

    def _connect(self) -> tuple[cv2.VideoCapture, str]:
        if self._bridge is None:
            return _open_url(self.url)
        for attempt in range(3):
            try:
                return self._connect_once()
            except CameraError:
                if attempt == 2 or not self._bridge.retryable():
                    raise
                log.warning("Cámara ocupada momentáneamente; reintentando en 3 s...")
                time.sleep(3.0)
        raise AssertionError("inalcanzable")

    def _connect_once(self) -> tuple[cv2.VideoCapture, str]:
        assert self._bridge is not None
        try:
            target = self._bridge.start()
        except Exception as exc:  # AndroidBridgeError u otros: mensaje claro a la UI
            self._bridge.stop()
            raise CameraError(str(exc)) from exc
        try:
            # Un servidor recién arrancado tarda unos segundos en aceptar conexiones.
            return _open_url(target, open_timeout_s=10.0 if target.startswith("tcp://") else 0.0)
        except CameraError as exc:
            hint = self._bridge.hint()
            self._bridge.stop()
            raise CameraError(hint or str(exc)) from exc

    def _reconnect(self) -> None:
        log.warning("Reconectando con la cámara de red %s...", self.url)
        self.cap.release()
        while self._running:
            try:
                self.cap, _ = self._connect()
                log.info("Cámara de red reconectada.")
                return
            except CameraError:
                time.sleep(2.0)

    def read(self) -> np.ndarray | None:
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=1.0)
        self.cap.release()
        if self._bridge is not None:
            self._bridge.stop()


class SimulatedSource:
    """Fuente sintética controlada desde la UI (Modo Simulación / Test).

    Al activar un escenario el "producto" permanece frente a la cámara
    `hold_s` segundos y luego la estación vuelve a quedar vacía, igual que
    cuando un operario pasa un producto y lo deposita en la caja.
    """

    mode = "simulation"
    SCENARIOS = ("direct", "degraded", "wrong_product", "empty")

    def __init__(self, hold_s: float = 3.5, variants: int = 4):
        self.hold_s = hold_s
        self.variants = variants
        self._lock = threading.Lock()
        self._frames: list[np.ndarray] = []
        self._idx = 0
        self._until = 0.0
        self._empty = [simulator.scene_empty(seed=s) for s in range(variants)]
        self.scenario = "empty"
        self.ean: str | None = None

    def set_scenario(self, scenario: str, ean: str | None = None) -> None:
        if scenario not in self.SCENARIOS:
            raise ValueError(f"Escenario desconocido: {scenario}")
        # Se pre-renderizan algunas variantes (ruido distinto) para animar el vídeo.
        frames = [simulator.render_scenario(scenario, ean, seed=s) for s in range(self.variants)]
        with self._lock:
            self.scenario, self.ean = scenario, ean
            self._frames, self._idx = frames, 0
            self._until = time.monotonic() + self.hold_s if scenario != "empty" else 0.0

    def read(self) -> np.ndarray | None:
        with self._lock:
            if self.scenario != "empty" and time.monotonic() > self._until:
                self.scenario, self.ean, self._frames = "empty", None, []
            frames = self._frames or self._empty
            self._idx = (self._idx + 1) % len(frames)
            return frames[self._idx].copy()

    def state(self) -> dict:
        with self._lock:
            remaining = max(0.0, self._until - time.monotonic()) if self.scenario != "empty" else 0.0
            return {"scenario": self.scenario, "ean": self.ean, "remaining_s": round(remaining, 1)}

    def close(self) -> None:
        pass


def _is_windows() -> bool:
    import os
    return os.name == "nt"


_BACKENDS = {"msmf": "CAP_MSMF", "dshow": "CAP_DSHOW", "v4l2": "CAP_V4L2",
             "avfoundation": "CAP_AVFOUNDATION", "any": "CAP_ANY"}


def _backend_candidates(preferred: str) -> list[str]:
    preferred = (preferred or "auto").lower()
    if preferred != "auto":
        return [preferred]
    # En Windows, MSMF funciona con la mayoría de webcams modernas y DSHOW con
    # algunas antiguas/virtuales; según la versión de OpenCV uno u otro falla,
    # así que se prueban ambos antes de rendirse.
    return ["msmf", "dshow", "any"] if _is_windows() else ["any"]


def _open_url(url: str, open_timeout_s: float = 0.0) -> tuple[cv2.VideoCapture, str]:
    deadline = time.monotonic() + open_timeout_s
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    while not cap.isOpened() and time.monotonic() < deadline:
        cap.release()
        time.sleep(0.5)
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if cap.isOpened():
        for _ in range(50):  # hasta ~5 s: la red tarda más que una webcam USB
            ret, _frame = cap.read()
            if ret:
                return cap, "ffmpeg"
            time.sleep(0.1)
    cap.release()
    raise CameraError(
        f"No se pudo abrir la cámara de red {url}. Verifica que la app del celular esté abierta, "
        "que el PC y el celular estén en la misma red WiFi y que ningún otro programa (OBS, el "
        "cliente de DroidCam, una pestaña del navegador) esté usando la cámara: DroidCam solo "
        "admite un cliente a la vez."
    )


def _open_capture(index: int, width: int, height: int, preferred: str) -> tuple[cv2.VideoCapture, str]:
    tried: list[str] = []
    for name in _backend_candidates(preferred):
        const = getattr(cv2, _BACKENDS.get(name, ""), None)
        if const is None:
            continue
        tried.append(name)
        cap = cv2.VideoCapture(index, const)
        if not cap.isOpened():
            cap.release()
            continue
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        # Abrir no basta: algunos backends "abren" pero nunca entregan frames.
        for _ in range(20):
            ret, _frame = cap.read()
            if ret:
                return cap, name
            time.sleep(0.05)
        log.warning("Backend %s abrió la cámara %d pero no entrega frames.", name, index)
        cap.release()
    raise CameraError(
        f"No se pudo abrir la cámara con índice {index} (backends probados: {', '.join(tried) or 'ninguno'}). "
        "Verifica que esté conectada, que otra app (Zoom, Teams, Cámara de Windows) no la esté usando "
        "y que Windows permita el acceso a la cámara para aplicaciones de escritorio."
    )
