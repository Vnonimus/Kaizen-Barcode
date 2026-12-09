"""Flujo de "Cerrar orden": diagnóstico → reporte → retirar → cerrar → texto PuTTY."""

from dataclasses import replace

# pyrefly: ignore[missing-import]
from fastapi.testclient import TestClient

from app.config import settings
from app.main import create_app
from app.orders import Item, Order, OrderSession
from app.simulator import FOREIGN_EAN

API_KEY = "test-key"
A, B = "8410000100013", "8410000100020"


def _order():
    return Order("ORD-1", "LPN-1", {A: Item("SKU-A", A, "Producto A", 2), B: Item("SKU-B", B, "Producto B", 1)})


def test_diagnose_stages():
    s = OrderSession(_order(), "OP1")
    for ean in (A, A, A, B, FOREIGN_EAN):  # 1 sobrante de A + 1 SKU erróneo
        s.register_scan(ean, "FAST")

    first = s.diagnose()
    assert first["stage"] == "REPORTED"
    assert {i["tipo"] for i in first["new_incidents"]} == {"SOBRANTE", "SKU_ERRONEO"}
    assert {(r["ean"], r["cantidad"]) for r in first["to_remove"]} == {(A, 1), (FOREIGN_EAN, 1)}
    assert s.status == "PENDING_REMOVAL" and not s.close()

    assert s.diagnose()["stage"] == "CONFIRM_REMOVAL"  # nada nuevo: pedir confirmación
    s.confirm_removal()
    assert s.is_complete and s.diagnose()["stage"] == "OK" and s.close()


def test_new_wrong_product_after_report_is_reported_again():
    s = OrderSession(_order())
    s.register_scan(FOREIGN_EAN, "FAST")
    assert s.diagnose()["stage"] == "REPORTED"
    s.register_scan(FOREIGN_EAN, "FAST")  # llega otra unidad errónea
    assert not s.can_confirm_removal()
    assert s.diagnose()["stage"] == "REPORTED"
    assert s.pending_removal == {FOREIGN_EAN: 2}


def test_missing_is_reported_once_and_blocks_close():
    s = OrderSession(_order())
    s.register_scan(A, "FAST")
    first = s.diagnose()
    assert first["stage"] == "REPORTED" and not first["to_remove"]
    s.register_scan(A, "FAST")  # sigue faltando B
    assert s.diagnose()["stage"] == "MISSING"
    s.register_scan(B, "FAST")
    assert s.diagnose()["stage"] == "OK"


def test_api_error_then_remove_then_close_generates_putty_text(tmp_path):
    cfg = replace(
        settings, api_key=API_KEY, station_id="PACK-01", stations="", jwt_secret="test-secret-" + "x" * 32,
        audit_log_path=tmp_path / "audit.jsonl", evidence_dir=tmp_path / "evidence",
        users_csv=tmp_path / "users.csv", admin_pin="9999",
        default_source="simulation", ocr_enabled=False, putty_sequence="{lpn}||2",
    )
    app = create_app(cfg, start_vision=False)
    app.state.users.create("OP7", "operator", "7777")
    app.state.users.create("SUP1", "supervisor", "5555")

    def login(code, pin):
        return {"Authorization": "Bearer " + client.post(
            "/api/auth/token", headers={"X-API-Key": API_KEY},
            json={"operator": code, "pin": pin}).json()["access_token"]}

    with TestClient(app) as client:
        h = login("op7", "7777")
        sup = login("sup1", "5555")
        started = client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=h).json()

        station = app.state.hub.station("PACK-01")
        def scan(ean):  # como el bucle de visión: registrar + dejar constancia en el audit log
            ev = station.session.register_scan(ean, "FAST")
            station.audit.append(f"SCAN_{ev.verdict.value}",
                                 {"order_id": ev.order_id, "sku": ev.sku, "ean": ev.ean, "cantidad": ev.scanned_qty},
                                 extra={"verdict": ev.verdict.value})

        with station.lock:  # sin cámara: la orden completa + un producto que no toca
            for ean, item in station.session.order.items.items():
                for _ in range(item.expected_qty):
                    scan(ean)
            scan(FOREIGN_EAN)

        assert client.post("/api/stations/PACK-01/session/validate", headers=h).json()["stage"] == "REPORTED"
        assert client.post("/api/stations/PACK-01/session/validate", headers=h).json()["stage"] == "CONFIRM_REMOVAL"
        body = client.post("/api/stations/PACK-01/session/close", json={"confirm_removed": True}, headers=h).json()
        assert body["closed"] and body["putty_text"] == f"{started['lpn']}\r\n\r\n2\r\n"

        rows = client.get("/api/incidents", headers=sup).json()
        assert [(r["tipo"], r["accion"], r["operario"]) for r in rows] == [("SKU_ERRONEO", "RETIRADO", "OP7")]
        closed = next(e for e in client.get("/api/audit", headers=sup).json() if e["event"] == "BOX_CLOSED")
        assert closed["operator"] == "OP7"
