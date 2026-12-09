# Barcode Validator · Auditoría de Packing

Sistema de validación en tiempo real para el packing de productos de cosmética, perfumería y cuidado personal con SKUs de alta similitud (*look-alike SKUs*). Una cámara en la estación de packing lee los códigos EAN-13 / Code 128, los compara con la orden y bloquea el cierre de la caja hasta que la orden está completa (Match 100 %).

---

## Arquitectura

```text
                     ┌──────────────────────── Nodo de Visión (app/main.py · FastAPI) ───────────────────────┐
[ Cámara USB ]  ──►  │  HybridBarcodeDetector                                                                 │
[ Simulador  ]  ──►  │   ETAPA 1  pyzbar directo ── lee ──► engine FAST  (badge azul)                         │
                     │      │ falla N frames                                                                  │
                     │      ▼                                                                                  │
                     │   ETAPA 2  ROI (YOLOv8 best.pt | OpenCV) → crop → CLAHE → sharpen → re-lectura         │
                     │                                     └─ lee ──► engine DL_FALLBACK (badge púrpura/ámbar) │
                     │        │                                                                               │
                     │  ScanGate (confirmación 2 frames + antirrebote) ──► OrderSession (requerido vs leído)  │
                     │        │                                                                               │
                     │  AuditLog: evidencia JPEG + SHA-256, JSONL con cadena de hashes, payload anonimizado   │
                     └───────────────┬────────────────────────────────────────────────────────────────────────┘
                     REST (JWT) + WebSocket (JWT en primer mensaje)
                                     ▼
        login.html  ·  packing.html (operario)  ·  control.html (supervisor / admin)
```

### Estructura

```text
├── app/
│   ├── config.py           # Configuración por variables de entorno / .env
│   ├── vision_pipeline.py  # HybridBarcodeDetector, localizadores ROI, preprocesado, overlay
│   ├── orders.py           # Carga de órdenes (CSV), ScanGate, OrderSession
│   ├── stations.py         # Hub de estaciones: cámara, hilo de visión y orden activa de cada una
│   ├── stats.py            # Productividad (órdenes, LPN, unidades, tiempos) desde el audit log
│   ├── security.py         # API Key → JWT con rol, SHA-256, audit log encadenado
│   ├── users.py            # Usuarios (código + rol + hash del PIN) y bloqueo por intentos
│   ├── camera.py           # CameraSource (OpenCV) y SimulatedSource
│   ├── simulator.py        # Codificador EAN-13 y escenas sintéticas de prueba
│   ├── ean.py              # Dígito de control EAN-13
│   └── main.py             # FastAPI: REST + WebSocket + servido de la UI
├── templates/              # login.html, packing.html, control.html (supervisor y admin)
├── static/                 # common.js + login.js / packing.js / control.js, style.css
├── data/orders.csv         # Órdenes (ORDER_ID, LPN, SKU, EAN, PRODUCT_NAME, EXPECTED_QTY)
├── data/users.csv          # Usuarios (se crea solo; ignorado por git)
├── models/                 # best.pt (YOLOv8) — ver models/README.md
├── tests/                  # pytest: pipeline, lógica de orden, API y seguridad
├── evidence/  logs/        # Generados en ejecución (ignorados por git)
└── documentacion/  docs/
```

---

## Instalación

Requiere **Python 3.10+** (probado con 3.14 en Windows 11).

