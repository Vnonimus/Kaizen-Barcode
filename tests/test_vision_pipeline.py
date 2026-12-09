"""Tests del pipeline híbrido y de la lógica de orden.

Ejecutar desde la raíz del proyecto:  pytest -q
"""

# pyrefly: ignore[missing-import]
import pytest

from app import simulator
from app.ean import ean13_check_digit, is_valid_ean13
from app.orders import Item, Order, OrderSession, ScanGate, Verdict, load_orders
from app.config import BASE_DIR
from app.vision_pipeline import (
    ENGINE_DL_FALLBACK, ENGINE_FAST, ENGINE_IDLE,
    GradientRoiLocator, HybridBarcodeDetector,
)

EANS = ["3348901250146", "3348901486385"]


def make_detector(n=3, k=1):
    return HybridBarcodeDetector(roi_locator=GradientRoiLocator(), fallback_after_n_frames=n, stage2_every_k=k)


# --------------------------------------------------------------------- EAN
def test_ean13_checksum():
    assert ean13_check_digit("334890125014") == 6
    assert ean13_check_digit("334890148638") == 5
    assert is_valid_ean13("3348901250146") and is_valid_ean13("3348901486385")
    assert not is_valid_ean13("3348901250147")  # dígito de control incorrecto
    assert not is_valid_ean13("334890125014")   # le falta un dígito
    assert not is_valid_ean13("33489012501A6")
    with pytest.raises(ValueError):
        ean13_check_digit("3348901250146")  # 13 dígitos: uso incorrecto
    assert len(simulator.ean13_modules("3348901486385")) == 95


# ---------------------------------------------------------------- Etapa 1
@pytest.mark.parametrize("ean", EANS)
def test_stage1_reads_sharp_barcode(ean):
    det = make_detector()
    res = det.process(simulator.scene_direct(ean, seed=1))
    assert res.engine == ENGINE_FAST
    assert [c.data for c in res.codes] == [ean]
    assert res.codes[0].stage == 1
    assert not res.stage2_active


# ---------------------------------------------------------------- Etapa 2
@pytest.mark.parametrize("ean", EANS)
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_cascade_falls_back_to_stage2_on_degraded_label(ean, seed):
    det = make_detector(n=3)
    frame = simulator.scene_degraded(ean, seed=seed)
    # Frames 1..N-1: Etapa 1 falla, todavía no se activa el fallback.
    for _ in range(2):
        res = det.process(frame)
        assert res.engine == ENGINE_IDLE and not res.codes
    # Frame N: se activa Etapa 2 (ROI + crop + CLAHE + sharpen) y recupera el código.
    res = det.process(frame)
    assert res.stage2_active
    assert res.engine == ENGINE_DL_FALLBACK, f"miss: rois={res.roi_boxes}"
    assert [c.data for c in res.codes] == [ean]
    assert res.codes[0].stage == 2
    assert res.roi_boxes


def test_reused_stage2_result_is_not_fresh():
    # Con stage2_every_k=2 la Etapa 2 corre 1 de cada 2 frames; el frame
    # intermedio reutiliza el resultado y no debe contar como lectura nueva.
    det = make_detector(n=1, k=2)
    frame = simulator.scene_degraded(EANS[0], seed=0)
    first = det.process(frame)
    assert first.codes and first.fresh
    reused = det.process(frame)
    assert reused.codes == first.codes and not reused.fresh


def test_stage1_success_resets_fallback():
    det = make_detector(n=2)
    deg = simulator.scene_degraded(EANS[0])
    det.process(deg)
    assert det.process(deg).stage2_active
    res = det.process(simulator.scene_direct(EANS[0]))
    assert res.engine == ENGINE_FAST and res.miss_streak == 0


@pytest.mark.parametrize("seed", range(4))
def test_empty_scene_runs_stage2_but_finds_no_roi(seed):
    det = make_detector(n=1)
    res = det.process(simulator.scene_empty(seed))
    assert res.stage2_active
    assert res.roi_boxes == [] and res.codes == []
    assert res.engine == ENGINE_IDLE  # badge azul: no hay nada que "cueste leer"


def test_degraded_scene_rois_exclude_full_frame():
    det = make_detector(n=1)
    res = det.process(simulator.scene_degraded(EANS[0]))
    h, w = simulator.FRAME_H, simulator.FRAME_W
    assert all(b.w * b.h < 0.5 * w * h for b in res.roi_boxes)


def test_wrong_product_is_decoded_as_foreign_ean():
    det = make_detector()
    res = det.process(simulator.render_scenario("wrong_product", None))
    assert [c.data for c in res.codes] == [simulator.FOREIGN_EAN]


# --------------------------------------------------------------- Órdenes
def test_orders_csv_loads_without_personal_data():
    orders = load_orders(BASE_DIR / "data" / "orders.csv")
    assert "ORD-1001" in orders
    assert not hasattr(orders["ORD-1001"], "client")


