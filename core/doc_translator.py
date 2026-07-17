"""文档翻译：docx / pdf / txt / md。

统一流程：提取段落 -> 按字符预算分块并发翻译（按 index 对齐）-> 重组输出。
- docx：OOXML 可见文字原位替换，只输出保版式中文 Word。
- pdf：保持原排版仍输出 PDF。按块提取文字并记录 bbox；中英对照=保留英文、
       块下方就地叠加蓝色中文；纯中文=擦掉英文文字（保留图线）就地写中文。
       内置 china-s 字体渲染中文，无需外挂字体。
- txt/md：按空行分段，输出同后缀文本。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Awaitable, Callable

import fitz  # PyMuPDF

import config_store
from config import settings
from core.bbox_client import detect_text_boxes
from core.glossary import build_glossary_prompt, load_glossary
from core.llm_client import global_sem, llm
from core.layout_docx_translator import translate_layout_docx
from core.model_profiles import get_profile
from core.pdf_classify import mark_repeated_artifacts
from core.pdf_extract import extract_pdf_structure
from core.pdf_group import group_body_paragraphs

ProgressCb = Callable[[str, int, int], Awaitable[None] | None]  # (阶段文案, done, total)
SUPPORTED = {".docx", ".pdf", ".txt", ".md"}


def _multimodal_visual_enabled(cfg: dict) -> bool:
    """Whether the single active multimodal translation profile can read images."""
    if cfg.get("use_mock"):
        return True
    profile = get_profile("translation_model", cfg)
    return bool(profile.get("enabled") and profile.get("base_url") and profile.get("model"))


# ---------------- 分段翻译（按 index 对齐） ----------------
async def translate_segments(texts: list[str], progress: ProgressCb | None = None) -> list[str]:
    n = len(texts)
    if n == 0:
        return []
    glossary = load_glossary()
    results = [""] * n
    lock = asyncio.Lock()
    done = 0

    # 按字符预算切批，每批是 {全局index字符串: 文本}
    batches: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    cur_chars = 0
    for i, t in enumerate(texts):
        cur[str(i)] = t
        cur_chars += len(t)
        if cur_chars >= settings.doc_chunk_chars:
            batches.append(cur)
            cur, cur_chars = {}, 0
    if cur:
        batches.append(cur)

    async def run(batch: dict[str, str]) -> None:
        nonlocal done
        gp = build_glossary_prompt(list(batch.values()), glossary)
        async with global_sem():
            try:
                got = await llm.translate_batch(batch, gp)
            except Exception:
                got = {}
            for k in batch:
                if not got.get(k):
                    try:
                        got[k] = await llm.translate_text(batch[k], gp)
                    except Exception:
                        got[k] = ""
        async with lock:
            for k in batch:
                # 失败（空译文）时回退为原文，避免文档内容丢失
                results[int(k)] = got.get(k) or batch[k]
            done += len(batch)
            await _report(progress, "翻译", done, n)

    await asyncio.gather(*(run(b) for b in batches))
    return results


async def _report(cb: ProgressCb | None, stage: str, done: int, total: int) -> None:
    if cb is None:
        return
    res = cb(stage, done, total)
    if asyncio.iscoroutine(res):
        await res


# ---------------- 各格式入口 ----------------
async def translate_document(
    src: Path, out_dir: Path, modes=("reader",), progress: ProgressCb | None = None
) -> dict:
    """modes：可多选的产出集合。
    - PDF：reader（重排双语阅读）| layout（固定版面对照）| pure（纯中文）| images（翻译页 PNG）。
    - docx：所有模式归一为 translated（保版式中文 Word）。
    - txt/md：pure（纯中文）| 其它模式为双语对照。
    返回 {variant: path/dir, 'total': n}。"""
    ext = src.suffix.lower()
    if ext not in SUPPORTED:
        raise ValueError(f"不支持的文档格式：{ext}")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    mset = set(modes) or {"reader"}

    await _report(progress, "解析文档…", 0, 0)
    if ext == ".pdf":
        mset &= {"reader", "layout", "pure", "images"}
        return await _emit_pdf(src, out_dir, stem, mset or {"reader"}, progress)
    if ext == ".docx":
        return await _do_docx(src, out_dir, stem, progress)
    # txt / md：pure 出纯中文，reader/layout 出逐段堆叠双语
    want_pure = "pure" in mset
    want_bi = bool(mset - {"pure"}) or not want_pure
    segs = await asyncio.to_thread(_extract_text, src)
    return await _emit_text(segs, out_dir, stem, ext, want_pure, want_bi, progress)


# 同步的文件读写一律经 asyncio.to_thread 调用，避免阻塞事件循环（大文件不卡全服务）
async def _do_docx(src, out_dir, stem, progress) -> dict:
    """Legacy endpoint adapter for the single lossless layout DOCX pipeline."""
    out_dir.mkdir(parents=True, exist_ok=True)
    primary = out_dir / f"{stem}_translated.docx"
    report_path = out_dir / f"{stem}_quality-report.json"
    queue: asyncio.Queue[tuple[str, int, int] | None] = asyncio.Queue()

    def sync_progress(stage: str, done: int, total: int) -> None:
        queue.put_nowait((stage, done, total))

    async def forward_progress() -> None:
        while True:
            item = await queue.get()
            if item is None:
                return
            await _report(progress, *item)

    forwarder = asyncio.create_task(forward_progress())
    try:
        result = await translate_layout_docx(
            src, primary, report_path=report_path, progress=sync_progress,
        )
    finally:
        queue.put_nowait(None)
        await forwarder
    return {"total": int(result.report.get("translatable_segments", 0)), "translated": primary}


async def _emit_pdf(src, out_dir, stem, modes: set, progress) -> dict:
    """按所选 modes（可多选）产出。reader/images 用段落级；layout/pure 共用一次块级翻译。
    - reader：段落级整段翻译 -> 可重排双语阅读资源；
    - images：段落级整段翻译 -> 按页 PNG，蓝色中文覆盖；
    - layout：块级 -> 固定版面图像查看器 + 并排对照 PDF；
    - pure：块级 -> 纯中文就地版 PDF。
    """
    out: dict = {}
    total = 0
    if "reader" in modes:
        items, page_dims = await asyncio.to_thread(_extract_structured_pdf, src)
        await _vlm_read_tables(items, progress)               # 表格区域 VLM 读准网格
        if not items:
            raise ValueError(
                "该 PDF 看起来是扫描/图片型，但未配置 OCR 或视觉模型，或图中无可识别英文。"
            )
        await _translate_items(items, progress)   # 段落整段 + 表格逐格，走文本模型 + 术语库
        if not _has_translatable_item_text(items):
            raise ValueError(_no_ocr_text_message(items))
        out["reader"] = await asyncio.to_thread(_build_reader, src, out_dir, items, page_dims, progress)
        total = len(items)
        if "images" in modes:
            await _report(progress, "生成翻译图片…", 0, 0)
            out["images"] = await asyncio.to_thread(_render_translated_images, src, out_dir, items, page_dims)
    if "images" in modes and "reader" not in modes:
        items, page_dims = await asyncio.to_thread(_extract_structured_pdf, src)
        await _vlm_read_tables(items, progress)
        if not items:
            raise ValueError(
                "该 PDF 看起来是扫描/图片型，但未配置 OCR 或视觉模型，或图中无可识别英文。"
            )
        await _translate_items(items, progress)
        if not _has_translatable_item_text(items):
            raise ValueError(_no_ocr_text_message(items))
        await _report(progress, "生成翻译图片…", 0, 0)
        out["images"] = await asyncio.to_thread(_render_translated_images, src, out_dir, items, page_dims)
        total = total or len(items)
    if modes & {"layout", "pure"}:
        texts, blocks = await asyncio.to_thread(_extract_pdf, src)
        btrans = await translate_segments(texts, progress)   # layout 与 pure 共用这次翻译
        total = total or len(texts)
        if "layout" in modes:
            out["viewer"] = await asyncio.to_thread(
                _build_viewer, src, out_dir, texts, blocks, btrans, progress
            )
            await _report(progress, "生成并排对照 PDF…", 0, 0)
            sbs = out_dir / f"{stem}_bilingual.pdf"
            await asyncio.to_thread(_render_sbs, src, sbs, blocks, btrans)
            out["bilingual"] = sbs
        if "pure" in modes:
            await _report(progress, "生成纯中文 PDF…", 0, 0)
            path = out_dir / f"{stem}_zh.pdf"
            await asyncio.to_thread(_render_pure, src, path, blocks, btrans)
            out["pure"] = path
    out["total"] = total
    return out


def _zh_doc(src, blocks, translations) -> "fitz.Document":
    """返回「就地中文」文档：擦掉英文文字（保留图线/图片），同位置写中文。调用方负责 close。"""
    pdf = fitz.open(src)
    for blk in blocks:
        pdf[blk["page"]].add_redact_annot(fitz.Rect(blk["bbox"]))
    for page in pdf:
        page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE,
            graphics=fitz.PDF_REDACT_LINE_ART_NONE,
        )
    # 同页各块位置，用于算「向下可用空间」，让中文最多长到下一挡路块为止，避免重影
    same_page: dict[int, list] = {}
    for blk in blocks:
        same_page.setdefault(blk["page"], []).append(blk["bbox"])
    for blk, zh in zip(blocks, translations):
        if not zh:
            continue
        page = pdf[blk["page"]]
        bottom = _avail_bottom(blk["bbox"], same_page[blk["page"]], page.rect.y1)
        _fit_textbox(page, fitz.Rect(blk["bbox"]), zh, blk["size"], (0, 0, 0), bottom)
    return pdf


def export_ir_layout_pdf(ir, source: Path, dst: Path) -> tuple[Path, list[str]]:
    """Render translated IR in source positions while marking every shortened block.

    This is the shared fixed-layout implementation for the evidence pipeline.  The
    legacy renderer above deliberately reuses the same redaction and textbox
    primitives so the two paths cannot silently develop different clipping rules.
    """
    pdf = fitz.open(source)
    renderable: list[tuple[object, fitz.Rect, str]] = []
    shortened: list[str] = []
    try:
        for block in ir.blocks:
            if block.page < 0 or block.page >= pdf.page_count:
                continue
            text = _ir_translation_text(block)
            if not text or block.type in {"figure", "chart", "drawing"}:
                continue
            page = pdf[block.page]
            rect = _ir_block_rect(page, block)
            if rect is None:
                continue
            renderable.append((block, rect, text))
            page.add_redact_annot(rect)
        for page in pdf:
            page.apply_redactions(
                images=fitz.PDF_REDACT_IMAGE_NONE,
                graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            )
        for block, rect, text in renderable:
            page = pdf[block.page]
            candidate = _estimate_clip(text, rect.width, rect.height, _MIN_FONT)
            if candidate != text:
                shortened.append(block.id)
                visible = _estimate_clip(text + " ↗", rect.width, rect.height, _MIN_FONT)
                _fit_textbox(page, rect, visible, 10, (0, 0, 0), rect.y1)
            else:
                _fit_textbox(page, rect, text, 10, (0, 0, 0), rect.y1)
        for page_no in sorted({b.page for b, _, _ in renderable if b.id in shortened}):
            page = pdf[page_no]
            marker = "↗ 完整译文见阅读版"
            box = fitz.Rect(4, max(4, page.rect.y1 - 16), page.rect.x1 - 4, page.rect.y1 - 2)
            page.draw_rect(box, color=(0.75, 0.45, 0), fill=(1, 0.97, 0.88), width=0.4, overlay=True)
            page.insert_textbox(
                box, marker, fontname="china-s", fontsize=6.5,
                color=(0.55, 0.25, 0), align=0, overlay=True,
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        pdf.save(dst, garbage=3, deflate=True)
    finally:
        pdf.close()
    return dst, shortened


def _ir_translation_text(block) -> str:
    if block.type == "table":
        rows = block.structured_content.get("translated_rows") or []
        return "\n".join(" | ".join(str(cell) for cell in row) for row in rows)
    if block.type == "list":
        items = block.structured_content.get("translated_items") or []
        return "\n".join(f"• {item}" for item in items)
    value = block.translation
    return str(value).strip() if value is not None else ""


def _ir_block_rect(page, block) -> fitz.Rect | None:
    if not block.bbox or len(block.bbox) < 4:
        return None
    raw = fitz.Rect(block.bbox[:4])
    normalized = fitz.Rect(
        raw.x0 / 1000 * page.rect.width,
        raw.y0 / 1000 * page.rect.height,
        raw.x1 / 1000 * page.rect.width,
        raw.y1 / 1000 * page.rect.height,
    )
    # MinerU stores 0..1000 coordinates.  Native fallbacks store PDF points.
    # Exact source-text geometry resolves ambiguous small MinerU boxes.
    searches = page.search_for(block.source_content[:120]) if block.source_content else []
    if searches:
        target = searches[0]
        raw_score = _rect_iou(raw, target)
        norm_score = _rect_iou(normalized, target)
        rect = normalized if norm_score > raw_score else raw
    elif raw.x1 > page.rect.width + 1 or raw.y1 > page.rect.height + 1:
        rect = normalized
    elif block.source in {"mineru", "unlimited_ocr"}:
        rect = normalized
    else:
        rect = raw
    rect &= page.rect
    return rect if rect.width >= 2 and rect.height >= 2 else None


def _rect_iou(left: fitz.Rect, right: fitz.Rect) -> float:
    intersection = left & right
    if intersection.is_empty:
        return 0.0
    union = left.get_area() + right.get_area() - intersection.get_area()
    return intersection.get_area() / union if union > 0 else 0.0


def _avail_bottom(bbox, siblings, page_bottom: float) -> float:
    """该块中文可向下延伸到的 y：碰到下方「水平重叠」的邻块就止住，从机制上杜绝重叠/重影。"""
    x0, y0, x1, y1 = bbox
    limit = page_bottom - 2
    for sx0, sy0, sx1, sy1 in siblings:
        if sy0 <= y0 + 1:               # 不在下方
            continue
        if sx1 <= x0 or sx0 >= x1:      # 水平不重叠 -> 不构成遮挡
            continue
        limit = min(limit, sy0 - 1)     # 在它上沿之前止住
    return max(limit, y1)               # 至少保留原块高度


def _render_pure(src, path, blocks, translations) -> None:
    doc = _zh_doc(src, blocks, translations)
    with doc:
        doc.save(path, garbage=3, deflate=True)


def _render_sbs(src, path, blocks, translations) -> None:
    """并排对照 PDF：竖版左右、横版上下，一侧原文、一侧同位置中文，零重叠。"""
    orig = fitz.open(src)
    zh = _zh_doc(src, blocks, translations)
    out = fitz.open()
    try:
        for i in range(orig.page_count):
            r = orig[i].rect
            w, h = r.width, r.height
            if h >= w:  # 竖版 -> 左右
                np = out.new_page(width=2 * w, height=h)
                lrect, rrect = fitz.Rect(0, 0, w, h), fitz.Rect(w, 0, 2 * w, h)
                np.draw_line((w, 0), (w, h), color=(.7, .7, .7), width=1)
            else:       # 横版 -> 上下
                np = out.new_page(width=w, height=2 * h)
                lrect, rrect = fitz.Rect(0, 0, w, h), fitz.Rect(0, h, w, 2 * h)
                np.draw_line((0, h), (w, h), color=(.7, .7, .7), width=1)
            np.show_pdf_page(lrect, orig, i)
            np.show_pdf_page(rrect, zh, i)
        out.save(path, garbage=3, deflate=True)
    finally:
        out.close(); zh.close(); orig.close()


def _build_viewer(src, out_dir, texts, blocks, translations, progress=None) -> Path:
    """渲染交互式对照查看资源：原文页图 + 中文页图 + data.json（每块 bbox/原文/译文）。"""
    vdir = out_dir / "viewer"
    vdir.mkdir(parents=True, exist_ok=True)
    orig = fitz.open(src)
    zh = _zh_doc(src, blocks, translations)
    mat = fitz.Matrix(2.0, 2.0)  # 约 144dpi，看屏/缩放够清晰
    try:
        n = orig.page_count
        pages = []
        for i in range(n):
            r = orig[i].rect
            en_name, zh_name = f"p{i}-en.png", f"p{i}-zh.png"
            orig[i].get_pixmap(matrix=mat).save(vdir / en_name)
            zh[i].get_pixmap(matrix=mat).save(vdir / zh_name)
            pages.append({"w": r.width, "h": r.height, "en": en_name, "zh": zh_name})
            if progress:  # 长尾阶段：逐页上报，避免「卡在 100%」的假死感
                progress("生成对照视图", i + 1, n)
        out_blocks = []
        for idx, (blk, en, t) in enumerate(zip(blocks, texts, translations)):
            x0, y0, x1, y1 = blk["bbox"]
            out_blocks.append({
                "i": idx, "page": blk["page"],
                "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                "en": en, "zh": t,
            })
        data = {"filename": Path(src).name, "pages": pages, "blocks": out_blocks}
        (vdir / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    finally:
        zh.close(); orig.close()
    return vdir


async def _translate_items(items: list[dict], progress) -> None:
    """Translate structured PDF items: paragraphs, table cells, and figure OCR text."""
    cfg = config_store.get()
    figures = [it for it in items if it["type"] == "figure" and it.get("png")]
    for idx, it in enumerate(figures):
        if _multimodal_visual_enabled(cfg):
            async with global_sem():
                try:
                    it["text"] = (await llm.ocr_extract(it["png"], cfg)).strip()
                    it.pop("_ocr_error", None)
                except Exception as err:
                    it["text"] = ""
                    it["_ocr_error"] = str(err)
            if cfg.get("bbox_backend") == "paddleocr" and it.get("text"):
                try:
                    it["_bbox_lines"] = await asyncio.to_thread(detect_text_boxes, it["png"], it["rect"], cfg)
                    it.pop("_bbox_error", None)
                except Exception as err:
                    it["_bbox_lines"] = []
                    it["_bbox_error"] = str(err)
        await _report(progress, "识别图片文字…", idx + 1, len(figures))

    units: list[str] = []
    slots: list[tuple] = []
    for it in items:
        if it["type"] == "text":
            slots.append(("text", it))
            units.append(it["text"])
        elif it["type"] == "figure":
            lines = _split_ocr_text(it.get("text", ""))
            if lines:
                it["_ocr_lines"] = lines
                for li, line in enumerate(lines):
                    slots.append(("figure_line", it, li))
                    units.append(line)
        elif it["type"] == "table":
            it["cells"] = [[{"en": c, "zh": ""} for c in row] for row in it["rows"]]
            for ri, row in enumerate(it["rows"]):
                for ci, c in enumerate(row):
                    if c.strip():
                        slots.append(("cell", it, ri, ci))
                        units.append(c)
        else:
            continue

    translations = await translate_segments(units, progress)
    for tr, slot in zip(translations, slots):
        if slot[0] == "text":
            slot[1]["zh"] = tr
        elif slot[0] == "figure":
            slot[1]["zh"] = tr
        elif slot[0] == "figure_line":
            _, it, li = slot
            zh_lines = it.setdefault("_zh_lines", [""] * len(it.get("_ocr_lines", [])))
            if li < len(zh_lines):
                zh_lines[li] = tr
        else:
            _, it, ri, ci = slot
            it["cells"][ri][ci]["zh"] = tr
    for it in figures:
        if it.get("_zh_lines"):
            it["zh"] = "\n".join(x for x in it["_zh_lines"] if x)
        if it.get("_ocr_lines"):
            it["ocr_lines"] = _build_ocr_line_records(it)


def _has_translatable_item_text(items: list[dict]) -> bool:
    """True when structured items contain recognized text that can appear as translation."""
    for it in items:
        typ = it.get("type")
        if typ == "text" and (it.get("text") or it.get("zh")):
            return True
        if typ == "figure" and (it.get("text") or it.get("zh")):
            return True
        if typ == "table":
            for row in it.get("cells", []):
                for cell in row:
                    if isinstance(cell, dict) and (cell.get("en") or cell.get("zh")):
                        return True
            for row in it.get("rows", []):
                if any(c for c in row):
                    return True
    return False


def _split_ocr_text(text: str) -> list[str]:
    lines = []
    seen = set()
    for raw in (text or "").replace("\r", "\n").split("\n"):
        line = " ".join(raw.strip().split())
        key = line.lower()
        if line and key not in seen and not _is_ocr_noise(line):
            lines.append(line)
            seen.add(key)
    if lines:
        return lines
    fallback = " ".join((text or "").split())
    return [fallback] if fallback and not _is_ocr_noise(fallback) else []


def _is_ocr_noise(line: str) -> bool:
    s = (line or "").strip()
    if not s:
        return True
    if len(s) <= 1:
        return True
    if s.isdigit() and len(s) <= 4:
        return True
    letters = sum(ch.isascii() and ch.isalpha() for ch in s)
    if letters == 0 and len(s) <= 6:
        return True
    return False


def _build_ocr_line_records(item: dict) -> list[dict]:
    lines = item.get("_ocr_lines") or []
    zh_lines = item.get("_zh_lines") or []
    bbox_lines = item.get("_bbox_lines") or []
    rect = item.get("rect") if isinstance(item.get("rect"), dict) else {}
    total = len(lines)
    out = []
    for idx, en in enumerate(lines):
        zh = zh_lines[idx] if idx < len(zh_lines) else ""
        bbox = bbox_lines[idx] if idx < len(bbox_lines) and isinstance(bbox_lines[idx], dict) else None
        out.append({
            "n": idx + 1,
            "en": en,
            "zh": zh,
            "source": "unlimited_ocr",
            "confidence": _estimate_ocr_confidence(en),
            "bbox_source": "paddleocr" if bbox else "estimated",
            "bbox_confidence": float(bbox.get("score") or 0.0) if bbox else 0.0,
            "rect": _clean_line_rect(bbox) if bbox else _ocr_line_rect(rect, idx, total),
        })
    return out


def _clean_line_rect(rect: dict) -> dict:
    return {
        "page": int(rect.get("page", 0)),
        "x": float(rect.get("x", 0)),
        "y": float(rect.get("y", 0)),
        "w": float(rect.get("w", 1)),
        "h": float(rect.get("h", 1)),
    }


def _ocr_line_rect(rect: dict, idx: int, total: int) -> dict:
    if not rect:
        return {}
    total = max(1, total)
    row_h = max(8.0, rect.get("h", 0) / total)
    y = rect.get("y", 0) + row_h * idx
    return {
        "page": rect.get("page", 0),
        "x": rect.get("x", 0),
        "y": y,
        "w": rect.get("w", 0),
        "h": min(row_h, rect.get("h", row_h)),
    }


def _estimate_ocr_confidence(text: str) -> float:
    s = (text or "").strip()
    if not s:
        return 0.0
    letters = sum(ch.isascii() and ch.isalpha() for ch in s)
    printable = sum(ch.isprintable() for ch in s)
    score = 0.88
    if letters == 0:
        score -= 0.35
    if len(s) <= 2:
        score -= 0.2
    if printable and printable < len(s):
        score -= 0.2
    return max(0.1, min(0.99, round(score, 2)))


def _first_ocr_error(items: list[dict]) -> str:
    for it in items:
        err = it.get("_ocr_error")
        if err:
            return str(err)
    return ""


def _no_ocr_text_message(items: list[dict]) -> str:
    err = _first_ocr_error(items)
    if err:
        return f"OCR 识别失败：{err}"
    return "该 PDF 只包含图片/图纸，但未能识别出可翻译文字；请在 /admin 配置 OCR 或视觉模型后重试。"


def _build_reader(src, out_dir, items, page_dims, progress=None) -> Path:
    """渲染可重排双语阅读资源：原文页图（左侧参考）+ reader.json（items：段落/表格 + 原文/译文）。
    右侧中文由前端 HTML 重排，故只渲染原文页图，不再把中文塞回版面。"""
    rdir = out_dir / "reader"
    rdir.mkdir(parents=True, exist_ok=True)
    orig = fitz.open(src)
    mat = fitz.Matrix(2.0, 2.0)
    try:
        n = orig.page_count
        pages = []
        for i in range(n):
            name = f"p{i}.png"
            orig[i].get_pixmap(matrix=mat).save(rdir / name)
            pages.append({"w": page_dims[i]["w"], "h": page_dims[i]["h"], "img": name})
            if progress:
                progress("生成阅读视图", i + 1, n)
    finally:
        orig.close()
    out_items = []
    figure_no = 0
    for idx, it in enumerate(items):
        if it["type"] == "table":
            out_items.append({"i": idx, "type": "table", "rect": it["rect"], "rows": it["cells"]})
        elif it["type"] == "figure":
            png = it.get("png")
            if png:
                figure_no += 1
                img_name = f"fig{figure_no}.png"
                (rdir / img_name).write_bytes(png)
                out_items.append({
                    "i": idx,
                    "type": "figure",
                    "rect": it["rect"],
                    "ocr_lines": it.get("ocr_lines", []),
                    "img": img_name,
                    "en": it.get("text", ""),
                    "zh": it.get("zh", ""),
                })
            elif it.get("text") or it.get("zh"):
                out_items.append({
                    "i": idx,
                    "type": "text",
                    "rects": [it["rect"]],
                    "en": it.get("text", ""),
                    "zh": it.get("zh", ""),
                })
        else:
            out_items.append({"i": idx, "type": "text", "rects": it["rects"],
                              "en": it["text"], "zh": it.get("zh", "")})
    if items and not out_items:
        raise ValueError("该 PDF 只包含图片/图纸，但未能识别出可翻译文字；请在 /admin 配置 OCR 或视觉模型后重试。")
    data = {"filename": Path(src).name, "pages": pages, "items": out_items}
    (rdir / "reader.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return rdir


def _rect_from_item_rect(r: dict) -> fitz.Rect | None:
    try:
        return fitz.Rect(r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])
    except (KeyError, TypeError, ValueError):
        return None


def _union_rects(rects: list[dict], page_no: int) -> fitz.Rect | None:
    if not isinstance(rects, list):
        return None
    boxes = []
    for r in rects:
        if not isinstance(r, dict):
            continue
        if r.get("page") != page_no:
            continue
        box = _rect_from_item_rect(r)
        if box is not None:
            boxes.append(box)
    if not boxes:
        return None
    out = fitz.Rect(boxes[0])
    for box in boxes[1:]:
        out |= box
    return out


def _safe_text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _render_translated_images(src, out_dir, items, page_dims) -> Path:
    import zipfile

    idir = out_dir / "translated_images"
    idir.mkdir(parents=True, exist_ok=True)
    pdf = fitz.open(src)
    mat = fitz.Matrix(2.0, 2.0)
    try:
        for pno, page in enumerate(pdf):
            pix = page.get_pixmap(matrix=mat)
            img_pdf = fitz.open()
            try:
                out_page = img_pdf.new_page(width=page.rect.width, height=page.rect.height)
                out_page.insert_image(page.rect, pixmap=pix)
                for it in items or []:
                    if not isinstance(it, dict):
                        continue
                    typ = it.get("type")
                    if typ == "text":
                        text = _safe_text(it.get("zh"))
                        box = _union_rects(it.get("rects", []), pno)
                        if text and box is not None:
                            box.y1 = min(page.rect.height - 2, box.y1 + 40)
                            _fit_textbox(out_page, box, text, 9, (0, 0, 1), box.y1)
                    elif typ == "figure":
                        r = it.get("rect")
                        if not isinstance(r, dict) or r.get("page") != pno:
                            continue
                        base = _rect_from_item_rect(r)
                        if base is None:
                            continue
                        line_items = [ln for ln in it.get("ocr_lines", []) if isinstance(ln, dict) and _safe_text(ln.get("zh"))]
                        if line_items:
                            _draw_figure_callouts(out_page, base, line_items, page.rect)
                            continue
                        text = _safe_text(it.get("zh"))
                        if not text:
                            continue
                        page_bottom = page.rect.y1 - 2
                        below_top = min(page_bottom, base.y1 + 2)
                        below_bottom = min(page_bottom, base.y1 + 70)
                        if below_bottom - below_top >= 12:
                            box = fitz.Rect(base.x0, below_top, base.x1, below_bottom)
                        else:
                            box = fitz.Rect(base.x0 + 2, max(2, page_bottom - 80), base.x1 - 2, page_bottom)
                        box = fitz.Rect(
                            max(page.rect.x0, box.x0),
                            max(page.rect.y0, box.y0),
                            min(page.rect.x1, box.x1),
                            min(page.rect.y1, box.y1),
                        )
                        if box.width > 2 and box.height > 2:
                            _draw_callout_box(out_page, box)
                            _fit_textbox(out_page, box, text, 8, (0, 0, 1), box.y1)
                    elif typ == "table":
                        r = it.get("rect")
                        if not isinstance(r, dict) or r.get("page") != pno:
                            continue
                        base = _rect_from_item_rect(r)
                        if base is None:
                            continue
                        lines = []
                        cells = it.get("cells", [])
                        if not isinstance(cells, list):
                            cells = []
                        for row in cells:
                            if not isinstance(row, list):
                                continue
                            vals = []
                            for c in row:
                                if not isinstance(c, dict):
                                    continue
                                value = _safe_text(c.get("zh")) or _safe_text(c.get("en"))
                                if value:
                                    vals.append(value)
                            if vals:
                                lines.append(" | ".join(vals))
                        text = "\n".join(lines)
                        if text:
                            box = fitz.Rect(base.x0, base.y0, base.x1, min(page.rect.height - 2, base.y1 + 80))
                            _fit_textbox(out_page, box, text, 7, (0, 0, 1), box.y1)
                png_name = f"page-{pno + 1}.png"
                out_page.get_pixmap(matrix=mat).save(idir / png_name)
            finally:
                img_pdf.close()
    finally:
        pdf.close()

    zpath = out_dir / "translated_images.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(idir.glob("*.png")):
            zf.write(p, arcname=p.name)
    return zpath


_MIN_FONT = 5.0   # 可读下限（密集处难免偏小，查看器可悬停/缩放看清）


def _fit_textbox(page, rect, text, start_size: float, color, max_bottom: float | None = None) -> None:
    """把中文写进 rect：优先原字号多行排版，向下最多到 max_bottom（下一挡路块的上沿）。
    有空隙就放大、密集就缩字塞进空隙——既不重影、也不蚂蚁字；`insert_textbox` 装不下会整段不画，
    故循环降字号直到放下；极端密集（空隙 < 一行）才放宽高度兜底，保证不丢字。"""
    size = min(start_size or 10.0, 14.0)
    bottom = rect.y1 if max_bottom is None else max(max_bottom, rect.y1)
    box = fitz.Rect(rect.x0, rect.y0, rect.x1, bottom)   # 高度受「向下可用空间」限定
    floor = min(size, _MIN_FONT)
    while size >= floor:
        rc = page.insert_textbox(box, text, fontname="china-s", fontsize=size, color=color, align=0)
        if rc >= 0:
            return
        size -= 0.5
    # 空隙太小、最小字也塞不下：截断到框内 + 省略号。`insert_textbox` 装不下会整段不画，
    # 故先按容量估算截断、再逐步收紧到真正装下——既不溢出与邻块重叠、也不让该块整段消失。
    # （固有取舍；文字多的文档应改用「对照阅读」，那边整段重排不丢字。）
    clipped = _estimate_clip(text, box.width, box.height, floor)
    for _ in range(40):
        if not clipped:
            return
        if page.insert_textbox(box, clipped, fontname="china-s", fontsize=floor, color=color, align=0) >= 0:
            return
        base = clipped[:-1] if clipped.endswith("…") else clipped   # 去掉省略号
        base = base[: max(0, len(base) - 2)].rstrip()               # 再砍 2 字
        clipped = (base + "…") if base else ""


def _draw_callout_box(page, rect: fitz.Rect) -> None:
    try:
        page.draw_rect(rect, color=(0.15, 0.25, 0.7), fill=(1, 1, 1), width=0.35)
    except Exception:
        pass


def _draw_figure_callouts(page, base: fitz.Rect, lines: list[dict], page_rect: fitz.Rect) -> None:
    labels = _callout_label_boxes(base, len(lines), page_rect)
    for idx, (line, label) in enumerate(zip(lines, labels), start=1):
        anchor = _line_anchor_point(base, idx - 1, len(lines))
        target = fitz.Point(label.x0, (label.y0 + label.y1) / 2)
        page.draw_line(anchor, target, color=(0.15, 0.25, 0.7), width=0.45)
        page.draw_circle(anchor, radius=4.0, color=(0.15, 0.25, 0.7), fill=(1, 1, 1), width=0.5)
        page.insert_text(
            fitz.Point(anchor.x - 2.2, anchor.y + 2.8),
            str(idx),
            fontname="helv",
            fontsize=5.5,
            color=(0.15, 0.25, 0.7),
        )
        _draw_callout_box(page, label)
        label_text = f"{idx}. {_safe_text(line.get('zh'))}"
        en = _safe_text(line.get("en"))
        if en:
            label_text += f"\n{en}"
        text_box = fitz.Rect(label.x0 + 3, label.y0 + 2, label.x1 - 3, label.y1 - 2)
        _fit_textbox(page, text_box, label_text, 7.2, (0, 0, 1), text_box.y1)


def _line_anchor_point(base: fitz.Rect, idx: int, total: int) -> fitz.Point:
    total = max(1, total)
    y = base.y0 + base.height * ((idx + 0.5) / total)
    return fitz.Point(base.x0 + min(16, max(6, base.width * 0.08)), y)


def _callout_label_boxes(base: fitz.Rect, count: int, page_rect: fitz.Rect) -> list[fitz.Rect]:
    count = max(1, count)
    label_w = min(210.0, max(120.0, page_rect.width * 0.34))
    gap = 5.0
    available_h = max(80.0, page_rect.height - 16 - (count - 1) * gap)
    row_h = max(24.0, min(38.0, available_h / count))
    right_space = page_rect.x1 - base.x1 - 10
    left_space = base.x0 - page_rect.x0 - 10
    if right_space >= label_w:
        x0 = base.x1 + 8
    elif left_space >= label_w:
        x0 = base.x0 - label_w - 8
    else:
        x0 = min(max(page_rect.x0 + 8, base.x0), page_rect.x1 - label_w - 8)
    total_h = count * row_h + (count - 1) * gap
    y0 = min(max(page_rect.y0 + 8, base.y0), max(page_rect.y0 + 8, page_rect.y1 - total_h - 8))
    boxes = []
    for i in range(count):
        top = y0 + i * (row_h + gap)
        bottom = min(page_rect.y1 - 4, top + row_h)
        if bottom - top >= 10:
            boxes.append(fitz.Rect(x0, top, x0 + label_w, bottom))
    return boxes


def _estimate_clip(text: str, w: float, h: float, size: float) -> str:
    """按 w×h 容量估算截断 text（CJK 用 china-s 度量），偏保守，再由调用方收紧。"""
    font = fitz.Font("china-s")
    max_lines = max(1, int(h / (size * 1.5)))
    lines, cur, consumed = [], "", 0
    for ch in text:
        consumed += 1
        if ch == "\n":
            lines.append(cur); cur = ""
        elif font.text_length(cur + ch, size) <= w - 2:
            cur += ch
        else:
            lines.append(cur); cur = ch
        if len(lines) >= max_lines:
            break
    if len(lines) < max_lines and cur:
        lines.append(cur); consumed = len(text)
    out = "\n".join(lines[:max_lines])
    return (out[:-1] + "…") if (consumed < len(text) and out) else out


async def _emit_text(segs, out_dir, stem, ext, want_pure, want_bi, progress) -> dict:
    translations = await translate_segments(segs, progress)
    out: dict = {"total": len(segs)}
    if want_pure:
        path = out_dir / f"{stem}_zh{ext}"
        await asyncio.to_thread(path.write_text, "\n\n".join(translations), encoding="utf-8")
        out["pure"] = path
    if want_bi:
        blocks = [f"{en}\n{zh}" for en, zh in zip(segs, translations)]
        path = out_dir / f"{stem}_bilingual{ext}"
        await asyncio.to_thread(path.write_text, "\n\n".join(blocks), encoding="utf-8")
        out["bilingual"] = path
    return out


# ---------------- 提取 ----------------
def _extract_pdf(src: Path) -> tuple[list[str], list[dict]]:
    """返回 (texts, blocks)：扁平文本列表 + 同序的块元数据（page/bbox/size）。"""
    try:
        pdf = fitz.open(src)
    except Exception as e:  # noqa: BLE001
        raise ValueError(
            "无法打开该 PDF：文件可能被加密（单位图纸的整体加密）或已损坏。"
            "请使用解密后的 PDF 重新上传。"
        ) from e
    with pdf:
        if pdf.needs_pass:
            raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
        texts: list[str] = []
        blocks: list[dict] = []
        for pno, page in enumerate(pdf):
            for block in page.get_text("dict")["blocks"]:
                if block.get("type") != 0:  # 跳过图片块
                    continue
                spans = [s for line in block["lines"] for s in line["spans"]]
                text = " ".join(" ".join(s["text"].split()) for s in spans).strip()
                if not text:
                    continue
                texts.append(text)
                blocks.append({
                    "page": pno,
                    "bbox": tuple(block["bbox"]),
                    "size": spans[0]["size"] if spans else 10.0,
                })
    if not texts:
        raise ValueError(
            "未能从该 PDF 提取到文字：可能是扫描件/图片型 PDF（暂不支持 OCR），"
            "或文件已加密。"
        )
    return texts, blocks


_SENT_END = (".", "!", "?", "。", "！", "？", ":", "；", ";", "…")


def _rect_of(page: int, bbox) -> dict:
    x0, y0, x1, y1 = bbox
    return {"page": page, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def _is_continuation(prev: dict, blk: dict, page_dims: list[dict]) -> bool:
    """blk 是否是 prev 段落的续接（同页续行 或 跨页续句）。prev 已确认不以句末标点结尾。"""
    last = prev["rects"][-1]
    lp, by0, bx0 = last["page"], blk["bbox"][1], blk["bbox"][0]
    if blk["page"] == lp:                                  # 同页：左对齐相近 + 垂直紧邻
        return abs(bx0 - last["x"]) < 24 and -2 <= (by0 - (last["y"] + last["h"])) < 18
    if blk["page"] == lp + 1:                              # 跨页：prev 近页底，blk 近页顶
        ph_prev = page_dims[lp]["h"]
        ph_cur = page_dims[blk["page"]]["h"]
        near_bottom = (last["y"] + last["h"]) > ph_prev * 0.82
        near_top = by0 < ph_cur * 0.22
        return near_bottom and near_top
    return False


def _clean_rows(rows: list) -> list:
    """单元格 strip；去掉全空行与全空列（text 策略常夹空行/列）。"""
    rows = [[(c or "").strip() for c in row] for row in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    ncol = max(len(r) for r in rows)
    keep = [c for c in range(ncol) if any(c < len(r) and r[c] for r in rows)]
    return [[r[c] if c < len(r) else "" for c in keep] for r in rows]


def _find_tables(page, pno: int) -> list[dict]:
    """只认**有框线**表格（lines_strict）——几乎不误判。
    无框线 text 策略会把正文整页误判成表（实测），危害远大于收益，故不用；
    需要无框线表时由后续「整页/区域 VLM」处理，而非靠几何猜。"""
    try:
        tabs = page.find_tables(strategy="lines_strict").tables
    except Exception:  # noqa: BLE001
        tabs = []
    out: list[dict] = []
    for t in tabs:
        rows = _clean_rows(t.extract())
        if not rows:
            continue
        region = fitz.Rect(t.bbox)
        # 裁剪区域图，留给 VLM 读准确网格（find_tables 只负责定位，内容它常切错）
        png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=region).tobytes("png")
        out.append({"type": "table", "rows": rows, "png": png,
                    "rect": _rect_of(pno, list(t.bbox)), "_bbox": region})
    return out


def _item_sort_key(it: dict):
    """Column-aware reading order for structured reader items."""
    if it["type"] == "table":
        r = it["rect"]
    elif it["type"] == "figure":
        r = it["rect"]
    else:
        r = it["rects"][0]
    return (r["page"], int(r["x"] // 240), r["y"], r["x"])


def _extract_structured_pdf(src: Path) -> tuple[list[dict], list[dict]]:
    text_blocks, tables, figures, page_dims = extract_pdf_structure(src)
    body_blocks, _artifacts = mark_repeated_artifacts(text_blocks, page_dims)
    text_items = group_body_paragraphs(body_blocks, page_dims)
    items = sorted(text_items + tables + figures, key=_item_sort_key)
    if not items:
        raise ValueError(
            "未能从该 PDF 提取到文字或图片：可能是扫描件/图片型 PDF（需在 /admin 配置 OCR 或视觉模型），或文件已加密。"
        )
    return items, page_dims


def _extract_pdf_paras(src: Path) -> tuple[list[dict], list[dict], list[dict]]:
    """段落/表格级抽取（给重排阅读器）：返回 (items, page_dims, ocr_targets)。

    items（按阅读顺序）：
    - {"type":"text", "text", "rects":[{page,x,y,w,h}]}：相邻块续接（同页续行/跨页续句）会合并成整段；
    - {"type":"table", "rows":[[cell,...]], "rect":{...}}：`find_tables` 识别的表格，保留网格、不拍平。
    ocr_targets：页面里够大的图像区域（含整页扫描），渲成 PNG 交 OCR 后端读字。"""
    try:
        pdf = fitz.open(src)
    except Exception as e:  # noqa: BLE001
        raise ValueError(
            "无法打开该 PDF：文件可能被加密或已损坏，请使用解密后的 PDF 重新上传。"
        ) from e
    with pdf:
        if pdf.needs_pass:
            raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
        page_dims: list[dict] = [{"w": p.rect.width, "h": p.rect.height} for p in pdf]
        raw: list[dict] = []          # 非表格文本块，全文阅读顺序
        tables: list[dict] = []
        ocr_targets: list[dict] = []
        for pno, page in enumerate(pdf):
            page_tables = _find_tables(page, pno)
            tab_rects = [t.pop("_bbox") for t in page_tables]
            tables.extend(page_tables)

            page_chars, page_has_img = 0, False
            for block in page.get_text("dict")["blocks"]:
                if block.get("type") != 0:                       # 图像块
                    page_has_img = True
                    ib = fitz.Rect(block["bbox"])
                    if ib.width >= 80 and ib.height >= 80:        # 够大才 OCR，跳过图标/logo
                        png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=ib).tobytes("png")
                        ocr_targets.append({"page": pno, "rect": _rect_of(pno, list(block["bbox"])), "png": png})
                    continue
                bb = fitz.Rect(block["bbox"])
                center = fitz.Point((bb.x0 + bb.x1) / 2, (bb.y0 + bb.y1) / 2)
                if any(r.contains(center) for r in tab_rects):    # 表格内的块交给表格处理
                    continue
                spans = [s for line in block["lines"] for s in line["spans"]]
                text = " ".join(" ".join(s["text"].split()) for s in spans).strip()
                if text:
                    raw.append({"page": pno, "bbox": list(block["bbox"]), "text": text})
                    page_chars += len(text)
            # 整页扫描兜底（图块没单独捕获到时）
            if page_chars < 20 and page_has_img and not any(o["page"] == pno for o in ocr_targets):
                png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0)).tobytes("png")
                ocr_targets.append({"page": pno, "rect": _rect_of(pno, list(page.rect)), "png": png})

    paras: list[dict] = []
    for b in raw:
        if paras:
            prev = paras[-1]
            if (not prev["text"].rstrip().endswith(_SENT_END)) and _is_continuation(prev, b, page_dims):
                prev["text"] += " " + b["text"]
                prev["rects"].append(_rect_of(b["page"], b["bbox"]))
                continue
        paras.append({"type": "text", "text": b["text"], "rects": [_rect_of(b["page"], b["bbox"])]})

    items = sorted(paras + tables, key=_item_sort_key)
    if not items and not ocr_targets:
        raise ValueError(
            "未能从该 PDF 提取到文字：可能是扫描件/图片型 PDF（需在 /admin 配置 OCR 或视觉模型），或文件已加密。"
        )
    return items, page_dims, ocr_targets


async def _ocr_into_items(items: list[dict], ocr_targets: list[dict], progress) -> None:
    """对图像区域用 OCR 后端读出英文，作为文本 item 并入，再按阅读顺序重排。
    未配置多模态翻译模型时跳过，不报错。"""
    if not ocr_targets:
        return
    cfg = config_store.get()
    if not _multimodal_visual_enabled(cfg):
        return
    n = len(ocr_targets)
    for k, t in enumerate(ocr_targets):
        async with global_sem():
            try:
                text = (await llm.ocr_extract(t["png"], cfg)).strip()
            except Exception as err:
                text = ""
                if not any(it.get("_ocr_error") for it in items):
                    items.append({"type": "text", "text": "", "rects": [t["rect"]], "_ocr_error": str(err)})
        for line in _split_ocr_text(text):
            items.append({"type": "text", "text": line, "rects": [t["rect"]]})
        await _report(progress, "识别图片文字…", k + 1, n)
    items.sort(key=_item_sort_key)


async def _vlm_read_tables(items: list[dict], progress) -> None:
    """表格区域交视觉模型读成准确网格（替换 find_tables 的兜底网格）。
    未配多模态翻译模型（vision_table 返回 []）则保留兜底网格，不报错。读完删除裁剪图。"""
    tbls = [it for it in items if it["type"] == "table"]
    if not tbls:
        return
    cfg = config_store.get()
    use_vlm = _multimodal_visual_enabled(cfg)
    n = len(tbls)
    for k, it in enumerate(tbls):
        png = it.pop("png", None)
        if use_vlm and png:
            async with global_sem():
                try:
                    grid = await llm.vision_table(png, cfg)
                except Exception:
                    grid = []
            if grid:
                it["rows"] = grid
        await _report(progress, "识别表格…", k + 1, n)


def _extract_text(src: Path) -> list[str]:
    raw = src.read_text(encoding="utf-8", errors="ignore")
    segs = [s.strip() for s in raw.split("\n\n")]
    return [s for s in segs if s]
