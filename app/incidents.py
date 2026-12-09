"""
Reporte de incidencias de packing (faltantes, sobrantes y SKU erróneos).

Reconstruye cada auditoría de caja a partir del audit log (JSONL con cadena de
hashes) y la compara con las cantidades esperadas de `orders.csv`:

  * FALTANTE     -> se escanearon menos unidades de las esperadas.
  * SOBRANTE     -> se escanearon más unidades de las esperadas.
  * SKU_ERRONEO  -> llegó un EAN que no pertenece a la orden.

Una auditoría empieza en SESSION_START y termina con BOX_CLOSED /
BOX_CLOSED_SUPERVISOR_OVERRIDE (logs antiguos), o cuando empieza otra en la
MISMA estación (queda "SIN CERRAR"). Con varias estaciones las entradas se
intercalan en el log: cada una se sigue por separado con su `station_id`.
Además:

  * VALIDATION_FAILED -> el operario pulsó "Cerrar orden" y había diferencias:
                         se reportan aunque luego se corrijan (p. ej. un
                         faltante que se escaneó después).
  * ITEMS_REMOVED     -> el operario confirmó que sacó los productos marcados.

Los faltantes de una caja abierta que aún no se validó no se reportan: se
puede seguir escaneando.

Responsable: se guarda el CÓDIGO de operario (usuario WMS / nº de credencial)
con el que se entró en la estación, nunca su nombre. El resto del Excel es lo
que ya guarda el audit log (orden, LPN, estación, horas, evidencia).
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .orders import Order

INCIDENT_TYPES = ("FALTANTE", "SOBRANTE", "SKU_ERRONEO")
CLOSE_EVENTS = ("BOX_CLOSED", "BOX_CLOSED_SUPERVISOR_OVERRIDE")


@dataclass
class _Audit:
    order_id: str
    station_id: str
    started_at: float
    closed_at: float | None = None
    close_type: str = "SIN CERRAR"
    closure_code: str | None = None
    operator: str = ""
    reported: dict[tuple[str, str], dict] = field(default_factory=dict)  # (tipo, ean) -> incidencia
    removed: set[str] = field(default_factory=set)  # EAN retirados (confirmado por el operario)
    open: bool = True  # sigue siendo la sesión activa (último SESSION_START del log)
    scanned: dict[str, int] = field(default_factory=dict)
    wrong: dict[str, int] = field(default_factory=dict)
    evidence: dict[str, list[str]] = field(default_factory=dict)  # ean -> hashes de errores


def _read_entries(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _audits_from_log(entries: list[dict]) -> list[_Audit]:
    audits: list[_Audit] = []
    by_station: dict[str, _Audit] = {}  # auditoría en curso de cada estación
    for e in entries:
        ev, p = e.get("event", ""), e.get("payload") or {}
        station = e.get("station_id", "")
        current = by_station.get(station)
        if ev == "SESSION_START":
            if current is not None:
                current.open = False
            current = by_station[station] = _Audit(p.get("order_id", ""), station, e["ts"],
                                                   operator=e.get("operator") or "")
            audits.append(current)
        elif current is None or current.closed_at is not None:
            continue  # evento fuera de una auditoría abierta
        elif ev.startswith("SCAN_"):
            ean, verdict = p.get("ean", ""), e.get("verdict")
            if verdict == "WRONG_SKU":
                current.wrong[ean] = current.wrong.get(ean, 0) + 1
            else:
                current.scanned[ean] = current.scanned.get(ean, 0) + 1
            if verdict != "MATCH" and e.get("evidence_sha256"):
                current.evidence.setdefault(ean, []).append(e["evidence_sha256"])
        elif ev == "VALIDATION_FAILED":
            for inc in e.get("incidents") or []:
                key = (inc.get("tipo", ""), inc.get("ean", ""))
                prev = current.reported.get(key)
                # Si se reporta varias veces, se queda la mayor diferencia.
                def diff(i: dict) -> int:
                    return abs(i.get("escaneado", 0) - i.get("esperado", 0))
                if prev is None or diff(inc) > diff(prev):
                    current.reported[key] = inc
            current.operator = current.operator or e.get("operator") or ""
        elif ev == "ITEMS_REMOVED":
            current.removed.update(r.get("ean", "") for r in e.get("removed") or [])
        elif ev in CLOSE_EVENTS:
            current.closed_at = e["ts"]
            current.open = False
            current.closure_code = e.get("closure_code")
            current.close_type = "SUPERVISOR" if ev == "BOX_CLOSED_SUPERVISOR_OVERRIDE" else "NORMAL"
    return audits


def _iso(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def build_incidents(audit_log: Path, orders: dict[str, Order],
                    date_from: float | None = None, date_to: float | None = None) -> list[dict]:
    """Una fila por incidencia (línea de producto con diferencia)."""
    rows: list[dict] = []
    for a in _audits_from_log(_read_entries(audit_log)):
        if date_from is not None and a.started_at < date_from:
            continue
        if date_to is not None and a.started_at > date_to:
            continue
        order = orders.get(a.order_id)
        base = {
            "fecha_inicio": _iso(a.started_at), "fecha_cierre": _iso(a.closed_at),
            "estacion": a.station_id, "order_id": a.order_id, "lpn": order.lpn if order else "",
            "tipo_cierre": a.close_type, "codigo_cierre": a.closure_code or "",
            "operario": a.operator,
        }
        seen: set[tuple[str, str]] = set()

        def action(tipo: str, ean: str) -> str:
            if tipo == "FALTANTE":
                return "COMPLETADO" if a.closed_at else "PENDIENTE"
            return "RETIRADO" if ean in a.removed else ("" if a.closed_at else "PENDIENTE DE RETIRAR")

        def add(tipo: str, ean: str, sku: str, name: str, expected: int, got: int) -> None:
            seen.add((tipo, ean))
            rows.append({**base, "tipo": tipo, "sku": sku, "ean": ean, "producto": name,
                         "esperado": expected, "escaneado": got, "diferencia": got - expected,
                         "accion": action(tipo, ean),
                         "evidencias": ", ".join(a.evidence.get(ean, []))})

        if order is not None:
            for ean, item in order.items.items():
                got = a.scanned.get(ean, 0)
                if got > item.expected_qty:
                    add("SOBRANTE", ean, item.sku, item.name, item.expected_qty, got)
                elif got < item.expected_qty and not a.open:
                    add("FALTANTE", ean, item.sku, item.name, item.expected_qty, got)
        for ean, n in a.wrong.items():
            add("SKU_ERRONEO", ean, "", "NO PERTENECE A LA ORDEN", 0, n)
        # Incidencias detectadas al pulsar "Cerrar orden" que no salen de los escaneos
        # (sobre todo faltantes que luego se completaron).
        for (tipo, ean), inc in a.reported.items():
            if (tipo, ean) not in seen:
                add(tipo, ean, inc.get("sku", ""), inc.get("producto", ""),
                    inc.get("esperado", 0), inc.get("escaneado", 0))
    return rows


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------
COLUMNS = [
    ("fecha_inicio", "Fecha inicio", 20), ("fecha_cierre", "Fecha cierre", 20),
    ("estacion", "Estación", 11), ("order_id", "Orden", 12), ("lpn", "LPN", 13),
    ("tipo", "Incidencia", 14), ("sku", "SKU", 15), ("ean", "EAN", 16),
    ("producto", "Producto", 30), ("esperado", "Esperado", 10), ("escaneado", "Escaneado", 11),
    ("diferencia", "Diferencia", 11), ("accion", "Acción", 20), ("operario", "Operario (código)", 18),
    ("tipo_cierre", "Tipo de cierre", 15), ("codigo_cierre", "Código de cierre", 22),
    ("evidencias", "Evidencia SHA-256", 40),
]
TYPE_FILL = {"FALTANTE": "FFF4CC", "SOBRANTE": "FFE0CC", "SKU_ERRONEO": "FFD6D6"}


def incidents_to_xlsx(rows: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")

    ws = wb.active or wb.create_sheet()
    ws.title = "Incidencias"
    ws.append([title for _, title, _ in COLUMNS])
    for i, (_, _, width) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
        cell = ws.cell(row=1, column=i)
        cell.font, cell.fill = header_font, header_fill
        cell.alignment = Alignment(vertical="center")
    for r in rows:
        ws.append([r[key] for key, _, _ in COLUMNS])
        fill = PatternFill("solid", fgColor=TYPE_FILL.get(r["tipo"], "FFFFFF"))
        for cell in ws[ws.max_row]:
            cell.fill = fill
        ws.cell(row=ws.max_row, column=8).number_format = "@"  # EAN como texto
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{ws.max_row}"

    # Hoja resumen: incidencias y unidades por tipo.
    summary = wb.create_sheet("Resumen")
    summary.append(["Incidencia", "Nº de líneas", "Unidades de diferencia"])
    for cell in summary[1]:
        cell.font, cell.fill = header_font, header_fill
    for tipo in INCIDENT_TYPES:
        sel = [r for r in rows if r["tipo"] == tipo]
        summary.append([tipo, len(sel), sum(abs(r["diferencia"]) for r in sel)])
    summary.append(["TOTAL", len(rows), sum(abs(r["diferencia"]) for r in rows)])
    summary[summary.max_row][0].font = Font(bold=True)
    summary.append([])
    summary.append(["Órdenes afectadas", len({r["order_id"] for r in rows})])
    summary.append(["Generado", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    for col, width in zip("ABC", (22, 14, 24)):
        summary.column_dimensions[col].width = width

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
