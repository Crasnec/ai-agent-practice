"""Optional local OCR for scanned pages and embedded images (no external API).

Engine selection (LAB_OCR): ``auto`` (default) uses RapidOCR when it is installed
(``pip install -r requirements-ocr.txt``), ``rapidocr`` requires it, ``off`` disables OCR.
Without an engine every OCR request returns the explicit status ``UNAVAILABLE`` so a
scanned page is never stored as if it were an empty or fully parsed page.

The Korean recognition model (PP-OCRv5 mobile) also reads Latin letters and digits, so one
model covers Korean, English and mixed lines. It is downloaded once from the RapidOCR model
hub on first use; document text is never sent anywhere.
"""
import logging
import os

OCR_DPI = 300  # Measured: Korean lines at 200 DPI/14pt were misread, 300 DPI read correctly.
_ENGINE = None


def min_confidence():
    value = float(os.getenv("LAB_OCR_MIN_CONFIDENCE", "0.80"))
    if not 0 <= value <= 1:
        raise ValueError("LAB_OCR_MIN_CONFIDENCE must be between 0 and 1.")
    return value


def engine_name():
    """Return 'rapidocr' or 'none' without loading any model."""
    choice = os.getenv("LAB_OCR", "auto").strip().lower()
    if choice not in ("auto", "rapidocr", "off"):
        raise ValueError("LAB_OCR must be auto, rapidocr or off.")
    if choice == "off":
        return "none"
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        if choice == "rapidocr":
            raise ValueError("LAB_OCR=rapidocr but the rapidocr package is not installed.") from None
        return "none"
    return "rapidocr"


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

        logging.getLogger("RapidOCR").setLevel(logging.WARNING)
        _ENGINE = RapidOCR(params={
            "Global.log_level": "warning",
            "Rec.lang_type": LangRec.KOREAN,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.model_type": ModelType.MOBILE,
        })
    return _ENGINE


def ocr_png(png_bytes):
    """OCR one PNG image. Returns a JSON-serialisable dict with an explicit status."""
    name = engine_name()
    if name == "none":
        return {"status": "UNAVAILABLE", "engine": "none", "lines": [], "mean_confidence": None}
    try:
        result = _engine()(png_bytes)
    except Exception as exc:  # A broken model must not look like an empty page.
        return {"status": "ERROR", "engine": name, "error": type(exc).__name__, "lines": [], "mean_confidence": None}
    texts = list(result.txts or ())
    scores = [float(score) for score in (result.scores or ())]
    boxes = result.boxes.tolist() if getattr(result, "boxes", None) is not None else [None] * len(texts)
    threshold = min_confidence()
    lines = []
    for text, score, box in zip(texts, scores, boxes):
        top = min(point[1] for point in box) if box else 0.0
        left = min(point[0] for point in box) if box else 0.0
        lines.append({"text": text.strip(), "confidence": round(score, 4), "low_confidence": score < threshold,
                      "y": round(top, 1), "x": round(left, 1)})
    lines = [line for line in lines if line["text"]]
    lines.sort(key=lambda line: (round(line["y"] / 12), line["x"]))  # reading order: rows, then left→right
    if not lines:
        return {"status": "NO_TEXT", "engine": name, "lines": [], "mean_confidence": None}
    mean = round(sum(line["confidence"] for line in lines) / len(lines), 4)
    status = "LOW_CONFIDENCE" if any(line["low_confidence"] for line in lines) else "OK"
    return {"status": status, "engine": name, "lines": lines, "mean_confidence": mean}
