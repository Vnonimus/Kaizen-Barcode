"""Usuarios con PIN, permisos por rol y endpoints de supervisor/admin."""

from dataclasses import replace

# pyrefly: ignore[missing-import]
import pytest
# pyrefly: ignore[missing-import]
from fastapi.testclient import TestClient

from app.config import settings
from app.main import create_app
from app.security import verify_chain
from app.users import MAX_FAILURES, UserError, UserStore, check_pin, hash_pin

API_KEY = "test-key"


@pytest.fixture()
def client(tmp_path):
    cfg = replace(settings, api_key=API_KEY, station_id="PACK-01", stations="", jwt_secret="test-secret-" + "x" * 32,
                  audit_log_path=tmp_path / "audit.jsonl", evidence_dir=tmp_path / "evidence",
                  users_csv=tmp_path / "users.csv", admin_pin="9999",
                  orders_csv=tmp_path / "orders.csv", default_source="simulation", ocr_enabled=False)
    cfg.orders_csv.write_text(settings.orders_csv.read_text(encoding="utf-8-sig"), encoding="utf-8")
    app = create_app(cfg, start_vision=False)
    app.state.users.create("OP1", "operator", "1111")
    app.state.users.create("SUP1", "supervisor", "2222")
    with TestClient(app) as c:
        c.cfg = cfg
        c.app_ = app
        yield c


def login(client, code, pin):
    r = client.post("/api/auth/token", headers={"X-API-Key": API_KEY}, json={"operator": code, "pin": pin})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}, r.json()["role"]


# -- UserStore ---------------------------------------------------------------------
def test_pin_hash_roundtrip():
    h = hash_pin("4321", iterations=1000)
    assert check_pin("4321", h) and not check_pin("4322", h) and "4321" not in h
    with pytest.raises(UserError):
        hash_pin("12ab")


def test_store_bootstraps_admin_and_persists(tmp_path):
    path = tmp_path / "users.csv"
    store = UserStore(path, "jefe", "123456")
    admin = store.authenticate("JEFE", "123456")
    assert admin is not None and admin.role == "admin"
    store.create("op-9", "operator", "73915")
    again = UserStore(path)  # se vuelve a leer del disco
    op = again.authenticate("op-9", "73915")
    assert op is not None and op.code == "OP-9"
    assert "73915" not in path.read_text(encoding="utf-8")


def test_lockout_after_failures(tmp_path):
    store = UserStore(tmp_path / "u.csv", "ADMIN", "1234")
    from app.users import LoginLocked
    for _ in range(MAX_FAILURES):
        assert store.authenticate("ADMIN", "0000") is None
    with pytest.raises(LoginLocked):
        store.authenticate("ADMIN", "1234")  # ni con el PIN bueno mientras dure el bloqueo


def test_last_admin_cannot_be_removed(tmp_path):
    store = UserStore(tmp_path / "u.csv", "ADMIN", "1234")
    with pytest.raises(UserError):
        store.update("ADMIN", role="operator")
    with pytest.raises(UserError):
        store.update("ADMIN", active=False)


# -- API ----------------------------------------------------------------------------
def test_token_carries_role_and_inactive_user_cannot_login(client):
    assert login(client, "op1", "1111")[1] == "operator"
    assert login(client, "sup1", "2222")[1] == "supervisor"
    assert login(client, "admin", "9999")[1] == "admin"
    client.app_.state.users.update("OP1", active=False)
    r = client.post("/api/auth/token", headers={"X-API-Key": API_KEY}, json={"operator": "op1", "pin": "1111"})
    assert r.status_code == 401


def test_login_lockout_returns_429(client):
    for _ in range(MAX_FAILURES):
        client.post("/api/auth/token", headers={"X-API-Key": API_KEY}, json={"operator": "op1", "pin": "0000"})
    r = client.post("/api/auth/token", headers={"X-API-Key": API_KEY}, json={"operator": "op1", "pin": "1111"})
    assert r.status_code == 429


@pytest.mark.parametrize("method,path,body,allowed", [
    ("post", "/api/stations/PACK-01/session/start", {"order_id": "ORD-1001"}, {"operator", "admin"}),
    ("get", "/api/audit", None, {"supervisor", "admin"}),
    ("get", "/api/audit/verify", None, {"supervisor", "admin"}),
    ("get", "/api/incidents", None, {"supervisor", "admin"}),
    ("get", "/api/ocr-review", None, {"supervisor", "admin"}),
    ("post", "/api/stations/PACK-01/sim/scenario", {"scenario": "empty"}, {"admin"}),
    ("post", "/api/stations/PACK-01/source", {"mode": "simulation"}, {"admin"}),
    ("get", "/api/users", None, {"admin"}),
    ("get", "/api/admin/system", None, {"admin"}),
    ("post", "/api/orders/reload", None, {"admin"}),
    ("get", "/api/orders", None, {"operator", "supervisor", "admin"}),
])
def test_role_permissions(client, method, path, body, allowed):
    for code, pin, role in (("op1", "1111", "operator"), ("sup1", "2222", "supervisor"), ("admin", "9999", "admin")):
        h, _ = login(client, code, pin)
        kwargs = {"headers": h} | ({"json": body} if body is not None else {})
        r = getattr(client, method)(path, **kwargs)
        assert (r.status_code != 403) == (role in allowed), (role, path, r.status_code)


