"""
Órdenes de packing y estado de auditoría de la caja.

Adaptado de `src/database.py` (load_lpn_from_csv): mismo formato CSV con
DictReader y `utf-8-sig`, agrupando por orden e indexando por EAN.

Cambios respecto al original:
  * Se elimina la columna CLIENT: el sistema solo maneja order_id, sku, ean y
    cantidad (cero datos personales).
  * Validación del dígito de control EAN-13 y errores tipados en vez de
    print/None.
  * `ScanGate`: confirmación temporal + antirrebote para no contar varias
    veces el mismo producto que permanece frente a la cámara.
  * `OrderSession`: comparación requerido vs escaneado y bloqueo de cierre.
"""

from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path

from .ean import is_valid_ean13

REQUIRED_COLUMNS = {"ORDER_ID", "LPN", "SKU", "EAN", "PRODUCT_NAME", "EXPECTED_QTY"}


class OrdersFileError(RuntimeError):
    """El CSV de órdenes no existe o tiene un formato inválido."""


@dataclass(frozen=True)
class Item:
    sku: str
    ean: str
    name: str
    expected_qty: int
    # Frases que identifican el producto por OCR (Etapa 3). Vacío = usar `name`.
    ocr_keywords: tuple[str, ...] = ()

    @property
    def ocr_phrases(self) -> tuple[str, ...]:
        return self.ocr_keywords or (self.name,)


@dataclass
class Order:
    order_id: str
    lpn: str
    items: dict[str, Item] = field(default_factory=dict)  # clave: EAN

    def summary(self) -> dict:
        return {"order_id": self.order_id, "lpn": self.lpn,
                "lines": len(self.items),
                "units": sum(i.expected_qty for i in self.items.values())}


