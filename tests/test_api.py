"""Tests de la API: autenticación, cierre de caja, anonimización y audit log."""

import json
import time
from dataclasses import replace

# pyrefly: ignore[missing-import]
import pytest
# pyrefly: ignore[missing-import]
from fastapi.testclient import TestClient

from app.config import settings
from app.main import create_app
from app.security import verify_chain

API_KEY = "test-key"


@pytest.fixture()
def client(tmp_path):
    cfg = replace(
        settings,
        api_key=API_KEY, station_id="PACK-01", stations="",
        jwt_secret="test-secret-" + "x" * 32,
        audit_log_path=tmp_path / "audit.jsonl",
        users_csv=tmp_path / "users.csv",
        admin_pin="9999",
        evidence_dir=tmp_path / "evidence",
        default_source="simulation",
        target_fps=30,
        fallback_after_n_frames=3,
        stage2_every_k=1,
        ocr_enabled=False,
    )
    app = create_app(cfg)
    app.state.users.create("OP-TEST", "operator", "1111")
    with TestClient(app) as c:
        c.cfg = cfg
        yield c


def auth(client, code="op-test", pin="1111"):
    r = client.post("/api/auth/token", headers={"X-API-Key": API_KEY}, json={"operator": code, "pin": pin})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def wait_for(client, h, predicate, timeout=10.0):
    end = time.time() + timeout
    s = None
    while time.time() < end:
        s = client.get("/api/stations/PACK-01/session", headers=h).json()
        if predicate(s):
            return s
        time.sleep(0.1)
    raise AssertionError(f"timeout; last session state: {s}")


def test_auth_required(client):
    assert client.post("/api/auth/token", headers={"X-API-Key": "wrong"},
                       json={"operator": "op-test", "pin": "1111"}).status_code == 401
    # El código de operario es obligatorio y no admite espacios ni nombres completos.
    assert client.post("/api/auth/token", headers={"X-API-Key": API_KEY}).status_code == 422
    assert client.post("/api/auth/token", headers={"X-API-Key": API_KEY},
                       json={"operator": "Juan Pérez", "pin": "1111"}).status_code == 422
    # PIN incorrecto o usuario inexistente.
    assert client.post("/api/auth/token", headers={"X-API-Key": API_KEY},
                       json={"operator": "op-test", "pin": "2222"}).status_code == 401
    assert client.post("/api/auth/token", headers={"X-API-Key": API_KEY},
                       json={"operator": "nadie", "pin": "1111"}).status_code == 401
    assert client.get("/api/orders").status_code == 401
    assert client.get("/api/orders", headers={"Authorization": "Bearer basura"}).status_code == 401
    assert client.get("/api/orders", headers=auth(client)).status_code == 200


def test_security_headers(client):
    r = client.get("/api/health")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]


def test_websocket_requires_token(client):
    with client.websocket_connect("/ws/stream") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": "invalido"}))
        with pytest.raises(Exception):
            ws.receive_json()


def test_websocket_streams_frames(client):
    token = auth(client)["Authorization"].split()[1]
    with client.websocket_connect("/ws/stream") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": token}))
        assert ws.receive_json()["type"] == "auth_ok"
        msg = ws.receive_json()
        assert msg["type"] == "frame" and msg["frame"] and "engine" in msg


def test_full_flow_simulation(client):
    h = auth(client)
    assert client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1003"}, headers=h).status_code == 200

    # Cierre bloqueado: orden incompleta.
    assert client.post("/api/stations/PACK-01/session/close", json={}, headers=h).status_code == 409

    # Escenario degradado: debe leerse vía Etapa 2 (la simulación es cosa del admin).
    assert client.post("/api/stations/PACK-01/sim/scenario", json={"scenario": "degraded"}, headers=h).status_code == 403
    client.post("/api/stations/PACK-01/sim/scenario", json={"scenario": "degraded"}, headers=auth(client, "admin", "9999"))
    s = wait_for(client, h, lambda s: s["is_complete"])
    assert s["status"] == "COMPLETE"

    adm = auth(client, "admin", "9999")
    audit = client.get("/api/audit", headers=adm).json()
    scan = next(e for e in audit if e["event"] == "SCAN_MATCH")
    assert scan["engine"] == "DL_FALLBACK"
    assert set(scan["payload"]) <= {"order_id", "sku", "ean", "cantidad"}
    assert len(scan["evidence_sha256"]) == 64
    assert client.get(f"/api/evidence/{scan['evidence_sha256']}", headers=h).status_code == 403
    assert client.get(f"/api/evidence/{scan['evidence_sha256']}", headers=adm).status_code == 200

    r = client.post("/api/stations/PACK-01/session/close", json={}, headers=h)
    assert r.status_code == 200 and r.json()["closed"]
    assert verify_chain(client.cfg.audit_log_path)[0]


