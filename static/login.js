/* Login: código + PIN + API Key de la estación -> JWT -> vista según el rol. */
"use strict";

const KEY_STORE = "packing.stationKey"; // solo si el usuario marca "Recordar"

(function init() {
  const u = Auth.user;
  if (Auth.token && u && (!u.exp || u.exp * 1000 > Date.now()) && HOME[u.role]) {
    location.replace(HOME[u.role]);
    return;
  }
  const flash = sessionStorage.getItem(FLASH_KEY);
  sessionStorage.removeItem(FLASH_KEY);
  if (flash) showError(flash);
  const saved = localStorage.getItem(KEY_STORE);
  if (saved) { $("apiKey").value = saved; $("rememberKey").checked = true; }
})();

function showError(msg) {
  $("loginError").hidden = !msg;
  $("loginError").textContent = msg || "";
}

$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginBtn").disabled = true;
  try {
    const key = $("apiKey").value;
    const tok = await api("/api/auth/token", {
      method: "POST", headers: { "X-API-Key": key },
      body: { operator: $("operatorCode").value.trim(), pin: $("pin").value },
    });
    if ($("rememberKey").checked) localStorage.setItem(KEY_STORE, key);
    else localStorage.removeItem(KEY_STORE);
    Auth.save(tok);
    location.replace(HOME[tok.role] || "/");
  } catch (err) {
    $("pin").value = "";
    const apiKeyWrong = err.status === 401 && /API Key/i.test(err.message);
    showError(apiKeyWrong ? "API Key de la estación incorrecta."
      : err.status === 401 ? "Código o PIN incorrecto."
      : err.status === 429 ? err.message
      : err.status === 422 ? "Revisa el código (letras, números, . _ -) y el PIN (4-12 dígitos)."
      : `Error: ${err.message}`);
    $("loginBtn").disabled = false;
  }
});
