"""Varias estaciones en un PC central, productividad y cuadrícula del supervisor."""

import json
from dataclasses import replace

# pyrefly: ignore[missing-import]
import pytest
# pyrefly: ignore[missing-import]
from fastapi.testclient import TestClient

from app.config import settings
from app.main import create_app
from app.orders import Item, Order
from app.security import verify_chain
from app.simulator import FOREIGN_EAN
from app.stations import StationSpec, parse_stations
from app.stats import build_stats

API_KEY = "test-key"


def test_parse_stations():
    base = replace(settings, station_id="PACK-09", camera_index=2, camera_url="")
    assert parse_stations(replace(base, stations="")) == [StationSpec("PACK-09", 2, "")]
    specs = parse_stations(replace(base, stations="pack-01=http://10.0.0.5:4747/video; PACK-02=1;PACK-03="))
    assert [(s.station_id, s.camera_index, s.camera_url, s.has_camera) for s in specs] == [
        ("PACK-01", None, "http://10.0.0.5:4747/video", True),
        ("PACK-02", 1, "", True),
        ("PACK-03", None, "", False),
    ]
    with pytest.raises(ValueError):
        parse_stations(replace(base, stations="PACK-01=1;pack-01=2"))


@pytest.fixture()
def client(tmp_path):
    cfg = replace(settings, api_key=API_KEY, jwt_secret="test-secret-" + "x" * 32,
                  stations="PACK-01=;PACK-02=", station_id="PACK-01",
                  audit_log_path=tmp_path / "audit.jsonl", evidence_dir=tmp_path / "evidence",
                  users_csv=tmp_path / "users.csv", admin_pin="9999", default_source="simulation",
                  ocr_enabled=False)
    app = create_app(cfg, start_vision=False)
    for code, role, pin in (("OP1", "operator", "1111"), ("OP2", "operator", "2222"), ("SUP1", "supervisor", "3333")):
        app.state.users.create(code, role, pin)
    with TestClient(app) as c:
        c.cfg, c.hub = cfg, app.state.hub
        yield c


def login(client, code, pin):
    r = client.post("/api/auth/token", headers={"X-API-Key": API_KEY}, json={"operator": code, "pin": pin})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def scan_all(client, station_id, extra_ean=None):
    """Como el bucle de visión: escanea la orden completa (y opcionalmente un EAN ajeno)."""
    st = client.hub.station(station_id)
    with st.lock:
        eans = [e for e, i in st.session.order.items.items() for _ in range(i.expected_qty)]
        for ean in eans + ([extra_ean] if extra_ean else []):
            ev = st.session.register_scan(ean, "FAST")
            st.log(f"SCAN_{ev.verdict.value}",
                   {"order_id": ev.order_id, "sku": ev.sku, "ean": ev.ean, "cantidad": ev.scanned_qty},
                   extra={"verdict": ev.verdict.value, "engine": "FAST", "operator": st.session.operator})


def test_stations_are_independent_and_share_orders(client):
    op1, op2 = login(client, "op1", "1111"), login(client, "op2", "2222")
    assert [s["station_id"] for s in client.get("/api/stations", headers=op1).json()] == ["PACK-01", "PACK-02"]
    assert client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=op1).status_code == 200
    # La misma orden no puede abrirse en otra estación mientras siga abierta.
    r = client.post("/api/stations/PACK-02/session/start", json={"order_id": "ORD-1001"}, headers=op2)
    assert r.status_code == 409 and "PACK-01" in r.json()["detail"]
    assert client.post("/api/stations/PACK-02/session/start", json={"order_id": "ORD-1002"}, headers=op2).status_code == 200
    assert client.post("/api/stations/PACK-09/session/start", json={"order_id": "ORD-1003"}, headers=op2).status_code == 404

    s1 = client.get("/api/stations/PACK-01/session", headers=op1).json()
    s2 = client.get("/api/stations/PACK-02/session", headers=op2).json()
    assert (s1["order_id"], s1["operator"]) == ("ORD-1001", "OP1")
    assert (s2["order_id"], s2["operator"]) == ("ORD-1002", "OP2")
    orders = {o["order_id"]: o for o in client.get("/api/orders", headers=op1).json()}
    assert orders["ORD-1001"]["active_at"] == "PACK-01" and orders["ORD-1002"]["active_at"] == "PACK-02"