def test_wrong_product_is_reported_and_must_be_removed(client):
    h = auth(client)
    adm = auth(client, "admin", "9999")
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=h)
    client.post("/api/stations/PACK-01/sim/scenario", json={"scenario": "wrong_product"}, headers=adm)
    wait_for(client, h, lambda s: s["has_errors"])
    client.post("/api/stations/PACK-01/sim/scenario", json={"scenario": "empty"}, headers=adm)

    # Sin validar antes, la caja con errores no se cierra.
    assert client.post("/api/stations/PACK-01/session/close", json={"confirm_removed": True}, headers=h).status_code == 409

    # 1er "Cerrar orden": se registra la incidencia y el producto queda para RETIRAR.
    v = client.post("/api/stations/PACK-01/session/validate", headers=h).json()
    assert v["stage"] == "REPORTED" and v["to_remove"][0]["producto"] == "NO PERTENECE A LA ORDEN"
    assert v["session"]["status"] == "PENDING_REMOVAL"

    # 2º "Cerrar orden": pide confirmar el retiro.
    assert client.post("/api/stations/PACK-01/session/validate", headers=h).json()["stage"] == "CONFIRM_REMOVAL"
    r = client.post("/api/stations/PACK-01/session/close", json={"confirm_removed": True}, headers=h)
    assert r.status_code == 409 and "Faltan" in r.json()["detail"]  # la orden sigue incompleta
    s = client.get("/api/stations/PACK-01/session", headers=h).json()
    assert not s["has_errors"] and not s["closed"] and s["operator"] == "OP-TEST"

    events = [e["event"] for e in client.get("/api/audit", headers=adm).json()]
    assert {"SCAN_WRONG_SKU", "VALIDATION_FAILED", "ITEMS_REMOVED"} <= set(events)
    assert not any(e.startswith("BOX_CLOSED") for e in events)

    rows = client.get("/api/incidents", headers=adm).json()
    wrong = next(r for r in rows if r["tipo"] == "SKU_ERRONEO")
    assert wrong["operario"] == "OP-TEST" and wrong["accion"] == "RETIRADO"
    assert any(r["tipo"] == "FALTANTE" and r["accion"] == "PENDIENTE" for r in rows)


def test_audit_chain_detects_tampering(client):
    h = auth(client)
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1002"}, headers=h)
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=h)
    path = client.cfg.audit_log_path
    assert verify_chain(path)[0]
    lines = path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["payload"]["order_id"] = "ORD-HACK"
    lines[0] = json.dumps(first)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok, _, msg = verify_chain(path)
    assert not ok and "alterado" in msg


def test_incidents_endpoints(client):
    h = auth(client)
    adm = auth(client, "admin", "9999")
    assert client.get("/api/incidents").status_code == 401
    assert client.get("/api/incidents", headers=h).status_code == 403
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=h)
    client.post("/api/stations/PACK-01/sim/scenario", json={"scenario": "wrong_product"}, headers=adm)
    wait_for(client, h, lambda s: s["has_errors"])
    h = adm
    rows = client.get("/api/incidents", headers=h).json()
    assert any(r["tipo"] == "SKU_ERRONEO" and r["order_id"] == "ORD-1001" for r in rows)
    r = client.get("/api/incidents.xlsx?desde=2000-01-01", headers=h)
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert "attachment" in r.headers["content-disposition"]
