"""Selective enhancement and evidence-bound visual adjudication."""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from pathlib import Path

import fitz

from core.document_fusion import extract_protected_tokens
from core.document_ir import BlockCandidate, BlockIR, DocumentIR, FallbackEvent
from core.mineru_client import parse_document, safe_exception_detail
from core.model_profiles import get_profile
from core.ocr_adapters import paddle_region, vision_adjudicate


async def adjudicate_document(
    ir: DocumentIR,
    src: Path | None,
    out_dir: Path | None,
    cfg: dict,
    progress=None,
    cancelled=lambda: False,
) -> DocumentIR:
    targets = [block for block in ir.blocks if not block.locked]
    workflow = cfg.get("four_model_workflow") if isinstance(cfg.get("four_model_workflow"), dict) else {}
    if not targets:
        return ir
    if src is not None and out_dir is not None:
        await _add_mineru_high_evidence(ir, src, out_dir, cfg, cancelled)
    pdf = fitz.open(src) if src is not None else None
    try:
        for index, block in enumerate(targets):
            if cancelled():
                raise asyncio.CancelledError
            image = _crop_block(pdf, block) if pdf is not None else b""
            if (
                workflow.get("paddle_enhancement", True)
                and image and _needs_paddle(block)
                and get_profile("paddle_ocr_vl", cfg).get("enabled")
            ):
                await _add_paddle_evidence(ir, block, image, cfg, out_dir)
            await _resolve_block(ir, block, image, cfg)
            await _report(progress, "复杂内容增强与裁决…", index + 1, len(targets))
    finally:
        if pdf is not None:
            pdf.close()
    return ir


def assert_lockable(ir: DocumentIR) -> None:
    failed_pages = sorted({
        block.page
        for block in ir.blocks
        if not block.locked or block.confidence_level == "failed"
    })
    if failed_pages:
        labels = "、".join(str(page + 1) for page in failed_pages)
        raise RuntimeError(f"第 {labels} 页仍有无法锁定的英文内容，停止正式翻译")


async def _add_mineru_high_evidence(
    ir: DocumentIR,
    src: Path,
    out_dir: Path,
    cfg: dict,
    cancelled,
) -> None:
    pages = sorted({
        block.page
        for block in ir.blocks
        if not block.locked and _conflict_kind(ir, block.id) == "structure"
    })
    if not pages or not get_profile("mineru_api", cfg).get("enabled"):
        return
    source_pdf = fitz.open(src)
    try:
        for page_index in pages:
            if cancelled():
                raise asyncio.CancelledError
            subset_dir = Path(out_dir) / "mineru-high" / f"page-{page_index + 1}"
            subset_dir.mkdir(parents=True, exist_ok=True)
            subset_path = subset_dir / "page.pdf"
            page_pdf = fitz.open()
            page_pdf.insert_pdf(source_pdf, from_page=page_index, to_page=page_index)
            page_pdf.save(subset_path)
            page_pdf.close()
            try:
                high = await parse_document(
                    subset_path,
                    subset_dir,
                    ir.source_hash,
                    cfg,
                    effort="high",
                )
            except Exception as error:
                message = (
                    "MinerU high调用失败，保留双主线候选并继续裁决："
                    f"{safe_exception_detail(error)}"
                )
                ir.fallback_events.append(FallbackEvent(
                    "MinerU", "high疑难页解析", "保留双主线并交Paddle/Qwen裁决",
                    message, page=page_index,
                ))
                continue
            targets = [block for block in ir.blocks if block.page == page_index and not block.locked]
            for block, high_block in zip(targets, high.blocks):
                content = _block_content(high_block)
                if content:
                    block.candidates.append(BlockCandidate(
                        "mineru_high",
                        content,
                        list(high_block.bbox),
                        dict(high_block.structured_content),
                    ))
    finally:
        source_pdf.close()


def _needs_paddle(block: BlockIR) -> bool:
    return block.type in {"table", "equation", "figure", "chart", "drawing"}


