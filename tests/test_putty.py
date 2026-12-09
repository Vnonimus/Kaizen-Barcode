"""Texto para pegar en PuTTY (WMS) al cerrar una caja. Sin red: solo texto."""

import re
from dataclasses import replace

# pyrefly: ignore[missing-import]
import pytest
# pyrefly: ignore[missing-import]
from fastapi.testclient import TestClient

from app.config import settings
from app.main import create_app
from app.putty import build_putty_text, make_closure_code, validate_template

API_KEY = "test-key"


def test_default_sequence_matches_excel_column():
    # Excel: [LPN] [vacío] [2]  →  LPN⏎ ⏎ 2⏎
    assert build_putty_text("{lpn}||2", lpn="LPN123") == "LPN123\r\n\r\n2\r\n"


def test_control_chars_cannot_inject_keystrokes():
    # Un LPN con saltos de línea o "|" escondidos no debe añadir Enters al WMS.
    text = build_putty_text("{lpn}||2", lpn="LPN\r\n9|9\x1b")
    assert text == "LPN99\r\n\r\n2\r\n"


def test_unknown_field_fails_at_startup():
    validate_template("{lpn}|{order_id}|{station_id}|{closure_code}")
    with pytest.raises(ValueError):
        validate_template("{lpn}|{cliente}")
    with pytest.raises(ValueError):
        validate_template("{lpn.__class__}")


def test_closure_code_format():
    code = make_closure_code("PACK-01", "ORD-1001")
    assert re.fullmatch(r"CC-PACK01-ORD1001-[0-9A-F]{6}", code)
    assert code != make_closure_code("PACK-01", "ORD-1001")


def test_close_returns_putty_text_only_when_complete(tmp_path):
    cfg = replace(
        settings, api_key=API_KEY, station_id="PACK-01", stations="", jwt_secret="test-secret-" + "x" * 32,
        audit_log_path=tmp_path / "audit.jsonl", evidence_dir=tmp_path / "evidence",
        users_csv=tmp_path / "users.csv", admin_pin="9999",
        default_source="simulation", ocr_enabled=False, putty_sequence="{lpn}||2",
    )
    app = create_app(cfg, start_vision=False)
    app.state.users.create("OP1", "operator", "1111")
    with TestClient(app) as client:
        h = {"Authorization": "Bearer " + client.post(
            "/api/auth/token", headers={"X-API-Key": API_KEY},
            json={"operator": "OP1", "pin": "1111"}).json()["access_token"]}
        started = client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=h).json()
        assert started["putty_text"] is None  # solo existe tras el cierre
        assert client.post("/api/stations/PACK-01/session/close", headers=h).status_code == 409  # incompleta

        # Completar la orden (sin cámara): registrar cada producto las veces requeridas.
        station = app.state.hub.station("PACK-01")
        with station.lock:
            for ean, item in station.session.order.items.items():
                for _ in range(item.expected_qty):
                    station.session.register_scan(ean, "FAST")

        body = client.post("/api/stations/PACK-01/session/close", headers=h).json()
        assert body["closed"]
        assert body["putty_text"] == f"{started['lpn']}\r\n\r\n2\r\n"
        assert body["closure_code"].startswith("CC-")
        # Se sigue viendo al recargar la sesión.
        assert client.get("/api/stations/PACK-01/session", headers=h).json()["putty_text"] == body["putty_text"]
