/* Código compartido por las vistas (login, packing, supervisor, admin).
 *
 * - Autenticación: código + PIN + API Key -> JWT con rol (sessionStorage, se
 *   borra al cerrar la pestaña). Cada vista comprueba el rol y, si no
 *   corresponde, vuelve al login; la API exige el rol en cada endpoint.
 * - WebSocket /ws/stream: el JWT se envía como primer mensaje (no en la URL).
 * - Todo texto que viene del backend se inserta con textContent: un Code 128
 *   puede contener cualquier carácter y nunca debe interpretarse como HTML.
 */
"use strict";

const $ = (id) => document.getElementById(id);
const TOKEN_KEY = "packing.jwt";
const USER_KEY = "packing.user";
const FLASH_KEY = "packing.flash";

const HOME = { operator: "/packing", supervisor: "/supervisor", admin: "/admin" };
const ROLE_LABEL = { operator: "Operario", supervisor: "Supervisor", admin: "Admin" };

const Auth = {
  get token() { return sessionStorage.getItem(TOKEN_KEY); },
  get user() {
    try { return JSON.parse(sessionStorage.getItem(USER_KEY) || "null"); } catch (_) { return null; }
  },
  save(tok) {
    sessionStorage.setItem(TOKEN_KEY, tok.access_token);
    sessionStorage.setItem(USER_KEY, JSON.stringify({ code: tok.operator, role: tok.role, exp: tok.expires_at }));
  },
  clear() { sessionStorage.removeItem(TOKEN_KEY); sessionStorage.removeItem(USER_KEY); },
};

/* Vuelve al login (con un mensaje opcional que el login muestra una vez). */
function logout(msg) {
  Auth.clear();
  if (msg) sessionStorage.setItem(FLASH_KEY, msg);
  location.replace("/");
}

/* Cada vista llama a esto al arrancar. Devuelve el usuario o redirige. */
function requireRole(...roles) {
  const u = Auth.user;
  if (!Auth.token || !u || (u.exp && u.exp * 1000 < Date.now())) { logout(Auth.token ? "Sesión expirada." : ""); return null; }
  if (!roles.includes(u.role)) { location.replace(HOME[u.role] || "/"); return null; }
  return u;
}

/* ------------------------------------------------------------------ utils */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

let toastTimer;
function toast(msg, kind = "") {
  const t = $("toast");
  t.textContent = msg;
  t.className = `toast ${kind}`;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 3200);
}

const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString("es-ES", { hour12: false });
const fmtDateTime = (ts) => new Date(ts * 1000).toLocaleString("es-ES", { hour12: false });
const todayISO = () => new Date().toLocaleDateString("sv"); // YYYY-MM-DD local
/* Segundos -> "m:ss" (o "h:mm:ss"). */
function fmtDuration(sec) {
  if (sec == null) return "—";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.round(sec % 60);
  const mm = h ? String(m).padStart(2, "0") : String(m);
  return `${h ? `${h}:` : ""}${mm}:${String(s).padStart(2, "0")}`;
}

class ApiError extends Error {
  constructor(status, detail) { super(detail); this.status = status; }
}

async function api(path, { method = "GET", body, headers = {} } = {}) {
  const opts = { method, headers: { ...headers } };
  if (Auth.token && path !== "/api/auth/token") opts.headers.Authorization = `Bearer ${Auth.token}`;
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && path !== "/api/auth/token") {
    logout("Sesión expirada. Vuelve a entrar.");
    throw new ApiError(401, "No autorizado");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = Array.isArray(j.detail) ? j.detail.map((d) => d.msg).join("; ") : (j.detail || detail);
    } catch (_) {}
    throw new ApiError(res.status, typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : res.blob();
}

// navigator.clipboard solo existe en HTTPS o localhost; si la UI se abre por
// http://IP-del-host se usa el método clásico con un textarea temporal.
async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = el("textarea", {});
  ta.value = text;
  ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  const ok = document.execCommand("copy");
  ta.remove();
  if (!ok) throw new Error("El navegador no permitió copiar");
}