def _order():
    return Order("ORD-T", "LPN-T", {
        "8410000100013": Item("F068524009", "3348901250146", "A", 2),
        "8410000100020": Item("C099600455", "3348901486385", "B", 1),
    })


def test_session_match_and_completion():
    s = OrderSession(_order())
    assert s.register_scan("8410000100013", ENGINE_FAST).verdict is Verdict.MATCH
    assert not s.is_complete and not s.close()
    s.register_scan("8410000100013", ENGINE_DL_FALLBACK)
    s.register_scan("8410000100020", ENGINE_FAST)
    assert s.is_complete and s.status == "COMPLETE"
    assert s.close() and s.closed


def test_session_errors_block_close():
    s = OrderSession(_order())
    assert s.register_scan(simulator.FOREIGN_EAN, ENGINE_FAST).verdict is Verdict.WRONG_SKU
    s.register_scan("8410000100020", ENGINE_FAST)
    assert s.register_scan("8410000100020", ENGINE_FAST).verdict is Verdict.OVER_QUANTITY
    assert s.status == "ERROR"
    assert not s.close() and not s.closed


def test_scan_gate_confirms_once_and_rearms():
    gate = ScanGate(confirm_frames=2, rearm_frames=3)
    code = "8410000100013"
    assert gate.update({code}) == []          # 1er frame: sin confirmar
    assert gate.update({code}) == [code]      # 2º frame: confirmado
    for _ in range(10):                        # sigue delante de la cámara
        assert gate.update({code}) == []
    for _ in range(3):                         # se retira
        gate.update(set())
    gate.update({code})
    assert gate.update({code}) == [code]      # nuevo producto -> cuenta otra vez


def test_scan_gate_filters_single_frame_misreads():
    gate = ScanGate(confirm_frames=2, rearm_frames=3)
    assert gate.update({"0031222000073"}) == []
    assert gate.update(set()) == []


# ------------------------------------------------- unidades idénticas a la vez
def _identical_scene(offset):
    """Fondo blanco con el mismo EAN-13 dos veces (offset=None: una sola vez)."""
    import cv2
    import numpy as np
    bc = simulator.render_ean13(EANS[0])
    bc = bc if bc.ndim == 2 else cv2.cvtColor(bc, cv2.COLOR_BGR2GRAY)
    h, w = bc.shape
    img = np.full((2 * h + 200, 2 * w + 200), 255, np.uint8)
    img[50:50 + h, 50:50 + w] = bc
    if offset:
        dx, dy = offset
        img[50 + dy:50 + dy + h, 50 + dx:50 + dx + w] = bc
    return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR), h, w


@pytest.mark.parametrize("layout", ["apiladas", "lado_a_lado", "diagonal"])
def test_identical_barcodes_are_separate_units(layout):
    # ZBar fusiona dos códigos iguales en un solo resultado; el detector
    # debe devolver una lectura por unidad, cada una con su recuadro.
    _, h, w = _identical_scene(None)
    offset = {"apiladas": (0, h + 60), "lado_a_lado": (w + 60, 0), "diagonal": (40, h + 60)}[layout]
    frame, _, _ = _identical_scene(offset)
    res = make_detector().process(frame)
    assert [c.data for c in res.codes] == [EANS[0], EANS[0]]
    a, b = (c.bbox for c in res.codes)
    assert a.w < w * 1.5 and b.w < w * 1.5 and (a.x, a.y) != (b.x, b.y)


def test_single_barcode_is_one_unit():
    frame, _, _ = _identical_scene(None)
    assert [c.data for c in make_detector().process(frame).codes] == [EANS[0]]


def test_split_can_be_disabled():
    _, h, _ = _identical_scene(None)
    frame, _, _ = _identical_scene((0, h + 60))
    det = HybridBarcodeDetector(roi_locator=GradientRoiLocator(), split_identical=False)
    assert [c.data for c in det.process(frame).codes] == [EANS[0]]


def test_scan_gate_counts_identical_units_once_each():
    gate = ScanGate(confirm_frames=2, rearm_frames=3)
    code = EANS[0]
    assert gate.update({code: 2}) == []
    assert gate.update({code: 2}) == [code, code]   # 2 cajas iguales -> 2 unidades
    assert gate.update({code: 1}) == []              # una tapada un instante
    assert gate.update({code: 2}) == []              # vuelve a verse: no recuenta
    gate.update({code: 3})
    assert gate.update({code: 3}) == [code]          # llega una 3ª -> +1
    for _ in range(3):
        gate.update({})                              # se retiran todas
    gate.update({code: 1})
    assert gate.update({code: 1}) == [code]          # producto nuevo -> cuenta otra vez


def test_scan_gate_needs_stable_count_before_adding_units():
    gate = ScanGate(confirm_frames=2, rearm_frames=3)
    code = EANS[0]
    gate.update({code: 1})
    assert gate.update({code: 2}) == [code]          # estable solo 1 unidad
    assert gate.update({code: 2}) == [code]          # ahora 2 estables -> +1
