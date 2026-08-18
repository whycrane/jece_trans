"""RQ/inline worker entrypoints for durable document processing."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import shutil
import os
import time
from dataclasses import asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from sqlalchemy import update

import config_store
from config import ACCEPTANCE_DIR, CONTENT_DIR, DATA_DIR, OUTPUT_DIR, PARSE_DIR
from core.engineering_excel_translator import (
    DefaultEngineeringExcelServices, translate_engineering_excel,
)
from core.glossary import load_glossary
from core.document_export import (
    export_bilingual_web, export_editable_docx, export_fixed_layout_pdf,
    export_reader_pdf, FixedLayoutResult,
)
from core.document_images import export_image_pairs, export_original_images
from core.document_package import (
    PackageInput, build_package, verify_manifest, verify_zip_against_manifest,
)
from core.document_quality import evaluate_release
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.doc_converter import convert_doc_to_docx
from core.docx_content_list import build_docx_content_list
from core.docx_content_list_writer import write_translated_docx
from core.content_list_translation import translate_content_list
from core.document_comparison import (
    DOCUMENT_CONTENT_LIST_PIPELINE_VERSION,
    build_document_comparison_manifest,
)
from core.local_document_ir import (
    LOCAL_DOCUMENT_PIPELINE_VERSION, LOCAL_DOCUMENT_PROMPT_VERSION,
    build_local_document_ir, is_local_document_suffix,
)
from core.document_pipeline import FOUR_MODEL_PIPELINE_VERSION, build_document_ir
from core.delivery_projection import build_pdf_source_map, project_pdf_delivery
from core.comparison_manifest import build_pdf_comparison_manifest, write_comparison_manifest
from core.pdf_markdown import export_translated_markdown
from core.pdf_trans_runtime import (
    PDF_TRANS_PIPELINE_VERSION, PDF_TRANS_PROMPT_VERSION,
    PDF_TRANS_UPSTREAM_COMMIT, build_translator, run_pdf_translation,
    translation_runtime_from_config,
)
from pdf_trans.translation_client import DEFAULT_TRANSLATION_MAX_RETRIES
from core.production_acceptance import run_acceptance
from core.versioned_translation import (
    docx_model_fingerprint, glossary_fingerprint, model_fingerprint, PROMPT_VERSION,
    TranslationIncomplete, translate_ir,
)
from database import SessionLocal
from models import Asset, AuditEvent, TaskRecord, TranslationVersion, utcnow
from task_queue import is_cancelled, update_task
from core.model_profiles import role_limit


class _DocumentConfigChanged(RuntimeError):
    pass


class _CompletionOutcome(Enum):
    COMMITTED_VALID = "committed_valid"
    CONFIRMED_UNCOMMITTED = "confirmed_uncommitted"
    COMMITTED_INVALID = "committed_invalid"
    VERIFICATION_UNAVAILABLE = "verification_unavailable"


class _DocumentCompletionVerificationUnavailable(RuntimeError):
    pass


class _DocumentCommittedInvalid(RuntimeError):
    pass


def _claim_document_task(task_id: str) -> dict | None:
    """Claim a queued persistent delivery once; duplicate deliveries are no-ops."""
    with SessionLocal.begin() as db:
        task = db.get(TaskRecord, task_id)
        if not task or task.kind != "document_translation" or not task.version_id:
            return None
        version = db.get(TranslationVersion, task.version_id)
        asset = db.get(Asset, version.asset_id) if version else None
        if not version or not asset:
            task.status, task.stage, task.error = "error", "失败", "文档或翻译版本不存在"
            return None
        result = {"document_id": task.document_id, "version_id": version.id}
        if version.status == "done":
            task.status, task.stage, task.done, task.total = "done", "完成", 1, 1
            task.result = {**dict(task.result or {}), **result}
            task.error = ""
            task.cancel_requested = False
            return None
        if task.status != "queued":
            return None
        if task.cancel_requested and task.status == "queued":
            task.status, task.stage, version.status = "cancelled", "已停止", "cancelled"
            return None
        claimed = db.execute(
            update(TaskRecord).where(
                TaskRecord.id == task_id,
                TaskRecord.kind == "document_translation",
                TaskRecord.status == "queued",
                TaskRecord.cancel_requested.is_(False),
            ).values(status="running", stage="准备文档翻译…", updated_at=utcnow())
        ).rowcount
        if claimed != 1:
            return None
        version.status, version.error = "running", ""
        task_seed = dict(task.result or {})
        return {
            **result, "asset_id": asset.id, "source_hash": asset.sha256,
            "source_path": asset.storage_path, "suffix": asset.suffix,
            "expected_model_fingerprint": version.model_fingerprint,
            "expected_glossary_fingerprint": version.glossary_version,
            "expected_pipeline_version": task_seed.get("pipeline_version", version.parser_version),
            "expected_prompt_version": task_seed.get("prompt_version", ""),
        }


def _document_source_path(value: str, suffix: str) -> Path:
    unresolved = Path(value)
    try:
        current = Path(os.path.abspath(CONTENT_DIR))
        while True:
            if current.is_symlink():
                raise ValueError
            if current.parent == current:
                break
            current = current.parent
        root = CONTENT_DIR.resolve(strict=True)
        resolved = unresolved.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        raise ValueError("文档源文件路径无效") from None
    current = root
    for part in resolved.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("文档源文件路径无效")
    if not resolved.is_file() or resolved.suffix.lower() != suffix:
        raise ValueError("文档源文件类型无效")
    return resolved


def _throttled_cancel(task_id: str, interval: float = 0.25):
    checked = 0.0
    value = False

    def cancelled() -> bool:
        nonlocal checked, value
        now = time.monotonic()
        if not value and (checked == 0.0 or now - checked >= interval):
            checked, value = now, is_cancelled(task_id)
        return value
    return cancelled


def _finish_document_success(
    task_id: str, version_id: str, *, version_values: dict, result: dict, stage: str = "完成",
) -> None:
    """Publish the durable version and task state in one database commit."""
    with SessionLocal.begin() as db:
        version = db.get(TranslationVersion, version_id, with_for_update=True)
        task = db.get(TaskRecord, task_id, with_for_update=True)
        if not version or not task or version.status != "running":
            raise RuntimeError("翻译版本状态已变更")
        if task.cancel_requested:
            raise asyncio.CancelledError
        asset = db.get(Asset, version.asset_id)
        manifest_value = str(version_values.get("package_manifest_path") or "")
        output_value = str(version_values.get("output_path") or "")
        if not manifest_value or not output_value:
            raise RuntimeError("翻译版本缺少已验证的结果包 manifest")
        verification = verify_manifest(Path(manifest_value))
        if (
            not verification.ok
            or not verify_zip_against_manifest(Path(output_value), Path(manifest_value)).ok
        ):
            raise RuntimeError("翻译版本的结果包 manifest 校验失败")
        for key, value in version_values.items():
            setattr(version, key, value)
        version.status, version.error = "done", ""
        task.status, task.stage, task.done, task.total = "done", stage, 1, 1
        task.error, task.cancel_requested, task.result = "", False, result


def _published_document_success(task_id: str, version_id: str) -> _CompletionOutcome:
    """Classify an uncertain completion using a new independent session."""
    try:
        with SessionLocal() as db:
            version = db.get(TranslationVersion, version_id)
            task = db.get(TaskRecord, task_id)
            if not version or not task:
                return _CompletionOutcome.CONFIRMED_UNCOMMITTED
            if version.status != "done" and task.status != "done":
                return _CompletionOutcome.CONFIRMED_UNCOMMITTED
            if version.status != "done" or task.status != "done":
                return _CompletionOutcome.COMMITTED_INVALID
            result = task.result if isinstance(task.result, dict) else {}
            if result.get("version_id") != version_id or result.get("document_id") != task.document_id:
                return _CompletionOutcome.COMMITTED_INVALID
            if version.output_path and result.get("output_path") != version.output_path:
                return _CompletionOutcome.COMMITTED_INVALID
            published_paths = [
                Path(value) for value in (
                    version.ir_path, version.translated_ir_path,
                    version.pdf_path, version.output_path, version.package_manifest_path,
                ) if value
            ]
            if not published_paths or not all(path.is_file() for path in published_paths):
                return _CompletionOutcome.COMMITTED_INVALID
            if not verify_manifest(Path(version.package_manifest_path)).ok:
                return _CompletionOutcome.COMMITTED_INVALID
            if not verify_zip_against_manifest(
                Path(version.output_path), Path(version.package_manifest_path)
            ).ok:
                return _CompletionOutcome.COMMITTED_INVALID
            return _CompletionOutcome.COMMITTED_VALID
    except Exception as verify_err:
        logging.getLogger("uvicorn.error").warning(
            "文档翻译完成状态核验失败 task_id=%s type=%s",
            task_id, type(verify_err).__name__,
        )
        return _CompletionOutcome.VERIFICATION_UNAVAILABLE


def _mark_document_completion_invalid(task_id: str, version_id: str) -> None:
    public_error = "翻译结果发布校验失败，请重试"
    with SessionLocal.begin() as db:
        version = db.get(TranslationVersion, version_id)
        task = db.get(TaskRecord, task_id)
        if version:
            for field in ("ir_path", "translated_ir_path", "pdf_path", "output_path", "package_manifest_path"):
                value = getattr(version, field, "")
                if value and not Path(value).is_file():
                    setattr(version, field, "")
            version.status, version.error = "error", public_error
        if task:
            task.status, task.stage, task.error = "error", "失败", public_error
            task.done, task.total, task.cancel_requested = 0, 0, False
            task.result = {"document_id": task.document_id, "version_id": version_id}


def _finish_document_success_resilient(
    task_id: str, version_id: str, *, version_values: dict, result: dict,
    stage: str = "完成",
) -> None:
    """Keep published files when the success commit has an unknown outcome."""
    try:
        _finish_document_success(
            task_id, version_id, version_values=version_values, result=result, stage=stage,
        )
    except Exception as finish_err:
        try:
            outcome = _published_document_success(task_id, version_id)
        except Exception as verify_err:
            logging.getLogger("uvicorn.error").warning(
                "文档翻译完成状态核验失败 task_id=%s type=%s",
                task_id, type(verify_err).__name__,
            )
            outcome = _CompletionOutcome.VERIFICATION_UNAVAILABLE
        if outcome is _CompletionOutcome.CONFIRMED_UNCOMMITTED:
            raise
        if outcome is _CompletionOutcome.COMMITTED_VALID:
            logging.getLogger("uvicorn.error").warning(
                "文档翻译完成提交已由独立会话确认 task_id=%s type=%s",
                task_id, type(finish_err).__name__,
            )
            return
        if outcome is _CompletionOutcome.COMMITTED_INVALID:
            try:
                _mark_document_completion_invalid(task_id, version_id)
            except Exception as invalid_err:
                logging.getLogger("uvicorn.error").warning(
                    "文档翻译无效完成状态修复失败 task_id=%s type=%s",
                    task_id, type(invalid_err).__name__,
                )
                raise _DocumentCompletionVerificationUnavailable(
                    "文档完成状态暂时无法核验，请重试"
                ) from None
            raise _DocumentCommittedInvalid("翻译结果发布校验失败，请重试") from None
        raise _DocumentCompletionVerificationUnavailable(
            "文档完成状态暂时无法核验，请重试"
        ) from None


def _finish_document_terminal(
    task_id: str, version_id: str, *, status: str, stage: str, error: str = "",
) -> None:
    with SessionLocal.begin() as db:
        version = db.get(TranslationVersion, version_id)
        task = db.get(TaskRecord, task_id)
        if version and version.status != "done":
            version.status, version.error = status, error
        if task and task.status != "done":
            task.status, task.stage, task.error = status, stage, error


def _publish_running_fallbacks(task_id: str, fallback_events: list[dict]) -> list[dict]:
    public = [
        {
            key: event[key]
            for key in ("service", "capability", "fallback", "page")
            if key in event and isinstance(event[key], (str, int))
        }
        for event in fallback_events[:100]
        if isinstance(event, dict)
    ]
    if public:
        update_task(
            task_id,
            result={"fallback_events": public},
            merge_result=True,
        )
    return public


def _export_reflow_layout_pdf(ir: DocumentIR, destination: Path, *, base_dir: Path) -> FixedLayoutResult:
    """Use the complete reflowed Chinese PDF where a source has no fixed page geometry."""
    return FixedLayoutResult(export_reader_pdf(ir, destination, base_dir=base_dir), [])


def _safe_pdf_trans_relative(path: Path, root: Path) -> Path:
    """Resolve one upstream file without allowing a symlink or directory escape."""
    candidate = Path(path)
    if candidate.is_symlink() or not candidate.is_file():
        raise ValueError("PDF 翻译产物不是安全的普通文件")
    try:
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
    except (OSError, ValueError):
        raise ValueError("PDF 翻译产物不在当前版本构建目录内") from None
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("PDF 翻译产物包含符号链接")
    return relative


def _publish_pdf_trans_artifacts(work_dir: Path, runtime_result) -> dict[str, Path]:
    """Flatten the verified upstream result root into this private build dir.

    Upstream content lists may be inside a nested archive folder while their
    image references are relative to that folder.  A copy into the build root
    preserves those relative references for existing JCEC exporters.  Every
    source is required to be a regular file under the current private build;
    no symlink or external file can become a published artifact.
    """
    destination = work_dir.resolve(strict=True)
    source_root_raw = Path(runtime_result.source_path).parent
    if source_root_raw.is_symlink() or not source_root_raw.is_dir():
        raise ValueError("PDF 翻译产物目录不可用")
    source_root = source_root_raw.resolve(strict=True)
    try:
        source_root.relative_to(destination)
    except ValueError:
        raise ValueError("PDF 翻译产物不在当前版本构建目录内") from None
    names = {
        "source": Path(runtime_result.source_path),
        "normalized": Path(runtime_result.normalized_path),
        "candidates": Path(runtime_result.candidates_path),
        "translated": Path(runtime_result.translated_path),
        "markdown": Path(runtime_result.markdown_path),
    }
    relatives = {
        name: _safe_pdf_trans_relative(path, source_root)
        for name, path in names.items()
    }
    if names["translated"].name != "translated_content_list.json":
        raise ValueError("PDF 翻译未生成权威译文 content list")
    for item in source_root.rglob("*"):
        if item.is_symlink():
            raise ValueError("PDF 翻译产物包含符号链接")
        if not item.is_file():
            continue
        relative = _safe_pdf_trans_relative(item, source_root)
        target = destination / relative
        if source_root == destination:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            raise ValueError("PDF 翻译产物发布路径冲突")
        shutil.copy2(item, target)
    return {
        name: destination / relative
        for name, relative in relatives.items()
    }


def _load_pdf_translated_items(path: Path) -> list[dict]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("权威译文 content list 无法读取") from exc
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("权威译文 content list 的 JSON 顶层必须是对象数组")
    return value


def _run_document_content_list_translation(
    source_path: Path,
    translated_path: Path,
    cfg: dict,
    *,
    progress,
    cancelled,
):
    """Own the synchronous translation client inside the worker thread."""
    runtime = translation_runtime_from_config(cfg)
    with build_translator(runtime) as translator:
        return translate_content_list(
            source_path,
            translated_path,
            translator=translator,
            progress=progress,
            cancelled=cancelled,
            concurrency=runtime.translation_concurrency,
            max_retries=DEFAULT_TRANSLATION_MAX_RETRIES,
        )


def _document_ir_from_comparison_manifest(
    manifest: dict, *, source_hash: str,
) -> DocumentIR:
    """Project authoritative local content-list results into export-only IR."""
    blocks: list[BlockIR] = []
    for unit in manifest["units"]:
        structured = copy.deepcopy(unit["structured_content"])
        if "source_rows" in structured:
            structured["rows"] = copy.deepcopy(structured["source_rows"])
        status = unit["translation_status"]
        translated = unit["translated_content"] if status == "success" else ""
        if unit["type"] == "table" and status == "success":
            translated = ""
        elif status == "skipped":
            translated = unit["source_content"]
        block_type = "figure" if unit["type"] == "image" else unit["type"]
        blocks.append(BlockIR(
            id=unit["id"],
            type=block_type,
            page=unit["source_pages"][0] - 1,
            order=unit["order"],
            bbox=unit["bbox"],
            source="docx-content-list",
            confidence=1.0,
            source_content=unit["source_content"],
            structured_content=structured,
            asset_ref=unit["asset_ref"],
            warnings=list(unit["warnings"]),
            translation=translated,
            translation_status=(
                "translated" if status == "success"
                else "not_required" if status == "skipped"
                else "source_fallback"
            ),
            confidence_level="high",
            locked=True,
            coordinate_space="native",
        ))
    page_count = manifest["page_count"]
    return DocumentIR(
        parser_name="docx-content-list",
        parser_version=DOCUMENT_CONTENT_LIST_PIPELINE_VERSION,
        source_hash=source_hash,
        page_count=page_count,
        pages=[PageIR(index, 595.0, 842.0) for index in range(page_count)],
        blocks=blocks,
        stage_versions={"content_list": DOCUMENT_CONTENT_LIST_PIPELINE_VERSION},
    )


def _content_list_untranslated_count(comparison: dict, local_stats: dict) -> int:
    """Cross-check private adapter fallback totals against the public projection."""
    units = comparison.get("units")
    if not isinstance(units, list):
        raise ValueError("DOCX 对比清单统计无效")
    unit_failures = sum(
        unit.get("translation_status") not in {"success", "skipped"}
        for unit in units
        if isinstance(unit, dict)
        and (unit.get("source_content") or unit.get("type") == "table")
    )
    projected_fallback_cells = 0
    for unit in units:
        if not isinstance(unit, dict) or unit.get("type") != "table":
            continue
        structured = unit.get("structured_content")
        if not isinstance(structured, dict):
            raise ValueError("DOCX 表格 fallback 统计无效")
        count = structured.get("fallback_cell_count", 0)
        if type(count) is not int or count < 0:
            raise ValueError("DOCX 表格 fallback 统计无效")
        projected_fallback_cells += count
    raw_fallback_cells = local_stats.get("fallback_count", 0)
    if (
        type(raw_fallback_cells) is not int
        or raw_fallback_cells < 0
        or raw_fallback_cells != projected_fallback_cells
    ):
        raise ValueError("DOCX 表格 fallback 统计无效")
    return unit_failures + projected_fallback_cells


async def _settle_document_exports(*operations):
    """Wait for every exporter thread before propagating the first failure."""
    results = await asyncio.gather(*operations, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return tuple(results)


async def run_document_task_async(task_id: str) -> None:
    seed = _claim_document_task(task_id)
    if seed is None:
        return
    version_id = seed["version_id"]
    asset_id = seed["asset_id"]
    document_id = seed["document_id"]
    suffix = seed["suffix"]
    source_hash = seed["source_hash"]
    cancel = _throttled_cancel(task_id)
    out_dir: Path | None = None
    published_dir: Path | None = None

    def progress(stage, done, total):
        update_task(task_id, status="running", stage=stage, done=done, total=total)

    try:
        # Everything after the durable claim stays inside this guarded region.
        cfg = copy.deepcopy(config_store.get())
        glossary_snapshot = copy.deepcopy(load_glossary())
        pdf_document = suffix == ".pdf"
        content_list_document = suffix in {".docx", ".doc"}
        local_document = is_local_document_suffix(suffix) and not content_list_document
        expected_model = (
            docx_model_fingerprint(cfg)
            if content_list_document
            else model_fingerprint(cfg)
        )
        expected_pipeline = (
            PDF_TRANS_PIPELINE_VERSION if pdf_document
            else DOCUMENT_CONTENT_LIST_PIPELINE_VERSION if content_list_document
            else LOCAL_DOCUMENT_PIPELINE_VERSION if local_document
            else FOUR_MODEL_PIPELINE_VERSION
        )
        expected_prompt = (
            PDF_TRANS_PROMPT_VERSION if pdf_document
            else PDF_TRANS_PROMPT_VERSION if content_list_document
            else LOCAL_DOCUMENT_PROMPT_VERSION if local_document
            else PROMPT_VERSION
        )
        if (
            expected_model != seed["expected_model_fingerprint"]
            or glossary_fingerprint(glossary_snapshot) != seed["expected_glossary_fingerprint"]
            or seed["expected_pipeline_version"] != expected_pipeline
            or seed["expected_prompt_version"] != expected_prompt
        ):
            raise _DocumentConfigChanged
        final_dir = (
            PARSE_DIR / asset_id / "versions" / version_id
            if pdf_document
            else OUTPUT_DIR / "documents" / asset_id / version_id
        )
        out_dir = final_dir.parent / f".{version_id}.building-{task_id}"
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        src = _document_source_path(seed["source_path"], suffix)
        package_source = src
        if not local_document and not content_list_document and not pdf_document:
            raise ValueError("不支持的文档类型")
        runtime_result = None
        if pdf_document:
            update_task(task_id, status="running", stage="准备 PDF 翻译…", done=0, total=1)
            # The workflow owns network clients in its worker thread.  The
            # progress/cancellation callbacks only use task IDs and therefore
            # never carry this coroutine's database session into that thread.
            async with role_limit("mineru_api", cfg), role_limit("translation_model", cfg):
                runtime_result = await asyncio.to_thread(
                    run_pdf_translation,
                    src,
                    out_dir,
                    cfg,
                    progress=progress,
                    cancelled=cancel,
                )
            if cancel():
                raise asyncio.CancelledError
            artifacts = _publish_pdf_trans_artifacts(out_dir, runtime_result)
            translated_items = _load_pdf_translated_items(artifacts["translated"])
            source_map = build_pdf_source_map(
                source_pdf=src,
                source_content_list=artifacts["source"],
                normalized_content_list=artifacts["normalized"],
                candidates_path=artifacts["candidates"],
            )
            (out_dir / "source_map.json").write_text(
                json.dumps(source_map, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            translated = project_pdf_delivery(
                source_pdf=src,
                source_hash=source_hash,
                translated_items=translated_items,
                source_map=source_map,
                asset_root=out_dir,
            )
            ir = translated
            for block in translated.blocks:
                block.locked = True
            locked = copy.deepcopy(translated)
            for block in locked.blocks:
                block.translation = ""
                block.translation_status = "pending"
            ir_path = out_dir / "locked_english_ir.json"
            locked.save(ir_path)
            translated_path = out_dir / "translated_ir.json"
            translated.save(translated_path)
            write_comparison_manifest(
                out_dir / "comparison_manifest.json",
                build_pdf_comparison_manifest(
                    translated,
                    upstream_commit=PDF_TRANS_UPSTREAM_COMMIT,
                ),
            )
            translation_stats = asdict(runtime_result.translation_stats)
            untranslated = sum(
                1
                for block in translated.blocks
                if block.source_content and block.translation_status != "success"
            )
            stats = {
                "total": len(translated.blocks),
                "untranslated": untranslated,
                "engine": "pdf_trans",
                "upstream_commit": PDF_TRANS_UPSTREAM_COMMIT,
                "canonical_translation": "translated_content_list.json",
                "comparison_manifest": "comparison_manifest.json",
                "translation_stats": translation_stats,
            }
        elif content_list_document:
            update_task(task_id, status="running", stage="准备本地内容清单…", done=0, total=1)
            source_docx = src
            if suffix == ".doc":
                source_docx = await asyncio.to_thread(
                    convert_doc_to_docx,
                    src,
                    out_dir / "converted",
                    timeout_seconds=120.0,
                    cancelled=cancel,
                )
            built = await asyncio.to_thread(
                build_docx_content_list,
                source_docx,
                out_dir,
                cancelled=cancel,
            )
            translated_content_path = out_dir / "translated_content_list.json"
            async with role_limit("translation_model", cfg):
                local_translation = await asyncio.to_thread(
                    _run_document_content_list_translation,
                    built.content_list_path,
                    translated_content_path,
                    cfg,
                    progress=progress,
                    cancelled=cancel,
                )
            if cancel():
                raise asyncio.CancelledError
            translated_items = _load_pdf_translated_items(translated_content_path)
            word_path = out_dir / "translated.docx"
            await asyncio.to_thread(
                write_translated_docx,
                built.source_path,
                translated_items,
                built.snapshot_path,
                Path("translated.docx"),
                cancelled=cancel,
                destination_root=out_dir,
            )
            comparison = build_document_comparison_manifest(
                translated_items,
                source_kind=suffix.removeprefix("."),
                engine="pdf_trans",
                pipeline_version=DOCUMENT_CONTENT_LIST_PIPELINE_VERSION,
            )
            write_comparison_manifest(out_dir / "comparison_manifest.json", comparison)
            translated = _document_ir_from_comparison_manifest(
                comparison,
                source_hash=source_hash,
            )
            ir = translated
            locked = copy.deepcopy(translated)
            for block in locked.blocks:
                block.translation = ""
                block.translation_status = "pending"
                block.structured_content.pop("translated_rows", None)
            ir_path = out_dir / "locked_english_ir.json"
            locked.save(ir_path)
            translated_path = out_dir / "translated_ir.json"
            translated.save(translated_path)
            local_stats = asdict(local_translation.stats)
            untranslated = _content_list_untranslated_count(comparison, local_stats)
            stats = {
                "total": len(comparison["units"]),
                "untranslated": untranslated,
                "engine": "pdf_trans",
                "canonical_translation": "translated_content_list.json",
                "comparison_manifest": "comparison_manifest.json",
                "translation_stats": local_stats,
                "source_kind": suffix.removeprefix("."),
            }
        elif local_document:
            update_task(task_id, status="running", stage="解析本地文档…", done=0, total=1)
            ir = await asyncio.to_thread(build_local_document_ir, src, source_hash)
            ir_path = out_dir / "locked_english_ir.json"
            ir.save(ir_path)
            progress("解析本地文档…", 1, 1)
        else:
            update_task(task_id, status="running", stage="准备解析…")
            ir = await build_document_ir(src, out_dir, source_hash, cfg, progress, cancel)
            ir_path = out_dir / "locked_english_ir.json"
        if cancel():
            raise asyncio.CancelledError
        if not pdf_document:
            if not content_list_document:
                translated, stats = await translate_ir(
                    ir, progress, cancel, out_dir / "raw_responses",
                    cfg=cfg, glossary=glossary_snapshot, allow_partial_delivery=True,
                )
        if pdf_document:
            page_summary = {
                "total": len(translated.pages),
                "parsed": [
                    page.index + 1 for page in translated.pages
                    if page.parse_status == "parsed"
                ],
                "partial": [
                    page.index + 1 for page in translated.pages
                    if page.parse_status == "partial"
                ],
                "failed": [
                    page.index + 1 for page in translated.pages
                    if page.parse_status == "failed"
                ],
            }
            mineru_total_failure = (
                bool(translated.pages)
                and len(page_summary["failed"]) == page_summary["total"]
            )
            no_effective_translation = mineru_total_failure or (
                int(stats.get("total") or 0) == int(stats.get("untranslated") or 0)
            )
            profile_counts: dict[str, int] = {}
            for profile in translated.page_profiles:
                profile_counts[profile.kind] = profile_counts.get(profile.kind, 0) + 1
            stats.update({
                "page_summary": page_summary,
                "native_text_summary": {
                    "kinds": profile_counts,
                    "pages_with_text": sum(
                        1 for profile in translated.page_profiles if profile.text_chars > 0
                    ),
                    "text_chars": sum(
                        profile.text_chars for profile in translated.page_profiles
                    ),
                },
                "mineru_total_failure": mineru_total_failure,
                "no_effective_translation": no_effective_translation,
            })
        fallback_events = [
            {
                "service": event.service,
                "capability": event.capability,
                "fallback": event.fallback,
                "message": event.message,
                "page": event.page,
                "block_id": event.block_id,
            }
            for event in translated.fallback_events
        ]
        public_fallback_events = _publish_running_fallbacks(task_id, fallback_events)
        stats["fallback_count"] = len(fallback_events)
        stats["fallback_events"] = fallback_events
        stats["parse_warnings"] = list(translated.warnings)[:100]
        if not pdf_document and not content_list_document:
            translated_path = out_dir / "translated_ir.json"
            translated.save(translated_path)
        layout_path = out_dir / "fixed-layout.pdf"
        reader_path = out_dir / "reader.pdf"
        word_path = out_dir / "translated.docx"
        images_dir = out_dir / "images"
        markdown_path = out_dir / "translated.md" if suffix == ".pdf" else None
        web_dir = out_dir / "bilingual-web"
        completed_exports = 0
        export_total = 4 if content_list_document else 6 if suffix == ".pdf" else 5
        export_lock = asyncio.Lock()

        async def run_export(stage_name, function, *args, **kwargs):
            nonlocal completed_exports
            update_task(
                task_id, status="running", stage=stage_name,
                done=completed_exports, total=export_total,
            )
            result = await asyncio.to_thread(function, *args, **kwargs)
            async with export_lock:
                completed_exports += 1
                update_task(
                    task_id, status="running", stage=stage_name,
                    done=completed_exports, total=export_total,
                )
            return result

        layout_export = export_fixed_layout_pdf if suffix == ".pdf" else _export_reflow_layout_pdf
        layout_args = (translated, src, layout_path) if suffix == ".pdf" else (translated, layout_path)
        layout_kwargs = {} if suffix == ".pdf" else {"base_dir": out_dir}
        image_export = export_original_images if suffix == ".pdf" else export_image_pairs
        image_stage = "整理原始图片…" if suffix == ".pdf" else "生成中文图片…"
        if content_list_document:
            layout, reader, images, web = await _settle_document_exports(
                run_export("生成中文原版式PDF…", layout_export, *layout_args, **layout_kwargs),
                run_export("生成中文阅读版PDF…", export_reader_pdf, translated, reader_path, base_dir=out_dir),
                run_export(image_stage, image_export, translated, images_dir, base_dir=out_dir),
                run_export("生成双语网页…", export_bilingual_web, translated, web_dir, base_dir=out_dir),
            )
            word = word_path
        else:
            layout, reader, word, images, web = await _settle_document_exports(
                run_export("生成中文原版式PDF…", layout_export, *layout_args, **layout_kwargs),
                run_export("生成中文阅读版PDF…", export_reader_pdf, translated, reader_path, base_dir=out_dir),
                run_export("生成可编辑Word…", export_editable_docx, translated, word_path, base_dir=out_dir),
                run_export(image_stage, image_export, translated, images_dir, base_dir=out_dir),
                run_export("生成双语网页…", export_bilingual_web, translated, web_dir, base_dir=out_dir),
            )
        if markdown_path is not None:
            await run_export(
                "生成Markdown译文…",
                export_translated_markdown,
                translated,
                markdown_path,
            )
        if cancel():
            raise asyncio.CancelledError
        required_artifacts = {
            "layout_pdf": layout.path,
            "reader_pdf": reader,
            "editable_docx": word,
            "images": images.image_map,
            "bilingual_web": web,
        }
        if markdown_path is not None:
            required_artifacts["translated_markdown"] = markdown_path
        quality = evaluate_release(
            translated,
            required_artifacts=required_artifacts,
            model_versions=_public_model_versions(cfg),
            allow_incomplete_translation=True,
        )
        quality.update({
            "fallback_events": fallback_events,
            "warnings": list(translated.warnings),
            "image_results": {
                "exported": list(images.exported), "failed": list(images.failed),
                "shortened_fixed_layout_blocks": list(layout.shortened_blocks),
            },
        })
        stats.update(quality)
        update_task(task_id, status="running", stage="核验并打包结果…", done=0, total=1)
        package_artifacts = {
            "source": package_source,
            "layout_pdf": layout.path,
            "reader_pdf": reader,
            "editable_docx": word,
            "bilingual_web": web,
            "images": images.image_map,
        }
        if markdown_path is not None:
            package_artifacts["translated_markdown"] = markdown_path
        package = await asyncio.to_thread(
            build_package,
            PackageInput(
                source_name=package_source.name,
                source_root=DATA_DIR,
                artifacts=package_artifacts,
                quality=quality,
                versions={"workflow": expected_pipeline, **_public_model_versions(cfg)},
            ),
            out_dir / "package",
        )
        if is_cancelled(task_id):
            raise asyncio.CancelledError
        if (
            not verify_manifest(package.manifest).ok
            or not verify_zip_against_manifest(package.zip_path, package.manifest).ok
        ):
            raise RuntimeError("结果包核验失败")
        stats["package_verified"] = True
        if is_cancelled(task_id):
            raise asyncio.CancelledError
        update_task(task_id, status="running", stage="核验并打包结果…", done=1, total=1)
        if is_cancelled(task_id):
            raise asyncio.CancelledError
        if final_dir.exists():
            raise RuntimeError("翻译版本发布目录已存在")
        out_dir.rename(final_dir)
        published_dir = final_dir
        if is_cancelled(task_id):
            raise asyncio.CancelledError
        ir_path = final_dir / ir_path.relative_to(out_dir)
        translated_path = final_dir / translated_path.relative_to(out_dir)
        manifest_path = final_dir / package.manifest.relative_to(out_dir)
        zip_path = final_dir / package.zip_path.relative_to(out_dir)
        # The package builder uses stable public names rather than temporary exporter names.
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        layout_record = next(item for item in manifest_data["artifacts"] if item["role"] == "layout_pdf")
        fixed_pdf_path = manifest_path.parent / layout_record["path"]
        notices = []
        if suffix == ".pdf":
            failed_pages = len((stats.get("page_summary") or {}).get("failed") or [])
            if failed_pages:
                notices.append(f"{failed_pages}页未提取到有效内容，已保留原页未翻译")
            elif fallback_events:
                notices.append(f"{len(fallback_events)}次处理未完成，已保留对应原文")
            if stats.get("no_effective_translation"):
                notices.append("未提取到有效可译内容，译文中展示原文")
        elif fallback_events:
            notices.append(f"{len(fallback_events)}次调用失败，已使用兜底解析")
        if stats.get("untranslated"):
            notices.append(f"{int(stats['untranslated'])}个单元未译，已保留原文待复核")
        stage = f"完成（{'；'.join(notices)}）" if notices else "完成"
        _finish_document_success_resilient(
            task_id, version_id, stage=stage,
            version_values={
                "parser_version": f"{ir.parser_name}:{ir.parser_version}",
                "ir_path": str(ir_path), "translated_ir_path": str(translated_path),
                "pdf_path": str(fixed_pdf_path), "output_path": str(zip_path),
                "package_manifest_path": str(manifest_path), "stats": stats,
            },
            result={
                "document_id": document_id, "version_id": version_id,
                "output_path": str(zip_path),
                "package_manifest_path": str(manifest_path),
                "report_path": str(manifest_path.parent / "quality-report.json"),
                "fallback_events": public_fallback_events,
            },
        )
    except _DocumentCompletionVerificationUnavailable:
        logging.getLogger("uvicorn.error").warning(
            "文档翻译完成状态待重试 task_id=%s type=%s",
            task_id, _DocumentCompletionVerificationUnavailable.__name__,
        )
        raise
    except _DocumentCommittedInvalid as err:
        if published_dir is not None and suffix in {".docx", ".doc"}:
            shutil.rmtree(published_dir, ignore_errors=True)
        logging.getLogger("uvicorn.error").warning(
            "文档翻译发布校验失败 task_id=%s type=%s", task_id, type(err).__name__
        )
    except (asyncio.CancelledError, InterruptedError):
        if out_dir is not None:
            shutil.rmtree(out_dir, ignore_errors=True)
        if published_dir is not None:
            shutil.rmtree(published_dir, ignore_errors=True)
        _finish_document_terminal(
            task_id, version_id, status="cancelled", stage="已停止"
        )
    except Exception as err:
        if out_dir is not None:
            shutil.rmtree(out_dir, ignore_errors=True)
        if published_dir is not None and suffix in {".docx", ".doc"}:
            shutil.rmtree(published_dir, ignore_errors=True)
        logging.getLogger("uvicorn.error").warning(
            "文档翻译任务失败 task_id=%s type=%s", task_id, type(err).__name__
        )
        if isinstance(err, _DocumentConfigChanged):
            public_error = "配置已变化，请新建翻译版本"
        else:
            public_error = (
                "PDF 翻译失败，请检查文件或模型配置后重试"
                if suffix == ".pdf" else "文档翻译失败，请检查文件或模型配置后重试"
            )
        _finish_document_terminal(
            task_id, version_id, status="error", stage="失败", error=public_error
        )


def run_document_task(task_id: str) -> None:
    asyncio.run(run_document_task_async(task_id))


def _acceptance_failure_message(err: Exception) -> str:
    if isinstance(err, TranslationIncomplete):
        ids = "、".join(err.failed_ids[:10])
        if len(err.failed_ids) > 10:
            ids += "等"
        detail = f"（{ids}）" if ids else ""
        return f"自动验收翻译不完整：{len(err.failed_ids)}个单元未通过{detail}"
    return "自动验收运行失败，请检查服务状态后重试"


def _acceptance_result_stage(result) -> str:
    case_check = result.checks.get("case_execution") or {}
    has_warnings = (
        result.status == "passed"
        and int(case_check.get("advisory_count") or 0) > 0
    )
    if has_warnings:
        return "自动验收通过（有告警）"
    return "自动验收通过" if result.status == "passed" else "自动验收未通过"


async def run_production_acceptance_async(task_id: str) -> None:
    with SessionLocal.begin() as db:
        task = db.get(TaskRecord, task_id)
        if not task or task.kind != "production_acceptance" or task.status != "queued":
            return
        task.status, task.stage, task.done, task.total = "running", "检查服务能力…", 0, 3
    cfg = copy.deepcopy(config_store.get())
    work_dir = ACCEPTANCE_DIR / "runs" / task_id
    if work_dir.exists():
        shutil.rmtree(work_dir)
    try:
        config_store.record_acceptance({
            "status": "running", "fingerprint": "", "tested_at": "",
            "checks": {}, "metrics": {}, "baseline": {}, "fallbacks": [], "error": "",
        })
        update_task(task_id, status="running", stage="生成机器真值验收语料…", done=1, total=3)
        result = await run_acceptance(cfg, work_dir)
        config_store.record_acceptance(result.to_dict())
        stage = _acceptance_result_stage(result)
        update_task(
            task_id, status="done", stage=stage, done=3, total=3,
            result={
                "acceptance": {
                    "status": result.status, "tested_at": result.finished_at,
                    "checks": result.checks, "metrics": result.metrics,
                    "fallbacks": result.fallbacks, "baseline": result.baseline,
                },
            },
        )
    except Exception as err:
        public_error = _acceptance_failure_message(err)
        logging.getLogger("uvicorn.error").warning(
            "生产自动验收失败 task_id=%s type=%s error=%s",
            task_id, type(err).__name__, public_error,
        )
        now = datetime.now(timezone.utc).isoformat()
        config_store.record_acceptance({
            "status": "failed", "fingerprint": "", "tested_at": now,
            "checks": {}, "metrics": {}, "baseline": {}, "fallbacks": [],
            "error": public_error,
        })
        update_task(
            task_id, status="error", stage="自动验收运行失败", done=0, total=3,
            error=public_error,
        )


def run_production_acceptance(task_id: str) -> None:
    asyncio.run(run_production_acceptance_async(task_id))


def _worker_data_path(value: object, root: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("工程 Excel 任务缺少受控输入路径")
    unresolved = DATA_DIR / value
    current = DATA_DIR
    for part in Path(value).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("工程 Excel 任务输入路径无效")
    path = unresolved.resolve(strict=True)
    path.relative_to(root.resolve())
    if not path.is_file() or unresolved.is_symlink():
        raise ValueError("工程 Excel 任务输入路径无效")
    return path


def _claim_engineering_task(task_id: str) -> dict | None:
    """Atomically claim one queued delivery; duplicate RQ deliveries become no-ops."""
    with SessionLocal.begin() as db:
        task = db.get(TaskRecord, task_id)
        if not task or task.kind != "engineering_excel":
            return None
        if task.cancel_requested and task.status == "queued":
            task.status, task.stage = "cancelled", "已停止"
            return None
        claimed = db.execute(
            update(TaskRecord)
            .where(
                TaskRecord.id == task_id,
                TaskRecord.kind == "engineering_excel",
                TaskRecord.status == "queued",
                TaskRecord.cancel_requested.is_(False),
            )
            .values(status="running", stage="准备工程 Excel 翻译…", updated_at=utcnow())
        ).rowcount
        if claimed != 1:
            return None
        db.flush()
        task = db.get(TaskRecord, task_id)
        return dict(task.result or {})


def _engineering_config_fingerprint(cfg: dict) -> str:
    """Stable engineering-translation identity using only active call inputs."""
    profiles = cfg.get("model_profiles") if isinstance(cfg.get("model_profiles"), dict) else {}
    translation = profiles.get("translation_model")
    translation = translation if isinstance(translation, dict) else {}
    payload = {
        "translation_model": {
            key: value for key, value in translation.items()
            if key != "api_key"
        },
        "translation_api_key_fingerprint": hashlib.sha256(
            str(translation.get("api_key") or "").encode()
        ).hexdigest(),
        "runtime": {
            "use_mock": bool(cfg.get("use_mock")),
            "temperature": cfg.get("temperature"),
            "json_mode": bool(cfg.get("json_mode")),
        },
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def _report_summary(report: dict) -> dict:
    """Whitelisted result fields; source strings, prompts and credentials stay out."""
    integer_fields = (
        "total_text_cells", "translated_cells", "skipped_cells", "failed_cells",
        "skipped_formula_cells", "protected_token_count",
        "preexisting_error_cells", "drawing_parts",
    )
    summary = {
        key: report[key]
        for key in integer_fields
        if type(report.get(key)) is int and report[key] >= 0
    }
    return summary


def _audit_engineering_task(task_id: str, action: str) -> None:
    try:
        with SessionLocal.begin() as db:
            task = db.get(TaskRecord, task_id)
            if task and task.kind == "engineering_excel":
                db.add(AuditEvent(
                    actor_id=None, action=action, target_user_id=task.user_id,
                    metadata_json={"task_id": task.id},
                ))
    except Exception:
        logging.getLogger("uvicorn.error").warning(
            "工程 Excel 审计写入失败 task_id=%s action=%s", task_id, action
        )


async def run_engineering_excel_task_async(task_id: str) -> None:
    seed = _claim_engineering_task(task_id)
    if seed is None:
        return
    output_dir = OUTPUT_DIR / task_id
    output = output_dir / "translated.xlsx"
    report_path = output_dir / "quality-report.json"

    def progress(stage: str, done: int, total: int) -> None:
        update_task(task_id, status="running", stage=stage, done=done, total=total)

    try:
        cfg_snapshot = copy.deepcopy(config_store.get())
        config_fingerprint = _engineering_config_fingerprint(cfg_snapshot)
        with SessionLocal.begin() as db:
            task = db.get(TaskRecord, task_id)
            if task and task.status == "running":
                task.result = {**dict(task.result or {}), "config_fingerprint": config_fingerprint}
        source = _worker_data_path(seed.get("upload_path"), Path(DATA_DIR) / "uploads")
        output_dir.mkdir(parents=True, exist_ok=True)
        services = DefaultEngineeringExcelServices(cfg=cfg_snapshot)
        result = await translate_engineering_excel(
            source,
            output,
            report_path=report_path,
            services=services,
            progress=progress,
            cancelled=lambda: is_cancelled(task_id),
        )
        summary = _report_summary(result.report)
        final = {
            "original_filename": seed.get("original_filename", "workbook.xlsx"),
            "upload_path": seed.get("upload_path"),
            "output_path": output.resolve().relative_to(DATA_DIR.resolve()).as_posix(),
            "report_path": report_path.resolve().relative_to(DATA_DIR.resolve()).as_posix(),
            "expires_at": seed.get("expires_at"),
            "client_upload_id": seed.get("client_upload_id"),
            "config_fingerprint": config_fingerprint,
            "report_summary": summary,
        }
        # A cancellation after the translator's publication commit must not hide a
        # valid deliverable.  The translator owns that exact commit boundary.
        update_task(
            task_id, status="done", stage="完成", done=1, total=1, error="", result=final
        )
        _audit_engineering_task(task_id, "engineering_excel_complete")
    except asyncio.CancelledError:
        shutil.rmtree(output_dir, ignore_errors=True)
        update_task(task_id, status="cancelled", stage="已停止", error="")
        _audit_engineering_task(task_id, "engineering_excel_cancelled")
    except Exception as err:
        shutil.rmtree(output_dir, ignore_errors=True)
        logging.getLogger("uvicorn.error").warning(
            "工程 Excel 任务失败 task_id=%s error_type=%s", task_id, type(err).__name__
        )
        update_task(
            task_id, status="error", stage="失败",
            error="工程 Excel 翻译失败，请联系管理员核查服务状态",
            result={
                "original_filename": seed.get("original_filename", "workbook.xlsx"),
                "upload_path": seed.get("upload_path"),
                "expires_at": seed.get("expires_at"),
                "client_upload_id": seed.get("client_upload_id"),
                "config_fingerprint": locals().get("config_fingerprint"),
            },
        )
        _audit_engineering_task(task_id, "engineering_excel_failed")


def run_engineering_excel_task(task_id: str) -> None:
    asyncio.run(run_engineering_excel_task_async(task_id))


def _public_model_versions(cfg: dict) -> dict[str, str]:
    profiles = cfg.get("model_profiles") if isinstance(cfg.get("model_profiles"), dict) else {}
    roles = ("mineru_api", "translation_model")
    result = {}
    for role in roles:
        profile = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        model = str(profile.get("model") or profile.get("backend") or profile.get("engine") or "").strip()
        if model:
            result[role] = model[:160]
    return result
