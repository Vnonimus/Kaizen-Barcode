"""
Generador de escenas sintéticas para el Modo Simulación / Test.

Permite probar el flujo completo SIN cámara física: se renderiza un código
EAN-13 real (codificador propio, sin dependencias extra), se pega sobre un
"producto" cosmético dibujado y se aplican degradaciones realistas (desenfoque,
bajo contraste, reflejo de celofán, ruido de sensor).

IMPORTANTE: el simulador solo fabrica *imágenes*. Esas imágenes pasan por el
mismo `HybridBarcodeDetector` que procesa la cámara real; no se simula el
resultado de la detección.
"""

from __future__ import annotations

import cv2
import numpy as np

from .ean import ean13_check_digit, is_valid_ean13

# ---------------------------------------------------------------------------
# Codificación EAN-13 (GS1)
# ---------------------------------------------------------------------------
_L_CODES = ["0001101", "0011001", "0010011", "0111101", "0100011",
            "0110001", "0101111", "0111011", "0110111", "0001011"]
_R_CODES = ["".join("1" if b == "0" else "0" for b in c) for c in _L_CODES]
_G_CODES = [c[::-1] for c in _R_CODES]
# Patrón de paridad del bloque izquierdo según el primer dígito.
_PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG",
           "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def ean13_modules(code: str) -> str:
    """Devuelve la secuencia de 95 módulos ('1' = barra) de un EAN-13."""
    if len(code) == 12:
        code += str(ean13_check_digit(code))
    if not is_valid_ean13(code):
        raise ValueError(f"EAN-13 inválido: {code!r}")
    parity = _PARITY[int(code[0])]
    left = "".join(
        (_L_CODES if parity[i] == "L" else _G_CODES)[int(d)] for i, d in enumerate(code[1:7])
    )
    right = "".join(_R_CODES[int(d)] for d in code[7:13])
    return "101" + left + "01010" + right + "101"