```bash
python -m venv venv
# Windows:  venv\Scripts\activate      Linux/macOS:  source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

* **zbar**: en Windows la rueda de `pyzbar` ya incluye la DLL. En Linux: `sudo dnf install zbar` (Fedora) o `sudo apt install libzbar0` (Debian/Ubuntu).
* **ultralytics** (YOLOv8) instala PyTorch y es pesado. Es opcional en tiempo de ejecución: sin él (o sin `models/best.pt`) la Etapa 2 usa un localizador clásico de OpenCV y todo el flujo sigue funcionando.

Configuración:

```bash
cp .env.example .env
```

Sin `.env` el sistema arranca con valores de desarrollo: API Key `dev-station-key-change-me` y usuario admin `ADMIN` con PIN `1234` (lo avisa en el log). Cambia el PIN desde la vista Admin.

---

## Uso

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Abre <http://127.0.0.1:8000> y entra con tu **código** (usuario WMS o nº de credencial, nunca el nombre), tu **PIN** y la **API Key** de la estación. Se abre la vista de tu rol:

| Rol | Vista | Qué puede hacer |
|---|---|---|
| Operario | `/packing` | Elegir su estación y la orden, escanear, **Cerrar orden**, copiar el texto para PuTTY y ver su **producción de hoy** (órdenes, LPNs, unidades, líneas, tiempo medio por caja, incidencias) |
| Supervisor | `/supervisor` | **Monitor en vivo** (cuadrícula con las cámaras de todas las estaciones, quién trabaja en cada una, su orden, progreso y totales de hoy; clic en una para ver su vídeo y su orden en detalle, solo lectura), **Productividad** (por operario y por estación en un rango de fechas), **Incidencias** (filtro por fechas y operario, Excel), **Auditoría** (logs, fotos de evidencia, verificar la cadena de hashes) y **Revisión OCR** (confirmar o rechazar los productos identificados por texto) |
| Admin | `/admin` (y las otras dos) | Lo del supervisor + **simulación y cámara**, **Usuarios** (alta, rol, PIN, activar/desactivar) y **Sistema** (configuración y recarga o subida de `orders.csv`) |

Las páginas comprueban el rol en el navegador, pero la protección real está en la API: cada endpoint exige su rol (403 si no corresponde).

### Varias estaciones (un PC central)

Un solo servidor atiende todas las estaciones de packing, cada una con su cámara:

```bash
STATIONS=PACK-01=http://192.168.1.95:4747/video;PACK-02=http://192.168.1.96:4747/video;PACK-03=0
```

* Cámara: URL de red (DroidCam, IP Webcam), número (cámara USB del PC) o vacío (solo simulación).
* Sin `STATIONS` hay una única estación `STATION_ID` con `CAMERA_URL` / `CAMERA_INDEX`, como antes.
* El operario abre `/packing` desde su puesto y elige su estación la primera vez (queda recordada en ese equipo; se cambia con **cambiar** en la cabecera).
* Una orden solo puede estar abierta en una estación a la vez. En la lista, las órdenes ya cerradas se marcan y las abiertas en otra estación no se pueden elegir.
* Comparten un único audit log (cada entrada lleva su `station_id`), el reporte de incidencias y la productividad. El modelo YOLOv8 y el OCR se cargan una sola vez.
* Rendimiento: cada estación tiene su hilo de visión. En el portátil de pruebas, 3 estaciones simuladas van a ~7 FPS cada una (objetivo 12). El antirrebote cuenta frames (`REARM_FRAMES`), así que a menos FPS hay que esperar algo más entre dos unidades iguales.

### Productividad

Se calcula del audit log: cada `BOX_CLOSED` guarda LPN, unidades y líneas de la caja.

* **Órdenes** cerradas (cada orden cuenta una vez aunque se re-audite), **LPNs** distintos, **unidades** y **líneas**.
* **Tiempo medio por caja**: de *Iniciar auditoría* al cierre, en la misma estación.
* **Incidencias** (filas del reporte) y **errores de escaneo** (SKU ajeno o exceso).
* El operario ve la suya de hoy en `/packing`. El supervisor la ve por operario y por estación (pestaña **Productividad**) y los totales de hoy en cada cámara de la cuadrícula. Se actualiza sola al cerrar cada caja.

### Usuarios y PIN

* `data/users.csv` guarda `CODE, ROLE, PIN_HASH, ACTIVE`: solo códigos, nunca nombres, y el PIN como hash PBKDF2-SHA256 con sal.
* Si no existe, se crea con un admin `ADMIN_CODE` / `ADMIN_PIN` (por defecto `ADMIN` / `1234`). Después los usuarios se gestionan en **Admin → Usuarios**.
* Tras 5 PIN incorrectos seguidos el código queda bloqueado 5 minutos.
* Siempre debe quedar al menos un admin activo.
* Cada alta o cambio queda en el audit log (`USER_CREATED`, `USER_UPDATED`) con quién lo hizo, sin el PIN.

### Modo Simulación / Test (sin cámara)

En **Admin → Monitor en vivo** hay un panel ámbar bajo el vídeo que genera escenas sintéticas. Pasan por el **mismo** detector que la cámara real. Inicia la orden en `/packing` (otra pestaña) y lanza los escenarios desde aquí:

| Botón | Qué ocurre |
|---|---|
| **Lectura directa** | Código nítido → lo lee la Etapa 1 (badge azul) |
| **Código bajo celofán** | Bajo contraste + reflejo + desenfoque → la Etapa 1 falla N frames, se activa la Etapa 2 y recupera el código (badge púrpura/ámbar) |
| **Producto erróneo** | EAN válido que no pertenece a la orden → alerta roja y cierre bloqueado |
| **Retirar producto** | Estación vacía |

Cada producto "permanece" 3,5 s frente a la cámara y luego se retira, como haría un operario.

### Cámara física

Pulsa **Cámara** en el panel de pruebas de la vista Admin (o `DEFAULT_SOURCE=camera` en `.env`). El índice se configura con `CAMERA_INDEX`.
Para una cámara de red (p. ej. un celular con DroidCam o IP Webcam) usa `CAMERA_URL=http://IP:PUERTO/video`.

