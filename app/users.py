"""
Usuarios de la estación y sus roles.

* Archivo `data/users.csv` (CODE, ROLE, PIN_HASH, ACTIVE). Nunca guarda nombres
  ni PIN en claro: solo el código de operario (usuario WMS / nº de credencial)
  y un hash PBKDF2-SHA256 con sal del PIN.
* Roles: `operator` (packing), `supervisor` (monitor, incidencias, auditoría) y
  `admin` (todo lo anterior + usuarios, órdenes, cámara y pruebas).
* Si el archivo no existe se crea con un único admin: código `ADMIN_CODE`
  (por defecto ADMIN) y PIN `ADMIN_PIN` (por defecto 1234, solo desarrollo).
* Tras `MAX_FAILURES` PIN incorrectos seguidos el código queda bloqueado
  `LOCKOUT_S` segundos (un PIN de 4 dígitos no aguanta fuerza bruta).

CLI:
    python -m app.users hash-pin 1234     # hash para pegar a mano en users.csv
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import logging
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

log = logging.getLogger(__name__)

ROLES = ("operator", "supervisor", "admin")
CODE_RE = re.compile(r"^[A-Z0-9._-]{2,32}$")
PIN_RE = re.compile(r"^\d{4,12}$")
PBKDF2_ITERATIONS = 200_000
MAX_FAILURES = 5
LOCKOUT_S = 300
FIELDS = ("CODE", "ROLE", "PIN_HASH", "ACTIVE")


class UserError(ValueError):
    """Dato de usuario inválido o regla de negocio incumplida."""


class LoginLocked(RuntimeError):
    def __init__(self, seconds: int):
        super().__init__(f"Demasiados intentos. Espera {seconds} s.")
        self.seconds = seconds


def hash_pin(pin: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    if not PIN_RE.match(pin or ""):
        raise UserError("El PIN debe tener entre 4 y 12 dígitos")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def check_pin(pin: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", (pin or "").encode(), bytes.fromhex(salt), int(iterations)).hex()
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(got, digest)


@dataclass(frozen=True)
class User:
    code: str
    role: str
    pin_hash: str
    active: bool = True

    def public(self) -> dict:
        return {"code": self.code, "role": self.role, "active": self.active}


def normalize_code(code: str) -> str:
    code = (code or "").strip().upper()
    if not CODE_RE.match(code):
        raise UserError("Código no válido (2-32 caracteres: letras, números, . _ -)")
    return code


def _check_role(role: str) -> str:
    if role not in ROLES:
        raise UserError(f"Rol no válido: {role}")
    return role


class UserStore:
    def __init__(self, path: Path, admin_code: str = "ADMIN", admin_pin: str = "1234"):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._users: dict[str, User] = {}
        self._failures: dict[str, tuple[int, float]] = {}  # code -> (fallos, bloqueado_hasta)
        if self.path.exists():
            self._load()
        else:
            code = normalize_code(admin_code)
            if admin_pin == "1234":
                log.warning("Se crea %s con el admin %s y PIN de desarrollo 1234: cámbialo en la vista Admin.",
                            self.path, code)
            try:
                pin_hash = hash_pin(admin_pin)
            except UserError as exc:
                raise UserError(f"ADMIN_PIN no válido: {exc}") from exc
            self._users[code] = User(code, "admin", pin_hash)
            self._save()

    # -- Persistencia -----------------------------------------------------------
    def _load(self) -> None:
        with open(self.path, "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                try:
                    code = normalize_code(row.get("CODE", ""))
                    role = _check_role((row.get("ROLE") or "").strip().lower())
                except UserError as exc:
                    log.warning("users.csv: fila ignorada (%s)", exc)
                    continue
                active = (row.get("ACTIVE") or "1").strip().lower() in ("1", "true", "yes", "si")
                self._users[code] = User(code, role, (row.get("PIN_HASH") or "").strip(), active)
        if not any(u.role == "admin" and u.active for u in self._users.values()):
            log.warning("%s no tiene ningún admin activo: nadie podrá gestionar usuarios.", self.path)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(FIELDS)
            for u in sorted(self._users.values(), key=lambda u: (ROLES.index(u.role), u.code)):
                w.writerow([u.code, u.role, u.pin_hash, "1" if u.active else "0"])
        tmp.replace(self.path)  # escritura atómica: nunca queda un CSV a medias

    # -- Login ----------------------------------------------------------------
    def authenticate(self, code: str, pin: str) -> User | None:
        """Devuelve el usuario si el PIN es correcto. Lanza `LoginLocked` si el
        código está bloqueado por intentos fallidos."""
        try:
            code = normalize_code(code)
        except UserError:
            return None
        with self._lock:
            fails, until = self._failures.get(code, (0, 0.0))
            now = time.time()
            if until > now:
                raise LoginLocked(int(until - now) + 1)
            user = self._users.get(code)
            # Se calcula el hash aunque el usuario no exista: mismo tiempo de respuesta.
            ok = check_pin(pin, user.pin_hash if user else self._dummy_hash())
            if user and ok and user.active:
                self._failures.pop(code, None)
                return user
            fails += 1
            self._failures[code] = (0, now + LOCKOUT_S) if fails >= MAX_FAILURES else (fails, 0.0)
            return None

    _dummy: str | None = None

    @classmethod
    def _dummy_hash(cls) -> str:
        if cls._dummy is None:
            cls._dummy = hash_pin("".join(secrets.choice("0123456789") for _ in range(8)))
        return cls._dummy

    # -- Gestión (vista Admin) --------------------------------------------------
    def all(self) -> list[dict]:
        with self._lock:
            return [u.public() for u in sorted(self._users.values(),
                                               key=lambda u: (ROLES.index(u.role), u.code))]

    def get(self, code: str) -> User | None:
        with self._lock:
            return self._users.get(code)

    def create(self, code: str, role: str, pin: str) -> User:
        code = normalize_code(code)
        user = User(code, _check_role(role), hash_pin(pin))
        with self._lock:
            if code in self._users:
                raise UserError(f"El usuario {code} ya existe")
            self._users[code] = user
            self._save()
        return user

    def update(self, code: str, *, role: str | None = None, active: bool | None = None,
               pin: str | None = None) -> User:
        with self._lock:
            user = self._users.get(code)
            if user is None:
                raise KeyError(code)
            new = replace(user,
                          role=_check_role(role) if role is not None else user.role,
                          active=user.active if active is None else active,
                          pin_hash=hash_pin(pin) if pin else user.pin_hash)
            others = [u for c, u in self._users.items() if c != code]
            if not any(u.role == "admin" and u.active for u in [*others, new]):
                raise UserError("Debe quedar al menos un admin activo")
            self._users[code] = new
            if pin:
                self._failures.pop(code, None)  # PIN nuevo: se levanta el bloqueo
            self._save()
            return new


def _cli(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "hash-pin":
        print(hash_pin(argv[1]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
