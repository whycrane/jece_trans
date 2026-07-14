"""Engineering-aware, layout-preserving DOCX translation orchestration."""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from config import settings
from core.engineering_context import DomainProfile, TaskTerm, TaskTermPlan
from core.engineering_excel_translator import (
    DefaultEngineeringServices, _TermMatcher, _normalise_phrase,
    async_render_smoke_check, safe_term_observation,
    select_matching_engineering_terms, match_locked_engineering_terms,
)
from core.engineering_protection import protect_engineering_text, restore_engineering_text, validate_placeholders
from core.ooxml_docx import DocxTextItem, patch_docx, scan_docx


STAGES = ("解析文档", "识别专业场景", "规划术语", "翻译", "一致性复核", "生成文件", "版式检查")
ProgressCb = Callable[[str, int, int], None]
CancelledCb = Callable[[], bool]
PACKAGE_CANCEL_POLL_SECONDS = 0.25
_MAX_BATCH = 50
_MAX_REPORT_IDS = 2_000
_TERM_CONFIDENCE = 0.85


@dataclass(frozen=True)
class LayoutDocxResult:
    output_path: Path
    report_path: Path
    report: dict[str, Any]


def _cancel(callback: CancelledCb) -> None:
    if callback():
        raise asyncio.CancelledError("DOCX 翻译已取消")


async def _package_io(function: Any, *args: Any, business_cancelled: CancelledCb | None = None, **kwargs: Any) -> Any:
    """Run blocking OPC work off-loop and never leave a writer behind."""
    stop = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(function, *args, cancelled=stop.is_set, **kwargs))

    async def monitor() -> None:
        while not task.done():
            if business_cancelled and await asyncio.to_thread(business_cancelled):
                stop.set(); return
            await asyncio.sleep(PACKAGE_CANCEL_POLL_SECONDS)

    monitor_task = asyncio.create_task(monitor()) if business_cancelled else None
    try:
        result = await asyncio.shield(task)
        if stop.is_set(): raise asyncio.CancelledError("DOCX 包处理已取消")
        return result
    except InterruptedError:
        raise asyncio.CancelledError("DOCX 包处理已取消")
    except asyncio.CancelledError:
        # The package functions publish only after validation. Awaiting the
        # worker prevents staging cleanup racing a still-running thread.
        stop.set()
        async def finish_thread() -> Any:
            return await asyncio.shield(task)
        cleanup = asyncio.create_task(finish_thread())
        while not cleanup.done():
            try: await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and hasattr(current, "uncancel"): current.uncancel()
        try: cleanup.result()
        except InterruptedError: pass
        raise
    finally:
        if monitor_task:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)


def _business_id(item: DocxTextItem) -> str:
    return f"{item.part}:p{item.paragraph_index}:s{item.segment_index}:textbox{int(item.in_textbox)}"


def _normalise_response(value: Any) -> tuple[dict[str, str], bool]:
    pairs = list(value.items()) if isinstance(value, Mapping) else list(value) if isinstance(value, (list, tuple)) else []
    result: dict[str, str] = {}
    duplicate = False
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2 or not all(isinstance(x, str) for x in pair):
            return {}, duplicate
        key, text = pair
        duplicate |= key in result
        result[key] = text.strip()
    return result, duplicate


def _samples(source: Path, items: tuple[DocxTextItem, ...]) -> list[dict[str, Any]]:
    representative = items if len(items) <= 16 else items[:8] + items[-8:]
    return [{
        "filename": source.name,
        "section": item.part,
        "title": item.text[:160],
        "representative_phrases": [value[:120] for value in item.context],
    } for item in representative]