def test_pages_are_served(client):
    for path in ("/", "/packing", "/supervisor", "/admin"):
        r = client.get(path)
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]


def test_admin_manages_users_and_actions_are_audited(client):
    adm, _ = login(client, "admin", "9999")
    r = client.post("/api/users", json={"code": "op-new", "role": "operator", "pin": "4444"}, headers=adm)
    assert r.status_code == 201 and r.json() == {"code": "OP-NEW", "role": "operator", "active": True}
    assert client.post("/api/users", json={"code": "OP-NEW", "role": "operator", "pin": "4444"},
                       headers=adm).status_code == 409
    login(client, "op-new", "4444")

    assert client.patch("/api/users/op-new", json={"role": "supervisor", "pin": "5555"}, headers=adm).status_code == 200
    assert login(client, "op-new", "5555")[1] == "supervisor"
    assert client.patch("/api/users/ADMIN", json={"active": False}, headers=adm).status_code == 409
    assert client.patch("/api/users/NOEXISTE", json={"active": False}, headers=adm).status_code == 404

    codes = [u["code"] for u in client.get("/api/users", headers=adm).json()]
    assert "OP-NEW" in codes and all("pin" not in str(u).lower() for u in client.get("/api/users", headers=adm).json())
    events = [e for e in client.get("/api/audit", headers=adm).json() if e["event"].startswith("USER_")]
    assert {e["event"] for e in events} == {"USER_CREATED", "USER_UPDATED"} and all(e["by"] == "ADMIN" for e in events)
    assert "5555" not in client.cfg.audit_log_path.read_text(encoding="utf-8")
    assert verify_chain(client.cfg.audit_log_path)[0]


def test_ocr_review_flow(client):
    station = client.app_.state.hub.station("PACK-01")
    op, _ = login(client, "op1", "1111")
    sup, _ = login(client, "sup1", "2222")
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=op)
    ean = next(iter(station.session.order.items))
    with station.lock:
        ev = station.session.register_scan(ean, "OCR_FALLBACK")
        scan = station.audit.append("SCAN_MATCH", {"order_id": ev.order_id, "sku": ev.sku, "ean": ev.ean,
                                                   "cantidad": ev.scanned_qty},
                                    extra={"verdict": "MATCH", "engine": "OCR_FALLBACK", "operator": "OP1"})

    pending = client.get("/api/ocr-review", headers=sup).json()
    assert [e["entry_hash"] for e in pending] == [scan["entry_hash"]] and pending[0]["review"] is None
    assert client.post("/api/ocr-review", json={"entry_hash": scan["entry_hash"], "ok": True},
                       headers=op).status_code == 403
    r = client.post("/api/ocr-review", json={"entry_hash": scan["entry_hash"], "ok": False}, headers=sup)
    assert r.status_code == 200 and r.json()["result"] == "ERRONEO"
    assert client.get("/api/ocr-review", headers=sup).json()[0]["review"]["reviewer"] == "SUP1"
    assert client.post("/api/ocr-review", json={"entry_hash": "0" * 64, "ok": True}, headers=sup).status_code == 404


def test_audit_verify_endpoint(client):
    sup, _ = login(client, "sup1", "2222")
    op, _ = login(client, "op1", "1111")
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=op)
    assert client.get("/api/audit/verify", headers=sup).json()["ok"] is True
    path = client.cfg.audit_log_path
    path.write_text(path.read_text(encoding="utf-8").replace("ORD-1001", "ORD-HACK"), encoding="utf-8")
    r = client.get("/api/audit/verify", headers=sup).json()
    assert r["ok"] is False and "alterado" in r["message"]


def test_orders_upload_validates_before_replacing(client):
    adm, _ = login(client, "admin", "9999")
    original = client.cfg.orders_csv.read_text(encoding="utf-8")
    bad = "ORDER_ID,LPN,SKU,EAN,PRODUCT_NAME,EXPECTED_QTY\nORD-9,LPN-9,SKU-9,1234567890123,X,1\n"
    r = client.post("/api/orders/reload", json={"csv": bad}, headers=adm)
    assert r.status_code == 422 and "EAN" in r.json()["detail"]
    assert client.cfg.orders_csv.read_text(encoding="utf-8") == original  # no se tocó

    good = "ORDER_ID,LPN,SKU,EAN,PRODUCT_NAME,EXPECTED_QTY\nORD-9,LPN-9,SKU-9,8410000100013,Serum,1\n"
    assert client.post("/api/orders/reload", json={"csv": good}, headers=adm).json() == {"orders": 1}
    assert [o["order_id"] for o in client.get("/api/orders", headers=adm).json()] == ["ORD-9"]
