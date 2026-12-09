/* Vista de control: /supervisor y /admin comparten esta página.
 *   Supervisor: cuadrícula con las cámaras de todas las estaciones + detalle
 *               de una (solo lectura), productividad, incidencias, auditoría
 *               y revisión de lecturas por OCR.
 *   Admin:      lo mismo + simulación/cámara, usuarios y sistema (órdenes).
 */
"use strict";

const isAdminPath = location.pathname.startsWith("/admin");
const user = isAdminPath ? requireRole("admin") : requireRole("supervisor", "admin");
const isAdmin = user && user.role === "admin" && isAdminPath;

const DETAIL_KEY = "control.station";
const state = {
  logs: new Map(),   // entry_hash -> entry
  incidents: [],
  ocr: [],
  simEanSignature: "",
  tab: "monitor",
  detail: localStorage.getItem(DETAIL_KEY),  // estación del detalle
  detailWs: null,
  stations: [],
  today: {},         // estación -> producción de hoy (para las tarjetas)
};

/* ------------------------------------------------------------------ tabs */
const TABS = ["monitor", "stats", "incidents", "audit", "ocr", ...(isAdmin ? ["users", "system"] : [])];
const TAB_LOADERS = {
  stats: () => loadStats(),
  incidents: () => loadIncidents(),
  audit: () => loadLogs(),
  ocr: () => loadOcr(),
  users: () => loadUsers(),
  system: () => loadSystem(),
};

function showTab(name) {
  if (!TABS.includes(name)) name = "monitor";
  state.tab = name;
  document.querySelectorAll("[data-tab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === name);
    b.setAttribute("aria-selected", b.dataset.tab === name);
  });
  document.querySelectorAll("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== name; });
  if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
  TAB_LOADERS[name]?.();
}

document.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));

/* ------------------------------------------------- cuadrícula de estaciones */
const TILE_STATUS = {
  IN_PROGRESS: ["info", "EN PROGRESO"], COMPLETE: ["ok", "COMPLETA"], ERROR: ["bad", "CON ERRORES"],
  PENDING_REMOVAL: ["bad", "RETIRAR"], CLOSED: ["ok", "CERRADA"],
};
const tiles = new Map(); // station_id -> { root, img, ... } (se reutilizan: sin parpadeo)

function buildTile(id) {
  const t = {
    img: el("img", { alt: `Cámara de ${id}` }),
    empty: el("div", { class: "tile-empty", text: "Sin imagen" }),
    status: el("span", { class: "chip info", text: "LIBRE" }),
    who: el("span", { class: "tile-who" }),
    order: el("span", { class: "muted" }),
    bar: el("div", { class: "bar-fill" }),
    progress: el("b", {}),
    today: el("div", { class: "tile-today" }),
    meta: el("span", { class: "muted tile-meta" }),
  };
  t.root = el("button", { type: "button", class: "station-tile", onclick: () => selectStation(id) },
    el("div", { class: "tile-video" }, t.img, t.empty,
      el("div", { class: "tile-overlay" }, el("b", { text: id }), t.status)),
    el("div", { class: "tile-body" },
      el("div", { class: "tile-line" }, t.who, t.progress),
      t.order,
      el("div", { class: "bar" }, t.bar),
      t.today,
      t.meta));
  return t;
}