/* ------------------------------------------------------------- cabecera */
/* Rellena usuario/rol, el botón Salir y la navegación entre vistas (solo admin). */
function initHeader(user, current) {
  $("userLabel").textContent = user.code;
  $("roleChip").textContent = ROLE_LABEL[user.role] || user.role;
  $("roleChip").className = `chip role-${user.role}`;
  $("logoutBtn").addEventListener("click", () => logout());
  const nav = $("viewNav");
  if (nav && user.role === "admin") {
    nav.replaceChildren(...Object.entries({ packing: "Packing", supervisor: "Supervisor", admin: "Admin" })
      .map(([k, label]) => el("a", { href: `/${k}`, class: `nav-link${k === current ? " active" : ""}`, text: label })));
    nav.hidden = false;
  }
}

/* ------------------------------------------------------------- websocket */
function setConn(ok) {
  $("conn").classList.toggle("ok", ok);
  $("connText").textContent = ok ? "En vivo" : "Desconectado";
}

/* Conecta al stream de una estación ("PACK-01") o a la cuadrícula ("*") y
 * llama a onMsg(msg) con cada frame / cuadrícula. Reconecta solo.
 * `indicator`: si este stream gobierna el punto "En vivo" de la cabecera.
 * Devuelve { close() } para cambiar de estación. */