### Etapa 3: OCR de texto (EAN ilegible)

Si la Etapa 2 ve una etiqueta pero no logra decodificar el código de barras, la Etapa 3 lee el texto impreso
(RapidOCR, en un hilo aparte, ~1 vez por segundo) y lo compara con las palabras clave de cada producto.
Las palabras clave van en la columna opcional `OCR_KEYWORDS` de `orders.csv`, separadas por `|`
(p. ej. `CeraVe Crema Hidratante|3612624747718`); si está vacía se usa `PRODUCT_NAME`.

- Una frase coincide solo si aparecen **todas** sus palabras (tolera errores leves de OCR en palabras largas;
  las cortas y las que llevan números deben ser exactas: `Rojo 01` ≠ `Rojo 02`).
- Un código numérico admite 1 dígito distinto si tiene 10 o más.
- Si dos productos empatan, no se cuenta nada.
- Las lecturas por OCR quedan en la auditoría con `engine = OCR_FALLBACK` y aparecen en **Supervisor → Revisión OCR**. El supervisor mira la foto y las marca como correctas o erróneas (evento `OCR_REVIEWED`).

Configuración: `OCR_ENABLED`, `OCR_INTERVAL_MS`, `OCR_MIN_SCORE` (ver `.env.example`).

### Reglas de cierre de caja

Mientras se escanea, cada línea sale en **verde** si corresponde a la orden y en **rojo** si no corresponde o sobra. El botón **Cerrar orden** siempre hace primero un diagnóstico:

1. **Todo correcto (Match 100 %)** → **"¿Estás seguro?"** → la orden se cierra y aparece el texto para PuTTY.
2. **Hay diferencias** → se muestran las incidencias y se **registran en el reporte de incidencias** (Excel, en la vista del supervisor), con el código del operario como responsable. Lo que sobra o no es de la orden queda marcado **RETIRAR**.
3. El operario saca esos productos y vuelve a pulsar **Cerrar orden** → **"¿Retiraste estos productos?"** → *Sí, los retiré* → se cierra y aparece el texto para PuTTY.

* Un **faltante** no se arregla retirando productos: se registra en el reporte y la orden no se cierra hasta escanear lo que falta.
* Si después del reporte llega otro producto erróneo, se registra como incidencia nueva.
* En el Excel, la columna *Acción* indica `RETIRADO` (confirmado por el operario), `PENDIENTE DE RETIRAR`, `COMPLETADO` o `PENDIENTE`, y la columna *Operario* el código del responsable.

### Texto para PuTTY (WMS) al cerrar la caja

Sustituye a la columna de Excel que se copia y pega en PuTTY para hacer el movimiento. Al cerrar una caja, la UI muestra el bloque **Texto para PuTTY** con el botón **Copiar para PuTTY**. El operario lo copia y lo pega en su sesión de PuTTY (clic derecho).

La secuencia se define en `.env` como si fueran celdas de Excel separadas por `|`. Cada celda termina en Enter y una celda vacía es solo un Enter:

```text
PUTTY_SEQUENCE={lpn}||2      →   LPN123 ⏎
                                  ⏎
                                  2 ⏎
```

Campos disponibles: `{lpn}`, `{order_id}`, `{station_id}` y `{closure_code}`.

* **Sin red**: la app no se conecta a PuTTY ni al WMS y no abre puertos. Solo genera texto en la pantalla, igual que Excel.
* Se eliminan saltos de línea, tabuladores y otros caracteres de control de los datos (por ejemplo, de un LPN mal cargado en el CSV), para que no puedan añadir pulsaciones extra en el WMS.
* El texto solo se genera al cerrar una caja al 100 %. El código de cierre (`CC-…`) queda en el audit log.

---

## Seguridad y privacidad

* **Autenticación**: `POST /api/auth/token` con cabecera `X-API-Key` y `{operator, pin}` → JWT HS256 con el rol (8 h por defecto). Todos los endpoints (salvo `/api/health`) y el WebSocket exigen el JWT, y cada endpoint su rol. En el WebSocket el token viaja en el primer mensaje, no en la URL.
* **Anonimización**: el payload de auditoría pasa por una lista blanca estricta: `order_id`, `sku`, `ean`, `cantidad`. Ningún dato de cliente entra al sistema (el CSV ya no tiene columna `CLIENT`).
* **Evidencia**: cada escaneo confirmado guarda el frame anotado como `evidence/<sha256>.jpg`; el hash se registra en el log.
* **Audit log a prueba de manipulación**: `logs/audit.jsonl` encadena cada entrada con el hash de la anterior. Verificar:
  ```bash
  python -m app.security verify-log
  ```