function renderGrid(list) {
  state.stations = list.map((x) => x.station_id);
  $("stationCount").textContent = String(list.length);
  if (!state.detail || !state.stations.includes(state.detail)) selectStation(state.stations[0]);
  else if (!state.detailWs) selectStation(state.detail); // estación recordada de otra visita
  const grid = $("stationGrid");
  if (grid.children.length !== list.length || [...tiles.keys()].join() !== state.stations.join()) {
    tiles.clear();
    list.forEach((x) => tiles.set(x.station_id, buildTile(x.station_id)));
    grid.replaceChildren(...[...tiles.values()].map((t) => t.root));
  }
  for (const x of list) {
    const t = tiles.get(x.station_id);
    t.root.classList.toggle("selected", x.station_id === state.detail);
    if (x.thumb) { t.img.src = `data:image/jpeg;base64,${x.thumb}`; t.empty.hidden = true; }
    const s = x.session;
    const [cls, label] = s ? (TILE_STATUS[s.status] || ["info", s.status]) : ["pending", "LIBRE"];
    t.status.className = `chip ${cls}`;
    t.status.textContent = label;
    t.who.textContent = s ? (s.operator || "—") : "Sin operario";
    t.order.textContent = s ? `${s.order_id} · ${s.lpn}` : "Sin orden activa";
    t.progress.textContent = s ? `${s.progress.scanned}/${s.progress.expected}` : "";
    const pct = s && s.progress.expected ? (s.progress.scanned / s.progress.expected) * 100 : 0;
    t.bar.style.width = `${pct}%`;
    t.bar.className = `bar-fill ${s && s.has_errors ? "err" : s && (s.closed || s.status === "COMPLETE") ? "ok" : ""}`;
    const d = state.today[x.station_id];
    t.today.textContent = `Hoy: ${d ? d.ordenes : 0} órdenes · ${d ? d.lpns : 0} LPNs · ${d ? d.unidades : 0} uds`;
    t.meta.textContent = `${x.source === "camera" ? x.camera : "simulación"} · ${x.fps.toFixed(1)} FPS`;
  }
}

/* Abre el vídeo completo de una estación en el detalle (un segundo stream). */
function selectStation(id) {
  if (!id) return;
  if (id === state.detail && state.detailWs) return;
  state.detail = id;
  localStorage.setItem(DETAIL_KEY, id);
  $("detailStation").textContent = id;
  state.simEanSignature = "";
  tiles.forEach((t, k) => t.root.classList.toggle("selected", k === id));
  if (state.detailWs) state.detailWs.close();
  $("videoPlaceholder").hidden = false;
  state.detailWs = connectStream(renderMonitor, id, { indicator: false });
}

/* --------------------------------------------------------------- monitor */
const STATUS_TEXT = {
  IN_PROGRESS: "En progreso", COMPLETE: "Completa", ERROR: "Con errores",
  PENDING_REMOVAL: "Pendiente de retirar", CLOSED: "Cerrada",
};

function renderMonitor(msg) {
  if (msg.station_id !== state.detail) return; // frame tardío de la estación anterior
  renderVideo(msg);
  const s = msg.session;
  renderOrder(s, { idle: "El operario aún no ha iniciado una orden",
                   complete: "Todos los productos verificados: falta que el operario cierre la orden." });
  $("monOperator").textContent = s?.operator || "—";
  $("monStatus").textContent = s ? (s.closed ? "Cerrada" : STATUS_TEXT[s.status] || s.status) : "—";
  $("monSource").textContent = msg.source === "camera" ? "Cámara física" : "Simulación";
  if (isAdmin) renderSim(msg);
}

function renderFeed() {
  const items = [...state.logs.values()].sort((a, b) => b.ts - a.ts).slice(0, 8);
  $("feed").replaceChildren(...(items.length ? items.map((e) => el("li", {},
    el("span", { class: "time", text: fmtTime(e.ts) }),
    el("span", { class: "chip info", text: e.station_id || "—" }),
    el("span", { class: `chip ${eventChip(e)}`, text: e.event }),
    el("span", { text: entrySummary(e) }),
  )) : [el("li", { class: "muted", text: "Sin eventos" })]));
}