def load_orders(file_path: Path) -> dict[str, Order]:
    """Carga todas las órdenes del CSV. Lanza `OrdersFileError` si algo falla."""
    if not Path(file_path).exists():
        raise OrdersFileError(f"Archivo de órdenes no encontrado: {file_path}")

    orders: dict[str, Order] = {}
    with open(file_path, mode="r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
        if missing:
            raise OrdersFileError(f"Faltan columnas en {file_path}: {sorted(missing)}")
        for line_no, row in enumerate(reader, start=2):
            ean = row["EAN"].strip()
            if not is_valid_ean13(ean):
                raise OrdersFileError(f"Línea {line_no}: EAN-13 inválido {ean!r}")
            try:
                qty = int(row["EXPECTED_QTY"].strip())
            except ValueError as exc:
                raise OrdersFileError(f"Línea {line_no}: cantidad inválida") from exc
            order_id = row["ORDER_ID"].strip()
            order = orders.setdefault(order_id, Order(order_id, row["LPN"].strip()))
            # Columna opcional: frases separadas por "|" (p. ej. "CeraVe|3612624747718").
            keywords = tuple(k.strip() for k in (row.get("OCR_KEYWORDS") or "").split("|") if k.strip())
            order.items[ean] = Item(row["SKU"].strip(), ean, row["PRODUCT_NAME"].strip(), qty, keywords)
    if not orders:
        raise OrdersFileError(f"{file_path} no contiene órdenes")
    return orders


# ---------------------------------------------------------------------------
# Confirmación temporal / antirrebote
# ---------------------------------------------------------------------------
class ScanGate:
    """Convierte "códigos visibles por frame" en "escaneos" discretos.

    * Un código se confirma tras verse en `confirm_frames` frames procesados
      consecutivos (filtra lecturas erróneas aisladas del decodificador).
    * Cuenta unidades iguales a la vez: si se ven 2 cajas con el mismo EAN
      (de forma estable durante `confirm_frames` frames) cuenta 2; si luego
      aparece una 3ª mientras siguen las otras, cuenta 1 más.
    * Tras contar, el código queda desarmado hasta que desaparece del campo de
      visión durante `rearm_frames` frames seguidos (el producto se retiró).
    """

    def __init__(self, confirm_frames: int = 2, rearm_frames: int = 6):
        self.confirm_frames = max(1, confirm_frames)
        self.rearm_frames = max(1, rearm_frames)
        self._history: dict[str, list[int]] = {}  # nº de unidades en los últimos frames
        self._absent: dict[str, int] = {}          # frames consecutivos ausente
        self._counted: dict[str, int] = {}         # unidades ya contadas en esta aparición

    def reset(self) -> None:
        self._history.clear()
        self._absent.clear()
        self._counted.clear()

    def update(self, visible: "set[str] | dict[str, int]") -> list[str]:
        """`visible`: códigos del frame (set) o código -> nº de unidades (dict).
        Devuelve un elemento por cada unidad nueva confirmada."""
        counts = visible if isinstance(visible, dict) else dict.fromkeys(visible, 1)
        confirmed: list[str] = []
        for code, n in counts.items():
            if n <= 0:
                continue
            self._absent[code] = 0
            hist = self._history.setdefault(code, [])
            hist.append(n)
            del hist[:-self.confirm_frames]
            if len(hist) < self.confirm_frames:
                continue
            stable = min(hist)  # unidades vistas en TODOS los frames de confirmación
            new = stable - self._counted.get(code, 0)
            if new > 0:
                confirmed.extend([code] * new)
                self._counted[code] = stable
        for code in list(self._history):
            if counts.get(code, 0) > 0:
                continue
            self._history[code] = []
            self._absent[code] = self._absent.get(code, 0) + 1
            if self._absent[code] >= self.rearm_frames:
                for d in (self._history, self._absent, self._counted):
                    d.pop(code, None)
        return confirmed


# ---------------------------------------------------------------------------
# Sesión de auditoría de una caja
# ---------------------------------------------------------------------------
class Verdict(str, Enum):
    MATCH = "MATCH"                  # producto esperado, dentro de la cantidad
    OVER_QUANTITY = "OVER_QUANTITY"  # producto esperado, pero sobra
    WRONG_SKU = "WRONG_SKU"          # producto que no pertenece a la orden


@dataclass
class ScanEvent:
    verdict: Verdict
    order_id: str
    ean: str
    sku: str | None
    name: str | None
    scanned_qty: int
    expected_qty: int
    engine: str
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["verdict"] = self.verdict.value
        return d


class OrderSession:
    """Auditoría de una caja.

    Flujo de cierre:
      1. `diagnose()` al pulsar "Cerrar orden": compara requerido vs escaneado.
      2. Si hay incidencias nuevas se registran (reporte Excel) y los productos
         que sobran o no son de la orden quedan marcados para RETIRAR.
      3. El operario los saca y vuelve a pulsar "Cerrar orden": confirma el
         retiro (`confirm_removal()`) y, si la orden está al 100 %, se cierra.
    Los faltantes nunca se "arreglan" retirando: bloquean el cierre hasta
    escanear lo que falta.
    """

    def __init__(self, order: Order, operator: str = ""):
        self.order = order
        self.operator = operator
        self.scanned: dict[str, int] = {ean: 0 for ean in order.items}
        self.unexpected: dict[str, int] = {}
        self.errors: list[ScanEvent] = []          # histórico de lecturas erróneas
        self.pending_removal: dict[str, int] = {}  # ean -> unidades a retirar
        self.reported: set[tuple] = set()          # incidencias ya registradas
        self.closed = False
        self.closure_code: str | None = None  # código de cierre (audit log)
        self.putty_text: str | None = None    # texto para pegar en PuTTY (WMS)
        self.started_at = time.time()

    # -- Registro -----------------------------------------------------------
    def register_scan(self, ean: str, engine: str) -> ScanEvent:
        item = self.order.items.get(ean)
        if item is None:
            self.unexpected[ean] = self.unexpected.get(ean, 0) + 1
            ev = ScanEvent(Verdict.WRONG_SKU, self.order.order_id, ean, None, None,
                           self.unexpected[ean], 0, engine)
            self.errors.append(ev)
            return ev
        self.scanned[ean] += 1
        verdict = Verdict.MATCH if self.scanned[ean] <= item.expected_qty else Verdict.OVER_QUANTITY
        ev = ScanEvent(verdict, self.order.order_id, ean, item.sku, item.name,
                       self.scanned[ean], item.expected_qty, engine)
        if verdict is not Verdict.MATCH:
            self.errors.append(ev)
        return ev

    # -- Diagnóstico ------------------------------------------------------------
    def removable(self) -> dict[str, int]:
        """Unidades que hay que sacar de la caja: SKU erróneos y sobrantes."""
        out = dict(self.unexpected)
        for ean, item in self.order.items.items():
            extra = self.scanned[ean] - item.expected_qty
            if extra > 0:
                out[ean] = extra
        return out

    def incidents(self) -> list[dict]:
        """Diferencias actuales entre lo requerido y lo escaneado."""
        rows = []
        for ean, item in self.order.items.items():
            got = self.scanned[ean]
            if got != item.expected_qty:
                rows.append({"tipo": "SOBRANTE" if got > item.expected_qty else "FALTANTE",
                             "ean": ean, "sku": item.sku, "producto": item.name,
                             "esperado": item.expected_qty, "escaneado": got})
        for ean, n in self.unexpected.items():
            rows.append({"tipo": "SKU_ERRONEO", "ean": ean, "sku": "",
                         "producto": "NO PERTENECE A LA ORDEN", "esperado": 0, "escaneado": n})
        return rows

    @staticmethod
    def _key(inc: dict) -> tuple:
        # Un faltante se registra una vez por producto; un sobrante o SKU erróneo
        # se vuelve a registrar si aumenta (llegó otra unidad que no toca).
        if inc["tipo"] == "FALTANTE":
            return ("FALTANTE", inc["ean"])
        return (inc["tipo"], inc["ean"], inc["escaneado"])

    def diagnose(self) -> dict:
        """Resultado de pulsar "Cerrar orden".

        stage:
          OK               -> todo correcto, se puede cerrar.
          REPORTED         -> incidencias nuevas: se registran y se marcan para retirar.
          CONFIRM_REMOVAL  -> ya registradas: falta confirmar que se sacaron.
          MISSING          -> solo faltan productos ya registrados: escanear lo que falta.
        """
        incidents = self.incidents()
        new = [i for i in incidents if self._key(i) not in self.reported]
        if not incidents:
            stage = "OK"
        elif new:
            self.reported.update(self._key(i) for i in new)
            self.pending_removal = self.removable()
            stage = "REPORTED"
        elif self.pending_removal and self.pending_removal == self.removable():
            stage = "CONFIRM_REMOVAL"
        else:
            stage = "MISSING"
        return {"stage": stage, "incidents": incidents, "new_incidents": new,
                "to_remove": self._removal_lines(), "missing": [i for i in incidents if i["tipo"] == "FALTANTE"]}

    def _removal_lines(self) -> list[dict]:
        lines = []
        for ean, qty in self.pending_removal.items():
            item = self.order.items.get(ean)
            lines.append({"ean": ean, "sku": item.sku if item else "",
                          "producto": item.name if item else "NO PERTENECE A LA ORDEN", "cantidad": qty})
        return lines

    def can_confirm_removal(self) -> bool:
        """Solo se confirma lo que ya se registró y marcó (sin novedades desde entonces)."""
        return bool(self.pending_removal) and self.pending_removal == self.removable()

    def confirm_removal(self) -> list[dict]:
        """El operario confirma que sacó de la caja los productos marcados."""
        removed = self._removal_lines()
        for ean, qty in self.pending_removal.items():
            if ean in self.unexpected:
                del self.unexpected[ean]
            else:
                self.scanned[ean] -= qty
        self.pending_removal = {}
        return removed

    # -- Estado ---------------------------------------------------------------
    @property
    def has_errors(self) -> bool:
        """Hay en la caja algo que no toca (SKU erróneo o sobrante)."""
        return bool(self.removable())

    @property
    def is_complete(self) -> bool:
        """Match 100 %: todas las líneas exactas y ningún error."""
        return not self.has_errors and all(
            self.scanned[ean] == item.expected_qty for ean, item in self.order.items.items()
        )

    @property
    def status(self) -> str:
        if self.closed:
            return "CLOSED"
        if self.pending_removal:
            return "PENDING_REMOVAL"
        if self.has_errors:
            return "ERROR"
        return "COMPLETE" if self.is_complete else "IN_PROGRESS"

    def close(self) -> bool:
        """Cierra la caja solo si está completa (Match 100 %)."""
        if self.closed:
            return True
        if self.is_complete:
            self.closed = True
            return True
        return False

    def to_dict(self) -> dict:
        lines: list[dict] = []
        for ean, item in self.order.items.items():
            got = self.scanned[ean]
            state = "OK" if got == item.expected_qty else ("OVER" if got > item.expected_qty else "PENDING")
            lines.append({"sku": item.sku, "ean": ean, "name": item.name,
                          "expected": item.expected_qty, "scanned": got, "state": state,
                          "to_remove": self.pending_removal.get(ean, 0)})
        for ean, n in self.unexpected.items():
            lines.append({"sku": None, "ean": ean, "name": "NO PERTENECE A LA ORDEN",
                          "expected": 0, "scanned": n, "state": "WRONG",
                          "to_remove": self.pending_removal.get(ean, 0)})
        total_exp = sum(i.expected_qty for i in self.order.items.values())
        total_ok = sum(min(self.scanned[e], i.expected_qty) for e, i in self.order.items.items())
        return {
            "order_id": self.order.order_id,
            "lpn": self.order.lpn,
            "operator": self.operator,
            "status": self.status,
            "is_complete": self.is_complete,
            "has_errors": self.has_errors,
            "pending_removal": bool(self.pending_removal),
            "closed": self.closed,
            "closure_code": self.closure_code,
            "putty_text": self.putty_text,
            "progress": {"scanned": total_ok, "expected": total_exp},
            "lines": lines,
        }
