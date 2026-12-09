"""Etapa 3: identificación por texto (OCR). No requiere rapidocr instalado."""

import time
from dataclasses import replace

import numpy as np

from app.config import settings
from app.stations import Hub

from app.ocr_fallback import OcrLine, OcrResult, OcrWorker, ProductMatcher, normalize
from app.vision_pipeline import ENGINE_DL_SEARCHING, ENGINE_OCR_FALLBACK, DetectionResult

CATALOG = {
    "3337875597388": ["CeraVe Crema Hidratante", "3612624747718"],
    "8410000200010": ["Labial Mate Rojo 01"],
    "8410000200027": ["Labial Mate Rosa 02"],
}


def lines(*texts):
    return [OcrLine(t, (10 * i, 10, 50, 12), 0.9) for i, t in enumerate(texts)]


def test_normalize_removes_accents_and_symbols():
    assert normalize("Tónico  facial-200ml®") == "TONICO FACIAL 200ML"


def test_matches_full_product_name_with_ocr_typo():
    m = ProductMatcher(CATALOG).match(lines("CERAVE", "Crema Hidratamte", "48 h"))
    assert m and m.ean == "3337875597388" and m.keyword == "CeraVe Crema Hidratante"


def test_matches_printed_numeric_code_with_one_wrong_digit():
    # Código vertical junto al EAN (zona amarilla); OCR confunde un 4 por un 9.
    m = ProductMatcher(CATALOG).match(lines("361262 4797718"))
    assert m and m.ean == "3337875597388"


def test_partial_name_is_not_enough():
    assert ProductMatcher(CATALOG).match(lines("CeraVe", "Moisturizing")) is None


def test_look_alike_skus_are_distinguished_by_exact_short_words():
    m = ProductMatcher(CATALOG).match(lines("LABIAL MATE", "ROSA 02"))
    assert m and m.ean == "8410000200027"
    # "Rojo" leído pero con el número de tono de otro SKU: no coincide ninguno.
    assert ProductMatcher(CATALOG).match(lines("LABIAL MATE", "ROJO 02")) is None


def test_ambiguous_match_is_discarded():
    cat = {"1111111111116": ["Serum Facial"], "2222222222222": ["Facial Serum"]}
    assert ProductMatcher(cat).match(lines("SERUM FACIAL")) is None


class FakeEngine:
    def __init__(self, texts):
        self.texts = texts

    def read(self, frame):
        return lines(*self.texts)


def test_worker_returns_each_result_once():
    worker = OcrWorker(FakeEngine(["CeraVe Crema Hidratante"]), ProductMatcher(CATALOG), min_interval_s=0)
    try:
        assert worker.submit(np.zeros((10, 10, 3), np.uint8))
        for _ in range(100):
            res = worker.poll()
            if res:
                break
            time.sleep(0.01)
        assert res is not None and res.match is not None
        assert res.match.ean == "3337875597388"
        assert worker.poll() is None
    finally:
        worker.close()


class StubWorker:
    """Sustituye al hilo OCR: entrega resultados preparados en orden."""

    def __init__(self, results):
        self.results = list(results)

    def submit(self, frame):
        return True

    def poll(self):
        return self.results.pop(0) if self.results else None

    def reset(self):
        pass


def test_station_uses_ocr_only_when_label_is_unreadable(tmp_path):
    station = Hub(replace(settings, ocr_enabled=False, stations="", station_id="PACK-01",
                          audit_log_path=tmp_path / "audit.jsonl", evidence_dir=tmp_path / "ev")).default
    match = ProductMatcher(CATALOG).match(lines("CeraVe Crema Hidratante"))
    # Doble de prueba con la misma interfaz que OcrWorker (submit/poll/reset).
    station.ocr = StubWorker([None, OcrResult(match)])  # pyrefly: ignore[bad-assignment]
    frame = np.zeros((20, 20, 3), np.uint8)

    waiting = DetectionResult(engine=ENGINE_DL_SEARCHING)
    station._apply_ocr(frame, waiting)
    assert not waiting.codes and not waiting.fresh   # OCR en curso: no cuenta

    got = DetectionResult(engine=ENGINE_DL_SEARCHING)
    station._apply_ocr(frame, got)
    assert got.engine == ENGINE_OCR_FALLBACK and got.fresh
    assert [c.data for c in got.codes] == ["3337875597388"] and got.codes[0].stage == 3

    # Si después se lee el EAN directamente, se descarta el resultado OCR.
    direct = DetectionResult(engine="FAST")
    station._apply_ocr(frame, direct)
    assert direct.engine == "FAST" and not station._ocr_codes