async def _request(
    services: Any, batch: list[DocxTextItem], protected: Mapping[str, Any],
    profile: DomainProfile, plan: TaskTermPlan,
    hit_index: Mapping[str, tuple[TaskTerm, ...]], cancelled: CancelledCb,
) -> tuple[dict[str, str], str | None]:
    payload = {_business_id(item): protected[item.id].text for item in batch}
    contexts = {_business_id(item): {
        "sheet": item.part, "cell": f"paragraph-{item.paragraph_index}",
        "row": list(item.context), "column": [],
    } for item in batch}
    conflicts = {value.casefold() for value in plan.conflicts}
    terms = tuple(dict.fromkeys(
        term for item in batch for term in hit_index.get(item.id, ())
        if term.protected or (
            not term.ambiguous and term.confidence >= _TERM_CONFIDENCE
            and term.source.casefold() not in conflicts
        )
    ))
    _cancel(cancelled)
    try:
        response = await services.translate_batch(payload, profile=profile, terms=terms, contexts=contexts)
    except asyncio.CancelledError:
        raise
    except Exception:
        return {}, "模型请求失败"
    values, duplicate = _normalise_response(response)
    if duplicate or set(values) != set(payload) or any(not text for text in values.values()):
        return {}, "模型返回的 ID 或空值校验失败"
    if any(not validate_placeholders(protected[item.id], values[_business_id(item)]) for item in batch):
        return {}, "工程占位符校验失败"
    if any(term.protected and term.target not in values[_business_id(item)]
           for item in batch for term in hit_index.get(item.id, ())):
        return {}, "锁定术语校验失败"
    return values, None


async def _translate(
    items: tuple[DocxTextItem, ...], services: Any, profile: DomainProfile,
    plan: TaskTermPlan, hit_index: Mapping[str, tuple[TaskTerm, ...]],
    progress: ProgressCb, cancelled: CancelledCb,
    batch_size: int, retries: int,
) -> tuple[dict[str, str], list[dict[str, str]], list[str], int]:
    protected = {item.id: protect_engineering_text(item.text) for item in items}
    translated = {item.id: item.text for item in items}
    failures: dict[str, str] = {}
    succeeded: list[str] = []
    progress(STAGES[3], 0, len(items))
    done = 0
    for offset in range(0, len(items), min(_MAX_BATCH, max(1, batch_size))):
        _cancel(cancelled)
        batch = list(items[offset:offset + min(_MAX_BATCH, max(1, batch_size))])
        values, reason = await _request(services, batch, protected, profile, plan, hit_index, cancelled)
        if reason:
            values = {}
            for item in batch:
                item_reason = reason
                for _ in range(max(0, retries - 1)):
                    one, item_reason = await _request(services, [item], protected, profile, plan, hit_index, cancelled)
                    if item_reason is None:
                        values.update(one); break
                if item_reason is not None: failures[_business_id(item)] = item_reason
        for item in batch:
            key = _business_id(item)
            if key not in values: continue
            try:
                translated[item.id] = restore_engineering_text(values[key], protected[item.id].tokens)
                succeeded.append(item.id)
            except ValueError:
                failures[key] = "工程占位符恢复失败"
        done += len(batch); progress(STAGES[3], done, len(items))
    return translated, [{"id": key, "reason": value} for key, value in list(failures.items())[:_MAX_REPORT_IDS]], succeeded, len(failures)


def _safe_label(value: str, sources: set[str]) -> str:
    clean = " ".join(str(value).split())[:40]
    folded = clean.casefold()
    return clean if clean and all(folded not in source and source not in folded for source in sources) else "未公开"


def _domain_report(profile: DomainProfile, items: tuple[DocxTextItem, ...]) -> dict[str, Any]:
    sources = {" ".join(item.text.split()).casefold() for item in items if item.text.strip()}
    return {
        "industry": _safe_label(profile.industry, sources),
        "disciplines": [_safe_label(value, sources) for value in profile.disciplines[:8]],
        "document_type": _safe_label(profile.document_type, sources),
        "confidence": profile.confidence,
        "evidence_count": len(profile.evidence),
    }


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True); handle.write("\n")
        handle.flush(); os.fsync(handle.fileno())


