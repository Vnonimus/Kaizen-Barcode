"""
Puente con un celular Android conectado por USB (vía `adb`).

Permite que el botón "Cámara" de la UI lo prepare todo sin tocar el celular:

    1. adb forward tcp:PUERTO tcp:PUERTO   → el stream viaja por el cable USB
    2. despertar la pantalla
    3. abrir la app de cámara (DroidCam por defecto)
    4. esperar a que el stream responda en http://127.0.0.1:PUERTO

Modo directo (recomendado), `CAMERA_URL=scrcpy://0`:
    sube `scrcpy-server` al celular, lo arranca en modo cámara y lee el vídeo
    H.264 crudo por el cable. No necesita ninguna app abierta en el celular, no
    tiene marca de agua y funciona con la pantalla bloqueada.

Requisitos en el celular: "Depuración USB" activada y el PC autorizado.
`adb.exe` viene incluido en scrcpy y en Android Platform Tools.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)

LOCAL_HOSTS = {"127.0.0.1", "localhost"}


class AndroidBridgeError(RuntimeError):
    pass


def resolve_adb(adb_path: str) -> str | None:
    """Ruta de adb: la configurada, o la que esté en el PATH."""
    if adb_path:
        return adb_path
    return shutil.which("adb")


def is_usb_url(url: str) -> bool:
    return (urlparse(url).hostname or "") in LOCAL_HOSTS


def is_scrcpy_url(url: str) -> bool:
    return url.strip().lower().startswith("scrcpy://")


def _adb(adb: str, *args: str, timeout: float = 10.0) -> str:
    try:
        out = subprocess.run([adb, *args], capture_output=True, text=True, timeout=timeout,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as exc:
        raise AndroidBridgeError(f"No se encontró adb en {adb!r}. Revisa ADB_PATH en .env.") from exc
    except subprocess.TimeoutExpired as exc:
        raise AndroidBridgeError(f"adb {' '.join(args)} no respondió.") from exc
    if out.returncode != 0:
        raise AndroidBridgeError((out.stderr or out.stdout).strip() or f"adb {' '.join(args)} falló")
    return out.stdout


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5) as s:
            s.settimeout(1.0)
            s.sendall(b"GET / HTTP/1.0\r\n\r\n")
            return bool(s.recv(1))  # con adb forward el puerto acepta aunque la app no esté
    except OSError:
        return False


def _require_device(adb: str, serial: str = "") -> None:
    devices = [l.split("\t") for l in _adb(adb, "devices").splitlines()[1:] if "\t" in l]
    if serial:
        devices = [d for d in devices if d[0] == serial]
        if not devices:
            raise AndroidBridgeError(f"El celular {serial} no está conectado por USB.")
    if not devices:
        raise AndroidBridgeError("No hay ningún celular conectado por USB (adb devices está vacío).")
    states = {state for _, state in devices}
    if "device" not in states:
        if "unauthorized" in states:
            raise AndroidBridgeError("El celular no autorizó este PC: acepta el aviso de depuración USB en la pantalla.")
        raise AndroidBridgeError(f"Celular en estado {', '.join(states)}: reconecta el cable.")
    if not serial and len(devices) > 1:
        raise AndroidBridgeError("Hay varios celulares conectados: indica cuál con scrcpy://0?serial=NUMERO_DE_SERIE.")


def prepare_usb_camera(url: str, adb_path: str, package: str, wait_s: float = 10.0) -> None:
    """Deja el stream del celular accesible en `url` (127.0.0.1) a través de USB."""
    adb = resolve_adb(adb_path)
    if adb is None:
        raise AndroidBridgeError("No se encontró adb. Define ADB_PATH en .env (p. ej. el adb.exe de scrcpy).")
    port = urlparse(url).port or 80

    _require_device(adb)

    _adb(adb, "forward", f"tcp:{port}", f"tcp:{port}")
    if _port_open(port):
        return  # la app ya está transmitiendo

    log.info("Abriendo %s en el celular...", package)
    _wake(adb)
    _adb(adb, "shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if _port_open(port):
            return
        time.sleep(0.5)
    if _locked(adb):
        raise AndroidBridgeError(
            "El celular está bloqueado y Android no deja usar la cámara así. Desbloquéalo (o quita el "
            "PIN/patrón del celular de la estación) y vuelve a pulsar Cámara."
        )
    raise AndroidBridgeError(
        f"Se abrió {package} pero no transmite en el puerto {port}. Cierra scrcpy u otras apps "
        "que usen la cámara y vuelve a intentarlo."
    )


def _wake(adb: str) -> None:
    """Enciende la pantalla y quita el bloqueo si es de deslizar (sin PIN).
    Con PIN/patrón/huella Android no permite quitarlo desde adb (correcto)."""
    _adb(adb, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    try:
        _adb(adb, "shell", "wm", "dismiss-keyguard")
    except AndroidBridgeError:
        pass


def _locked(adb: str) -> bool:
    try:
        out = _adb(adb, "shell", "dumpsys", "window")
    except AndroidBridgeError:
        return False
    return "isKeyguardShowing=true" in out or "mDreamingLockscreen=true" in out


# ---------------------------------------------------------------------------
# Puentes usados por CameraSource
# ---------------------------------------------------------------------------
class DroidCamUsbBridge:
    """DroidCam por USB: redirige el puerto y abre la app antes de conectar."""

    def __init__(self, url: str, adb_path: str, package: str):
        self.url, self.adb_path, self.package = url, adb_path, package

    def start(self) -> str:
        prepare_usb_camera(self.url, self.adb_path, self.package)
        return self.url

    def stop(self) -> None:
        pass

    def hint(self) -> str:
        return ""

    def retryable(self) -> bool:
        return False


REMOTE_JAR = "/data/local/tmp/scrcpy-server-packing.jar"


class ScrcpyCameraBridge:
    """Cámara del celular en directo con `scrcpy-server` (sin apps en el celular).

    `scrcpy://ID_CAMARA[?serial=..&max_size=1920&fps=30&bitrate=8000000]`
    (ID 0 = trasera principal; se listan con `scrcpy --list-cameras`).
    """

    def __init__(self, url: str, adb_path: str, server_path: str = "", version: str = ""):
        adb = resolve_adb(adb_path)
        if adb is None:
            raise AndroidBridgeError("No se encontró adb. Define ADB_PATH en .env (el adb.exe de scrcpy).")
        self.adb = adb
        parsed = urlparse(url)
        q = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        self.camera_id = parsed.hostname or "0"
        self.serial = q.get("serial", "")
        self.max_size = int(q.get("max_size", 1920))
        self.fps = int(q.get("fps", 30))
        self.bitrate = int(q.get("bitrate", 8_000_000))
        self.server_path = server_path or str(Path(adb).with_name("scrcpy-server"))
        self.version = version or _scrcpy_version(Path(adb).with_name("scrcpy.exe"))
        self._proc: subprocess.Popen | None = None
        self._port = 0
        self._log: deque[str] = deque(maxlen=60)

    def _adb_args(self, *args: str) -> list[str]:
        return [self.adb, *(["-s", self.serial] if self.serial else []), *args]

    def _run(self, *args: str, timeout: float = 15.0) -> str:
        return _adb(*self._adb_args(*args), timeout=timeout)

    def start(self) -> str:
        self.stop()
        if not Path(self.server_path).exists():
            raise AndroidBridgeError(f"No se encontró scrcpy-server en {self.server_path}. Define SCRCPY_SERVER en .env.")
        if not self.version:
            raise AndroidBridgeError("No se pudo detectar la versión de scrcpy. Define SCRCPY_VERSION en .env (p. ej. 5.0.1).")
        _require_device(self.adb, self.serial)
        # El servidor borra su .jar al arrancar: hay que subirlo cada vez.
        self._run("push", self.server_path, REMOTE_JAR)
        scid = f"{secrets.randbits(31):08x}"
        self._port = _free_port()
        self._run("forward", f"tcp:{self._port}", f"localabstract:scrcpy_{scid}")
        cmd = (f"CLASSPATH={REMOTE_JAR} app_process / com.genymobile.scrcpy.Server {self.version} "
               f"scid={scid} log_level=info tunnel_forward=true audio=false control=false cleanup=false "
               f"raw_stream=true video_source=camera camera_id={self.camera_id} "
               f"max_size={self.max_size} camera_fps={self.fps} video_bit_rate={self.bitrate}")
        self._log.clear()
        self._proc = subprocess.Popen(self._adb_args("shell", cmd), stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        threading.Thread(target=self._pump, args=(self._proc,), name="scrcpy-log", daemon=True).start()
        log.info("scrcpy-server %s iniciado (cámara %s, puerto %d).", self.version, self.camera_id, self._port)
        return f"tcp://127.0.0.1:{self._port}"

    def _pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout or []:
            line = line.rstrip()
            if line:
                self._log.append(line)
                if "ERROR" in line or "Exception" in line:
                    log.warning("scrcpy-server: %s", line)

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._port:
            try:
                self._run("forward", "--remove", f"tcp:{self._port}", timeout=5)
            except AndroidBridgeError:
                pass
            self._port = 0

    def retryable(self) -> bool:
        """Cámara ocupada de forma pasajera (p. ej. el desbloqueo facial de
        Samsung la toma unos segundos con el celular bloqueado)."""
        text = "\n".join(self._log)
        return any(k in text for k in ("Higher-priority client", "currently unavailable",
                                       "limit for number of open cameras"))

    def hint(self) -> str:
        text = "\n".join(self._log)
        if "limit for number of open cameras" in text:
            return ("Otra función del celular está usando la cámara (normalmente el desbloqueo facial con "
                    "el celular bloqueado). Desbloquéalo o espera unos segundos y vuelve a pulsar Cámara.")
        if "Higher-priority client" in text or "currently unavailable" in text:
            return ("La cámara del celular la está usando otra app (DroidCam, scrcpy, la app Cámara...). "
                    "Ciérrala y vuelve a pulsar Cámara.")
        if "ClassNotFoundException" in text:
            return "El celular no encontró scrcpy-server. Revisa SCRCPY_SERVER en .env."
        if "server version" in text.lower() or "does not match" in text.lower():
            return "La versión de scrcpy-server no coincide: revisa SCRCPY_VERSION en .env."
        if self._proc is not None and self._proc.poll() is not None:
            last = next((l for l in reversed(self._log) if "ERROR" in l), "")
            return f"scrcpy-server se detuvo. {last}".strip()
        return ""


def _scrcpy_version(exe: Path) -> str:
    try:
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.TimeoutExpired):
        return os.environ.get("SCRCPY_VERSION", "")
    m = re.search(r"scrcpy\s+v?(\d+(?:\.\d+)+)", out)
    return m.group(1) if m else ""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