/* ----------------------------------------------------- simulación (admin) */
function renderSim(msg) {
  $("srcSim").classList.toggle("active", msg.source === "simulation");
  $("srcCam").classList.toggle("active", msg.source === "camera");
  $("simPanel").classList.toggle("disabled", msg.source !== "simulation");
  $("simState").textContent = !msg.sim ? "Cámara física activa"
    : msg.sim.scenario === "empty" ? "Estación vacía"
    : `Escenario: ${msg.sim.scenario} · EAN ${msg.sim.ean} · ${msg.sim.remaining_s}s`;
  const s = msg.session;
  const sig = s ? `${s.order_id}:${s.lines.length}` : "";
  if (sig === state.simEanSignature) return;
  state.simEanSignature = sig;
  const sel = $("simEan");
  const keep = sel.value;
  sel.replaceChildren(el("option", { value: "", text: "(primer pendiente de la orden)" }),
    ...(s ? s.lines.filter((l) => l.sku).map((l) => el("option", { value: l.ean, text: `${l.sku} · ${l.name}` })) : []));
  sel.value = keep;
}

if (isAdmin) {
  document.querySelectorAll("[data-scenario]").forEach((btn) => btn.addEventListener("click", async () => {
    const scenario = btn.dataset.scenario;
    const ean = $("simEan").value || undefined;
    try {
      await api(`/api/stations/${encodeURIComponent(state.detail)}/sim/scenario`,
        { method: "POST", body: { scenario, ean: scenario === "wrong_product" ? undefined : ean } });
    } catch (err) { toast(err.message, "err"); }
  }));
  document.querySelectorAll("[data-source]").forEach((btn) => btn.addEventListener("click", async () => {
    try {
      await api(`/api/stations/${encodeURIComponent(state.detail)}/source`,
        { method: "POST", body: { mode: btn.dataset.source } });
      toast(btn.dataset.source === "camera" ? "Cámara física activada" : "Modo simulación activado");
    } catch (err) { toast(err.message, "err"); }
  }));
}

/* ------------------------------------------------------------- auditoría */
const ADMIN_EVENTS = ["USER_CREATED", "USER_UPDATED", "ORDERS_RELOADED", "OCR_REVIEWED"];
const LOG_FILTERS = {
  "": () => true,
  SCAN_: (e) => e.event.startsWith("SCAN_"),
  ERR: (e) => eventChip(e) === "bad",
  BOX_CLOSED: (e) => e.event.startsWith("BOX_CLOSED"),
  ADMIN: (e) => ADMIN_EVENTS.includes(e.event),
};

async function loadLogs() {
  try {
    (await api("/api/audit?limit=500")).forEach((e) => state.logs.set(e.entry_hash, e));
    renderLogs();
    renderFeed();
  } catch (err) { if (err.status !== 401) toast(`Logs: ${err.message}`, "err"); }
}

function renderLogs() {
  const f = LOG_FILTERS[$("logFilter").value] || LOG_FILTERS[""];
  const entries = [...state.logs.values()].filter(f).sort((a, b) => b.ts - a.ts).slice(0, 300);
  $("logsBody").replaceChildren(...(entries.length ? entries.map(logRow)
    : [el("tr", {}, el("td", { colspan: "8", class: "muted center", text: "Sin eventos" }))]));
}

$("logFilter").addEventListener("change", renderLogs);
$("logReload").addEventListener("click", loadLogs);
$("verifyBtn").addEventListener("click", async () => {
  const out = $("verifyResult");
  out.textContent = "Verificando…";
  out.className = "verify-result";
  try {
    const r = await api("/api/audit/verify");
    out.textContent = r.ok ? `✔ Cadena íntegra · ${r.entries} entradas` : `✖ ALTERADA · ${r.message}`;
    out.className = `verify-result ${r.ok ? "ok" : "bad"}`;
  } catch (err) { out.textContent = err.message; out.className = "verify-result bad"; }
});

/* ------------------------------------------------------------ incidencias */
function incidentQuery() {
  const q = new URLSearchParams();
  if ($("incFrom").value) q.set("desde", $("incFrom").value);
  if ($("incTo").value) q.set("hasta", $("incTo").value);
  const s = q.toString();
  return s ? `?${s}` : "";
}

