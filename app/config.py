"""
Configuración centralizada del nodo de visión.

Todos los valores se leen de variables de entorno (o de un archivo `.env` en la
raíz del proyecto). Así no hay secretos ni rutas "hardcodeadas" en el código,
a diferencia del antiguo `scanner.py` (TARGET_LPN / CAMERA_INDEX globales).
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Parser mínimo de `.env` (KEY=VALUE) para no añadir dependencias.

    Las variables ya definidas en el entorno tienen prioridad.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _resolve(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else BASE_DIR / p


@dataclass
class Settings:
    # --- Identidad de la estación -------------------------------------------
    station_id: str = field(default_factory=lambda: _env("STATION_ID", "PACK-01"))
    # Varias estaciones en este PC: "PACK-01=http://IP:4747/video;PACK-02=1;PACK-03="
    # (URL = cámara de red, número = cámara USB, vacío = solo simulación).
    # Vacío = una sola estación STATION_ID con CAMERA_URL / CAMERA_INDEX.
    stations: str = field(default_factory=lambda: _env("STATIONS", ""))

    # --- Seguridad -------------------------------------------------------------
    # API Key de la estación: se intercambia por un JWT de corta duración.
    api_key: str = field(default_factory=lambda: _env("API_KEY", "dev-station-key-change-me"))
    # Secreto para firmar JWT (HS256). Si no se define, se genera uno aleatorio
    # por arranque (los tokens dejan de valer al reiniciar: seguro por defecto).
    jwt_secret: str = field(default_factory=lambda: _env("JWT_SECRET", secrets.token_urlsafe(48)))
    jwt_expire_minutes: int = field(default_factory=lambda: _env_int("JWT_EXPIRE_MINUTES", 480))
    # Usuarios (código + rol + hash del PIN). Si el archivo no existe se crea con
    # un admin ADMIN_CODE / ADMIN_PIN (por defecto ADMIN / 1234, solo desarrollo).
    users_csv: Path = field(default_factory=lambda: _resolve(_env("USERS_CSV", "data/users.csv")))
    admin_code: str = field(default_factory=lambda: _env("ADMIN_CODE", "ADMIN"))
    admin_pin: str = field(default_factory=lambda: _env("ADMIN_PIN", "1234"))

    # --- Visión ----------------------------------------------------------------
    camera_index: int = field(default_factory=lambda: _env_int("CAMERA_INDEX", 0))
    # Backend de captura de OpenCV: auto | msmf | dshow | any (auto prueba varios).
    camera_backend: str = field(default_factory=lambda: _env("CAMERA_BACKEND", "auto"))
    # Cámara de red (p. ej. DroidCam: http://IP:4747/video). Si se define, se usa
    # en lugar de CAMERA_INDEX.
    camera_url: str = field(default_factory=lambda: _env("CAMERA_URL", ""))
    # Celular por USB: si CAMERA_URL apunta a 127.0.0.1, la app usa adb para
    # redirigir el puerto y abrir la app de cámara en el celular.
    adb_path: str = field(default_factory=lambda: _env("ADB_PATH", ""))
    android_camera_app: str = field(default_factory=lambda: _env("ANDROID_CAMERA_APP", "com.dev47apps.obsdroidcam"))
    # Modo directo CAMERA_URL=scrcpy://0: ruta de scrcpy-server y su versión.
    # Vacíos = junto a ADB_PATH / detectar con `scrcpy --version`.
    scrcpy_server: str = field(default_factory=lambda: _env("SCRCPY_SERVER", ""))
    scrcpy_version: str = field(default_factory=lambda: _env("SCRCPY_VERSION", ""))
    model_path: Path = field(default_factory=lambda: _resolve(_env("MODEL_PATH", "models/best.pt")))
    # Nº de frames consecutivos sin lectura en Etapa 1 antes de activar Etapa 2.
    fallback_after_n_frames: int = field(default_factory=lambda: _env_int("FALLBACK_AFTER_N_FRAMES", 8))
    # Con Etapa 2 activa, ejecutar el modelo cada K frames (ahorro de CPU).
    stage2_every_k: int = field(default_factory=lambda: _env_int("STAGE2_EVERY_K", 2))
    target_fps: int = field(default_factory=lambda: _env_int("TARGET_FPS", 12))
    # Modo inicial de la fuente de vídeo: "simulation" o "camera".
    default_source: str = field(default_factory=lambda: _env("DEFAULT_SOURCE", "simulation"))

    # --- Etapa 3: OCR de texto -------------------------------------------------
    # Si el EAN no se lee, identificar el producto por el texto impreso.
    ocr_enabled: bool = field(default_factory=lambda: _env("OCR_ENABLED", "1").lower() in ("1", "true", "yes", "si"))
    ocr_interval_ms: int = field(default_factory=lambda: _env_int("OCR_INTERVAL_MS", 700))
    ocr_min_score: float = field(default_factory=lambda: float(_env("OCR_MIN_SCORE", "0.5")))

    # --- Rutas -----------------------------------------------------------------
    orders_csv: Path = field(default_factory=lambda: _resolve(_env("ORDERS_CSV", "data/orders.csv")))
    evidence_dir: Path = field(default_factory=lambda: _resolve(_env("EVIDENCE_DIR", "evidence")))
    audit_log_path: Path = field(default_factory=lambda: _resolve(_env("AUDIT_LOG", "logs/audit.jsonl")))

    # --- Lógica de conteo --------------------------------------------------------
    # Un mismo EAN solo vuelve a contar si desaparece del campo de visión al
    # menos `rearm_frames` frames seguidos (evita contar 30 veces un producto).
    rearm_frames: int = field(default_factory=lambda: _env_int("REARM_FRAMES", 18))
    # Contar por separado unidades con el mismo EAN visibles a la vez (2 cajas
    # iguales = 2). Desactivar si algún envase trae el código impreso 2 veces.
    count_identical: bool = field(default_factory=lambda: _env("COUNT_IDENTICAL", "1").lower() in ("1", "true", "yes", "si"))

    # --- Texto para pegar en PuTTY (WMS) al cerrar la caja ----------------------
    # Celdas separadas por "|"; cada celda termina en Enter (celda vacía = solo Enter).
    # Campos: {lpn} {order_id} {station_id} {closure_code}. Vacío = desactivado.
    putty_sequence: str = field(default_factory=lambda: _env("PUTTY_SEQUENCE", "{lpn}||2"))


settings = Settings()