def test_productivity_and_incidents_per_operator_and_station(client):
    op1, op2, sup = login(client, "op1", "1111"), login(client, "op2", "2222"), login(client, "sup1", "3333")
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1001"}, headers=op1)
    client.post("/api/stations/PACK-02/session/start", json={"order_id": "ORD-1002"}, headers=op2)
    # Entradas intercaladas en el log: PACK-02 mete un producto ajeno.
    scan_all(client, "PACK-01")
    scan_all(client, "PACK-02", extra_ean=FOREIGN_EAN)

    assert client.post("/api/stations/PACK-01/session/close", json={}, headers=op1).json()["closed"]
    assert client.post("/api/stations/PACK-02/session/validate", headers=op2).json()["stage"] == "REPORTED"
    assert client.post("/api/stations/PACK-02/session/close", json={"confirm_removed": True},
                       headers=op2).json()["closed"]
    # Con la orden cerrada, OP1 empieza otra en PACK-01 y la cierra.
    client.post("/api/stations/PACK-01/session/start", json={"order_id": "ORD-1003"}, headers=op1)
    scan_all(client, "PACK-01")
    client.post("/api/stations/PACK-01/session/close", json={}, headers=op1)

    orders = client.hub.orders
    units = {oid: sum(i.expected_qty for i in o.items.values()) for oid, o in orders.items()}
    stats = client.get("/api/stats", headers=sup).json()
    ops = {r["operario"]: r for r in stats["operarios"]}
    assert ops["OP1"]["ordenes"] == 2 and ops["OP1"]["lpns"] == 2
    assert ops["OP1"]["unidades"] == units["ORD-1001"] + units["ORD-1003"]
    assert ops["OP2"]["ordenes"] == 1 and ops["OP2"]["incidencias"] == 1 and ops["OP2"]["errores_escaneo"] == 1
    assert ops["OP1"]["incidencias"] == 0 and ops["OP1"]["tiempo_medio_s"] is not None
    sts = {r["estacion"]: r for r in stats["estaciones"]}
    assert sts["PACK-01"]["ordenes"] == 2 and sts["PACK-02"]["ordenes"] == 1
    assert stats["totales"]["ordenes"] == 3 and stats["totales"]["incidencias"] == 1

    me = client.get("/api/stats/me", headers=op2).json()
    assert (me["operario"], me["ordenes"], me["unidades"]) == ("OP2", 1, units["ORD-1002"])
    assert client.get("/api/stats", headers=op1).status_code == 403

    # La incidencia se atribuye a la estación y al operario correctos.
    rows = client.get("/api/incidents", headers=sup).json()
    assert [(r["estacion"], r["operario"], r["tipo"]) for r in rows] == [("PACK-02", "OP2", "SKU_ERRONEO")]
    closed = {o["order_id"]: o for o in client.get("/api/orders", headers=op1).json()}
    assert closed["ORD-1001"]["closed"] and closed["ORD-1001"]["closed_by"] == "OP1"
    assert verify_chain(client.cfg.audit_log_path)[0]


def test_grid_websocket_only_for_supervisors(client):
    op = login(client, "op1", "1111")["Authorization"].split()[1]
    sup = login(client, "sup1", "3333")["Authorization"].split()[1]
    with client.websocket_connect("/ws/stream") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": op, "station": "*"}))
        with pytest.raises(Exception):
            ws.receive_json()
    with client.websocket_connect("/ws/stream") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": sup, "station": "*"}))
        assert ws.receive_json()["stations"] == ["PACK-01", "PACK-02"]
        msg = ws.receive_json()
        assert msg["type"] == "grid" and [t["station_id"] for t in msg["stations"]] == ["PACK-01", "PACK-02"]


def test_build_stats_counts_each_order_once():
    orders = {"O1": Order("O1", "L1", {"E": Item("S", "E", "P", 3)})}
    entries = [
        {"ts": 100, "event": "SESSION_START", "station_id": "A", "payload": {"order_id": "O1"}},
        {"ts": 160, "event": "BOX_CLOSED", "station_id": "A", "payload": {"order_id": "O1"}, "operator": "X"},
        # Re-auditoría de la misma orden: no se vuelve a contar.
        {"ts": 200, "event": "SESSION_START", "station_id": "B", "payload": {"order_id": "O1"}},
        {"ts": 230, "event": "BOX_CLOSED", "station_id": "B", "payload": {"order_id": "O1"}, "operator": "Y"},
    ]
    s = build_stats(entries, orders)
    assert s["totales"]["ordenes"] == 1 and s["totales"]["unidades"] == 3  # sin units en el log: de orders.csv
    assert s["operarios"] == [{**s["operarios"][0], "operario": "X", "tiempo_medio_s": 60}]
    # Dentro de un rango que no incluye el primer cierre, cuenta el que sí entra.
    assert [r["operario"] for r in build_stats(entries, orders, date_from=170)["operarios"]] == ["Y"]
