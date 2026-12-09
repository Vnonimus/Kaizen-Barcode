"""Tests del reporte de incidencias (faltantes, sobrantes, SKU erróneos) y su Excel."""

import io
import json

from openpyxl import load_workbook

from app.incidents import build_incidents, incidents_to_xlsx
from app.orders import Item, Order

ORDER = Order("ORD-1", "LPN-1", {
    "8410000100013": Item("SKU-A", "8410000100013", "Producto A", 2),
    "8410000100020": Item("SKU-B", "8410000100020", "Producto B", 1),
})


def write_log(path, events):
    with open(path, "w", encoding="utf-8") as fh:
        for i, (event, payload, extra) in enumerate(events):
            fh.write(json.dumps({"ts": 1_800_000_000 + i, "station_id": "PACK-01", "event": event,
                                 "payload": payload, "evidence_sha256": extra.pop("ev", None), **extra}) + "\n")


def scan(ean, verdict, ev=None):
    return (f"SCAN_{verdict}", {"order_id": "ORD-1", "ean": ean}, {"verdict": verdict, "ev": ev})


def test_detects_over_short_and_wrong(tmp_path):
    log = tmp_path / "audit.jsonl"
    write_log(log, [
        ("SESSION_START", {"order_id": "ORD-1"}, {}),
        scan("8410000100013", "MATCH"), scan("8410000100013", "MATCH"),
        scan("8410000100013", "OVER_QUANTITY", ev="a" * 64),
        scan("7801620001643", "WRONG_SKU", ev="b" * 64),
        ("BOX_CLOSED_SUPERVISOR_OVERRIDE", {"order_id": "ORD-1"}, {"closure_code": "X-1"}),
    ])
    rows = {r["tipo"]: r for r in build_incidents(log, {"ORD-1": ORDER})}
    assert set(rows) == {"SOBRANTE", "FALTANTE", "SKU_ERRONEO"}
    assert rows["SOBRANTE"]["diferencia"] == 1 and rows["SOBRANTE"]["evidencias"] == "a" * 64
    assert rows["FALTANTE"]["sku"] == "SKU-B" and rows["FALTANTE"]["diferencia"] == -1
    assert rows["SKU_ERRONEO"]["escaneado"] == 1 and rows["SKU_ERRONEO"]["tipo_cierre"] == "SUPERVISOR"
    assert rows["FALTANTE"]["lpn"] == "LPN-1" and rows["FALTANTE"]["codigo_cierre"] == "X-1"


def test_open_box_has_no_shortage_but_abandoned_box_does(tmp_path):
    log = tmp_path / "audit.jsonl"
    write_log(log, [
        ("SESSION_START", {"order_id": "ORD-1"}, {}),   # abandonada: empieza otra
        scan("8410000100013", "MATCH"),
        ("SESSION_START", {"order_id": "ORD-1"}, {}),   # sigue abierta
    ])
    rows = build_incidents(log, {"ORD-1": ORDER})
    assert {(r["tipo"], r["sku"]) for r in rows} == {("FALTANTE", "SKU-A"), ("FALTANTE", "SKU-B")}
    assert all(r["tipo_cierre"] == "SIN CERRAR" for r in rows)


def test_complete_box_has_no_incidents(tmp_path):
    log = tmp_path / "audit.jsonl"
    write_log(log, [
        ("SESSION_START", {"order_id": "ORD-1"}, {}),
        scan("8410000100013", "MATCH"), scan("8410000100013", "MATCH"), scan("8410000100020", "MATCH"),
        ("BOX_CLOSED", {"order_id": "ORD-1"}, {}),
    ])
    assert build_incidents(log, {"ORD-1": ORDER}) == []


def test_xlsx_export(tmp_path):
    log = tmp_path / "audit.jsonl"
    write_log(log, [("SESSION_START", {"order_id": "ORD-1"}, {}), ("BOX_CLOSED_SUPERVISOR_OVERRIDE", {}, {})])
    wb = load_workbook(io.BytesIO(incidents_to_xlsx(build_incidents(log, {"ORD-1": ORDER}))))
    ws = wb["Incidencias"]
    assert ws.max_row == 3 and ws["F2"].value == "FALTANTE" and ws["H2"].value == "8410000100013"
    assert wb["Resumen"]["B5"].value == 2  # TOTAL de líneas