async function loadIncidents() {
  try {
    state.incidents = await api(`/api/incidents${incidentQuery()}`);
    renderIncidents();
  } catch (err) { if (err.status !== 401) toast(`Incidencias: ${err.message}`, "err"); }
}

function renderIncidents() {
  const op = $("incOperator").value.trim().toUpperCase();
  const rows = op ? state.incidents.filter((r) => (r.operario || "").includes(op)) : state.incidents;
  const counts = {};
  rows.forEach((r) => { counts[r.tipo] = (counts[r.tipo] || 0) + 1; });
  $("incCounts").replaceChildren(...Object.entries(INC_CHIP).map(([tipo, [cls, label]]) =>
    el("span", { class: `chip ${counts[tipo] ? cls : "info"}`, text: `${label}: ${counts[tipo] || 0}` })));
  const open = state.incidents.filter((r) => r.accion && r.accion.startsWith("PENDIENTE")).length;
  $("incCount").textContent = String(open);
  $("incCount").hidden = !open;
  if (!rows.length) {
    $("incBody").replaceChildren(el("tr", {}, el("td", { colspan: "13", class: "muted center", text: "Sin incidencias" })));
    return;
  }
  $("incBody").replaceChildren(...[...rows].reverse().map((r) => {
    const [cls, label] = INC_CHIP[r.tipo] || ["info", r.tipo];
    return el("tr", {},
      el("td", { class: "time", text: r.fecha_inicio }),
      el("td", { class: "sku", text: r.estacion || "—" }),
      el("td", { text: r.order_id }),
      el("td", { text: r.lpn }),
      el("td", {}, el("span", { class: `chip ${cls}`, text: label })),
      el("td", { class: "sku", text: r.sku || r.ean }),
      el("td", { text: r.producto }),
      el("td", { class: "num", text: String(r.esperado) }),
      el("td", { class: "num", text: String(r.escaneado) }),
      el("td", { class: "num", text: (r.diferencia > 0 ? "+" : "") + r.diferencia }),
      el("td", { text: r.accion || "" }),
      el("td", { class: "sku", text: r.operario || "—" }),
      el("td", { text: r.tipo_cierre === "SIN CERRAR" ? "Sin cerrar" : `${r.tipo_cierre} ${r.codigo_cierre}`.trim() }),
    );
  }));
}

$("incidentsForm").addEventListener("submit", (e) => { e.preventDefault(); loadIncidents(); });
$("incOperator").addEventListener("input", renderIncidents);
$("incExcel").addEventListener("click", () => downloadIncidents(incidentQuery()));

/* ---------------------------------------------------------- revisión OCR */
const VERDICT_CHIP = { MATCH: ["ok", "MATCH"], OVER_QUANTITY: ["bad", "EXCESO"], WRONG_SKU: ["bad", "SKU ERRÓNEO"] };

async function loadOcr() {
  try {
    state.ocr = await api("/api/ocr-review");
    renderOcr();
  } catch (err) { if (err.status !== 401) toast(`Revisión OCR: ${err.message}`, "err"); }
}