def render_ean13(code: str, module_px: int = 3, bar_height: int = 90, quiet: int = 11) -> np.ndarray:
    """Renderiza una etiqueta EAN-13 en escala de grises (blanco = 255)."""
    modules = ean13_modules(code)
    total = len(modules) + 2 * quiet
    row = np.full(total, 255, dtype=np.uint8)
    for i, m in enumerate(modules):
        if m == "1":
            row[quiet + i] = 0
    bars = np.repeat(row, module_px)[None, :].repeat(bar_height, axis=0)
    text_h = 8 * module_px
    label = np.full((bar_height + text_h, bars.shape[1]), 255, dtype=np.uint8)
    label[:bar_height] = bars
    cv2.putText(label, code, (quiet * module_px, bar_height + text_h - module_px),
                cv2.FONT_HERSHEY_SIMPLEX, module_px * 0.32, 0, max(1, module_px // 2), cv2.LINE_AA)
    return label


# ---------------------------------------------------------------------------
# Composición de escenas
# ---------------------------------------------------------------------------
FRAME_W, FRAME_H = 960, 540

# Colores BGR de "envases" cosméticos para dar variedad visual.
_PRODUCT_COLORS = [(180, 120, 230), (90, 170, 240), (200, 200, 120), (140, 90, 200), (120, 200, 220)]


def _background(rng: np.random.Generator) -> np.ndarray:
    """Mesa de packing: gris oscuro con textura y viñeteado."""
    bg = np.full((FRAME_H, FRAME_W, 3), 52, dtype=np.uint8)
    noise = rng.normal(0, 6, (FRAME_H, FRAME_W, 1)).astype(np.int16)
    bg = np.clip(bg.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    # Líneas de la cinta transportadora
    for y in range(0, FRAME_H, 60):
        cv2.line(bg, (0, y), (FRAME_W, y), (60, 60, 60), 1)
    return bg


def _draw_product(frame: np.ndarray, color, rng: np.random.Generator) -> tuple[int, int, int, int]:
    """Dibuja una caja de producto y devuelve su rectángulo."""
    w, h = 460, 330
    x = (FRAME_W - w) // 2 + int(rng.integers(-15, 15))
    y = (FRAME_H - h) // 2 + int(rng.integers(-10, 10))
    cv2.rectangle(frame, (x + 8, y + 10), (x + w + 8, y + h + 10), (25, 25, 25), -1)  # sombra
    cv2.rectangle(frame, (x, y), (x + w, y + h), color, -1)
    cv2.rectangle(frame, (x, y), (x + w, y + h), tuple(int(c * 0.7) for c in color), 3)
    cv2.putText(frame, "BEAUTY CARE", (x + 20, y + 45), cv2.FONT_HERSHEY_DUPLEX, 0.9,
                (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(frame, "serum 30 ml", (x + 22, y + 75), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                (245, 245, 245), 1, cv2.LINE_AA)
    return x, y, w, h


def _paste_gray(frame: np.ndarray, label: np.ndarray, x: int, y: int) -> None:
    h, w = label.shape[:2]
    frame[y:y + h, x:x + w] = cv2.cvtColor(label, cv2.COLOR_GRAY2BGR)


def scene_direct(ean: str, seed: int = 0) -> np.ndarray:
    """Escenario 1: código nítido y bien iluminado -> Etapa 1 (pyzbar directo)."""
    rng = np.random.default_rng(seed)
    frame = _background(rng)
    px, py, pw, ph = _draw_product(frame, _PRODUCT_COLORS[int(ean[-1]) % len(_PRODUCT_COLORS)], rng)
    label = render_ean13(ean, module_px=3, bar_height=110)
    _paste_gray(frame, label, px + (pw - label.shape[1]) // 2, py + ph - label.shape[0] - 25)
    noise = rng.normal(0, 3, frame.shape).astype(np.int16)
    return np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)


# Parámetros de degradación calibrados (ver tests/test_vision_pipeline.py):
# con estos valores pyzbar falla sobre el frame completo y la Etapa 2 recupera
# el código tras el recorte + CLAHE + sharpening.
DEGRADED_MODULE_PX = 3
DEGRADED_BAR_LEVEL = 110.0
DEGRADED_CONTRAST = 12.0
DEGRADED_GLARE = 40.0
DEGRADED_DEFOCUS = 0.9
DEGRADED_SHEEN = 20.0
DEGRADED_NOISE = 3.0


def scene_degraded(ean: str, seed: int = 0) -> np.ndarray:
    """Escenario 2: etiqueta bajo celofán -> la Etapa 1 falla, se activa Etapa 2.

    Degradaciones aplicadas a la etiqueta:
      * contraste muy comprimido (barras gris medio sobre fondo gris),
      * reflejo especular de celofán en diagonal que lava parte del código,
      * desenfoque leve (cámara ligeramente fuera de foco) y ruido de sensor.
    El recorte + upscale + CLAHE + sharpening de la Etapa 2 recupera el
    contraste local y el código vuelve a ser legible.
    """
    rng = np.random.default_rng(seed)
    frame = _background(rng)
    px, py, pw, ph = _draw_product(frame, _PRODUCT_COLORS[int(ean[-1]) % len(_PRODUCT_COLORS)], rng)

    label = render_ean13(ean, module_px=DEGRADED_MODULE_PX, bar_height=40 * DEGRADED_MODULE_PX).astype(np.float32)
    # 1) Contraste comprimido: negro -> BAR_LEVEL, blanco -> BAR_LEVEL + CONTRAST.
    label = DEGRADED_BAR_LEVEL + (label / 255.0) * DEGRADED_CONTRAST
    lh, lw = label.shape
    # 2) Reflejo de celofán: banda brillante diagonal + gradiente de iluminación.
    #    Se mantiene por debajo de la saturación (255): un reflejo saturado
    #    destruye la información y ningún preprocesado podría recuperarla.
    yy, xx = np.mgrid[0:lh, 0:lw].astype(np.float32)
    band = np.exp(-(((xx - 0.55 * lw) + 0.8 * (yy - lh / 2)) ** 2) / (2 * (0.16 * lw) ** 2))
    label = label + DEGRADED_GLARE * band
    # 3) Desenfoque leve (cámara algo fuera de foco).
    label = cv2.GaussianBlur(label, (0, 0), DEGRADED_DEFOCUS)
    label = np.clip(label, 0, 255).astype(np.uint8)
    _paste_gray(frame, label, px + (pw - lw) // 2, py + ph - lh - 20)

    # Reflejo global del film plástico sobre el producto.
    overlay = frame.astype(np.float32)
    fy, fx = np.mgrid[0:FRAME_H, 0:FRAME_W].astype(np.float32)
    sheen = np.exp(-(((fx - FRAME_W * 0.62) + 0.6 * (fy - FRAME_H / 2)) ** 2) / (2 * 60.0 ** 2))
    overlay += DEGRADED_SHEEN * sheen[..., None]
    overlay += rng.normal(0, DEGRADED_NOISE, overlay.shape)
    return np.clip(overlay, 0, 255).astype(np.uint8)


def scene_empty(seed: int = 0) -> np.ndarray:
    """Escenario 4: estación vacía (sin producto)."""
    rng = np.random.default_rng(seed)
    frame = _background(rng)
    cv2.putText(frame, "SIN PRODUCTO", (FRAME_W // 2 - 130, FRAME_H // 2),
                cv2.FONT_HERSHEY_SIMPLEX, 1.0, (90, 90, 90), 2, cv2.LINE_AA)
    return frame


# EAN-13 válido que no pertenece a ninguna orden de ejemplo (escenario 3).
FOREIGN_EAN = "8412345999994"
assert is_valid_ean13(FOREIGN_EAN)


def render_scenario(scenario: str, ean: str | None, seed: int = 0) -> np.ndarray:
    """Punto de entrada único usado por `SimulatedSource`."""
    if scenario == "direct" and ean:
        return scene_direct(ean, seed)
    if scenario == "degraded" and ean:
        return scene_degraded(ean, seed)
    if scenario == "wrong_product":
        return scene_direct(ean or FOREIGN_EAN, seed)
    return scene_empty(seed)
