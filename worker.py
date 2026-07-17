"""RQ/inline worker entrypoints for durable document processing."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import shutil
import fcntl
import os
import tempfile
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from sqlalchemy import update

import config_store
from config import ACCEPTANCE_DIR, CONTENT_DIR, DATA_DIR, OUTPUT_DIR, PARSE_DIR
from core.engineering_context import DOMAIN_OVERRIDE_PROFILES
from core.engineering_excel_translator import DefaultEngineeringServices, translate_engineering_excel
from core.glossary import load_glossary
from core.document_export import (
    export_bilingual_web, export_editable_docx, export_fixed_layout_pdf,
    export_reader_pdf, export_pdf,
)
from core.document_images import export_image_pairs
from core.document_package import (
    PackageInput, build_package, verify_manifest, verify_zip_against_manifest,
)
from core.document_quality import evaluate_release
from core.document_ir import DocumentIR
from core.document_pipeline import FOUR_MODEL_PIPELINE_VERSION, build_document_ir
from core.production_acceptance import run_acceptance
from core.layout_docx_translator import translate_layout_docx
from core.versioned_translation import (
    DOCX_PIPELINE_VERSION, DOCX_PROMPT_VERSION, docx_model_fingerprint,
    glossary_fingerprint, model_fingerprint, PROMPT_VERSION,
    TranslationIncomplete, translate_ir,
)
from database import SessionLocal
from models import Asset, AuditEvent, TaskRecord, TranslationVersion, utcnow
from task_queue import is_cancelled, update_task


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


def _docx_report_summary(report: dict) -> dict:
    integer_fields = (
        "total_visible_paragraphs", "translatable_segments", "translated_paragraphs",
        "failed_paragraphs", "translated_segments", "failed_segments", "skipped_paragraphs",
        "english_residual_paragraph_count", "low_confidence_paragraph_count",
        "term_issue_count", "textbox_count", "image_relationship_count",
        "section_break_count", "page_break_count",
    )
    summary = {key: report[key] for key in integer_fields if type(report.get(key)) is int and report[key] >= 0}
    render = report.get("render_check") if isinstance(report.get("render_check"), dict) else {}
    summary["render_check"] = {
        key: render[key] for key in ("status", "pages", "reason")
        if isinstance(render.get(key), (str, int, float, bool))
    }
    domain = report.get("domain") if isinstance(report.get("domain"), dict) else {}
    summary["domain"] = {
        key: domain[key] for key in ("industry", "disciplines", "document_type", "confidence", "evidence_count")
        if isinstance(domain.get(key), (str, int, float, bool, list))
    }
    return summary


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _finish_document_success(
    task_id: str, version_id: str, *, version_values: dict, result: dict, stage: str = "完成",
) -> None:
    """Publish the durable version and task state in one database commit."""
    with SessionLocal.begin() as db:
        version = db.get(TranslationVersion, version_id)
        task = db.get(TaskRecord, task_id)
        if not version or not task or version.status != "running":
            raise RuntimeError("翻译版本状态已变更")
        asset = db.get(Asset, version.asset_id)
        if asset and asset.suffix == ".pdf":
            manifest_value = str(version_values.get("package_manifest_path") or "")
            output_value = str(version_values.get("output_path") or "")
            if not manifest_value or not output_value:
                raise RuntimeError("PDF翻译版本缺少已验证的结果包 manifest")
            verification = verify_manifest(Path(manifest_value))
            if (
                not verification.ok
                or not verify_zip_against_manifest(Path(output_value), Path(manifest_value)).ok
            ):
                raise RuntimeError("PDF翻译版本的结果包 manifest 校验失败")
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
            asset = db.get(Asset, version.asset_id)
            if asset and asset.suffix == ".pdf" and not verify_manifest(
                Path(version.package_manifest_path)
            ).ok:
                return _CompletionOutcome.COMMITTED_INVALID
            if asset and asset.suffix == ".pdf" and not verify_zip_against_manifest(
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

    def progress(stage, done, total):
        update_task(task_id, status="running", stage=stage, done=done, total=total)

    try:
        # Everything after the durable claim stays inside this guarded region.
        cfg = copy.deepcopy(config_store.get())
        glossary_snapshot = copy.deepcopy(load_glossary())
        expected_model = docx_model_fingerprint(cfg) if suffix == ".docx" else model_fingerprint(cfg)
        expected_pipeline = DOCX_PIPELINE_VERSION if suffix == ".docx" else FOUR_MODEL_PIPELINE_VERSION
        expected_prompt = DOCX_PROMPT_VERSION if suffix == ".docx" else PROMPT_VERSION
        if (
            expected_model != seed["expected_model_fingerprint"]
            or glossary_fingerprint(glossary_snapshot) != seed["expected_glossary_fingerprint"]
            or seed["expected_pipeline_version"] != expected_pipeline
            or seed["expected_prompt_version"] != expected_prompt
        ):
            raise _DocumentConfigChanged
        parse_key = _parse_fingerprint(cfg)
        parse_dir = PARSE_DIR / asset_id / f"parse-{parse_key[:16]}"
        final_dir = PARSE_DIR / asset_id / "versions" / version_id
        out_dir = (
            OUTPUT_DIR / "documents" / asset_id / version_id
            if suffix == ".docx"
            else final_dir.parent / f".{version_id}.building-{task_id}"
        )
        if suffix == ".pdf" and out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        src = _document_source_path(seed["source_path"], suffix)
        if suffix == ".docx":
            update_task(task_id, status="running", stage="准备 DOCX 翻译…")
            output = out_dir / "translated.docx"
            report_path = out_dir / "quality-report.json"
            services = DefaultEngineeringServices(cfg=cfg, session_factory=SessionLocal)
            services.locked_terms = lambda: dict(glossary_snapshot or {})
            result = await translate_layout_docx(
                src, output, report_path=report_path, services=services,
                progress=progress, cancelled=cancel,
            )
            summary = _docx_report_summary(result.report)
            render_summary_path = out_dir / "render-summary.json"
            _atomic_json(render_summary_path, summary.get("render_check", {}))
            _finish_document_success_resilient(
                task_id, version_id,
                version_values={
                    "parser_version": DOCX_PIPELINE_VERSION, "ir_path": "",
                    "translated_ir_path": "", "pdf_path": "",
                    "output_path": str(output), "stats": summary,
                },
                result={
                    "document_id": document_id, "version_id": version_id,
                    "download_url": f"/api/documents/{document_id}/translations/{version_id}/download",
                    "output_path": str(output), "report_path": str(report_path),
                    "render_summary_path": str(render_summary_path),
                },
            )
            return
        if suffix != ".pdf":
            raise ValueError("不支持的文档类型")
        update_task(task_id, status="running", stage="准备解析…")
        parse_dir.mkdir(parents=True, exist_ok=True)
        lock = (parse_dir / ".lock").open("a+b")
        await asyncio.to_thread(fcntl.flock, lock.fileno(), fcntl.LOCK_EX)
        try:
            cached = parse_dir / "locked_english_ir.json"
            if cached.is_file():
                candidate = DocumentIR.load(cached)
                if candidate.source_hash == source_hash and all(
                    block.locked for block in candidate.blocks
                ):
                    progress("复用已有解析结果…", 1, 1)
                    ir = candidate
                else:
                    ir = await build_document_ir(src, parse_dir, source_hash, cfg, progress, cancel)
            else:
                ir = await build_document_ir(src, parse_dir, source_hash, cfg, progress, cancel)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        if cancel():
            raise asyncio.CancelledError
        if (parse_dir / "assets").is_dir():
            shutil.copytree(parse_dir / "assets", out_dir / "assets", dirs_exist_ok=True)
        translated, stats = await translate_ir(
            ir, progress, cancel, out_dir / "raw_responses",
            cfg=cfg, glossary=glossary_snapshot,
        )
        if stats.get("untranslated"):
            raise RuntimeError(
                f"翻译模型调用失败，仍有{int(stats['untranslated'])}个内容单元未得到译文"
            )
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
        ir_path = parse_dir / "locked_english_ir.json"
        translated_path = out_dir / "translated_ir.json"
        translated.save(translated_path)
        layout_path = out_dir / "fixed-layout.pdf"
        reader_path = out_dir / "reader.pdf"
        word_path = out_dir / "translated.docx"
        images_dir = out_dir / "images"
        web_dir = out_dir / "bilingual-web"
        completed_exports = 0
        export_lock = asyncio.Lock()

        async def run_export(stage_name, function, *args, **kwargs):
            nonlocal completed_exports
            update_task(task_id, status="running", stage=stage_name, done=completed_exports, total=5)
            result = await asyncio.to_thread(function, *args, **kwargs)
            async with export_lock:
                completed_exports += 1
                update_task(
                    task_id, status="running", stage=stage_name,
                    done=completed_exports, total=5,
                )
            return result

        layout, reader, word, images, web = await asyncio.gather(
            run_export("生成中文原版式PDF…", export_fixed_layout_pdf, translated, src, layout_path),
            run_export("生成中文阅读版PDF…", export_reader_pdf, translated, reader_path, base_dir=out_dir),
            run_export("生成可编辑Word…", export_editable_docx, translated, word_path, base_dir=out_dir),
            run_export("生成中文图片…", export_image_pairs, translated, images_dir, base_dir=out_dir),
            run_export("生成双语网页…", export_bilingual_web, translated, web_dir, base_dir=out_dir),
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
        quality = evaluate_release(
            translated,
            required_artifacts=required_artifacts,
            model_versions=_public_model_versions(cfg),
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
        package = await asyncio.to_thread(
            build_package,
            PackageInput(
                source_name=src.name,
                source_root=DATA_DIR,
                artifacts={
                    "source": src,
                    "layout_pdf": layout.path,
                    "reader_pdf": reader,
                    "editable_docx": word,
                    "bilingual_web": web,
                    "images": images.image_map,
                },
                quality=quality,
                versions={"workflow": FOUR_MODEL_PIPELINE_VERSION, **_public_model_versions(cfg)},
            ),
            out_dir / "package",
        )
        if (
            not verify_manifest(package.manifest).ok
            or not verify_zip_against_manifest(package.zip_path, package.manifest).ok
        ):
            raise RuntimeError("结果包核验失败")
        stats["package_verified"] = True
        update_task(task_id, status="running", stage="核验并打包结果…", done=1, total=1)
        if final_dir.exists():
            raise RuntimeError("翻译版本发布目录已存在")
        out_dir.rename(final_dir)
        translated_path = final_dir / translated_path.relative_to(out_dir)
        manifest_path = final_dir / package.manifest.relative_to(out_dir)
        zip_path = final_dir / package.zip_path.relative_to(out_dir)
        # The package builder uses stable public names rather than temporary exporter names.
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        layout_record = next(item for item in manifest_data["artifacts"] if item["role"] == "layout_pdf")
        fixed_pdf_path = manifest_path.parent / layout_record["path"]
        notices = [f"{len(fallback_events)}次调用失败，已使用兜底解析"] if fallback_events else []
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
        logging.getLogger("uvicorn.error").warning(
            "文档翻译发布校验失败 task_id=%s type=%s", task_id, type(err).__name__
        )
    except asyncio.CancelledError:
        if out_dir is not None:
            shutil.rmtree(out_dir, ignore_errors=True)
        _finish_document_terminal(
            task_id, version_id, status="cancelled", stage="已停止"
        )
    except Exception as err:
        if out_dir is not None:
            shutil.rmtree(out_dir, ignore_errors=True)
        logging.getLogger("uvicorn.error").warning(
            "文档翻译任务失败 task_id=%s type=%s", task_id, type(err).__name__
        )
        if isinstance(err, _DocumentConfigChanged):
            public_error = "配置已变化，请新建翻译版本"
        else:
            public_error = (
                "DOCX 翻译失败，请检查文件或模型配置后重试"
                if suffix == ".docx" else "PDF 翻译失败，请检查文件或模型配置后重试"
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


class _OverrideEngineeringServices:
    """Force only domain detection while retaining the standard service surface."""

    def __init__(self, delegate: DefaultEngineeringServices, override: str) -> None:
        self._delegate = delegate
        self._profile = DOMAIN_OVERRIDE_PROFILES[override]

    async def detect_domain(self, _samples):
        return self._profile

    def __getattr__(self, name):
        return getattr(self._delegate, name)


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
    """Stable audit identifier; credentials never leave the worker snapshot."""
    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items() if key.lower() not in {"api_key", "token", "password"}}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value
    return hashlib.sha256(json.dumps(clean(cfg), sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _report_summary(report: dict) -> dict:
    """Whitelisted result fields; source strings, prompts and credentials stay out."""
    integer_fields = (
        "total_text_cells", "translated_cells", "skipped_cells", "failed_cells",
        "low_confidence_cell_count", "skipped_formula_cells", "protected_token_count",
        "preexisting_error_cells", "drawing_parts",
    )
    summary = {
        key: report[key]
        for key in integer_fields
        if type(report.get(key)) is int and report[key] >= 0
    }
    render = report.get("render_check") if isinstance(report.get("render_check"), dict) else {}
    summary["render_check"] = {
        key: render[key] for key in ("status", "pages", "reason")
        if key in render and isinstance(render[key], (str, int, float, bool))
    }
    term_plan = report.get("term_plan") if isinstance(report.get("term_plan"), dict) else {}
    summary["term_plan"] = {
        key: term_plan[key]
        for key in ("term_count", "active_term_count", "conflict_count")
        if type(term_plan.get(key)) is int and term_plan[key] >= 0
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
    render_dir = output_dir / "render-check"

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
        override = seed.get("domain_override")
        if override is not None and override not in DOMAIN_OVERRIDE_PROFILES:
            raise ValueError("工程 Excel 专业覆盖值无效")
        output_dir.mkdir(parents=True, exist_ok=True)
        render_dir.mkdir(parents=True, exist_ok=True)
        base_services = DefaultEngineeringServices(cfg=cfg_snapshot, session_factory=SessionLocal)
        services = _OverrideEngineeringServices(base_services, override) if override else base_services
        result = await translate_engineering_excel(
            source,
            output,
            report_path=report_path,
            services=services,
            progress=progress,
            cancelled=lambda: is_cancelled(task_id),
        )
        summary = _report_summary(result.report)
        render_summary = summary.get("render_check", {})
        render_summary_path = render_dir / "summary.json"
        try:
            render_summary_path.write_text(
                json.dumps(render_summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            # The quality report already carries the render result; failure to
            # create this convenience copy must not invalidate committed output.
            render_summary_path = None
        domain = result.report.get("domain") if isinstance(result.report.get("domain"), dict) else {}
        safe_domain = {
            key: domain[key] for key in (
                "industry", "disciplines", "document_type", "subdomains", "confidence",
                "evidence_count", "prompt_profile",
            ) if key in domain and isinstance(domain[key], (str, int, float, bool, list))
        }
        final = {
            "original_filename": seed.get("original_filename", "workbook.xlsx"),
            "upload_path": seed.get("upload_path"),
            "output_path": output.resolve().relative_to(DATA_DIR.resolve()).as_posix(),
            "report_path": report_path.resolve().relative_to(DATA_DIR.resolve()).as_posix(),
            "expires_at": seed.get("expires_at"),
            "domain_override": override,
            "client_upload_id": seed.get("client_upload_id"),
            "config_fingerprint": config_fingerprint,
            "domain": safe_domain,
            "report_summary": summary,
        }
        if render_summary_path is not None:
            final["render_check_path"] = render_summary_path.resolve().relative_to(DATA_DIR.resolve()).as_posix()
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
                "domain_override": seed.get("domain_override"),
                "client_upload_id": seed.get("client_upload_id"),
                "config_fingerprint": locals().get("config_fingerprint"),
            },
        )
        _audit_engineering_task(task_id, "engineering_excel_failed")


def run_engineering_excel_task(task_id: str) -> None:
    asyncio.run(run_engineering_excel_task_async(task_id))


def _parse_fingerprint(cfg: dict) -> str:
    roles = ("mineru_api", "mineru_vlm", "paddle_ocr_vl", "unlimited_ocr", "vision_review_model")
    profiles = cfg.get("model_profiles") or {}
    allowed = {"enabled", "model", "base_url", "backend", "engine", "service_kind", "timeout", "concurrency"}
    safe = {
        role: {
            **{key: value for key, value in (profiles.get(role) or {}).items() if key in allowed},
            "api_key_fingerprint": hashlib.sha256(
                str((profiles.get(role) or {}).get("api_key") or "").encode()
            ).hexdigest(),
        }
        for role in roles
    }
    workflow = cfg.get("four_model_workflow") or {}
    safe["workflow"] = {
        key: workflow[key]
        for key in (
            "mineru_effort", "unlimited_char_budget", "unlimited_max_pages",
            "render_dpi", "paddle_enhancement", "qwen_adjudication",
            "restricted_recovery", "active_component_version",
        )
        if key in workflow
    }
    safe["pipeline_version"] = FOUR_MODEL_PIPELINE_VERSION
    return hashlib.sha256(json.dumps(safe, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _public_model_versions(cfg: dict) -> dict[str, str]:
    profiles = cfg.get("model_profiles") if isinstance(cfg.get("model_profiles"), dict) else {}
    roles = (
        "mineru_api", "unlimited_ocr", "paddle_ocr_vl", "vision_review_model",
        "translation_model", "engineering_context_model", "text_review_model",
    )
    result = {}
    for role in roles:
        profile = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        model = str(profile.get("model") or profile.get("backend") or profile.get("engine") or "").strip()
        if model:
            result[role] = model[:160]
    return result