async def translate_layout_docx(
    source: str | os.PathLike[str], output: str | os.PathLike[str], *,
    services: Any | None = None, progress: ProgressCb | None = None,
    cancelled: CancelledCb | None = None, report_path: str | os.PathLike[str] | None = None,
    batch_size: int | None = None, max_retries: int | None = None, soffice: str = "soffice",
) -> LayoutDocxResult:
    source_path, output_path = Path(source), Path(output)
    report_file = Path(report_path) if report_path else output_path.with_name("quality-report.json")
    if source_path.resolve() == output_path.resolve() or report_file.resolve() in {source_path.resolve(), output_path.resolve()}:
        raise ValueError("DOCX 源文件、输出文件和报告路径必须互不相同")
    services = services or DefaultEngineeringServices()
    progress = progress or (lambda _s, _d, _t: None)
    cancelled = cancelled or (lambda: False)
    retries = max(1, max_retries if max_retries is not None else settings.max_retries)
    batch_size = max(1, batch_size if batch_size is not None else settings.excel_batch_size)
    _cancel(cancelled); progress(STAGES[0], 0, 1)
    scan = await _package_io(scan_docx, source_path, business_cancelled=cancelled); items = scan.items; progress(STAGES[0], 1, 1)
    _cancel(cancelled); progress(STAGES[1], 0, 1)
    profile = await services.detect_domain(_samples(source_path, items))
    if not isinstance(profile, DomainProfile): raise ValueError("专业场景识别服务必须返回 DomainProfile")
    progress(STAGES[1], 1, 1)
    _cancel(cancelled); progress(STAGES[2], 0, 1)
    texts = tuple(dict.fromkeys(item.text for item in items))
    locked = match_locked_engineering_terms(
        services.locked_terms(),
        (protect_engineering_text(item.text).text for item in items),
    )
    memory = services.memory_terms(profile, texts)
    if inspect.isawaitable(memory): memory = await memory
    plan = await services.plan_terms(texts, profile, locked, tuple(memory))
    if not isinstance(plan, TaskTermPlan): raise ValueError("术语规划服务必须返回 TaskTermPlan")
    planned = {term.source.casefold(): term for term in plan.terms}
    for source, target in locked.items():
        planned[source.casefold()] = TaskTerm(source.strip(), target.strip(), "locked", 1.0, protected=True)
    plan = TaskTermPlan(tuple(planned.values()), plan.conflicts)
    selected_terms = select_matching_engineering_terms(
        plan, (protect_engineering_text(item.text).text for item in items)
    )
    matcher = _TermMatcher(selected_terms)
    hit_index = {item.id: matcher.find(item.text) for item in items}
    progress(STAGES[2], 1, 1)
    _cancel(cancelled)
    translations, failures, succeeded, failed_count = await _translate(items, services, profile, plan, hit_index, progress, cancelled, batch_size, retries)
    progress(STAGES[4], 0, 1)
    succeeded_set = set(succeeded)
    residual = [_business_id(item) for item in items if item.id in succeeded_set and re.search(r"[A-Za-z]{2,}", protect_engineering_text(translations[item.id]).text)]
    conflicts = {value.casefold() for value in plan.conflicts}
    low_confidence_all: list[str] = []
    term_issues: list[dict[str, str]] = []
    for item in items:
        if item.id not in succeeded_set:
            continue
        business_id = _business_id(item)
        for term in hit_index.get(item.id, ()):
            if term.protected:
                continue
            if term.ambiguous or term.confidence < _TERM_CONFIDENCE or term.source.casefold() in conflicts:
                low_confidence_all.append(business_id)
            elif term.target not in translations[item.id]:
                term_issues.append({"id": business_id, "reason": "术语未采用"})
    low_confidence_all = list(dict.fromkeys(low_confidence_all))
    progress(STAGES[4], 1, 1)
    output_path.parent.mkdir(parents=True, exist_ok=True); report_file.parent.mkdir(parents=True, exist_ok=True)
    staged_output: Path | None = None; staged_report: Path | None = None; report_backup: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{output_path.name}.", suffix=".docx", dir=output_path.parent, delete=False) as h: staged_output = Path(h.name)
        with tempfile.NamedTemporaryFile(prefix=f".{report_file.name}.", suffix=".json", dir=report_file.parent, delete=False) as h: staged_report = Path(h.name)
        _cancel(cancelled); progress(STAGES[5], 0, 1)
        after = await _package_io(
            patch_docx, source_path, staged_output, translations, scan=scan
            , business_cancelled=cancelled
        )
        if scan.snapshot != after: raise ValueError("DOCX 结构校验失败")
        progress(STAGES[5], 1, 1)
        _cancel(cancelled); progress(STAGES[6], 0, 1)
        if scan.snapshot.external_relationship_count:
            render = {"status": "warning", "reason": "external_relationships"}
        else:
            render = await async_render_smoke_check(staged_output, soffice=soffice, cancelled=cancelled)
        _cancel(cancelled); progress(STAGES[6], 1, 1)
        success_paragraphs = {(item.part, item.paragraph_index) for item in items if item.id in succeeded_set}
        failed_paragraphs = {(item.part, item.paragraph_index) for item in items if item.id not in succeeded_set}
        skipped_paragraphs = set(scan.skipped_paragraph_keys)
        all_keys = success_paragraphs | failed_paragraphs | skipped_paragraphs
        partial_keys = {key for key in all_keys if sum(key in group for group in (success_paragraphs, failed_paragraphs, skipped_paragraphs)) > 1}
        translated_only = success_paragraphs - partial_keys
        failed_only = failed_paragraphs - partial_keys
        skipped_only = skipped_paragraphs - partial_keys
        report: dict[str, Any] = {
            "domain": _domain_report(profile, items),
            "total_visible_paragraphs": scan.total_visible_paragraphs,
            "translatable_segments": len(items),
            "translated_paragraphs": len(translated_only), "failed_paragraphs": len(failed_only),
            "translated_segments": len(succeeded_set), "failed_segments": failed_count,
            "skipped_paragraphs": len(skipped_only),
            "paragraph_outcomes": {"translated_only": len(translated_only), "partial": len(partial_keys), "failed_only": len(failed_only), "skipped_only": len(skipped_only)},
            "skipped_reasons": {key: value for key, value in scan.skipped_reasons},
            "failures": failures, "english_residual_paragraphs": residual[:_MAX_REPORT_IDS],
            "english_residual_paragraph_count": len(residual),
            "low_confidence_paragraphs": low_confidence_all[:_MAX_REPORT_IDS],
            "low_confidence_paragraph_count": len(low_confidence_all),
            "term_issues": term_issues[:_MAX_REPORT_IDS],
            "term_issue_count": len(term_issues),
            "textbox_count": scan.snapshot.textbox_count,
            "textboxes_before": scan.snapshot.textbox_count, "textboxes_after": after.textbox_count,
            "image_relationship_count": len(scan.snapshot.image_relationships),
            "section_break_count": scan.snapshot.section_break_count,
            "page_break_count": scan.snapshot.page_break_count,
            "structural_changes": [], "render_check": render,
            "term_plan": {"term_count": len(plan.terms), "conflict_count": len(plan.conflicts)},
        }
        _write_json(staged_report, report)
        _cancel(cancelled)
        report_existed = report_file.exists()
        if report_existed:
            with tempfile.NamedTemporaryFile(prefix=f".{report_file.name}.", suffix=".backup", dir=report_file.parent, delete=False) as handle:
                report_backup = Path(handle.name)
            shutil.copy2(report_file, report_backup)
        os.replace(staged_report, report_file); staged_report = None
        try:
            os.replace(staged_output, output_path); staged_output = None
        except Exception:
            if report_existed and report_backup is not None:
                os.replace(report_backup, report_file); report_backup = None
            else:
                report_file.unlink(missing_ok=True)
            raise
        if report_backup is not None:
            try: report_backup.unlink(missing_ok=True)
            except OSError: pass
            report_backup = None
        # Term memory is deliberately best effort and contains only short term pairs.
        full_values = {_normalise_phrase(value) for item in items for value in (item.text, translations[item.id]) if value.strip()}
        observations = []
        for term in plan.terms:
            matching = [item for item in items if term in hit_index.get(item.id, ())]
            used = any(item.id in succeeded_set and term.target in translations[item.id] for item in matching)
            context_values = {
                _normalise_phrase(value) for item in matching
                for value in item.context if value.strip()
            }
            if safe_term_observation(
                term, full_values=full_values, context_values=context_values,
                conflict_keys=conflicts, used=used, reject_context_containment=True,
            ):
                observations.append({"source": term.source, "target": term.target, "category": term.category, "confidence": term.confidence})
        if observations:
            try: await asyncio.wait_for(services.observe_terms(profile.disciplines[0], observations), timeout=3.0)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and hasattr(current, "uncancel"): current.uncancel()
            except Exception: pass
        return LayoutDocxResult(output_path, report_file, report)
    finally:
        for temporary in (staged_output, staged_report, report_backup):
            if temporary:
                try: temporary.unlink(missing_ok=True)
                except OSError: pass


__all__ = ["LayoutDocxResult", "STAGES", "translate_layout_docx"]