function renderOcr() {
  const pending = state.ocr.filter((e) => !e.review);
  $("ocrCount").textContent = String(pending.length);
  $("ocrCount").hidden = !pending.length;
  const rows = $("ocrPendingOnly").checked ? pending : state.ocr;
  if (!rows.length) {
    $("ocrBody").replaceChildren(el("tr", {}, el("td", { colspan: "8", class: "muted center",
      text: $("ocrPendingOnly").checked ? "No hay lecturas por OCR pendientes de revisar" : "Sin lecturas por OCR" })));
    return;
  }
  $("ocrBody").replaceChildren(...rows.map((e) => {
    const p = e.payload || {};
    const [cls, label] = VERDICT_CHIP[e.verdict] || ["info", e.verdict || "—"];
    const review = e.review
      ? el("span", { class: `chip ${e.review.result === "CORRECTO" ? "ok" : "bad"}`,
          text: `${e.review.result} · ${e.review.reviewer}`, title: fmtDateTime(e.review.ts) })
      : el("span", { class: "row-actions" },
          el("button", { class: "btn small ok-btn", type: "button", text: "Correcto", onclick: () => reviewOcr(e, true) }),
          el("button", { class: "btn small bad-btn", type: "button", text: "Erróneo", onclick: () => reviewOcr(e, false) }));
    return el("tr", {},
      el("td", { class: "time", text: fmtDateTime(e.ts) }),
      el("td", { class: "sku", text: e.station_id || "—" }),
      el("td", { text: p.order_id || "—" }),
      el("td", { class: "sku", text: [p.sku, p.ean].filter(Boolean).join(" · ") }),
      el("td", {}, el("span", { class: `chip ${cls}`, text: label })),
      el("td", { class: "sku", text: e.operator || "—" }),
      el("td", {}, e.evidence_sha256
        ? el("button", { class: "link", type: "button", text: "Ver foto", onclick: () => showEvidence(e.evidence_sha256) })
        : el("span", { class: "muted", text: "—" })),
      el("td", {}, review),
    );
  }));
}

async function reviewOcr(entry, ok) {
  try {
    await api("/api/ocr-review", { method: "POST", body: { entry_hash: entry.entry_hash, ok } });
    toast(ok ? "Lectura confirmada" : "Lectura marcada como errónea", ok ? "ok" : "err");
    loadOcr();
  } catch (err) { toast(err.message, "err"); }
}

$("ocrPendingOnly").addEventListener("change", renderOcr);
$("ocrReload").addEventListener("click", loadOcr);

/* ------------------------------------------------------------ productividad */
function statsQuery() {
  const q = new URLSearchParams();
  if ($("statsFrom").value) q.set("desde", $("statsFrom").value);
  if ($("statsTo").value) q.set("hasta", $("statsTo").value);
  return q.toString() ? `?${q}` : "";
}

/* Producción de hoy por estación (tarjetas de la cuadrícula). */
async function loadToday() {
  try {
    const data = await api("/api/stats");
    state.today = Object.fromEntries(data.estaciones.map((r) => [r.estacion, r]));
  } catch (err) { if (err.status !== 401) toast(`Productividad: ${err.message}`, "err"); }
}

async function loadStats() {
  try { renderStats(await api(`/api/stats${statsQuery()}`)); }
  catch (err) { if (err.status !== 401) toast(`Productividad: ${err.message}`, "err"); }
}

function statsRow(r, key) {
  return el("tr", {},
    el("td", { class: "sku", text: r[key] }),
    el("td", { class: "num", text: String(r.ordenes) }),
    el("td", { class: "num", text: String(r.lpns) }),
    el("td", { class: "num", text: String(r.unidades) }),
    el("td", { class: "num", text: String(r.lineas) }),
    el("td", { class: "num", text: fmtDuration(r.tiempo_medio_s) }),
    el("td", { class: "num" }, el("span", { class: r.incidencias ? "chip bad" : "", text: String(r.incidencias) })),
    el("td", { class: "num", text: String(r.errores_escaneo) }),
    el("td", { class: "time", text: r.ultima_actividad ? fmtDateTime(r.ultima_actividad) : "—" }),
  );
}