function connectStream(onMsg, station, { indicator = true } = {}) {
  let delay = 1000, closed = false, ws = null;
  const open = () => {
    if (!Auth.token || closed) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/stream`);
    ws.onopen = () => ws.send(JSON.stringify({ type: "auth", token: Auth.token, station }));
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "auth_ok") {
        if (indicator) setConn(true);
        delay = 1000;
      } else {
        onMsg(msg);
      }
    };
    ws.onclose = (ev) => {
      if (indicator) setConn(false);
      if (closed) return;
      if (ev.code === 4401) { logout("Sesión expirada. Vuelve a entrar."); return; }
      setTimeout(open, delay);
      delay = Math.min(delay * 2, 10000);
    };
  };
  open();
  return { close() { closed = true; if (ws) ws.close(); } };
}

/* Detecta eventos nuevos del audit log que llegan en cada frame. En el primer
 * frame tras (re)conectar solo sincroniza: no anuncia lo que pasó antes. */
function eventTracker() {
  let lastSeq = 0, primed = false;
  return (msg) => {
    if (msg.event_seq === lastSeq) return { fresh: [], announce: false };
    const fresh = msg.events.filter((e) => e.seq > lastSeq).reverse();
    const announce = primed;
    primed = true;
    lastSeq = msg.event_seq;
    return { fresh, announce };
  };
}

/* --------------------------------------------------------- vídeo y motor */
const ENGINE_TEXT = {
  FAST: "Motor Rápido (Pyzbar Directo)",
  IDLE: "Motor Rápido (Pyzbar Directo)",
  DL_SEARCHING: "Fallback Deep Learning Activo (YOLOv8 ROI + Crop)",
  DL_FALLBACK: "Fallback Deep Learning Activo (YOLOv8 ROI + Crop)",
  OCR_FALLBACK: "Etapa 3: OCR de texto (EAN ilegible)",
};
// Etiqueta corta por motor para avisos e historial.
const ENGINE_CHIP = {
  DL_FALLBACK: { cls: "dl", text: "YOLOv8 ROI", via: " (vía YOLOv8 ROI)" },
  OCR_FALLBACK: { cls: "ocr", text: "OCR TEXTO", via: " (vía OCR de texto: verificar)" },
};

/* Actualiza los elementos de vídeo/motor que existan en la página. */
function renderVideo(msg) {
  $("video").src = `data:image/jpeg;base64,${msg.frame}`;
  $("videoPlaceholder").hidden = true;
  if ($("fps")) $("fps").textContent = msg.fps.toFixed(1);
  if ($("latency")) $("latency").textContent = msg.latency_ms.toFixed(0);
  if ($("roiBackend")) $("roiBackend").textContent = msg.roi_backend;

  const dl = msg.engine === "DL_SEARCHING" || msg.engine === "DL_FALLBACK";
  $("engineBadge").className = `engine-badge ${msg.engine === "OCR_FALLBACK" ? "ocr" : dl ? "dl" : "fast"}`;
  let text = ENGINE_TEXT[msg.engine] || msg.engine;
  if (msg.engine === "DL_FALLBACK") text += " · código recuperado";
  if (msg.engine === "OCR_FALLBACK") text += " · producto identificado por texto";
  if (msg.engine === "DL_SEARCHING") text += " · leyendo ROI…";
  if (msg.engine === "IDLE") text += msg.stage2_active ? " · esperando producto" : " · buscando código…";
  $("engineText").textContent = text;

  if ($("missBar")) {
    const n = msg.fallback_after;
    const miss = Math.min(msg.miss_streak, n);
    $("missText").textContent = msg.stage2_active ? `${msg.miss_streak} (Etapa 2 activa)` : `${miss} / ${n}`;
    $("missBar").style.width = `${(miss / n) * 100}%`;
    $("missBar").className = `bar-fill ${msg.stage2_active ? "dl" : ""}`;
  }
}

/* ---------------------------------------------------- orden: banner + líneas */
function setBanner(kind, title, sub) {
  $("banner").className = `status-banner ${kind}`;
  $("bannerTitle").textContent = title;
  $("bannerSub").textContent = sub;
}

function flashBanner() {
  const b = $("banner");
  b.classList.remove("flash");
  void b.offsetWidth; // reinicia la animación
  b.classList.add("flash");
}

const STATE_CHIP = {
  OK: ["ok", "COMPLETO"], PENDING: ["pending", "PENDIENTE"],
  OVER: ["bad", "EXCESO"], WRONG: ["bad", "ERRÓNEO"],
};

/* Banner, progreso y tabla requerido vs escaneado (común a packing y monitor).
 * `texts` permite adaptar los mensajes del banner a quien mira. */
function renderOrder(s, texts = {}) {
  if (!s) {
    setBanner("idle", "SIN ORDEN ACTIVA", texts.idle || "Selecciona una orden para empezar");
    $("orderMeta").textContent = "—";
    $("progressText").textContent = "0 / 0";
    $("progressBar").style.width = "0";
    $("linesBody").replaceChildren(el("tr", {}, el("td", { colspan: "5", class: "muted center", text: "—" })));
    return;
  }
  $("orderMeta").textContent = `${s.order_id} · ${s.lpn}`;
  $("progressText").textContent = `${s.progress.scanned} / ${s.progress.expected}`;
  const pct = s.progress.expected ? (s.progress.scanned / s.progress.expected) * 100 : 0;
  $("progressBar").style.width = `${pct}%`;
  $("progressBar").className = `bar-fill ${s.has_errors ? "err" : s.is_complete ? "ok" : ""}`;

  $("linesBody").replaceChildren(...s.lines.map((l) => {
    let [cls, label] = STATE_CHIP[l.state] || ["pending", l.state];
    if (l.to_remove) label = `RETIRAR ${l.to_remove}`;
    return el("tr", { class: l.state === "OK" ? "row-ok" : (cls === "bad" ? "row-bad" : "") },
      el("td", { class: "sku", text: l.sku || l.ean }),
      el("td", { text: l.name }),
      el("td", { class: "num", text: String(l.expected) }),
      el("td", { class: "num", text: String(l.scanned) }),
      el("td", {}, el("span", { class: `chip ${cls}`, text: label })),
    );
  }));

  if (s.closed) {
    setBanner("closed", "CAJA CERRADA", texts.closed || `Match 100 % verificado · ${s.closure_code || ""}`);
  } else if (s.pending_removal) {
    const rm = s.lines.filter((l) => l.to_remove).map((l) => `${l.sku || l.ean} (${l.to_remove})`);
    setBanner("err", "RETIRA LOS PRODUCTOS EN ROJO", `Sácalos de la caja y pulsa Cerrar orden: ${rm.join(", ")}`);
  } else if (s.has_errors) {
    const bad = s.lines.filter((l) => l.state === "WRONG" || l.state === "OVER");
    setBanner("err", "PRODUCTOS QUE NO CORRESPONDEN",
      bad.map((l) => `${l.state === "WRONG" ? "SKU erróneo" : "Exceso"}: ${l.sku || l.ean}`).join(" · "));
  } else if (s.is_complete) {
    setBanner("ok", "MATCH 100 %", texts.complete || "Todos los productos verificados. Puedes cerrar la orden.");
  } else {
    const missing = s.lines.filter((l) => l.state === "PENDING").map((l) => `${l.sku} (${l.expected - l.scanned})`);
    setBanner("progress", "EN PROGRESO", `Faltan: ${missing.join(", ")}`);
  }
}

/* ------------------------------------------------------------- evidencia */
async function showEvidence(digest) {
  try {
    const blob = await api(`/api/evidence/${digest}`);
    const img = $("evidenceImg");
    if (img.dataset.url) URL.revokeObjectURL(img.dataset.url);
    img.dataset.url = URL.createObjectURL(blob);
    img.src = img.dataset.url;
    $("evidenceHash").textContent = `SHA-256: ${digest}`;
    $("evidenceModal").hidden = false;
  } catch (err) { toast(`No se pudo cargar la evidencia: ${err.message}`, "err"); }
}

function initEvidenceModal() {
  $("evidenceClose").addEventListener("click", () => { $("evidenceModal").hidden = true; });
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") document.querySelectorAll(".modal.dismissable").forEach((m) => { m.hidden = true; });
});

/* ------------------------------------------------------------------ logs */
function eventChip(e) {
  if (e.event === "SCAN_MATCH" || e.event === "BOX_CLOSED") return "ok";
  if (e.event === "OCR_REVIEWED") return e.result === "CORRECTO" ? "ok" : "bad";
  if (e.event.startsWith("SCAN_") || e.event.includes("REJECTED") || e.event.includes("OVERRIDE")
      || e.event === "VALIDATION_FAILED") return "bad";
  if (e.event.startsWith("USER_") || e.event === "ORDERS_RELOADED") return "dl";
  return "info";
}

/* Resumen corto de una entrada: payload o, si no hay, quién hizo qué. */
function entrySummary(e) {
  const p = e.payload || {};
  const parts = [p.sku, p.ean, p.cantidad != null ? `x${p.cantidad}` : null].filter(Boolean);
  if (parts.length) return parts.join(" · ");
  if (e.user) return `${e.user}${e.role ? ` → ${e.role}` : ""}${e.active === false ? " (desactivado)" : ""}${e.pin_reset ? " · PIN" : ""}`;
  if (e.event === "ORDERS_RELOADED") return `${e.orders} órdenes${e.uploaded ? " (CSV subido)" : ""}`;
  return p.order_id || "—";
}

function shortHash(h) { return `${h.slice(0, 12)}…${h.slice(-6)}`; }

function hashButton(digest) {
  return el("button", { class: "hash", type: "button", title: `${digest}\n(clic para copiar)`, text: shortHash(digest),
    onclick: () => copyText(digest).then(() => toast("SHA-256 copiado")).catch(() => {}) });
}

function logRow(e) {
  const json = JSON.stringify(Object.fromEntries(Object.entries(e).filter(([k]) => k !== "seq")), null, 2);
  const pre = el("pre", { text: json });
  pre.hidden = true;
  const engine = e.engine
    ? el("span", { class: `chip ${ENGINE_CHIP[e.engine]?.cls || "fast"}`, text: ENGINE_CHIP[e.engine]?.text || "PYZBAR" })
    : el("span", { class: "muted", text: "—" });
  const who = e.operator || e.by || e.reviewer || "";
  return el("tr", {},
    el("td", { class: "time", text: fmtTime(e.ts) }),
    el("td", {}, el("span", { class: `chip ${eventChip(e)}`, text: e.event })),
    el("td", {}, engine),
    el("td", {},
      el("span", { text: entrySummary(e) }), " ",
      el("button", { class: "link", type: "button", text: "JSON", onclick: () => { pre.hidden = !pre.hidden; } }),
      pre),
    el("td", { class: "sku", text: who || "—" }),
    el("td", { class: "sku", text: e.station_id || "—" }),
    el("td", {}, e.evidence_sha256 ? hashButton(e.evidence_sha256) : el("span", { class: "muted", text: "—" })),
    el("td", {}, e.evidence_sha256
      ? el("button", { class: "link", type: "button", text: "Ver foto", onclick: () => showEvidence(e.evidence_sha256) })
      : null),
  );
}

/* ------------------------------------------------------------ incidencias */
const INC_CHIP = { FALTANTE: ["ocr", "FALTANTE"], SOBRANTE: ["bad", "SOBRANTE"], SKU_ERRONEO: ["bad", "SKU ERRÓNEO"] };

async function downloadIncidents(query) {
  try {
    const blob = await api(`/api/incidents.xlsx${query}`);
    const url = URL.createObjectURL(blob);
    const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "");
    el("a", { href: url, download: `incidencias_${stamp}.xlsx` }).click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (err) { toast(`No se pudo generar el Excel: ${err.message}`, "err"); }
}