async def _add_paddle_evidence(
    ir: DocumentIR,
    block: BlockIR,
    image: bytes,
    cfg: dict,
    out_dir: Path | None,
) -> None:
    task = "table" if block.type == "table" else "chart" if block.type == "chart" else "spotting"
    try:
        result = await paddle_region(image, task, cfg)
        data = result.get("data") if isinstance(result, dict) else {}
        data = data if isinstance(data, dict) else {}
        if task == "table":
            rows = data.get("rows") or []
            content = "\n".join(" | ".join(str(cell) for cell in row) for row in rows)
            structured = {"rows": rows}
        else:
            labels = data.get("labels") or []
            content = "\n".join(
                str(item.get("text") or "") for item in labels if isinstance(item, dict)
            ).strip()
            structured = {"labels": labels}
        if content:
            raw_ref = ""
            if out_dir is not None:
                raw_dir = Path(out_dir) / "raw_responses"
                raw_dir.mkdir(parents=True, exist_ok=True)
                raw_path = raw_dir / f"{block.id}-paddle.json"
                raw_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                raw_ref = raw_path.relative_to(Path(out_dir)).as_posix()
            block.candidates.append(BlockCandidate(
                "paddle_ocr_vl", content, list(block.bbox), structured, raw_ref
            ))
    except Exception as error:
        message = f"PaddleOCR-VL调用失败，保留双主线并交Qwen裁决：{str(error)[:300]}"
        block.warnings.append(message)
        ir.fallback_events.append(FallbackEvent(
            "PaddleOCR-VL",
            task,
            "保留双主线并交Qwen裁决",
            message,
            page=block.page,
            block_id=block.id,
        ))


async def _resolve_block(ir: DocumentIR, block: BlockIR, image: bytes, cfg: dict) -> None:
    candidates = [candidate for candidate in block.candidates if candidate.content.strip()]
    if not candidates:
        if block.type in {"figure", "chart", "drawing"}:
            block.final_source = "original_image"
            block.confidence_level = "low"
            block.locked = True
            block.warnings.append("图片区域未检测到可翻译英文，已保留原图")
            _mark_conflict(ir, block.id, "image_preserved")
            return
        block.confidence_level = "failed"
        block.locked = False
        return
    workflow = cfg.get("four_model_workflow") if isinstance(cfg.get("four_model_workflow"), dict) else {}
    qwen_enabled = bool(
        workflow.get("qwen_adjudication", True)
        and image
        and get_profile("vision_review_model", cfg).get("enabled")
        and get_profile("vision_review_model", cfg).get("model")
    )
    if qwen_enabled:
        public_candidates = [
            {
                "id": f"c{index}",
                "service": candidate.service,
                "content": candidate.content,
                "structured_content": candidate.structured_content,
            }
            for index, candidate in enumerate(candidates)
        ]
        constraints = sorted({
            token for candidate in candidates for token in extract_protected_tokens(candidate.content)
        })
        try:
            decision = await vision_adjudicate(image, public_candidates, constraints, cfg)
            selected_id = str(decision.get("candidate") or "")
            if not re.fullmatch(r"c\d+", selected_id):
                raise RuntimeError("Qwen视觉裁决选择了不存在的候选")
            selected_index = int(selected_id[1:])
            if selected_index >= len(candidates):
                raise RuntimeError("Qwen视觉裁决选择了不存在的候选")
            selected = candidates[selected_index]
            corrected = str(decision.get("corrected_text") or selected.content).strip()
            if extract_protected_tokens(corrected) != extract_protected_tokens(selected.content):
                raise RuntimeError("Qwen视觉裁决改变了工程关键字符")
            _apply_candidate(block, selected, corrected, f"qwen_adjudicated:{selected.service}")
            _mark_conflict(ir, block.id, "resolved")
            return
        except Exception as error:
            try:
                selected = _most_supported(candidates)
            except ValueError as tie_error:
                block.confidence_level = "low"
                block.locked = False
                block.warnings.append(f"视觉裁决失败且候选无多数共识，保留人工复核：{tie_error}")
                ir.fallback_events.append(FallbackEvent(
                    "Qwen3.6", "视觉语义裁决", "保留冲突并阻止发布",
                    f"候选无多数共识：{tie_error}", page=block.page, block_id=block.id,
                ))
                return
            _apply_candidate(block, selected, selected.content, selected.service)
            message = f"Qwen3.6视觉裁决调用失败，已采用证据最多的候选：{str(error)[:300]}"
            block.warnings.append(message)
            ir.fallback_events.append(FallbackEvent(
                "Qwen3.6",
                "视觉语义裁决",
                f"采用{selected.service}候选",
                message,
                page=block.page,
                block_id=block.id,
            ))
            _mark_conflict(ir, block.id, "fallback_resolved")
            return
    restricted = bool(workflow.get("restricted_recovery", True))
    if len(candidates) == 1 and not restricted:
        block.confidence_level = "low"
        block.locked = False
        block.warnings.append("仅有一个识别来源，受限恢复已关闭，等待人工复核")
        return
    try:
        selected = _most_supported(candidates)
    except ValueError as tie_error:
        block.confidence_level = "low"
        block.locked = False
        block.warnings.append(f"候选无多数共识，保留人工复核：{tie_error}")
        return
    _apply_candidate(block, selected, selected.content, selected.service)
    if len(candidates) == 1 and restricted:
        message = "受限恢复：仅有一个识别来源，已继续翻译并将本页标记为低置信度，建议人工抽查"
        block.warnings.append(message)
        ir.fallback_events.append(FallbackEvent(
            selected.service, "单一来源恢复", "继续翻译并标记低置信度", message,
            page=block.page, block_id=block.id,
        ))
    _mark_conflict(ir, block.id, "single_source_resolved")


