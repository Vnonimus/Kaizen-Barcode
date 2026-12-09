/* Vista de packing (operario; el admin también puede usarla para probar).
 * El operario elige su estación (se recuerda en el equipo) y ve su vídeo, la
 * orden en curso, "Cerrar orden", el texto para PuTTY y su producción del día.
 * Sin logs ni simulación: eso está en las vistas de supervisor y admin. */
"use strict";

const STATION_KEY = "packing.station";
const user = requireRole("operator", "admin");
let session = null;
let station = null;
const sessionPath = (action = "") => `/api/stations/${encodeURIComponent(station)}/session${action}`;

/* Pitido corto: el operario no siempre mira la pantalla. */
let audioCtx;
function beep(ok) {
  try {
    audioCtx = audioCtx || new AudioContext();
    const osc = audioCtx.createOscillator();
    const gain = audioCtx.createGain();
    osc.type = ok ? "sine" : "square";
    osc.frequency.value = ok ? 1250 : 320;
    gain.gain.value = 0.08;
    osc.connect(gain).connect(audioCtx.destination);
    osc.start();
    osc.stop(audioCtx.currentTime + (ok ? 0.12 : 0.45));
  } catch (_) { /* audio no disponible */ }
}

/* Alerta visual + sonora de cada escaneo confirmado. */
function announce(e) {
  if (!e.event.startsWith("SCAN_")) return;
  const ok = e.verdict === "MATCH";
  beep(ok);
  flashBanner();
  const p = e.payload || {};
  const via = ENGINE_CHIP[e.engine]?.via || "";
  if (ok) toast(`✔ ${p.sku} · ${p.cantidad}/${e.expected_qty}${via}`, "ok");
  else if (e.verdict === "OVER_QUANTITY") toast(`✖ Exceso de ${p.sku}${via}`, "err");
  else toast(`✖ SKU erróneo: EAN ${p.ean} no pertenece a la orden${via}`, "err");
}

/* ------------------------------------------------------------ render */
function renderSession(s) {
  session = s;
  renderOrder(s, { closed: "Match 100 % verificado. Copia el texto para PuTTY." });
  showPuttyText(s && s.closed ? s.putty_text : null);
  if (!s) { $("closeBtn").disabled = true; return; }
  if (s.closed) {
    $("closeBtn").disabled = true;
    $("closeBtn").className = "btn close-btn done";
    $("closeIcon").textContent = "✔";
    $("closeText").textContent = "Caja cerrada";
  } else if (s.pending_removal) setCloseBtn("locked", "↩", "Cerrar orden (confirmar retiro)");
  else if (s.is_complete && !s.has_errors) setCloseBtn("ready", "✔", "Cerrar orden");
  else setCloseBtn("locked", "⚠", "Cerrar orden (validar)");
}

function setCloseBtn(kind, icon, text) {
  const b = $("closeBtn");
  b.disabled = false;
  b.className = `btn close-btn ${kind}`;
  $("closeIcon").textContent = icon;
  $("closeText").textContent = text;
}

// Texto para pegar en PuTTY: muestra cada línea con un "⏎" visible (celda vacía = solo Enter).
function showPuttyText(text) {
  const box = $("puttyBox");
  if (!text) { box.hidden = true; return; }
  if (box.dataset.text === text) { box.hidden = false; return; }
  box.dataset.text = text;
  const lines = text.split("\r\n").slice(0, -1);
  $("puttyText").replaceChildren(...lines.flatMap((l) => [
    document.createTextNode(l), el("span", { class: "enter", text: " ⏎\n" }),
  ]));
  box.hidden = false;
}

$("puttyCopy").addEventListener("click", async () => {
  try { await copyText($("puttyBox").dataset.text || ""); toast("Copiado: pégalo en PuTTY (clic derecho)", "ok"); }
  catch (err) { toast(err.message, "err"); }
});

/* ------------------------------------------------------------ acciones */
$("startBtn").addEventListener("click", async () => {
  const id = $("orderSelect").value;
  if (!id) return;
  try {
    renderSession(await api(sessionPath("/start"), { method: "POST", body: { order_id: id } }));
    toast(`Auditoría iniciada: ${id}`);
  } catch (err) { toast(err.message, "err"); }
  loadOrders();
});