function renderStats(data) {
  if (!$("statsFrom").value) $("statsFrom").value = data.desde;
  if (!$("statsTo").value) $("statsTo").value = data.hasta;
  const t = data.totales;
  $("statsTotals").replaceChildren(...[
    ["Órdenes", t.ordenes], ["LPNs", t.lpns], ["Unidades", t.unidades], ["Líneas", t.lineas],
    ["Tiempo medio / caja", fmtDuration(t.tiempo_medio_s)], ["Incidencias", t.incidencias],
    ["Errores de escaneo", t.errores_escaneo],
  ].map(([label, v]) => el("div", { class: "kpi" }, el("b", { text: String(v) }), el("span", { text: label }))));
  const empty = (n) => [el("tr", {}, el("td", { colspan: String(n), class: "muted center", text: "Sin cajas cerradas en el periodo" }))];
  $("statsOps").replaceChildren(...(data.operarios.length ? data.operarios.map((r) => statsRow(r, "operario")) : empty(9)));
  $("statsStations").replaceChildren(...(data.estaciones.length ? data.estaciones.map((r) => statsRow(r, "estacion")) : empty(9)));
}

$("statsForm").addEventListener("submit", (e) => { e.preventDefault(); loadStats(); });
$("statsToday").addEventListener("click", () => {
  $("statsFrom").value = todayISO();
  $("statsTo").value = todayISO();
  loadStats();
});

/* --------------------------------------------------------- usuarios (admin) */
async function loadUsers() {
  try { renderUsers(await api("/api/users")); }
  catch (err) { if (err.status !== 401) toast(`Usuarios: ${err.message}`, "err"); }
}

async function patchUser(code, body, okMsg) {
  try {
    await api(`/api/users/${encodeURIComponent(code)}`, { method: "PATCH", body });
    toast(okMsg, "ok");
  } catch (err) { toast(err.message, "err"); }
  loadUsers();
}

function renderUsers(list) {
  $("usersBody").replaceChildren(...list.map((u) => {
    const role = el("select", { class: "compact", "aria-label": `Rol de ${u.code}`,
      onchange: (ev) => patchUser(u.code, { role: ev.target.value }, `${u.code} ahora es ${ROLE_LABEL[ev.target.value]}`) },
      ...Object.entries(ROLE_LABEL).map(([v, label]) => el("option", { value: v, text: label, selected: v === u.role })));
    const self = u.code === user.code;
    return el("tr", { class: u.active ? "" : "row-off" },
      el("td", { class: "sku", text: u.code + (self ? " (tú)" : "") }),
      el("td", {}, role),
      el("td", {}, el("span", { class: `chip ${u.active ? "ok" : "pending"}`, text: u.active ? "ACTIVO" : "DESACTIVADO" })),
      el("td", {}, el("span", { class: "row-actions" },
        el("button", { class: "btn small", type: "button", text: "Cambiar PIN", onclick: () => openPin(u.code) }),
        el("button", { class: "btn small", type: "button", text: u.active ? "Desactivar" : "Activar",
          onclick: () => patchUser(u.code, { active: !u.active }, `${u.code} ${u.active ? "desactivado" : "activado"}`) }))),
    );
  }));
}

if (isAdmin) {
  $("userForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const u = await api("/api/users", { method: "POST",
        body: { code: $("newCode").value.trim(), role: $("newRole").value, pin: $("newPin").value } });
      toast(`Usuario ${u.code} creado`, "ok");
      $("userForm").reset();
      loadUsers();
    } catch (err) { toast(err.message, "err"); }
  });

  $("pinCancel").addEventListener("click", () => { $("pinModal").hidden = true; });
  $("pinForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const code = $("pinForm").dataset.code;
    $("pinModal").hidden = true;
    await patchUser(code, { pin: $("pinValue").value }, `PIN de ${code} actualizado`);
  });
}

function openPin(code) {
  $("pinForm").dataset.code = code;
  $("pinUser").textContent = code;
  $("pinValue").value = "";
  $("pinModal").hidden = false;
  $("pinValue").focus();
}

