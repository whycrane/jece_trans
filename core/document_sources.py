"""Concurrent primary evidence collection for the four-model workflow."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.document_ir import DocumentIR, FallbackEvent, PageProfile
from core.mineru_client import parse_document, safe_exception_detail
from core.ocr_adapters import unlimited_pages


@dataclass
class PrimarySources:
    mineru: DocumentIR | None
    unlimited: list[dict]
    failures: list[FallbackEvent]


def plan_unlimited_groups(
    profiles: list[PageProfile],
    *,
    budget: int = 10000,
    max_pages: int = 4,
) -> list[list[int]]:
    """Group consecutive pages by estimated decoder load, isolating dense pages."""
    groups: list[list[int]] = []
    current: list[int] = []
    current_cost = 0
    dense_threshold = max(1, int(budget * 0.8))
    for profile in sorted(profiles, key=lambda item: item.page):
        cost = max(1000, profile.text_chars)
        if profile.kind in {"scan", "drawing"}:
            cost = max(cost, dense_threshold)
        is_dense = profile.text_chars >= dense_threshold
        if is_dense:
            if current:
                groups.append(current)
                current, current_cost = [], 0
            groups.append([profile.page])
            continue
        consecutive = not current or profile.page == current[-1] + 1
        if current and (
            not consecutive or len(current) >= max_pages or current_cost + cost > budget
        ):
            groups.append(current)
            current, current_cost = [], 0
        current.append(profile.page)
        current_cost += cost
    if current:
        groups.append(current)
    return groups


async def collect_primary_sources(
    src: Path,
    out_dir: Path,
    source_hash: str,
    cfg: dict,
    profiles: list[PageProfile],
    *,
    progress=None,
    cancelled=lambda: False,
) -> PrimarySources:
    mineru_task = asyncio.create_task(
        parse_document(
            src,
            Path(out_dir) / "mineru-medium",
            source_hash,
            cfg,
            effort=str((cfg.get("four_model_workflow") or {}).get("mineru_effort") or "medium"),
        )
    )
    unlimited_task = asyncio.create_task(
        _collect_unlimited(
            src,
            Path(out_dir) / "unlimited",
            cfg,
            profiles,
            progress=progress,
            cancelled=cancelled,
        )
    )
    mineru_result, unlimited_result = await asyncio.gather(
        mineru_task, unlimited_task, return_exceptions=True
    )
    if cancelled():
        raise asyncio.CancelledError
    failures: list[FallbackEvent] = []
    mineru = None if isinstance(mineru_result, BaseException) else mineru_result
    unlimited = [] if isinstance(unlimited_result, BaseException) else unlimited_result
    if isinstance(mineru_result, BaseException):
        message = (
            "MinerU调用失败，使用Unlimited-OCR + PyMuPDF几何兜底解析："
            f"{safe_exception_detail(mineru_result)}"
        )
        failures.append(FallbackEvent(
            "MinerU",
            "medium 文档解析",
            "Unlimited-OCR + PyMuPDF几何",
            message,
        ))
        await _report(progress, message, 0, max(1, len(profiles)))
    if isinstance(unlimited_result, BaseException):
        message = f"Unlimited-OCR调用失败，使用MinerU兜底解析：{str(unlimited_result)[:300]}"
        failures.append(FallbackEvent(
            "Unlimited-OCR",
            "全文文字解析",
            "MinerU",
            message,
        ))
        await _report(progress, message, 0, max(1, len(profiles)))
    if mineru is None and not unlimited:
        raise RuntimeError("MinerU 与 Unlimited-OCR 均未返回可用解析结果")
    return PrimarySources(mineru, unlimited, failures)


async def _collect_unlimited(
    src: Path,
    out_dir: Path,
    cfg: dict,
    profiles: list[PageProfile],
    *,
    progress=None,
    cancelled=lambda: False,
) -> list[dict]:
    workflow = cfg.get("four_model_workflow") if isinstance(cfg.get("four_model_workflow"), dict) else {}
    budget = max(1000, int(workflow.get("unlimited_char_budget") or 10000))
    max_pages = max(1, int(workflow.get("unlimited_max_pages") or 4))
    render_dpi = max(72, min(600, int(workflow.get("render_dpi") or 300)))
    groups = plan_unlimited_groups(profiles, budget=budget, max_pages=max_pages)
    if not groups:
        return []
    root = Path(out_dir)
    raw_dir = root / "raw_responses"
    raw_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    pdf = fitz.open(src)
    try:
        for index, pages in enumerate(groups):
            if cancelled():
                raise asyncio.CancelledError
            images = [
                pdf[page].get_pixmap(matrix=fitz.Matrix(render_dpi / 72, render_dpi / 72)).tobytes("png")
                for page in pages
            ]
            response = await unlimited_pages(images, cfg)
            raw_name = f"pages-{pages[0] + 1}-{pages[-1] + 1}.json"
            raw_path = raw_dir / raw_name
            raw_path.write_text(
                json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            results.append({
                "pages": list(pages),
                "text": str(response.get("text") or "").strip(),
                "raw_ref": raw_path.relative_to(root).as_posix(),
                "mode": str(response.get("mode") or ""),
            })
            await _report(
                progress,
                "MinerU与Unlimited-OCR并行解析…",
                index + 1,
                len(groups),
            )
    finally:
        pdf.close()
    return results


async def _report(callback, stage: str, done: int, total: int) -> None:
    if callback is None:
        return
    value = callback(stage, done, total)
    if asyncio.iscoroutine(value):
        await value