/* Cerrar orden
 * 1. "Cerrar orden" -> /api/session/validate (diagnóstico).
 *    OK               -> "¿Estás seguro?" -> cerrar -> texto PuTTY.
 *    REPORTED         -> incidencias registradas para el supervisor; retirar lo marcado en rojo.
 *    CONFIRM_REMOVAL  -> "¿Retiraste estos productos?" -> cerrar.
 *    MISSING          -> faltan productos: escanearlos (no se puede cerrar).
 */
let dialogAction = null;

function openDialog({ title, text, items = [], okLabel = "Entendido", onOk = null }) {
  $("confirmTitle").textContent = title;
  $("confirmText").textContent = text;
  $("confirmList").replaceChildren(...items.map((t) => el("li", { text: t })));
  $("confirmList").hidden = !items.length;
  $("confirmError").hidden = true;
  $("confirmCancel").hidden = !onOk;  // diálogos informativos: un solo botón
  $("confirmOk").textContent = okLabel;
  $("confirmOk").disabled = false;
  dialogAction = onOk;
  $("confirmModal").hidden = false;
  (onOk ? $("confirmCancel") : $("confirmOk")).focus();
}

const INC_LABEL = { FALTANTE: "Faltante", SOBRANTE: "Sobrante", SKU_ERRONEO: "No corresponde" };
const incText = (i) => i.tipo === "SKU_ERRONEO"
  ? `${INC_LABEL[i.tipo]}: EAN ${i.ean} (${i.escaneado} ud.)`
  : `${INC_LABEL[i.tipo]}: ${i.sku} · ${i.producto} (${i.escaneado}/${i.esperado})`;
const rmText = (r) => `${r.sku || `EAN ${r.ean}`} · ${r.producto} → sacar ${r.cantidad} ud.`;

async function doClose(confirmRemoved) {
  $("confirmOk").disabled = true; // evita doble clic
  try {
    const r = await api(sessionPath("/close"), { method: "POST", body: { confirm_removed: confirmRemoved } });
    $("confirmModal").hidden = true;
    renderSession(r);
    toast("Orden cerrada ✔ · Copia el texto para PuTTY", "ok");
    loadMyStats();
    loadOrders();
  } catch (err) {
    // p. ej. se confirmó el retiro pero aún faltan productos.
    $("confirmError").hidden = false;
    $("confirmError").textContent = err.message;
    $("confirmCancel").hidden = true;
    $("confirmOk").textContent = "Entendido";
    $("confirmOk").disabled = false;
    dialogAction = null;
    api(sessionPath()).then(renderSession).catch(() => {});
  }
}

$("closeBtn").addEventListener("click", async () => {
  if (!session || session.closed) return;
  let v;
  try { v = await api(sessionPath("/validate"), { method: "POST" }); }
  catch (err) { toast(err.message, "err"); return; }
  renderSession(v.session);
  const ss = v.session;
  if (v.stage === "OK") {
    openDialog({
      title: "¿Estás seguro?",
      text: `Se cerrará la orden ${ss.order_id} (LPN ${ss.lpn}) con ${ss.progress.scanned}/${ss.progress.expected} unidades. Después no se podrá modificar.`,
      okLabel: "Sí, cerrar orden", onOk: () => doClose(false),
    });
  } else if (v.stage === "REPORTED") {
    openDialog({
      title: "Orden con incidencias",
      text: `Se registraron en el reporte de incidencias del supervisor (responsable: ${ss.operator || "—"}). `
        + (v.to_remove.length ? "Saca de la caja los productos marcados en rojo y vuelve a pulsar Cerrar orden."
                              : "Escanea los productos que faltan y vuelve a pulsar Cerrar orden."),
      items: v.new_incidents.map(incText),
    });
  } else if (v.stage === "CONFIRM_REMOVAL") {
    openDialog({
      title: "¿Retiraste estos productos?",
      text: v.missing.length
        ? `Confirma que los sacaste de la caja. Aún faltan ${v.missing.map((i) => i.sku).join(", ")}: no se podrá cerrar hasta escanearlos.`
        : "Confirma que los sacaste de la caja. Después se cerrará la orden.",
      items: v.to_remove.map(rmText), okLabel: "Sí, los retiré", onOk: () => doClose(true),
    });
  } else if (v.stage === "MISSING") {
    openDialog({
      title: "Faltan productos",
      text: "Escanea los productos que faltan y vuelve a pulsar Cerrar orden.",
      items: v.missing.map(incText),
    });
  }
});