/* ---------------------------------------------------------- sistema (admin) */
const SYSTEM_LABELS = {
  station_id: "Estación", source: "Fuente de vídeo", camera: "Cámara", roi_backend: "Motor Etapa 2 (ROI)",
  ocr: "Etapa 3 (OCR)", target_fps: "FPS objetivo", fallback_after_n_frames: "Frames hasta Etapa 2",
  rearm_frames: "Frames para volver a contar", putty_sequence: "Secuencia PuTTY", orders_csv: "Archivo de órdenes",
  orders: "Órdenes cargadas", jwt_expire_minutes: "Duración de la sesión (min)",
};

async function loadSystem() {
  try {
    const info = await api("/api/admin/system");
    const rows = Object.entries(SYSTEM_LABELS).map(([k, label]) =>
      el("div", {}, el("span", { class: "muted", text: label }), el("b", { text: String(info[k]) })));
    if (info.dev_api_key) rows.unshift(el("p", { class: "error", text: "⚠ La estación usa la API Key de desarrollo: define API_KEY en .env." }));
    $("systemInfo").replaceChildren(...rows);
  } catch (err) { if (err.status !== 401) toast(`Sistema: ${err.message}`, "err"); }
}

async function reloadOrders(body) {
  try {
    const r = await api("/api/orders/reload", { method: "POST", body });
    toast(`${r.orders} órdenes cargadas`, "ok");
    loadSystem();
  } catch (err) { toast(err.message, "err"); }
}

if (isAdmin) {
  $("ordersReload").addEventListener("click", () => reloadOrders(undefined));
  $("ordersFile").addEventListener("change", () => { $("ordersUpload").disabled = !$("ordersFile").files.length; });
  $("ordersUpload").addEventListener("click", async () => {
    const file = $("ordersFile").files[0];
    if (!file) return;
    if (file.size > 2_000_000) { toast("El CSV supera 2 MB", "err"); return; }
    await reloadOrders({ csv: await file.text() });
    $("ordersFile").value = "";
    $("ordersUpload").disabled = true;
  });
}

/* ------------------------------------------------------------------ boot */
function boot() {
  initHeader(user, isAdminPath ? "admin" : "supervisor");
  initEvidenceModal();
  $("viewTitle").textContent = isAdmin ? "Admin" : "Supervisor";
  document.title = `${isAdmin ? "Admin" : "Supervisor"} · Auditoría de Packing`;
  document.querySelectorAll(".admin-only").forEach((n) => { n.hidden = !isAdmin; });

  // Cuadrícula de todas las estaciones (miniaturas + eventos de todas). El
  // detalle de la estación elegida abre su propio stream (selectStation).
  const track = eventTracker();
  connectStream((msg) => {
    if (msg.type !== "grid") return;
    renderGrid(msg.stations);
    const { fresh, announce } = track(msg);
    if (!fresh.length) return;
    fresh.forEach((e) => state.logs.set(e.entry_hash, e));
    renderFeed();
    if (state.tab === "audit") renderLogs();
    if (!announce) return;
    // Refresca solo lo que cambia con estos eventos.
    if (fresh.some((e) => e.event.startsWith("SCAN_") || e.event.startsWith("BOX_CLOSED")
        || ["SESSION_START", "VALIDATION_FAILED", "ITEMS_REMOVED"].includes(e.event))) loadIncidents();
    if (fresh.some((e) => e.event.startsWith("BOX_CLOSED") || e.event === "VALIDATION_FAILED"
        || e.verdict === "WRONG_SKU" || e.verdict === "OVER_QUANTITY")) {
      loadToday();
      if (state.tab === "stats") loadStats();
    }
    if (fresh.some((e) => e.engine === "OCR_FALLBACK" || e.event === "OCR_REVIEWED")) loadOcr();
    if (state.tab === "users" && fresh.some((e) => e.event.startsWith("USER_"))) loadUsers();
  }, "*");

  // Contadores de las pestañas desde el principio.
  loadToday();
  loadLogs();
  loadIncidents();
  loadOcr();
  showTab(location.hash.slice(1) || "monitor");
}

if (user) boot();