def _apply_candidate(
    block: BlockIR, candidate: BlockCandidate, content: str, final_source: str
) -> None:
    block.source_content = content
    if candidate.structured_content:
        block.structured_content = dict(candidate.structured_content)
    block.final_source = final_source
    block.source = candidate.service
    block.confidence_level = "low"
    block.locked = True


def _most_supported(candidates: list[BlockCandidate]) -> BlockCandidate:
    keys = [_normalized(candidate.content) for candidate in candidates]
    counts = Counter(keys)
    best_count = max(counts.values())
    winners = [candidate for candidate, key in zip(candidates, keys) if counts[key] == best_count]
    if len(winners) != 1:
        raise ValueError("候选来源无法形成多数共识")
    return winners[0]


def _normalized(value: str) -> str:
    return " ".join(str(value or "").casefold().split())


def _conflict_kind(ir: DocumentIR, block_id: str) -> str:
    for conflict in ir.conflicts:
        if conflict.block_id == block_id and conflict.status == "open":
            return conflict.kind
    return ""


def _mark_conflict(ir: DocumentIR, block_id: str, status: str) -> None:
    for conflict in ir.conflicts:
        if conflict.block_id == block_id and conflict.status == "open":
            conflict.status = status


def _block_content(block: BlockIR) -> str:
    if block.source_content.strip():
        return block.source_content.strip()
    if block.type == "table":
        return "\n".join(
            " | ".join(str(cell) for cell in row)
            for row in block.structured_content.get("rows", [])
        )
    return ""


def _crop_block(pdf: fitz.Document, block: BlockIR) -> bytes:
    if block.page < 0 or block.page >= len(pdf):
        return b""
    page = pdf[block.page]
    x0, y0, x1, y1 = block.bbox
    if block.coordinate_space == "normalized":
        rect = fitz.Rect(
            x0 / 1000 * page.rect.width,
            y0 / 1000 * page.rect.height,
            x1 / 1000 * page.rect.width,
            y1 / 1000 * page.rect.height,
        )
    else:
        rect = fitz.Rect(x0, y0, x1, y1)
    rect &= page.rect
    if rect.is_empty:
        return b""
    return page.get_pixmap(matrix=fitz.Matrix(3, 3), clip=rect).tobytes("png")


async def _report(callback, stage: str, done: int, total: int) -> None:
    if callback is None:
        return
    value = callback(stage, done, total)
    if asyncio.iscoroutine(value):
        await value
