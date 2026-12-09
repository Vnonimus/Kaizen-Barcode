"""
Seguridad del nodo de visión.

* API Key de estación  -> se intercambia por un JWT HS256 de corta duración.
* JWT                   -> protege todos los endpoints REST y el WebSocket.
                           Lleva el rol del usuario (operator | supervisor |
                           admin) y `require_role` limita cada endpoint.
* Evidencia             -> SHA-256 de la imagen JPEG guardada en disco.
* Audit log             -> JSONL append-only con cadena de hashes
                           (cada entrada incluye el hash de la anterior: si se
                           edita o borra una línea, la cadena deja de validar).
* Anonimización         -> whitelist estricta de campos: solo order_id, sku,
                           ean, cantidad y metadatos técnicos. Ningún dato
                           personal de clientes sale del nodo.

CLI:
    python -m app.security verify-log [ruta]  # verifica la cadena del audit log
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sys
import threading
import time
from collections import deque
from pathlib import Path

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings

log = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"


# ---------------------------------------------------------------------------
# Gestor de autenticación
# ---------------------------------------------------------------------------
class SecurityManager:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        if cfg.api_key == "dev-station-key-change-me":
            log.warning("API_KEY por defecto en uso. Define API_KEY en .env para producción.")

    # -- API Key -> JWT -------------------------------------------------------
    def check_api_key(self, key: str | None) -> bool:
        return bool(key) and hmac.compare_digest(key.encode(), self.cfg.api_key.encode())

    def issue_token(self, operator: str, role: str) -> dict:
        """`operator` es el código del operario (usuario WMS / nº de credencial), no su nombre:
        identifica al responsable en el reporte de incidencias sin guardar datos personales."""
        now = int(time.time())
        exp = now + self.cfg.jwt_expire_minutes * 60
        payload = {"sub": self.cfg.station_id, "op": operator, "role": role, "iat": now, "exp": exp,
                   "jti": secrets.token_hex(8)}
        token = jwt.encode(payload, self.cfg.jwt_secret, algorithm=JWT_ALGORITHM)
        return {"access_token": token, "token_type": "bearer", "expires_at": exp,
                "station_id": self.cfg.station_id, "operator": operator, "role": role}

    def decode_token(self, token: str) -> dict:
        try:
            return jwt.decode(token, self.cfg.jwt_secret, algorithms=[JWT_ALGORITHM],
                              options={"require": ["exp", "sub"]})
        except jwt.PyJWTError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token inválido o expirado",
                                headers={"WWW-Authenticate": "Bearer"}) from exc


# -- Dependencias FastAPI -------------------------------------------------------
_bearer = HTTPBearer(auto_error=False)


def get_security(request: Request) -> SecurityManager:
    return request.app.state.security


def require_api_key(request: Request, sec: SecurityManager = Depends(get_security)) -> None:
    if not sec.check_api_key(request.headers.get("X-API-Key")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "API Key inválida")


def require_jwt(creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
                sec: SecurityManager = Depends(get_security)) -> dict:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Falta token Bearer",
                            headers={"WWW-Authenticate": "Bearer"})
    return sec.decode_token(creds.credentials)


def require_role(*roles: str):
    """Dependencia FastAPI: JWT válido y rol permitido (403 si no)."""
    def dep(claims: dict = Depends(require_jwt)) -> dict:
        if claims.get("role") not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu rol no tiene acceso a esta función")
        return claims
    return dep


# ---------------------------------------------------------------------------
# Evidencia y audit log
# ---------------------------------------------------------------------------
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Únicos campos que pueden salir del nodo en el payload de auditoría.
ALLOWED_PAYLOAD_FIELDS = ("order_id", "sku", "ean", "cantidad")


def anonymize(payload: dict) -> dict:
    """Whitelist estricta: cualquier otro campo (cliente, dirección...) se descarta."""
    return {k: payload[k] for k in ALLOWED_PAYLOAD_FIELDS if k in payload}


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


GENESIS_HASH = "0" * 64


class AuditLog:
    """Log append-only con cadena de hashes (tamper-evident)."""

    def __init__(self, path: Path, evidence_dir: Path, station_id: str):
        self.path = Path(path)
        self.evidence_dir = Path(evidence_dir)
        self.station_id = station_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_hash = self._read_last_hash()

    def _read_last_hash(self) -> str:
        if not self.path.exists():
            return GENESIS_HASH
        last = GENESIS_HASH
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = json.loads(line)["entry_hash"]
        return last

    def save_evidence(self, jpeg: bytes) -> str:
        """Guarda la evidencia con su SHA-256 como nombre y devuelve el hash."""
        digest = sha256_bytes(jpeg)
        target = self.evidence_dir / f"{digest}.jpg"
        if not target.exists():
            target.write_bytes(jpeg)
        return digest

    def evidence_path(self, digest: str) -> Path | None:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return None  # evita path traversal
        p = self.evidence_dir / f"{digest}.jpg"
        return p if p.exists() else None

    def append(self, event: str, payload: dict, evidence_sha256: str | None = None,
               extra: dict | None = None, station_id: str | None = None) -> dict:
        with self._lock:
            entry = {
                "ts": round(time.time(), 3),
                "station_id": station_id or self.station_id,
                "event": event,
                "payload": anonymize(payload),
                "evidence_sha256": evidence_sha256,
                **(extra or {}),
                "prev_hash": self._last_hash,
            }
            entry["entry_hash"] = sha256_bytes(_canonical(entry))
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._last_hash = entry["entry_hash"]
            return entry

    def search(self, predicate, limit: int = 500) -> list[dict]:
        """Últimas `limit` entradas que cumplen `predicate` (más recientes primero)."""
        if not self.path.exists():
            return []
        found: deque[dict] = deque(maxlen=limit)
        with self._lock, open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    entry = json.loads(line)
                    if predicate(entry):
                        found.append(entry)
        return list(reversed(found))

    def tail(self, limit: int = 50) -> list[dict]:
        if not self.path.exists():
            return []
        with self._lock, open(self.path, "r", encoding="utf-8") as fh:
            lines = deque(fh, maxlen=limit)
        return [json.loads(line) for line in reversed(lines) if line.strip()]


def verify_chain(path: Path) -> tuple[bool, int, str]:
    """Recalcula la cadena. Devuelve (ok, nº de entradas, mensaje)."""
    prev = GENESIS_HASH
    n = 0
    if not Path(path).exists():
        return True, 0, "log vacío"
    with open(path, "r", encoding="utf-8") as fh:
        for n, line in enumerate((l for l in fh if l.strip()), start=1):
            entry = json.loads(line)
            stored = entry.pop("entry_hash")
            if entry.get("prev_hash") != prev:
                return False, n, f"entrada {n}: prev_hash no coincide"
            if sha256_bytes(_canonical(entry)) != stored:
                return False, n, f"entrada {n}: contenido alterado"
            prev = stored
    return True, n, "cadena íntegra"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cli(argv: list[str]) -> int:
    if argv and argv[0] == "verify-log":
        from .config import settings
        ok, n, msg = verify_chain(Path(argv[1]) if len(argv) > 1 else settings.audit_log_path)
        print(f"{'OK' if ok else 'ALTERADO'} ({n} entradas): {msg}")
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