* **Cabeceras**: CSP restrictiva, `X-Frame-Options: DENY`, sin CORS (solo la propia UI puede llamar a la API desde un navegador).
* **Cifrado en tránsito (TLS)**: si la UI se abre desde otro equipo, sirve por HTTPS:
  ```bash
  mkdir certs
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout certs/key.pem -out certs/cert.pem -subj "/CN=packing-station"
  uvicorn app.main:app --host 0.0.0.0 --port 8443 --ssl-keyfile certs/key.pem --ssl-certfile certs/cert.pem
  ```

---

## API

| Método | Ruta | Descripción |
|---|---|---|
Roles: **O** operario, **S** supervisor, **A** admin.

| Método | Ruta | Roles | Descripción |
|---|---|---|---|
| POST | `/api/auth/token` | — | API Key + `{operator, pin}` → JWT con `role` (429 si el código está bloqueado) |
| GET | `/api/health` | público | Estado y motor de Etapa 2 activo |
| GET | `/api/stations` | O S A | Estaciones: cámara, fuente, operario y orden en curso |
| GET | `/api/orders` | O S A | Órdenes, con `closed`, `closed_by` y `active_at` (estación donde está abierta) |
| GET | `/api/stations/{id}/session` | O S A | Estado de la orden activa de la estación |
| POST | `/api/stations/{id}/session/start` | O A | `{order_id}` inicia la auditoría (409 si está abierta en otra estación) |
| POST | `/api/stations/{id}/session/validate` | O A | Diagnóstico de "Cerrar orden": `stage` = `OK`, `REPORTED`, `CONFIRM_REMOVAL` o `MISSING` |
| POST | `/api/stations/{id}/session/close` | O A | `{confirm_removed?}` cierra la orden si está al 100 %. Devuelve `closure_code` y `putty_text` |
| GET | `/api/stats/me` | O S A | Producción de hoy del usuario |
| GET | `/api/stats` | S A | Productividad por operario, estación y total (`desde`, `hasta`; por defecto hoy) |
| GET | `/api/audit?limit=50` | S A | Últimas entradas del log |
| GET | `/api/audit/verify` | S A | Recalcula la cadena de hashes |
| GET | `/api/evidence/{sha256}` | S A | Imagen de evidencia |
| GET | `/api/incidents`, `/api/incidents.xlsx` | S A | Reporte de incidencias (`desde`, `hasta`) |
| GET / POST | `/api/ocr-review` | S A | Lecturas por OCR y su revisión `{entry_hash, ok}` |
| POST | `/api/stations/{id}/source` | A | `{mode: camera\|simulation}` |
| POST | `/api/stations/{id}/sim/scenario` | A | `{scenario: direct\|degraded\|wrong_product\|empty, ean?}` |
| GET / POST | `/api/users` | A | Lista / alta `{code, role, pin}` |
| PATCH | `/api/users/{code}` | A | `{role?, active?, pin?}` |
| POST | `/api/orders/reload` | A | Vuelve a leer `orders.csv`, o lo sustituye con `{csv}` (se valida antes) |
| GET | `/api/admin/system` | A | Configuración de la estación (sin secretos) |
| WS | `/ws/stream` | O S A | Primer mensaje `{type:"auth", token, station}`. Con una estación: su vídeo, motor, orden y eventos. Con `station:"*"` (S A): cuadrícula de todas las estaciones con miniaturas |

Documentación interactiva en `/docs`.

---

## Tests

```bash
pytest -q
```

Cubren: varias estaciones (órdenes compartidas, incidencias intercaladas, cuadrícula), productividad, usuarios y PIN, permisos por rol, revisión OCR, subida de órdenes, lectura directa en Etapa 1, cascada a Etapa 2 sobre etiquetas degradadas, filtro de lecturas erróneas, lógica de orden y cierre, autenticación, bloqueo de cierre sin Match 100 %, texto para PuTTY, anonimización e integridad de la cadena de hashes.

---

## Versión anterior

La v1 era un script de escritorio (`src/scanner.py` + `src/database.py`) con ventana OpenCV. Su lógica (captura de cámara, decodificación pyzbar, overlay verde/rojo, carga del manifiesto CSV) se ha migrado a `app/`. Capturas de la v1 en `docs/screenshots/`.
"# Kaizen-Barcode" 
"# Kaizen-Barcode" 
