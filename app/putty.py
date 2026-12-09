"""
Texto para pegar en PuTTY (terminal del WMS) al cerrar una caja.

Sustituye a la columna de Excel que el operario copia y pega en PuTTY:
cada celda se convierte en "texto + Enter". La app NO se conecta a PuTTY ni
al WMS: solo muestra el texto en la UI para que el operario lo copie, igual
que hoy desde Excel. No abre puertos ni envía datos fuera de la estación.

Plantilla (`PUTTY_SEQUENCE` en .env): celdas separadas por `|`; cada celda
termina en Enter. Una celda vacía es solo un Enter.

    PUTTY_SEQUENCE={lpn}||2     →   LPN⏎  ⏎  2⏎

Campos disponibles: {lpn} {order_id} {station_id} {closure_code}
"""

from __future__ import annotations

import re
import secrets
import string

FIELDS = ("lpn", "order_id", "station_id", "closure_code")
CELL_SEP = "|"
ENTER = "\r\n"  # PuTTY convierte el salto de línea pegado en un Enter

# Caracteres de control (saltos de línea, tabuladores, ESC...) y el separador.
# Un LPN con un salto de línea "escondido" metería pulsaciones extra en el WMS.
_UNSAFE = re.compile(r"[\x00-\x1f\x7f|]")


def make_closure_code(station_id: str, order_id: str) -> str:
    """Código de cierre único y legible, p. ej. `CC-PACK01-ORD1001-7F3A9C`."""
    def clean(s: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", s.upper())[:16] or "X"

    return f"CC-{clean(station_id)}-{clean(order_id)}-{secrets.token_hex(3).upper()}"


def validate_template(template: str) -> None:
    """Falla al arrancar (no al cerrar una caja) si la plantilla usa un campo desconocido."""
    for _, name, spec, conv in string.Formatter().parse(template):
        if name is None:
            continue
        if name not in FIELDS or spec or conv:
            raise ValueError(f"PUTTY_SEQUENCE: campo no válido {{{name}}}. Usa: "
                             + ", ".join("{%s}" % f for f in FIELDS))


def build_putty_text(template: str, **values: str) -> str:
    safe = {k: _UNSAFE.sub("", values.get(k, "")) for k in FIELDS}
    cells = template.split(CELL_SEP)
    return "".join(cell.format_map(safe) + ENTER for cell in cells)