$("confirmCancel").addEventListener("click", () => { $("confirmModal").hidden = true; });
$("confirmOk").addEventListener("click", () => {
  if (dialogAction) dialogAction();
  else $("confirmModal").hidden = true;
});

/* ------------------------------------------------- mi producción de hoy */
async function loadMyStats() {
  try {
    const me = await api("/api/stats/me");
    $("myOrders").textContent = me.ordenes;
    $("myLpns").textContent = me.lpns;
    $("myUnits").textContent = me.unidades;
    $("myLines").textContent = me.lineas;
    $("myAvg").textContent = fmtDuration(me.tiempo_medio_s);
    $("myIncidents").textContent = me.incidencias;
  } catch (err) { if (err.status !== 401) toast(`Producción: ${err.message}`, "err"); }
}

/* Órdenes: las cerradas y las abiertas en otra estación se marcan (y estas
 * últimas no se pueden elegir). Las pendientes van primero. */
async function loadOrders() {
  try {
    const orders = await api("/api/orders");
    const sel = $("orderSelect");
    const keep = sel.value;
    const rank = (o) => (o.active_at && o.active_at !== station ? 2 : o.closed ? 1 : 0);
    sel.replaceChildren(...[...orders].sort((a, b) => rank(a) - rank(b)).map((o) => {
      const busy = o.active_at && o.active_at !== station;
      const tag = busy ? ` · en ${o.active_at}` : o.closed ? ` · ✔ cerrada${o.closed_by ? ` por ${o.closed_by}` : ""}` : "";
      return el("option", { value: o.order_id, disabled: !!busy,
        text: `${o.order_id} · ${o.lpn} · ${o.lines} líneas / ${o.units} uds${tag}` });
    }));
    if ([...sel.options].some((o) => o.value === keep && !o.disabled)) sel.value = keep;
  } catch (err) { if (err.status !== 401) toast(`Error al cargar órdenes: ${err.message}`, "err"); }
}

/* --------------------------------------------------------------- estación */
async function pickStation(cancellable) {
  let list;
  try { list = await api("/api/stations"); } catch (err) { toast(err.message, "err"); return; }
  $("stationList").replaceChildren(...list.map((st) => {
    const busy = st.session && !st.session.closed;
    const who = busy ? `${st.session.operator || "—"} · ${st.session.order_id}` : "Libre";
    return el("button", { type: "button", class: `btn station-btn${st.station_id === station ? " active" : ""}`,
      onclick: () => { localStorage.setItem(STATION_KEY, st.station_id); location.reload(); } },
      el("b", { text: st.station_id }), el("small", { text: `${who} · ${st.camera}` }));
  }));
  $("stationCancel").hidden = !cancellable;
  $("stationModal").hidden = false;
}
$("changeStation").addEventListener("click", () => pickStation(true));
$("stationCancel").addEventListener("click", () => { $("stationModal").hidden = true; });

/* ------------------------------------------------------------------ boot */
async function boot() {
  initHeader(user, "packing");
  let stations;
  try { stations = await api("/api/stations"); }
  catch (err) { if (err.status !== 401) toast(`Error al cargar estaciones: ${err.message}`, "err"); return; }
  const saved = localStorage.getItem(STATION_KEY);
  if (stations.some((s) => s.station_id === saved)) station = saved;
  else if (stations.length === 1) station = stations[0].station_id;
  else { pickStation(false); return; }
  $("stationId").textContent = station;
  $("changeStation").hidden = stations.length < 2;

  loadOrders();
  loadMyStats();
  const track = eventTracker();
  connectStream((msg) => {
    renderVideo(msg);
    renderSession(msg.session);
    const { fresh, announce: shout } = track(msg);
    const mine = fresh.filter((e) => e.station_id === station);
    if (shout) mine.forEach(announce);
    // Otra estación abrió o cerró una orden: refrescar la lista.
    if (shout && fresh.some((e) => e.station_id !== station
        && (e.event === "SESSION_START" || e.event.startsWith("BOX_CLOSED")))) loadOrders();
  }, station);
}

if (user) boot();
