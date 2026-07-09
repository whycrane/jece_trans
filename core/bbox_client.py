from __future__ import annotations

import tempfile
from pathlib import Path

import fitz

_paddle_ocr = None


def detect_text_boxes(image_bytes: bytes, page_rect: dict, cfg: dict | None = None) -> list[dict]:
    """Detect text boxes with PaddleOCR and map image-pixel boxes back to PDF coordinates."""
    cfg = cfg or {}
    if cfg.get("bbox_backend") != "paddleocr":
        return []
    if not image_bytes or not isinstance(page_rect, dict):
        return []

    ocr = _get_paddle_ocr()
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp.write(image_bytes)
        tmp_path = Path(tmp.name)
    try:
        raw = ocr.ocr(str(tmp_path), cls=True)
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass

    img_doc = fitz.open(stream=image_bytes, filetype="png")
    try:
        img_w = int(img_doc[0].rect.width)
        img_h = int(img_doc[0].rect.height)
    finally:
        img_doc.close()
    if img_w <= 0 or img_h <= 0:
        return []

    boxes = []
    for poly, text, score in _iter_paddle_results(raw):
        rect = _poly_to_pdf_rect(poly, page_rect, img_w, img_h)
        if rect:
            boxes.append({**rect, "score": score, "det_text": text})
    return sorted(boxes, key=lambda r: (r["page"], r["y"], r["x"]))


def _get_paddle_ocr():
    global _paddle_ocr
    if _paddle_ocr is None:
        try:
            from paddleocr import PaddleOCR
        except Exception as err:  # noqa: BLE001
            raise RuntimeError("未安装 PaddleOCR。请安装 paddleocr 后再启用文本位置检测，或关闭 BBox 检测。") from err
        try:
            _paddle_ocr = PaddleOCR(use_angle_cls=True, lang="en", show_log=False)
        except TypeError:
            _paddle_ocr = PaddleOCR(use_angle_cls=True, lang="en")
    return _paddle_ocr


def _iter_paddle_results(raw):
    if not raw:
        return
    candidates = raw
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], list) and not _looks_like_result_item(raw[0]):
        candidates = raw[0]
    for item in candidates or []:
        if not item:
            continue
        poly, text, score = None, "", 0.0
        if _looks_like_poly(item):
            poly = item
        elif isinstance(item, (list, tuple)) and item:
            poly = item[0]
            if len(item) > 1 and isinstance(item[1], (list, tuple)):
                text = str(item[1][0]) if item[1] else ""
                try:
                    score = float(item[1][1])
                except (IndexError, TypeError, ValueError):
                    score = 0.0
        if _looks_like_poly(poly):
            yield poly, text, score


def _looks_like_poly(value) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) >= 4
        and all(isinstance(p, (list, tuple)) and len(p) >= 2 for p in value[:4])
    )


def _looks_like_result_item(value) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) >= 2
        and _looks_like_poly(value[0])
        and isinstance(value[1], (list, tuple))
    )


def _poly_to_pdf_rect(poly, page_rect: dict, img_w: int, img_h: int) -> dict | None:
    try:
        xs = [float(p[0]) for p in poly[:4]]
        ys = [float(p[1]) for p in poly[:4]]
        rx, ry = float(page_rect["x"]), float(page_rect["y"])
        rw, rh = float(page_rect["w"]), float(page_rect["h"])
        page = int(page_rect.get("page", 0))
    except (KeyError, TypeError, ValueError):
        return None
    if rw <= 0 or rh <= 0:
        return None
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return {
        "page": page,
        "x": rx + x0 / img_w * rw,
        "y": ry + y0 / img_h * rh,
        "w": max(1.0, (x1 - x0) / img_w * rw),
        "h": max(1.0, (y1 - y0) / img_h * rh),
    }
