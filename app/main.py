"""
Nodo de Visión + API local (FastAPI). Un PC central con una o varias estaciones.

Arranque:
    uvicorn app.main:app --host 127.0.0.1 --port 8000
Con TLS (recomendado si la UI se abre desde otro equipo de la bodega):
    uvicorn app.main:app --host 0.0.0.0 --port 8443 \
        --ssl-keyfile certs/key.pem --ssl-certfile certs/cert.pem

Flujo (por estación, ver app/stations.py):
    hilo de visión ──► HybridBarcodeDetector ──► ScanGate ──► OrderSession
         │                                                     │
         └── frame anotado + miniatura ──► snapshot ◄── estado ┘
                                              │
                    WebSocket /ws/stream (JWT) ──► vistas por rol

Vistas (cada una comprueba el rol en el navegador; la API lo exige siempre):
    /             login (código + PIN + API Key) → redirige según el rol
    /packing      operario: elige su estación; vídeo, orden, cerrar caja, PuTTY, su producción del día
    /supervisor   cuadrícula de cámaras, productividad, incidencias, logs, revisión OCR
    /admin        lo del supervisor + usuarios, órdenes, cámara y simulación
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, time as dtime

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .camera import CameraError
from .config import BASE_DIR, Settings, settings as default_settings
from .incidents import _read_entries, build_incidents, incidents_to_xlsx
from .orders import OrderSession, OrdersFileError
from .putty import build_putty_text, make_closure_code, validate_template
from .security import SecurityManager, require_api_key, require_jwt, require_role, verify_chain
from .simulator import FOREIGN_EAN
from .stations import Hub, OrderInUse, Station, StationNotFound
from .stats import build_stats
from .users import LoginLocked, UserError, UserStore
from .vision_pipeline import ENGINE_OCR_FALLBACK

# Quién puede hacer qué. El admin hereda todo.
OPERATE = ("operator", "admin")      # trabajar una caja
SUPERVISE = ("supervisor", "admin")  # auditoría, incidencias, evidencias, cuadrícula
ADMIN = ("admin",)
GRID = "*"                           # WebSocket: todas las estaciones (miniaturas)
GRID_PERIOD_S = 0.3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("packing")


# ---------------------------------------------------------------------------
# Esquemas de la API
# ---------------------------------------------------------------------------
class TokenIn(BaseModel):
    # Código de operario (usuario WMS o nº de credencial). Nunca el nombre.
    operator: str = Field(..., min_length=2, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    pin: str = Field(..., min_length=4, max_length=12, pattern=r"^\d+$")


class UserIn(BaseModel):
    code: str = Field(..., min_length=2, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    role: str = Field(..., pattern="^(operator|supervisor|admin)$")
    pin: str = Field(..., min_length=4, max_length=12, pattern=r"^\d+$")


class UserPatch(BaseModel):
    role: str | None = Field(None, pattern="^(operator|supervisor|admin)$")
    active: bool | None = None
    pin: str | None = Field(None, min_length=4, max_length=12, pattern=r"^\d+$")


class OcrReviewIn(BaseModel):
    entry_hash: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    ok: bool  # True = el producto leído por OCR era el correcto


class OrdersUploadIn(BaseModel):
    csv: str = Field(..., min_length=10, max_length=2_000_000)


class CloseIn(BaseModel):
    # True = el operario confirma que sacó de la caja los productos marcados para retirar.
    confirm_removed: bool = False


class StartSessionIn(BaseModel):
    order_id: str = Field(..., max_length=64)


class SourceIn(BaseModel):
    mode: str = Field(..., pattern="^(camera|simulation)$")


class ScenarioIn(BaseModel):
    scenario: str = Field(..., pattern="^(direct|degraded|wrong_product|empty)$")
    ean: str | None = Field(None, pattern=r"^\d{13}$")


def day_range(desde: date | None, hasta: date | None) -> tuple[float | None, float | None]:
    return (datetime.combine(desde, dtime.min).timestamp() if desde else None,
            datetime.combine(hasta, dtime.max).timestamp() if hasta else None)


# ---------------------------------------------------------------------------
# Aplicación
# ---------------------------------------------------------------------------
def create_app(cfg: Settings | None = None, start_vision: bool = True) -> FastAPI:
    cfg = cfg or default_settings
    hub = Hub(cfg)
    security = SecurityManager(cfg)
    users = UserStore(cfg.users_csv, cfg.admin_code, cfg.admin_pin)
    validate_template(cfg.putty_sequence)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if start_vision:
            hub.start()
        yield
        hub.stop()

    app = FastAPI(title="Auditoría de Packing - Nodo de Visión", version="3.0.0", lifespan=lifespan)
    app.state.hub = hub
    app.state.security = security
    app.state.users = users

    def get_station(station_id: str) -> Station:
        try:
            return hub.station(station_id)
        except StationNotFound as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Estación {station_id} no existe") from exc

    def assign_closure_code(st: Station, s: OrderSession) -> None:
        """Código de cierre + texto para pegar en PuTTY (llamar con el lock).
        No se envía nada por red: el operario copia el texto desde la UI."""
        s.closure_code = make_closure_code(st.station_id, s.order.order_id)
        if cfg.putty_sequence:
            s.putty_text = build_putty_text(cfg.putty_sequence, lpn=s.order.lpn,
                                            order_id=s.order.order_id, station_id=st.station_id,
                                            closure_code=s.closure_code)

    # Sin CORS: la UI se sirve desde el mismo origen, así que solo ella puede
    # llamar a la API desde un navegador.
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; connect-src 'self' ws: wss:; "
            "style-src 'self'; script-src 'self'; frame-ancestors 'none'"
        )
        return response

    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    # Las páginas son "cáscaras" sin datos: el JS comprueba el rol del token y
    # redirige; la protección real está en cada endpoint de la API.
    def page(name: str):
        def view() -> FileResponse:
            return FileResponse(BASE_DIR / "templates" / name)
        return view

    app.get("/", include_in_schema=False)(page("login.html"))
    app.get("/packing", include_in_schema=False)(page("packing.html"))
    app.get("/supervisor", include_in_schema=False)(page("control.html"))
    app.get("/admin", include_in_schema=False)(page("control.html"))

    # -- Autenticación ------------------------------------------------------
    @app.post("/api/auth/token", dependencies=[Depends(require_api_key)])
    def token(body: TokenIn) -> dict:
        try:
            user = users.authenticate(body.operator, body.pin)
        except LoginLocked as exc:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc)) from exc
        if user is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Código o PIN incorrecto")
        return security.issue_token(user.code, user.role)

    @app.get("/api/health")
    def health() -> dict:
        # Público y sin datos sensibles: útil para monitorización.
        return {"status": "ok", "stations": list(hub.stations), "roi_backend": hub.roi_locator.name}

    # -- Estaciones y órdenes -------------------------------------------------
    @app.get("/api/stations", dependencies=[Depends(require_jwt)])
    def list_stations() -> list[dict]:
        return [st.status() for st in hub.stations.values()]

    @app.get("/api/orders", dependencies=[Depends(require_jwt)])
    def list_orders() -> list[dict]:
        return hub.order_summaries()

    # -- Sesión de una estación ------------------------------------------------
    @app.post("/api/stations/{station_id}/session/start")
    def start_session(station_id: str, body: StartSessionIn,
                      claims: dict = Depends(require_role(*OPERATE))) -> dict:
        st = get_station(station_id)
        try:
            return st.start_session(body.order_id, claims.get("op", "")).to_dict()
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Orden {body.order_id} no existe") from exc
        except OrderInUse as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    @app.get("/api/stations/{station_id}/session", dependencies=[Depends(require_jwt)])
    def get_session(station_id: str) -> dict:
        st = get_station(station_id)
        with st.lock:
            if st.session is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "No hay orden activa")
            return st.session.to_dict()

    def active_session(st: Station) -> OrderSession:
        if st.session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No hay orden activa")
        return st.session

    @app.post("/api/stations/{station_id}/session/validate")
    def validate_session(station_id: str, claims: dict = Depends(require_role(*OPERATE))) -> dict:
        """Botón "Cerrar orden" (paso 1): diagnóstico de la caja.
        Si hay incidencias nuevas se registran en el audit log -> reporte Excel."""
        st = get_station(station_id)
        with st.lock:
            s = active_session(st)
            if s.closed:
                return {"stage": "CLOSED", "incidents": [], "new_incidents": [], "to_remove": [],
                        "missing": [], "session": s.to_dict()}
            result = s.diagnose()
            if result["stage"] == "REPORTED":
                st.log("VALIDATION_FAILED", {"order_id": s.order.order_id},
                       extra={"operator": claims.get("op", ""), "incidents": result["new_incidents"]})
            return {**result, "session": s.to_dict()}

    @app.post("/api/stations/{station_id}/session/close")
    def close_session(station_id: str, body: CloseIn | None = None,
                      claims: dict = Depends(require_role(*OPERATE))) -> dict:
        """Botón "Cerrar orden" (paso 2): cierra solo con Match 100 %.
        Si hay productos marcados para retirar, exige `confirm_removed`."""
        st = get_station(station_id)
        operator = claims.get("op", "")
        with st.lock:
            s = active_session(st)
            if s.closed:
                return s.to_dict()
            if s.has_errors:
                if not (body and body.confirm_removed) or not s.can_confirm_removal():
                    raise HTTPException(status.HTTP_409_CONFLICT,
                                        "Hay productos que no corresponden: pulsa Cerrar orden para validar")
                removed = s.confirm_removal()
                st.log("ITEMS_REMOVED", {"order_id": s.order.order_id},
                       extra={"operator": operator, "removed": removed})
            if not s.is_complete:
                missing = ", ".join(f"{l['sku']} ({l['expected'] - l['scanned']})"
                                    for l in s.to_dict()["lines"] if l["state"] == "PENDING")
                raise HTTPException(status.HTTP_409_CONFLICT,
                                    f"Faltan productos: {missing}. Escanéalos para poder cerrar.")
            s.close()
            assign_closure_code(st, s)
            # LPN, unidades y líneas quedan en el log: la productividad no depende
            # de que la orden siga en orders.csv.
            st.log("BOX_CLOSED", {"order_id": s.order.order_id},
                   extra={"operator": operator, "closure_code": s.closure_code, "lpn": s.order.lpn,
                          "units": sum(i.expected_qty for i in s.order.items.values()),
                          "lines": len(s.order.items)})
            return s.to_dict()

    # -- Fuente de vídeo y simulación ----------------------------------------
    @app.post("/api/stations/{station_id}/source", dependencies=[Depends(require_role(*ADMIN))])
    def set_source(station_id: str, body: SourceIn) -> dict:
        st = get_station(station_id)
        try:
            st.set_source(body.mode)
        except CameraError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        return {"source": st.source.mode}

    @app.post("/api/stations/{station_id}/sim/scenario", dependencies=[Depends(require_role(*ADMIN))])
    def sim_scenario(station_id: str, body: ScenarioIn) -> dict:
        st = get_station(station_id)
        st.set_source("simulation")
        ean = body.ean
        if body.scenario == "wrong_product":
            ean = FOREIGN_EAN
        elif body.scenario in ("direct", "degraded") and not ean:
            # Por defecto: primer producto pendiente de la orden activa.
            with st.lock:
                s = st.session
                if s is None:
                    raise HTTPException(status.HTTP_409_CONFLICT, "Inicia una orden o indica un EAN")
                pending = [e for e, i in s.order.items.items() if s.scanned[e] < i.expected_qty]
                ean = (pending or list(s.order.items))[0]
        st.sim.set_scenario(body.scenario, ean)
        return st.sim.state()

    # -- Productividad ----------------------------------------------------------
    def _incident_rows(desde: date | None, hasta: date | None) -> list[dict]:
        date_from, date_to = day_range(desde, hasta)
        return build_incidents(cfg.audit_log_path, hub.orders, date_from=date_from, date_to=date_to)

    def _stats(desde: date, hasta: date) -> dict:
        date_from, date_to = day_range(desde, hasta)
        return build_stats(_read_entries(cfg.audit_log_path), hub.orders, date_from, date_to,
                           incidents=_incident_rows(desde, hasta))

    @app.get("/api/stats", dependencies=[Depends(require_role(*SUPERVISE))])
    def stats(desde: date | None = None, hasta: date | None = None) -> dict:
        """Órdenes, LPN, unidades, tiempo medio, incidencias… por operario y estación (por defecto, hoy)."""
        today = date.today()
        return {"desde": str(desde or today), "hasta": str(hasta or desde or today),
                **_stats(desde or today, hasta or desde or today)}

    @app.get("/api/stats/me")
    def my_stats(claims: dict = Depends(require_jwt)) -> dict:
        """Producción de hoy del usuario que pregunta (barra de la vista de packing)."""
        op = claims.get("op", "")
        data = _stats(date.today(), date.today())
        mine = next((r for r in data["operarios"] if r["operario"] == op), None)
        return mine or {"operario": op, "ordenes": 0, "lpns": 0, "unidades": 0, "lineas": 0,
                        "tiempo_medio_s": None, "incidencias": 0, "errores_escaneo": 0, "ultima_actividad": None}

    # -- Auditoría -------------------------------------------------------------
    @app.get("/api/audit", dependencies=[Depends(require_role(*SUPERVISE))])
    def audit(limit: int = 50) -> list[dict]:
        return hub.audit.tail(max(1, min(limit, 500)))

    @app.get("/api/audit/verify", dependencies=[Depends(require_role(*SUPERVISE))])
    def audit_verify() -> dict:
        """Recalcula la cadena de hashes del audit log (como `python -m app.security verify-log`)."""
        ok, n, msg = verify_chain(cfg.audit_log_path)
        return {"ok": ok, "entries": n, "message": msg}

    # -- Revisión de lecturas por OCR (supervisor) ------------------------------
    @app.get("/api/ocr-review", dependencies=[Depends(require_role(*SUPERVISE))])
    def ocr_review_list(limit: int = 200) -> list[dict]:
        """Escaneos identificados por texto (Etapa 3) con el resultado de su revisión."""
        reviews = {e["ref"]: e for e in hub.audit.search(lambda e: e["event"] == "OCR_REVIEWED", 5000)}
        scans = hub.audit.search(lambda e: e["event"].startswith("SCAN_")
                                 and e.get("engine") == ENGINE_OCR_FALLBACK, max(1, min(limit, 1000)))
        out = []
        for e in scans:
            r = reviews.get(e["entry_hash"])
            out.append({**e, "review": None if r is None else
                        {"result": r["result"], "reviewer": r.get("reviewer", ""), "ts": r["ts"]}})
        return out

    @app.post("/api/ocr-review")
    def ocr_review(body: OcrReviewIn, claims: dict = Depends(require_role(*SUPERVISE))) -> dict:
        target = hub.audit.search(lambda e: e["entry_hash"] == body.entry_hash, 1)
        if not target or target[0].get("engine") != ENGINE_OCR_FALLBACK:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Lectura OCR no encontrada")
        p = target[0]["payload"]
        return hub.log(target[0].get("station_id"), "OCR_REVIEWED",
                       {"order_id": p.get("order_id"), "sku": p.get("sku"), "ean": p.get("ean")},
                       extra={"ref": body.entry_hash, "result": "CORRECTO" if body.ok else "ERRONEO",
                              "reviewer": claims.get("op", "")})

    @app.get("/api/incidents", dependencies=[Depends(require_role(*SUPERVISE))])
    def incidents(desde: date | None = None, hasta: date | None = None) -> list[dict]:
        """Faltantes, sobrantes y SKU erróneos (fechas YYYY-MM-DD, ambas incluidas)."""
        return _incident_rows(desde, hasta)

    @app.get("/api/incidents.xlsx", dependencies=[Depends(require_role(*SUPERVISE))])
    def incidents_xlsx(desde: date | None = None, hasta: date | None = None) -> Response:
        data = incidents_to_xlsx(_incident_rows(desde, hasta))
        name = f"incidencias_{datetime.now():%Y%m%d_%H%M}.xlsx"
        return Response(data, headers={"Content-Disposition": f'attachment; filename="{name}"'},
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.get("/api/evidence/{digest}", dependencies=[Depends(require_role(*SUPERVISE))])
    def evidence(digest: str) -> FileResponse:
        path = hub.audit.evidence_path(digest)
        if path is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidencia no encontrada")
        return FileResponse(path, media_type="image/jpeg")

    # -- Administración -----------------------------------------------------------
    def admin_event(event: str, claims: dict, **extra) -> None:
        hub.log(None, event, {}, extra={"by": claims.get("op", ""), **extra})

    @app.get("/api/users", dependencies=[Depends(require_role(*ADMIN))])
    def list_users() -> list[dict]:
        return users.all()

    @app.post("/api/users", status_code=status.HTTP_201_CREATED)
    def create_user(body: UserIn, claims: dict = Depends(require_role(*ADMIN))) -> dict:
        try:
            user = users.create(body.code, body.role, body.pin)
        except UserError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        admin_event("USER_CREATED", claims, user=user.code, role=user.role)
        return user.public()

    @app.patch("/api/users/{code}")
    def update_user(code: str, body: UserPatch, claims: dict = Depends(require_role(*ADMIN))) -> dict:
        try:
            user = users.update(code.upper(), role=body.role, active=body.active, pin=body.pin)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Usuario {code} no existe") from exc
        except UserError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        changes = {k: v for k, v in (("role", body.role), ("active", body.active)) if v is not None}
        admin_event("USER_UPDATED", claims, user=user.code, pin_reset=bool(body.pin), **changes)
        return user.public()

    @app.post("/api/orders/reload")
    def reload_orders(body: OrdersUploadIn | None = None, claims: dict = Depends(require_role(*ADMIN))) -> dict:
        """Sin cuerpo: vuelve a leer orders.csv del disco. Con `csv`: lo sustituye (validado antes)."""
        try:
            n = hub.reload_orders(body.csv if body else None)
        except OrdersFileError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
        admin_event("ORDERS_RELOADED", claims, orders=n, uploaded=body is not None)
        return {"orders": n}

    @app.get("/api/admin/system", dependencies=[Depends(require_role(*ADMIN))])
    def system_info() -> dict:
        any_ocr = any(st.ocr for st in hub.stations.values())
        ocr = "activo" if any_ocr else ("sin rapidocr" if cfg.ocr_enabled else "desactivado")
        return {
            "stations": ", ".join(f"{st.station_id} ({st.spec.camera_label}, {st.source.mode})"
                                  for st in hub.stations.values()),
            "roi_backend": hub.roi_locator.name,
            "ocr": ocr,
            "target_fps": cfg.target_fps,
            "fallback_after_n_frames": cfg.fallback_after_n_frames,
            "rearm_frames": cfg.rearm_frames,
            "putty_sequence": cfg.putty_sequence or "(desactivado)",
            "orders_csv": cfg.orders_csv.name,
            "orders": len(hub.orders),
            "jwt_expire_minutes": cfg.jwt_expire_minutes,
            "dev_api_key": cfg.api_key == "dev-station-key-change-me",
        }

    # -- WebSocket de vídeo + estado --------------------------------------------
    @app.websocket("/ws/stream")
    async def ws_stream(ws: WebSocket) -> None:
        """Primer mensaje: {"type":"auth","token":..., "station": "PACK-01" | "*"}.
        El token va en el mensaje y no en la URL, para que no quede en logs ni en
        el historial. "*" (solo supervisor/admin) envía la cuadrícula de todas las
        estaciones con miniaturas; una estación envía su vídeo completo."""
        await ws.accept()
        try:
            msg = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=5.0))
            claims = security.decode_token(str(msg.get("token", "")))
            target = str(msg.get("station") or hub.default.station_id)
            if target == GRID and claims.get("role") not in SUPERVISE:
                raise ValueError("grid")
            station = None if target == GRID else hub.station(target)
        except (asyncio.TimeoutError, ValueError, HTTPException, WebSocketDisconnect, StationNotFound):
            await ws.close(code=4401, reason="No autorizado")
            return
        await ws.send_json({"type": "auth_ok", "station_id": target, "role": claims.get("role"),
                            "stations": list(hub.stations)})
        last: object = None
        period = GRID_PERIOD_S if station is None else 1.0 / max(1, cfg.target_fps)
        try:
            while True:
                if time.time() >= claims["exp"]:
                    await ws.close(code=4401, reason="Token expirado")
                    return
                event_seq, events = hub.events()
                if station is None:
                    tiles = hub.grid()
                    key = (tuple(t["seq"] for t in tiles), event_seq)
                    if key != last:
                        last = key
                        await ws.send_json({"type": "grid", "stations": tiles,
                                            "event_seq": event_seq, "events": events})
                else:
                    snap = station.snapshot()
                    if snap and snap["seq"] != last:
                        last = snap["seq"]
                        await ws.send_json({**snap, "event_seq": event_seq, "events": events})
                await asyncio.sleep(period)
        except (WebSocketDisconnect, RuntimeError):
            return

    return app


app = create_app()
