"""Authenticated enterprise document library API and pages."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import stat
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

import config
import config_store
from config import OUTPUT_DIR, PARSE_DIR, settings
from auth import authenticate, current_admin, current_user, find_directory_user, normalize_username
from core.document_ir import DocumentIR, PAGE_TRANSLATION_DISPOSITIONS
from core.document_comparison import (
    DOCUMENT_CONTENT_LIST_PIPELINE_VERSION,
    MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES,
)
from core.formula_display import normalize_formula_payload
from core.local_document_ir import (
    LOCAL_DOCUMENT_PIPELINE_VERSION, LOCAL_DOCUMENT_PROMPT_VERSION,
    is_local_document_suffix,
)
from core.document_package import verify_manifest, verify_zip_against_manifest
from core.ooxml_excel import scan_workbook
from core.term_memory import (
    ConcurrentTermChangeError, DuplicateTermError,
    MAX_DISCIPLINE_LENGTH, MAX_RESULT_LIMIT, MAX_SOURCE_LENGTH,
    MAX_TARGET_LENGTH, create_locked_term, create_locked_terms, delete_managed_term,
    normalize_term_source, update_managed_term,
)
from core.versioned_translation import (
    docx_model_fingerprint, glossary_fingerprint, model_fingerprint,
)
from core.pdf_trans_runtime import PDF_TRANS_PIPELINE_VERSION, PDF_TRANS_PROMPT_VERSION
from database import SessionLocal, get_db
from document_store import (
    StoredDocumentUpload, execute_asset_purge, register_document, require_document,
    soft_delete_document, store_document_upload,
)
from models import Asset, AuditEvent, DocumentGrant, ReadingState, TaskRecord, TermMemory, TranslationVersion, User, UserDocument, new_id, utcnow
from task_queue import create_task, enqueue, public_task, request_cancel
from worker import run_document_task_async


router = APIRouter()
_TERM_IMPORT_LIMIT = 500
EXPORT_ROLES = {
    "layout-pdf": "layout_pdf",
    "reader-pdf": "reader_pdf",
    "word": "editable_docx",
    "images": "images",
    "quality-html": "quality_html",
    "quality-json": "quality_json",
    "markdown": "translated_markdown",
}


def workflow_for_request(
    cfg: dict, user_id: str = "", document_kind: str = "pdf", *,
    is_admin: bool = False, username: str = "",
) -> str:
    """All users use the MinerU + multimodal fast path."""
    return "fast_path"


def _templates(request: Request):
    return request.app.state.templates


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return _templates(request).TemplateResponse(request, "login.html", {"active": "login"})


@router.post("/api/auth/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    user = authenticate(db, username.strip(), password)
    if not user:
        return _templates(request).TemplateResponse(
            request, "login.html", {"active": "login", "error": "用户名或密码错误"}, status_code=401
        )
    request.session.clear()
    request.session["user_id"] = user.id
    db.add(AuditEvent(actor_id=user.id, action="login"))
    return RedirectResponse("/documents", status_code=303)


@router.post("/api/auth/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/documents", response_class=HTMLResponse)
async def library_page(request: Request, user: User = Depends(current_user)):
    return _templates(request).TemplateResponse(request, "library.html", {"active": "document", "user": user})


@router.post("/api/documents")
async def upload_document(
    file: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(current_user)
):
    upload = await store_document_upload(file)
    original = Path(file.filename or f"document{upload.suffix}").name
    filename = f"{Path(original).stem or 'document'}{upload.suffix}"
    try:
        doc, reused = register_document(
            db, user, filename, upload.sha256, upload.size, upload.path
        )
        # The blob lock spans the database commit.  This makes compensation
        # safe even when another process uploads the same hash concurrently.
        db.commit()
    except Exception as err:
        db.rollback()
        _compensate_failed_upload(upload)
        logging.getLogger("uvicorn.error").warning(
            "文档上传登记失败 type=%s", type(err).__name__
        )
        raise HTTPException(500, "文档上传登记失败，请稍后重试") from None
    finally:
        upload.release()
    versions = db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == doc.asset_id, TranslationVersion.deleted_at.is_(None)
    ).order_by(TranslationVersion.created_at.desc())).all()
    return {"document_id": doc.id, "reused": reused, "versions": [_version(v) for v in versions]}


def _compensate_failed_upload(upload: StoredDocumentUpload) -> None:
    """Remove only a blob this request created and no committed Asset owns."""
    if not upload.created_blob:
        return
    try:
        with SessionLocal() as verification:
            referenced = verification.scalar(select(Asset.id).where(Asset.sha256 == upload.sha256))
    except Exception:
        # Commit outcome is uncertain while the database is unavailable.  A
        # retained blob is safer than deleting a potentially committed asset.
        return
    if not referenced:
        upload.path.unlink(missing_ok=True)


@router.get("/api/documents")
async def list_documents(db: Session = Depends(get_db), user: User = Depends(current_user)):
    owned = db.scalars(select(UserDocument).where(
        UserDocument.user_id == user.id, UserDocument.deleted_at.is_(None)
    ).order_by(UserDocument.created_at.desc())).all()
    shared = db.scalars(select(UserDocument).join(
        DocumentGrant, (DocumentGrant.asset_id == UserDocument.asset_id)
        & (DocumentGrant.granted_by_id == UserDocument.user_id)
    ).where(
        DocumentGrant.grantee_id == user.id, UserDocument.deleted_at.is_(None)
    ).order_by(UserDocument.created_at.desc())).all()
    seen, rows = set(), []
    for doc in [*owned, *shared]:
        if doc.asset_id in seen:
            continue
        seen.add(doc.asset_id)
        latest = db.scalar(select(TranslationVersion).where(
            TranslationVersion.asset_id == doc.asset_id, TranslationVersion.deleted_at.is_(None)
        ).order_by(TranslationVersion.created_at.desc()))
        rows.append({"id": doc.id, "filename": doc.filename, "created_at": doc.created_at.isoformat(),
                     "owner": doc.user.display_name, "access_source": doc.access_source,
                     "can_manage": user.is_admin or doc.user_id == user.id,
                     "latest_version": _version(latest) if latest else None})
    return {"documents": rows}


@router.get("/api/documents/{document_id}")
async def document_detail(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    versions = db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == doc.asset_id, TranslationVersion.deleted_at.is_(None)
    ).order_by(TranslationVersion.created_at.desc())).all()
    db.add(AuditEvent(actor_id=user.id, action="document_view", asset_id=doc.asset_id))
    return {"id": doc.id, "filename": doc.filename, "owner_id": doc.user_id,
            "can_manage": user.is_admin or doc.user_id == user.id, "versions": [_version(v) for v in versions]}


def _provisional_signature(asset: Asset) -> tuple[str, str, str]:
    cfg = config_store.get()
    glossary = glossary_fingerprint()
    if asset.suffix == ".pdf":
        model = model_fingerprint(cfg)
        raw = "|".join([
            asset.sha256, PDF_TRANS_PIPELINE_VERSION, model, glossary,
            PDF_TRANS_PROMPT_VERSION,
        ])
    elif asset.suffix in {".docx", ".doc"}:
        model = docx_model_fingerprint(cfg)
        raw = "|".join([
            asset.sha256, DOCUMENT_CONTENT_LIST_PIPELINE_VERSION, model, glossary,
            PDF_TRANS_PROMPT_VERSION,
        ])
    elif is_local_document_suffix(asset.suffix):
        model = model_fingerprint(cfg)
        raw = "|".join([
            asset.sha256, LOCAL_DOCUMENT_PIPELINE_VERSION, model, glossary,
            LOCAL_DOCUMENT_PROMPT_VERSION,
        ])
    else:
        raise HTTPException(400, "不支持的文档类型")
    return hashlib.sha256(raw.encode()).hexdigest(), model, glossary


@router.post("/api/documents/{document_id}/translations")
async def create_translation(
    document_id: str, background: BackgroundTasks, force: bool = False,
    db: Session = Depends(get_db), user: User = Depends(current_user),
):
    doc = require_document(db, user, document_id, write=True)
    asset = db.get(Asset, doc.asset_id)
    base_signature, model_fp, glossary_fp = _provisional_signature(asset)
    version_id = new_id()
    signature = hashlib.sha256(
        f"{base_signature}:{user.id}:{version_id}".encode()
    ).hexdigest()
    version = TranslationVersion(
        id=version_id,
        asset_id=asset.id,
        created_by_id=user.id,
        signature=signature,
        status="queued",
        model_fingerprint=model_fp,
        glossary_version=glossary_fp,
        parser_version=(
            DOCUMENT_CONTENT_LIST_PIPELINE_VERSION
            if asset.suffix in {".docx", ".doc"}
            else LOCAL_DOCUMENT_PIPELINE_VERSION if is_local_document_suffix(asset.suffix) else ""
        ),
    )
    db.add(version)
    db.flush()
    task = create_task(db, kind="document_translation", user_id=user.id, document_id=doc.id, version_id=version.id)
    task.result = {
        "pipeline_version": (
            PDF_TRANS_PIPELINE_VERSION if asset.suffix == ".pdf"
            else DOCUMENT_CONTENT_LIST_PIPELINE_VERSION if asset.suffix in {".docx", ".doc"}
            else LOCAL_DOCUMENT_PIPELINE_VERSION
        ),
        "prompt_version": (
            PDF_TRANS_PROMPT_VERSION if asset.suffix in {".pdf", ".docx", ".doc"}
            else LOCAL_DOCUMENT_PROMPT_VERSION
        ),
        "config_fingerprint": model_fp,
    }
    db.add(AuditEvent(actor_id=user.id, action="translation_create", asset_id=asset.id,
                      metadata_json={"version_id": version.id}))
    # The RQ worker may start immediately in another process; persist before enqueueing.
    db.commit()
    try:
        mode = enqueue(task.id, "worker.run_document_task")
    except Exception as err:
        public_error = "任务队列暂时不可用，请稍后重试"
        task.status, task.stage, task.error = "error", "入队失败", public_error
        version.status, version.error = "error", public_error
        db.commit()
        logging.getLogger("uvicorn.error").warning(
            "文档翻译任务入队失败 task_id=%s type=%s", task.id, type(err).__name__
        )
        raise HTTPException(503, public_error) from None
    if mode == "inline":
        background.add_task(run_document_task_async, task.id)
    return {"reused": False, "task_id": task.id, "version": _version(version)}


@router.get("/api/documents/{document_id}/translations")
async def list_translations(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    rows = db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == doc.asset_id, TranslationVersion.deleted_at.is_(None)
    ).order_by(TranslationVersion.created_at.desc())).all()
    return {"versions": [_version(v) for v in rows]}


@router.post("/api/documents/{document_id}/shares")
async def share_document(document_id: str, username: str = Form(...), db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id, write=True)
    target = find_directory_user(db, username.strip())
    if not target:
        raise HTTPException(404, "LDAP中未找到该用户")
    grant = db.scalar(select(DocumentGrant).where(
        DocumentGrant.asset_id == doc.asset_id, DocumentGrant.grantee_id == target.id,
        DocumentGrant.granted_by_id == doc.user_id,
    ))
    if not grant:
        # Administrators act on behalf of the selected document owner so the
        # authorization remains visible and revocable from that owner's view.
        db.add(DocumentGrant(asset_id=doc.asset_id, grantee_id=target.id, granted_by_id=doc.user_id))
    db.add(AuditEvent(actor_id=user.id, action="share", asset_id=doc.asset_id, target_user_id=target.id))
    return {"ok": True, "user": {"username": target.username, "display_name": target.display_name}}


@router.get("/api/documents/{document_id}/shares")
async def list_shares(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id, write=True)
    rows = db.execute(select(DocumentGrant, User).join(User, User.id == DocumentGrant.grantee_id).where(
        DocumentGrant.asset_id == doc.asset_id,
        DocumentGrant.granted_by_id == doc.user_id,
    )).all()
    return {"shares": [{"user_id": grant.grantee_id, "username": target.username,
                        "display_name": target.display_name, "created_at": grant.created_at.isoformat()}
                       for grant, target in rows]}


@router.delete("/api/documents/{document_id}/shares/{target_user_id}")
async def revoke_share(document_id: str, target_user_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id, write=True)
    grant = db.scalar(select(DocumentGrant).where(
        DocumentGrant.asset_id == doc.asset_id, DocumentGrant.grantee_id == target_user_id,
        DocumentGrant.granted_by_id == doc.user_id,
    ))
    if grant:
        db.delete(grant)
    db.add(AuditEvent(actor_id=user.id, action="share_revoke", asset_id=doc.asset_id, target_user_id=target_user_id))
    return {"ok": True}


@router.delete("/api/documents/{document_id}")
async def delete_document(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id, write=True)
    soft_delete_document(db, user, doc)
    return {"ok": True, "recycle_days": 30}


@router.post("/api/documents/{document_id}/restore")
async def restore_document(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = db.get(UserDocument, document_id)
    if not doc or not (user.is_admin or doc.user_id == user.id):
        raise HTTPException(404, "文档不存在")
    doc.deleted_at = None
    asset = db.get(Asset, doc.asset_id)
    if not asset or not asset.storage_path or not Path(asset.storage_path).is_file():
        raise HTTPException(410, "底层文件已被物理删除，无法恢复")
    asset.purge_after = None
    for version in db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == doc.asset_id, TranslationVersion.created_by_id == doc.user_id
    )).all():
        version.deleted_at = None
    db.add(AuditEvent(actor_id=user.id, action="document_restore", asset_id=doc.asset_id))
    return {"ok": True}


@router.get("/api/tasks/{task_id}")
async def task_status(task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    task = db.get(TaskRecord, task_id)
    if not task or (task.user_id != user.id and not user.is_admin):
        raise HTTPException(404, "任务不存在")
    return public_task(task)


@router.get("/api/tasks")
async def list_tasks(db: Session = Depends(get_db), user: User = Depends(current_user)):
    statement = select(TaskRecord).where(TaskRecord.user_id == user.id).order_by(TaskRecord.created_at.desc()).limit(100)
    return {"tasks": [public_task(task) for task in db.scalars(statement).all()]}


@router.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    task = db.get(TaskRecord, task_id)
    if not task or (task.user_id != user.id and not user.is_admin):
        raise HTTPException(404, "任务不存在")
    request_cancel(db, task)
    return public_task(task)


@router.get("/documents/{document_id}/read/{version_id}", response_class=HTMLResponse)
async def reader_page(request: Request, document_id: str, version_id: str,
                      db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or version.status != "done" or version.deleted_at is not None:
        raise HTTPException(404, "翻译版本不存在")
    db.add(AuditEvent(actor_id=user.id, action="reader_open", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id}))
    markdown_ready = False
    if _package_ready(version):
        try:
            _manifest_path, manifest = _load_verified_manifest(version.package_manifest_path)
            markdown_ready = any(
                isinstance(item, dict) and item.get("role") == "translated_markdown"
                for item in manifest.get("artifacts", [])
            )
        except HTTPException:
            markdown_ready = False
    return _templates(request).TemplateResponse(request, "library_reader.html", {
        "document_id": doc.id, "version_id": version.id, "filename": doc.filename,
        "source_iframe_ready": not doc.filename.lower().endswith((".docx", ".doc")),
        "pdf_ready": bool(version.pdf_path and Path(version.pdf_path).is_file()),
        "package_ready": _package_ready(version),
        "markdown_ready": markdown_ready,
    })


@router.get("/api/documents/{document_id}/read/{version_id}")
async def reader_data(document_id: str, version_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or version.status != "done" or version.deleted_at is not None or not version.translated_ir_path:
        raise HTTPException(404, "阅读数据不存在")
    stats = version.stats if isinstance(version.stats, dict) else {}
    if "comparison_manifest" in stats:
        manifest_name = stats.get("comparison_manifest")
        # Only a missing field is historical legacy. Present fields are a
        # manifest contract and must never silently fall through to IR.
        manifest_name = _manifest_artifact_name(manifest_name)
        if not manifest_name:
            raise _reader_not_found()
        root = _trusted_version_root(version.translated_ir_path)
        version_fd = open_trusted_version_dir(root)
        try:
            manifest_fd, _ = open_trusted_version_file_at(version_fd, manifest_name)
            asset = db.get(Asset, doc.asset_id)
            if not asset:
                raise _reader_not_found()
            return JSONResponse(public_comparison_manifest(
                manifest_fd, doc.id, version.id,
                expected_source_kind=asset.suffix.removeprefix(".").casefold(),
            ))
        finally:
            os.close(version_fd)
    payload = _public_reader_payload(DocumentIR.load(Path(version.translated_ir_path)))
    _attach_image_urls(payload, version, doc.id)
    payload = normalize_formula_payload(payload)
    try:
        untranslated = int(stats.get("untranslated") or 0)
    except (TypeError, ValueError, OverflowError):
        untranslated = 0
    payload["delivery_summary"] = {
        "page_summary": _public_page_summary(stats.get("page_summary")),
        "mineru_total_failure": bool(stats.get("mineru_total_failure")),
        "no_effective_translation": bool(stats.get("no_effective_translation")),
        "untranslated": untranslated,
    }
    return JSONResponse(payload)


MAX_COMPARISON_MANIFEST_BYTES = MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES
_MANIFEST_STATUSES = {"success", "failed", "fallback", "skipped", "pending", "unknown"}
_MANIFEST_TYPES = {"title", "paragraph", "table", "equation", "image", "figure", "chart", "list", "caption", "footnote"}
_IMAGE_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff",
}


def _reader_not_found() -> HTTPException:
    return HTTPException(404, "阅读数据不存在")


def _safe_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or "\\" in value:
        return ""
    if any(unicodedata.category(character).startswith("C") for character in value):
        return ""
    if any(part in {"", ".", ".."} for part in value.split("/")):
        return ""
    path = Path(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        return ""
    return path.as_posix()


def _manifest_artifact_name(value: object) -> str:
    relative = _safe_relative_path(value)
    return relative if relative and len(Path(relative).parts) == 1 else ""


def _assert_no_symlink_segments(root: Path, target: Path) -> None:
    current = root
    try:
        if root.is_symlink():
            raise ValueError
        for part in target.relative_to(root).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError
    except (OSError, ValueError):
        raise _reader_not_found() from None


def _trusted_version_root(translated_ir_path: str) -> Path:
    if not translated_ir_path:
        raise _reader_not_found()
    try:
        ir = Path(os.path.abspath(translated_ir_path))
        root = ir.parent
        allowed = [Path(os.path.abspath(value)) for value in (config.DATA_DIR, PARSE_DIR, OUTPUT_DIR)]
        base = next((value for value in allowed if ir.is_relative_to(value)), None)
        if base is None:
            raise ValueError
        _assert_no_symlink_segments(base, ir)
        if not stat.S_ISREG(os.lstat(ir).st_mode):
            raise ValueError
        return root
    except (OSError, ValueError):
        raise _reader_not_found() from None


def trusted_version_artifact(root: Path, name: str) -> Path:
    """Return one regular, non-symlink artifact directly below a trusted version root."""
    relative = _safe_relative_path(name)
    if not relative:
        raise _reader_not_found()
    try:
        base = Path(root).resolve(strict=True)
        if base.is_symlink():
            raise ValueError
        target = base / relative
        _assert_no_symlink_segments(base, target)
        resolved = target.resolve(strict=True)
        if not resolved.is_relative_to(base) or not resolved.is_file():
            raise ValueError
        _assert_no_symlink_segments(base, resolved)
        return resolved
    except (OSError, ValueError):
        raise _reader_not_found() from None


def open_trusted_version_dir(root: Path) -> int:
    """Open one immutable-in-use version directory capability from a trusted base."""
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    current = None
    try:
        root_path = Path(os.path.abspath(root))
        bases = [Path(os.path.abspath(value)) for value in (config.DATA_DIR, PARSE_DIR, OUTPUT_DIR)]
        base = next((item for item in bases if root_path.is_relative_to(item)), None)
        if base is None:
            raise ValueError
        # The data root is the trust anchor. Every writable descendant, including
        # the version directory, is opened relative to this descriptor.
        current = os.open(base, directory_flags)
        for part in root_path.relative_to(base).parts:
            following = os.open(part, directory_flags, dir_fd=current)
            os.close(current); current = following
        return current
    except (OSError, ValueError):
        if current is not None:
            try: os.close(current)
            except OSError: pass
        raise _reader_not_found() from None


def open_trusted_version_file_at(version_fd: int, name: str) -> tuple[int, int]:
    """Open a regular descendant from one already-open version capability."""
    relative = _safe_relative_path(name)
    if not relative:
        raise _reader_not_found()
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    current = None
    try:
        current = os.dup(version_fd)
        parts = relative.split("/")
        for index, part in enumerate(parts):
            following = os.open(part, file_flags if index == len(parts) - 1 else directory_flags, dir_fd=current)
            os.close(current); current = following
        info = os.fstat(current)
        if not stat.S_ISREG(info.st_mode): raise ValueError
        return current, info.st_size
    except (OSError, ValueError):
        if current is not None:
            try: os.close(current)
            except OSError: pass
        raise _reader_not_found() from None


def open_trusted_version_file(root: Path, name: str) -> tuple[int, int]:
    version_fd = open_trusted_version_dir(root)
    try:
        return open_trusted_version_file_at(version_fd, name)
    finally:
        os.close(version_fd)


def _manifest_string(value: object, *, maximum: int = 200_000) -> str:
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError
    return value


def _manifest_pages(value: object, page_count: int) -> list[int]:
    if not isinstance(value, list) or not value or len(value) > 128:
        raise ValueError
    pages = []
    for page in value:
        if type(page) is not int or not 1 <= page <= page_count or page in pages:
            raise ValueError
        pages.append(page)
    return pages


def _manifest_bbox(value: object) -> list[float]:
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError
    result = []
    for number in value:
        try:
            finite = type(number) in (int, float) and math.isfinite(float(number))
        except (OverflowError, ValueError):
            finite = False
        if not finite:
            raise ValueError
        result.append(float(number))
    return result


def _manifest_strings(value: object, *, maximum: int = 128, item_maximum: int = 20_000) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError
    return [_manifest_string(item, maximum=item_maximum) for item in value]


_DOCUMENT_ANCHOR_FIELDS = {
    "story_part", "paragraph_index", "segment_index", "in_textbox",
    "table_index", "row_index", "cell_index", "equation_index",
    "relationship_id", "occurrence_index", "node_ordinal", "reference_index",
    "note_kind", "note_id", "carrier_kind", "relationship_attribute",
}


def _manifest_source_anchor(value: object) -> dict:
    if not isinstance(value, dict) or not value:
        raise ValueError
    output = {}
    for key, item in value.items():
        if key not in _DOCUMENT_ANCHOR_FIELDS:
            continue
        if key == "in_textbox":
            if type(item) is not bool:
                raise ValueError
        elif key.endswith("_index") or key in {"node_ordinal", "reference_index"}:
            if type(item) is not int or item < 0:
                raise ValueError
        else:
            item = _manifest_string(item, maximum=256)
            relative = Path(item)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError
        output[key] = item
    if not output:
        raise ValueError
    return output


def _manifest_structured(value: object, page_count: int) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError
    output: dict = {}
    if "source_anchor" in value:
        output["source_anchor"] = _manifest_source_anchor(value["source_anchor"])
    if "story_index" in value:
        story_index = value["story_index"]
        if type(story_index) is not int or story_index < 0:
            raise ValueError
        output["story_index"] = story_index
    if "story_kind" in value:
        output["story_kind"] = _manifest_string(value["story_kind"], maximum=32)
    if "associated_source_id" in value:
        output["associated_source_id"] = _manifest_string(
            value["associated_source_id"], maximum=256,
        )
    if "association_kind" in value:
        association_kind = value["association_kind"]
        if association_kind not in {"content_unit", "story_reference"}:
            raise ValueError
        output["association_kind"] = association_kind
    if "formula" in value:
        formula = value["formula"]
        if not isinstance(formula, dict) or set(formula) - {"equation_index", "display_text"}:
            raise ValueError
        equation_index = formula.get("equation_index")
        if equation_index is not None and (type(equation_index) is not int or equation_index < 0):
            raise ValueError
        display_text = _manifest_string(formula.get("display_text", ""), maximum=20_000)
        if not display_text:
            raise ValueError
        output["formula"] = {"display_text": display_text}
        if equation_index is not None:
            output["formula"]["equation_index"] = equation_index
    if "image" in value:
        image = value["image"]
        if (
            not isinstance(image, dict) or set(image) != {"sha256", "media_type"}
            or not isinstance(image.get("sha256"), str)
            or len(image["sha256"]) != 64
            or any(character not in "0123456789abcdef" for character in image["sha256"])
            or image.get("media_type") not in {
                "image/png", "image/jpeg", "image/gif", "image/bmp", "image/tiff",
            }
        ):
            raise ValueError
        output["image"] = dict(image)
    if "level" in value:
        level = value["level"]
        if type(level) is not int or not 1 <= level <= 9:
            raise ValueError
        output["level"] = level
    if "source_stable_ids" in value:
        output["source_stable_ids"] = _manifest_strings(value["source_stable_ids"], item_maximum=256)
    if "source_page_indices" in value:
        indices = value["source_page_indices"]
        if not isinstance(indices, list) or len(indices) > 128 or any(type(item) is not int or not 0 <= item < page_count for item in indices):
            raise ValueError
        output["source_page_indices"] = list(indices)
    if "source_bboxes" in value:
        bboxes = value["source_bboxes"]
        if not isinstance(bboxes, list) or len(bboxes) > 128:
            raise ValueError
        output["source_bboxes"] = [None if item is None else _manifest_bbox(item) for item in bboxes]
    for name in ("source_rows", "translated_rows"):
        if name in value:
            rows = value[name]
            if not isinstance(rows, list) or len(rows) > 512:
                raise ValueError
            output[name] = [_manifest_strings(row, maximum=512) for row in rows]
    if "translation_partial" in value:
        partial = value["translation_partial"]
        if type(partial) is not bool:
            raise ValueError
        output["translation_partial"] = partial
    for name in ("success_cell_count", "fallback_cell_count"):
        if name in value:
            count = value[name]
            if type(count) is not int or count < 0:
                raise ValueError
            output[name] = count
    for name in ("caption", "translated_caption", "footnote", "translated_footnote"):
        if name in value:
            output[name] = _manifest_strings(value[name])
    if value.get("unparsed_page") is True:
        output["unparsed_page"] = True
    return output


def public_comparison_manifest(
    path: Path | int, document_id: str, version_id: str, *,
    expected_source_kind: str | None = None,
) -> dict:
    """Validate and rebuild the narrow public comparison representation."""
    owned_fd = path if isinstance(path, int) else None
    try:
        if isinstance(path, int):
            size = os.fstat(path).st_size
            raw = os.read(path, MAX_COMPARISON_MANIFEST_BYTES + 1).decode("utf-8")
        else:
            size = Path(path).stat().st_size
            raw = Path(path).read_text(encoding="utf-8")
        if size > MAX_COMPARISON_MANIFEST_BYTES:
            raise ValueError
        data = json.loads(raw, parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()))
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            raise ValueError
        engine = _manifest_string(data.get("engine"), maximum=64)
        source_kind = _manifest_string(data.get("source_kind"), maximum=16)
        if expected_source_kind is not None and source_kind != expected_source_kind:
            raise ValueError
        page_count = data.get("page_count")
        if source_kind not in {"pdf", "docx", "doc"} or type(page_count) is not int or not 0 <= page_count <= 100_000:
            raise ValueError
        if source_kind in {"docx", "doc"} and page_count < 1:
            raise ValueError
        pipeline_version = data.get("pipeline_version")
        if pipeline_version is not None:
            pipeline_version = _manifest_string(pipeline_version, maximum=128)
        failed_pages = data.get("failed_pages", [])
        if not isinstance(failed_pages, list) or any(type(item) is not int or not 1 <= item <= page_count for item in failed_pages):
            raise ValueError
        raw_units = data.get("units")
        if not isinstance(raw_units, list) or len(raw_units) > 100_000:
            raise ValueError
        units = []
        unit_ids: set[str] = set()
        local_allowed = {
            "title": {"source_anchor", "story_index", "story_kind", "level"},
            "paragraph": {"source_anchor", "story_index", "story_kind"},
            "caption": {
                "source_anchor", "story_index", "story_kind",
                "associated_source_id", "association_kind",
            },
            "footnote": {
                "source_anchor", "story_index", "story_kind",
                "associated_source_id", "association_kind",
            },
            "table": {
                "source_anchor", "story_index", "source_rows", "translated_rows",
                "translation_partial", "success_cell_count", "fallback_cell_count",
            },
            "equation": {"source_anchor", "story_index", "formula"},
            "image": {"source_anchor", "story_index", "image"},
        }
        local_required = {
            "title": {"source_anchor", "story_index", "level"},
            "paragraph": {"source_anchor", "story_index"},
            "caption": {
                "source_anchor", "story_index", "associated_source_id", "association_kind",
            },
            "footnote": {"source_anchor", "story_index"},
            "table": {"source_anchor", "story_index", "source_rows"},
            "equation": {"source_anchor", "story_index", "formula"},
            "image": {"source_anchor", "story_index", "image"},
        }
        for item in raw_units:
            if not isinstance(item, dict):
                raise ValueError
            status = item.get("translation_status")
            if status not in _MANIFEST_STATUSES:
                raise ValueError
            if source_kind in {"docx", "doc"} and status not in {"success", "failed", "fallback", "skipped"}:
                raise ValueError
            unit_type = item.get("type")
            if unit_type not in _MANIFEST_TYPES or type(item.get("order")) is not int:
                raise ValueError
            raw_structured = item.get("structured_content")
            if source_kind in {"docx", "doc"}:
                if unit_type not in local_allowed or not isinstance(raw_structured, dict):
                    raise ValueError
                raw_keys = set(raw_structured)
                required = set(local_required[unit_type])
                if unit_type == "table" and item.get("translation_status") == "success":
                    required.add("translated_rows")
                if not required <= raw_keys or not raw_keys <= local_allowed[unit_type]:
                    raise ValueError
            warnings = _manifest_strings(item.get("warnings", []), maximum=20, item_maximum=512)
            source = _manifest_string(item.get("source_content"))
            translated = _manifest_string(item.get("translated_content", ""))
            # A failed unit must never masquerade as a successful translation.
            if status != "success":
                translated = ""
            asset = _safe_relative_path(item.get("asset_ref"))
            structured = _manifest_structured(item.get("structured_content"), page_count)
            partial_fields = {
                "translation_partial", "success_cell_count", "fallback_cell_count",
            }
            if source_kind == "pdf" and partial_fields & set(structured):
                raise ValueError
            if source_kind in {"docx", "doc"} and unit_type == "table":
                present_partial_fields = partial_fields & set(structured)
                if present_partial_fields:
                    if present_partial_fields != partial_fields or status != "success":
                        raise ValueError
                    partial = structured["translation_partial"]
                    success_count = structured["success_cell_count"]
                    fallback_count = structured["fallback_cell_count"]
                    source_rows = structured.get("source_rows")
                    translated_rows = structured.get("translated_rows")
                    cell_count = (
                        sum(len(row) for row in source_rows)
                        if isinstance(source_rows, list) else -1
                    )
                    same_shape = (
                        isinstance(translated_rows, list)
                        and [len(row) for row in translated_rows]
                        == [len(row) for row in source_rows]
                    )
                    unchanged_count = (
                        sum(
                            source_cell == translated_cell
                            for source_row, translated_row in zip(
                                source_rows, translated_rows
                            )
                            for source_cell, translated_cell in zip(
                                source_row, translated_row
                            )
                        )
                        if same_shape else -1
                    )
                    expected_warning = (
                        f"表格有 {fallback_count} 个单元格未翻译，已保留原文"
                    )
                    if (
                        partial is not True
                        or fallback_count <= 0
                        or success_count + fallback_count > cell_count
                        or fallback_count > unchanged_count
                        or warnings != [expected_warning]
                    ):
                        raise ValueError
                elif status == "success" and warnings:
                    raise ValueError
            if source_kind in {"docx", "doc"} and unit_type == "image":
                image = structured.get("image", {})
                suffix = Path(asset).suffix.casefold()
                expected_media = _IMAGE_MEDIA_TYPES.get(suffix)
                if (
                    not expected_media or image.get("media_type") != expected_media
                    or asset != f"assets/{image.get('sha256', '')}{suffix}"
                ):
                    raise ValueError
            if status != "success":
                for key in ("translated_rows", "translated_caption", "translated_footnote"):
                    structured.pop(key, None)
            unit_id = _manifest_string(item.get("id"), maximum=256)
            if (
                not unit_id or unit_id in unit_ids
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", unit_id) is None
            ):
                raise ValueError
            unit_ids.add(unit_id)
            unit = {
                "id": unit_id, "type": unit_type,
                "order": item["order"], "source_pages": _manifest_pages(item.get("source_pages"), page_count),
                "bbox": _manifest_bbox(item.get("bbox")), "source_content": source,
                "translated_content": translated, "translation_status": status, "warnings": warnings,
                "asset_ref": (
                    f"/api/documents/{quote(document_id, safe='')}/assets/{quote(version_id, safe='')}/{quote(asset, safe='/')}"
                    if asset else ""
                ),
                "structured_content": structured,
            }
            units.append(unit)
        for unit in units:
            structured = unit["structured_content"]
            associated = structured.get("associated_source_id")
            association_kind = structured.get("association_kind")
            if associated is not None and (
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", associated) is None
            ):
                raise ValueError
            if source_kind in {"docx", "doc"} and unit["type"] == "caption":
                target = next((candidate for candidate in units if candidate["id"] == associated), None)
                if association_kind != "content_unit" or not target or target["type"] != "image":
                    raise ValueError
            elif associated is not None:
                if association_kind == "content_unit" and associated not in unit_ids:
                    raise ValueError
                if association_kind not in {"content_unit", "story_reference"}:
                    raise ValueError
            elif association_kind is not None:
                raise ValueError
            if source_kind in {"docx", "doc"}:
                if structured.get("story_index") != unit["order"]:
                    raise ValueError
                if unit["type"] == "equation" and (
                    structured.get("formula", {}).get("display_text") != unit["source_content"]
                ):
                    raise ValueError
                if unit["type"] == "image" and (
                    "image" not in structured or not unit["asset_ref"] or unit["source_content"]
                ):
                    raise ValueError
                if unit["type"] == "table" and "source_rows" not in structured:
                    raise ValueError
                if unit["type"] == "footnote" and associated is not None and association_kind != "story_reference":
                    raise ValueError
                if unit["type"] in {"image", "equation"}:
                    if unit["translation_status"] != "skipped":
                        raise ValueError
                if unit["type"] != "image" and unit["asset_ref"]:
                    raise ValueError
                if unit["type"] not in {"image", "table"} and not unit["source_content"].strip():
                    raise ValueError
        output = {
            "schema_version": 1, "engine": engine, "source_kind": source_kind, "page_count": page_count,
            "failed_pages": list(dict.fromkeys(failed_pages)), "units": units,
        }
        if pipeline_version is not None:
            output["pipeline_version"] = pipeline_version
        return output
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise _reader_not_found() from None
    finally:
        if owned_fd is not None:
            try:
                os.close(owned_fd)
            except OSError:
                pass


_READER_TRANSLATION_STATUSES = {
    "pending", "translated", "not_required", "warning", "done", "source_fallback", "failed",
}
_READER_STRUCTURED_LISTS = {
    "items", "translated_items", "caption", "translated_caption", "footnote",
    "translated_footnote",
}
_READER_STRUCTURED_ROWS = {"rows", "translated_rows"}


def _public_reader_payload(ir: DocumentIR) -> dict:
    pages = []
    for page in ir.pages:
        status = page.parse_status if page.parse_status in {"parsed", "partial", "failed"} else "parsed"
        raw_disposition = getattr(page, "translation_disposition", "")
        disposition = (
            raw_disposition
            if isinstance(raw_disposition, str)
            and raw_disposition in PAGE_TRANSLATION_DISPOSITIONS
            else "translated"
        )
        if disposition == "image_only_skipped":
            warnings = ["本页仅包含图片内容，按当前文本翻译模式未翻译"]
        elif status == "failed" or disposition == "parse_failed":
            warnings = ["本页未提取到有效内容，当前显示原始页面，未翻译"]
        elif status == "partial":
            warnings = ["本页未完整解析，部分内容已保留原文"]
        elif page.warnings:
            warnings = ["本页包含需复核内容"]
        else:
            warnings = []
        pages.append({
            "index": max(0, _reader_int(page.index)),
            "width": _reader_number(page.width),
            "height": _reader_number(page.height),
            "parse_status": status,
            "translation_disposition": disposition,
            "warnings": warnings,
        })

    blocks = []
    for block in ir.blocks:
        structured_content = _public_reader_structured(block.structured_content)
        status = (
            block.translation_status
            if block.translation_status in _READER_TRANSLATION_STATUSES
            else "warning"
        )
        confidence_level = (
            block.confidence_level
            if block.confidence_level in {"high", "medium", "low", "failed"}
            else "low"
        )
        source_fallback = (
            status in {"source_fallback", "failed"}
            or "翻译失败，已保留原文" in block.warnings
        )
        if structured_content.get("unparsed_page"):
            warnings = ["本页未提取到有效内容，当前显示原始页面，未翻译"]
        elif source_fallback:
            warnings = ["翻译未完整完成，已保留原文"]
        elif status == "warning" or block.warnings:
            warnings = ["该内容可能不完整，请复核"]
        else:
            warnings = []
        bbox = [_reader_number(value) for value in list(block.bbox or [])[:4]]
        bbox.extend([0] * (4 - len(bbox)))
        blocks.append({
            "id": str(block.id or ""),
            "type": str(block.type or "paragraph"),
            "page": max(0, _reader_int(block.page)),
            "order": _reader_int(block.order),
            "bbox": bbox,
            "source_content": _reader_text(block.source_content),
            "translation": _reader_text(block.translation),
            "translation_status": status,
            "confidence_level": confidence_level,
            "warnings": warnings,
            "asset_ref": _public_reader_asset_ref(block.asset_ref),
            "structured_content": structured_content,
        })
    return {
        "page_count": max(0, _reader_int(ir.page_count)),
        "pages": pages,
        "blocks": blocks,
    }


def _reader_number(value) -> int | float:
    if isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number):
        return 0
    return int(number) if number.is_integer() else number


def _reader_int(value) -> int:
    number = _reader_number(value)
    return int(number) if isinstance(number, (int, float)) else 0


def _reader_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return ""


def _reader_text_list(value) -> list:
    if not isinstance(value, (list, tuple)):
        return []
    return [_reader_text(item) for item in value if isinstance(item, (str, int, float, bool))]


def _public_reader_structured(value) -> dict:
    source = value if isinstance(value, dict) else {}
    result = {
        key: _reader_text_list(source.get(key))
        for key in _READER_STRUCTURED_LISTS if key in source
    }
    for key in _READER_STRUCTURED_ROWS:
        if key not in source:
            continue
        rows = source.get(key)
        result[key] = [
            _reader_text_list(row) for row in rows
            if isinstance(row, (list, tuple))
        ] if isinstance(rows, (list, tuple)) else []
    if "unparsed_page" in source:
        result["unparsed_page"] = bool(source.get("unparsed_page"))
    if "image_only_page" in source:
        result["image_only_page"] = bool(source.get("image_only_page"))
    if "level" in source:
        result["level"] = min(9, max(1, _reader_int(source.get("level")) or 1))
    return result


def _public_reader_asset_ref(value) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    path = Path(raw)
    if (
        not raw or path.is_absolute() or ".." in path.parts
        or path.parts[:1] not in {("assets",), ("images",)}
    ):
        return ""
    return path.as_posix()


def _public_page_summary(value) -> dict:
    if not isinstance(value, dict) or not value:
        return {}

    def integer(raw, *, positive: bool = False) -> int | None:
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            number = raw
        elif isinstance(raw, float):
            if not raw.is_integer():
                return None
            number = int(raw)
        elif isinstance(raw, str):
            text = raw.strip()
            if not text or not text.lstrip("+").isdigit():
                return None
            number = int(text)
        else:
            return None
        if positive and number <= 0:
            return None
        if not positive and number < 0:
            return None
        return number

    def pages(raw) -> list[int]:
        if not isinstance(raw, (list, tuple)):
            return []
        result = []
        for item in raw:
            page = integer(item, positive=True)
            if page is not None and page not in result:
                result.append(page)
        return result

    return {
        "total": integer(value.get("total")) or 0,
        "parsed": pages(value.get("parsed")),
        "partial": pages(value.get("partial")),
        "failed": pages(value.get("failed")),
    }


def _attach_image_urls(payload: dict, version: TranslationVersion, document_id: str) -> None:
    if not version.package_manifest_path:
        return
    try:
        manifest_path, manifest = _load_verified_manifest(version.package_manifest_path)
        images_dir = _manifest_export_path(manifest_path, manifest, "images")
        mapping = json.loads((images_dir / "image-map.json").read_text(encoding="utf-8"))
    except (HTTPException, OSError, ValueError, json.JSONDecodeError):
        return
    records = {
        str(item.get("block_id")): item for item in mapping.get("images", [])
        if isinstance(item, dict) and item.get("block_id")
    }
    for block in payload.get("blocks", []):
        if not isinstance(block, dict) or block.get("id") not in records:
            continue
        record = records[block["id"]]
        structured = block.setdefault("structured_content", {})
        relative = _public_package_asset_name(record.get("original"))
        if relative:
            structured["original_image_url"] = (
                f"/api/documents/{document_id}/package-assets/{version.id}/"
                f"{quote(relative, safe='/')}"
            )


def _public_package_asset_name(value) -> str:
    raw = str(value or "").strip()
    path = Path(raw)
    if not raw or "\\" in raw or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        return ""
    return path.as_posix()


@router.get("/api/documents/{document_id}/package-assets/{version_id}/{name:path}")
async def package_image_asset(
    document_id: str, version_id: str, name: str,
    db: Session = Depends(get_db), user: User = Depends(current_user),
):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or version.status != "done" or version.deleted_at is not None:
        raise HTTPException(404, "图片资源不存在")
    manifest_path, manifest = _load_verified_manifest(version.package_manifest_path)
    images_dir = _manifest_export_path(manifest_path, manifest, "images")
    try:
        mapping = json.loads((images_dir / "image-map.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        raise HTTPException(404, "图片资源不存在") from None
    allowed = {
        str(item.get(field))
        for item in mapping.get("images", []) if isinstance(item, dict)
        for field in ("original", "translated") if item.get(field)
    }
    if name not in allowed:
        raise HTTPException(404, "图片资源不存在")
    try:
        path = (images_dir / name).resolve(strict=True)
        path.relative_to(images_dir.resolve(strict=True))
    except (OSError, ValueError):
        raise HTTPException(404, "图片资源不存在") from None
    return FileResponse(path)


@router.get("/api/documents/{document_id}/source")
async def source_document(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    path = Path(asset.storage_path) if asset and asset.storage_path else None
    if not path or not path.is_file():
        raise HTTPException(404, "原文件已被物理清理")
    db.add(AuditEvent(actor_id=user.id, action="source_view", asset_id=doc.asset_id))
    media = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc": "application/msword",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
        ".markdown": "text/markdown; charset=utf-8",
    }.get(asset.suffix, "application/octet-stream")
    return FileResponse(path, media_type=media, filename=Path(doc.filename).name,
                        content_disposition_type="inline" if asset.suffix == ".pdf" else "attachment")


def _open_controlled_version_file(path_value: str, root: Path) -> tuple[int, int]:
    """Open a regular file below root without following a final symlink."""
    if not path_value:
        raise HTTPException(404, "译文文件不存在")
    unresolved = Path(path_value)
    try:
        current = Path(os.path.abspath(root))
        while True:
            if current.is_symlink():
                raise ValueError
            if current.parent == current:
                break
            current = current.parent
        root_resolved = root.resolve(strict=True)
        path = unresolved.resolve(strict=True)
        path.relative_to(root_resolved)
    except (OSError, ValueError):
        raise HTTPException(404, "译文文件不存在") from None
    current = root_resolved
    for part in path.relative_to(root_resolved).parts:
        current = current / part
        try:
            if current.is_symlink():
                raise HTTPException(404, "译文文件不存在")
        except OSError:
            raise HTTPException(404, "译文文件不存在") from None
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            os.close(descriptor)
            raise HTTPException(404, "译文文件不存在")
        return descriptor, info.st_size
    except HTTPException:
        raise
    except OSError:
        raise HTTPException(404, "译文文件不存在") from None


def _download_response(descriptor: int, size: int, filename: str, media_type: str) -> StreamingResponse:
    def body():
        with os.fdopen(descriptor, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                yield chunk

    ascii_fallback = "translated" + Path(filename).suffix.lower()
    disposition = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"
    return StreamingResponse(body(), media_type=media_type, headers={
        "Content-Disposition": disposition, "Content-Length": str(size),
        "X-Content-Type-Options": "nosniff",
    })


def _resolve_version_download(
    doc: UserDocument, version: TranslationVersion | None, asset: Asset | None,
) -> tuple[int, int, str, str]:
    if (
        not version or not asset or version.asset_id != doc.asset_id
        or asset.id != doc.asset_id or version.deleted_at is not None
    ):
        raise HTTPException(404, "翻译版本不存在")
    if version.status != "done":
        raise HTTPException(409, "翻译尚未完成")
    manifest_path, _ = _load_verified_manifest(version.package_manifest_path)
    path = Path(version.output_path)
    if not verify_zip_against_manifest(path, manifest_path).ok:
        raise HTTPException(409, "结果包校验失败，请重新生成")
    descriptor, size = _open_controlled_version_file(str(path), manifest_path.parent)
    return descriptor, size, f"{Path(doc.filename).stem}_完整翻译结果包.zip", "application/zip"


@router.get("/api/documents/{document_id}/translations/{version_id}/download")
async def download_translation(document_id: str, version_id: str,
                               db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    asset = db.get(Asset, doc.asset_id)
    descriptor, size, filename, media = _resolve_version_download(doc, version, asset)
    db.add(AuditEvent(actor_id=user.id, action="translation_download", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id}))
    return _download_response(descriptor, size, filename, media)


@router.get("/api/documents/{document_id}/assets/{version_id}/{name:path}")
async def reader_asset(document_id: str, version_id: str, name: str,
                       db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or version.status != "done" or version.deleted_at is not None or not version.translated_ir_path:
        raise HTTPException(404, "资源不存在")
    stats = version.stats if isinstance(version.stats, dict) else {}
    try:
        root = _trusted_version_root(version.translated_ir_path)
        version_fd = open_trusted_version_dir(root)
        relative = _safe_relative_path(name)
        if not relative or relative.split("/")[0] not in {"assets", "images"} or Path(relative).suffix.lower() not in _IMAGE_MEDIA_TYPES:
            raise ValueError
        if "comparison_manifest" in stats:
            manifest_name = _manifest_artifact_name(stats.get("comparison_manifest"))
            if not manifest_name:
                raise ValueError
            manifest_fd, _ = open_trusted_version_file_at(version_fd, manifest_name)
            asset = db.get(Asset, doc.asset_id)
            if not asset:
                raise ValueError
            payload = public_comparison_manifest(
                manifest_fd, doc.id, version.id,
                expected_source_kind=asset.suffix.removeprefix(".").casefold(),
            )
            expected = f"/api/documents/{quote(doc.id, safe='')}/assets/{quote(version.id, safe='')}/{quote(relative, safe='/')}"
            if expected not in {str(unit.get("asset_ref") or "") for unit in payload["units"]}:
                raise ValueError
        else:
            ir = _public_reader_payload(DocumentIR.load(Path(version.translated_ir_path)))
            if relative not in {str(block.get("asset_ref") or "") for block in ir["blocks"]}:
                raise ValueError
        descriptor, size = open_trusted_version_file_at(version_fd, relative)
    except (HTTPException, OSError, ValueError):
        raise HTTPException(404, "资源不存在") from None
    finally:
        if "version_fd" in locals():
            try: os.close(version_fd)
            except OSError: pass
    return _reader_asset_response(descriptor, size, _IMAGE_MEDIA_TYPES[Path(relative).suffix.lower()])


def _reader_asset_response(descriptor: int, size: int, media_type: str) -> StreamingResponse:
    def body():
        with os.fdopen(descriptor, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                yield chunk
    return StreamingResponse(body(), media_type=media_type, headers={"Content-Length": str(size), "X-Content-Type-Options": "nosniff"})


@router.get("/api/documents/{document_id}/exports/{version_id}/pdf")
async def download_pdf(document_id: str, version_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or version.status != "done" or version.deleted_at is not None:
        raise HTTPException(404, "翻译版本不存在")
    manifest_path, manifest = _load_verified_manifest(version.package_manifest_path)
    path = _manifest_export_path(manifest_path, manifest, "layout_pdf")
    descriptor, size = _open_controlled_version_file(str(path), manifest_path.parent)
    filename, media = f"{Path(doc.filename).stem}_中文.pdf", "application/pdf"
    db.add(AuditEvent(actor_id=user.id, action="download_pdf", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id}))
    return _download_response(descriptor, size, filename, media)


@router.get("/api/documents/{document_id}/exports/{version_id}/{export_role}")
async def download_export(
    document_id: str, version_id: str, export_role: str,
    db: Session = Depends(get_db), user: User = Depends(current_user),
):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if (
        not version or version.asset_id != doc.asset_id or version.deleted_at is not None
        or version.status != "done"
    ):
        raise HTTPException(404, "翻译版本不存在")
    manifest_path, manifest = _load_verified_manifest(version.package_manifest_path)
    if export_role == "package":
        path = Path(version.output_path)
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(manifest_path.parent.resolve(strict=True))
            if path.is_symlink():
                raise ValueError
            path = resolved
        except (OSError, ValueError):
            raise HTTPException(409, "结果包路径异常") from None
        if not verify_zip_against_manifest(path, manifest_path).ok:
            raise HTTPException(409, "结果包校验失败，请重新生成")
        media = "application/zip"
    else:
        role = EXPORT_ROLES.get(export_role)
        if role is None:
            raise HTTPException(404, "下载类型不存在")
        path = _manifest_export_path(manifest_path, manifest, role)
        if export_role == "images":
            path = path / "图片对照.zip"
        media = {
            "layout-pdf": "application/pdf",
            "reader-pdf": "application/pdf",
            "word": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "images": "application/zip",
            "quality-html": "text/html; charset=utf-8",
            "quality-json": "application/json; charset=utf-8",
            "markdown": "text/markdown; charset=utf-8",
        }[export_role]
    if not path.is_file():
        raise HTTPException(404, "结果文件不存在")
    db.add(AuditEvent(
        actor_id=user.id, action="translation_export_download", asset_id=doc.asset_id,
        metadata_json={"version_id": version.id, "role": export_role},
    ))
    return FileResponse(
        path, media_type=media,
        filename=_download_name(doc.filename, export_role, path),
    )


def _load_verified_manifest(path_value: str) -> tuple[Path, dict]:
    if not path_value:
        raise HTTPException(404, "结果包尚未生成")
    path = Path(path_value)
    verification = verify_manifest(path)
    if not verification.ok:
        raise HTTPException(409, "结果包校验失败，请重新生成")
    try:
        return path.resolve(strict=True), json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        raise HTTPException(409, "结果包校验失败，请重新生成") from None


def _manifest_export_path(manifest_path: Path, manifest: dict, role: str) -> Path:
    record = next((
        item for item in manifest.get("artifacts", [])
        if isinstance(item, dict) and item.get("role") == role
    ), None)
    if not record:
        raise HTTPException(404, "结果文件不存在")
    relative = Path(str(record.get("path") or ""))
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(409, "结果包路径异常")
    root = manifest_path.parent.resolve(strict=True)
    try:
        path = (root / relative).resolve(strict=True)
        path.relative_to(root)
    except (OSError, ValueError):
        raise HTTPException(409, "结果包路径异常") from None
    return path


def _download_name(filename: str, role: str, path: Path) -> str:
    stem = Path(filename).stem
    labels = {
        "package": "完整翻译结果包", "layout-pdf": "固定版中文",
        "reader-pdf": "完整阅读版", "word": "可编辑中文版",
        "images": "图片对照", "quality-html": "质量报告",
        "quality-json": "质量数据",
        "markdown": "中文译文",
    }
    return f"{stem}_{labels.get(role, '翻译结果')}{path.suffix}"


@router.post("/api/documents/{document_id}/exports")
async def create_export(document_id: str, body: dict, db: Session = Depends(get_db),
                        user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, str(body.get("version_id") or ""))
    if not version or version.asset_id != doc.asset_id or version.status != "done":
        raise HTTPException(404, "翻译版本不存在")
    if not version.pdf_path or not Path(version.pdf_path).is_file():
        raise HTTPException(409, "PDF导出尚未生成，可重试该翻译任务")
    db.add(AuditEvent(actor_id=user.id, action="export_request", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id, "format": "pdf"}))
    return {"status": "done", "format": "pdf",
            "url": f"/api/documents/{doc.id}/exports/{version.id}/pdf"}


@router.get("/api/documents/{document_id}/reading-state")
async def get_reading_state(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    state = db.scalar(select(ReadingState).where(ReadingState.user_id == user.id, ReadingState.asset_id == doc.asset_id))
    return {"progress": state.progress, "anchor": state.anchor, "bookmarks": state.bookmarks, "version_id": state.version_id} if state else {}


@router.put("/api/documents/{document_id}/reading-state")
async def save_reading_state(document_id: str, body: dict, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    state = db.scalar(select(ReadingState).where(ReadingState.user_id == user.id, ReadingState.asset_id == doc.asset_id))
    if not state:
        state = ReadingState(user_id=user.id, asset_id=doc.asset_id)
        db.add(state)
    state.progress = max(0.0, min(1.0, float(body.get("progress", 0))))
    state.anchor = str(body.get("anchor", ""))[:255]
    state.bookmarks = list(body.get("bookmarks", []))[:500]
    state.version_id = body.get("version_id")
    return {"ok": True}


def _version(v: TranslationVersion | None) -> dict | None:
    if not v:
        return None
    stats = v.stats if isinstance(v.stats, dict) else {}
    count_fields = (
        "total", "failed", "total_visible_paragraphs", "translatable_segments",
        "translated_paragraphs", "failed_paragraphs", "translated_segments",
        "failed_segments", "skipped_paragraphs", "english_residual_paragraph_count",
        "low_confidence_paragraph_count", "term_issue_count", "textbox_count",
        "image_relationship_count", "section_break_count", "page_break_count",
        "fallback_count",
        "conflict_count", "adjudicated_count", "translated_blocks",
    )
    public_stats = {
        key: stats[key] for key in count_fields
        if type(stats.get(key)) is int and stats[key] >= 0
    }
    if stats.get("export_error"):
        public_stats["export_failed"] = True
    events = stats.get("fallback_events") if isinstance(stats.get("fallback_events"), list) else []
    public_stats["fallback_events"] = [
        {
            key: event[key]
            for key in ("service", "capability", "fallback", "page")
            if key in event and isinstance(event[key], (str, int))
        }
        for event in events[:100]
        if isinstance(event, dict)
    ]
    for section, allowed in (
        ("render_check", ("status", "pages", "reason")),
        ("domain", ("industry", "disciplines", "document_type", "confidence", "evidence_count")),
    ):
        source = stats.get(section) if isinstance(stats.get(section), dict) else {}
        public_stats[section] = {
            key: source[key] for key in allowed
            if isinstance(source.get(key), (str, int, float, bool, list))
        }
    quality_level = stats.get("quality_level")
    if quality_level in {"可靠", "可用，建议抽查", "存在风险"}:
        public_stats["quality_level"] = quality_level
    coverage = stats.get("translation_coverage")
    if isinstance(coverage, (int, float)) and 0 <= coverage <= 1:
        public_stats["translation_coverage"] = float(coverage)
    package_ready = _package_ready(v)
    artifact_roles = []
    if package_ready:
        try:
            manifest = json.loads(Path(v.package_manifest_path).read_text(encoding="utf-8"))
            artifact_roles = sorted(
                str(item["role"]) for item in manifest.get("artifacts", [])
                if isinstance(item, dict) and item.get("role") in set(EXPORT_ROLES.values()) | {"source"}
            )
        except (OSError, ValueError, json.JSONDecodeError):
            package_ready = False
    return {"id": v.id, "status": v.status, "created_at": v.created_at.isoformat(),
            "stats": public_stats, "error": "翻译失败，请联系管理员查看任务记录" if v.error else "",
            "parser_version": v.parser_version,
            "pdf_ready": bool(v.pdf_path), "download_ready": bool(v.output_path or v.pdf_path),
            "package_ready": package_ready, "artifact_roles": artifact_roles}


def _package_ready(version: TranslationVersion) -> bool:
    if not version.package_manifest_path or not version.output_path:
        return False
    try:
        return (
            bool((version.stats or {}).get("package_verified"))
            and Path(version.package_manifest_path).is_file()
            and Path(version.output_path).is_file()
        )
    except (OSError, ValueError):
        return False


@router.get("/api/admin/documents", dependencies=[Depends(current_admin)])
async def admin_documents(db: Session = Depends(get_db)):
    assets = db.scalars(select(Asset).order_by(Asset.created_at.desc()).limit(500)).all()
    rows = []
    for asset in assets:
        docs = db.scalars(select(UserDocument).where(UserDocument.asset_id == asset.id)).all()
        versions = db.scalars(select(TranslationVersion).where(TranslationVersion.asset_id == asset.id)).all()
        rows.append({
            "asset_id": asset.id, "sha256_short": asset.sha256[:12], "size_bytes": asset.size_bytes,
            "created_at": asset.created_at.isoformat(), "purge_after": asset.purge_after.isoformat() if asset.purge_after else None,
            "uploads": [{"document_id": d.id, "filename": d.filename, "username": d.user.username,
                         "uploaded_at": d.created_at.isoformat(), "deleted": d.deleted_at is not None} for d in docs],
            "translation_count": len(versions),
        })
    return {"assets": rows}


def _term_text(value, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(400, f"{field} 必须是非空字符串")
    value = value.strip()
    if len(value) > limit:
        raise HTTPException(400, f"{field} 最长为 {limit} 个字符")
    return value


def _public_term(term: TermMemory) -> dict:
    """Expose aggregate term evidence only; never source business context."""
    return {
        "id": term.id, "source": term.source, "target": term.target,
        "discipline": term.discipline, "category": term.category,
        "confidence": term.confidence, "usage_count": term.usage_count,
        "conflict_count": term.conflict_count, "has_conflict": term.conflict_count > 0,
        "locked": term.locked, "updated_at": term.updated_at.isoformat(),
    }


def _term_query(search: str = "", discipline: str = ""):
    statement = select(TermMemory)
    if discipline:
        statement = statement.where(TermMemory.discipline == _term_text(
            discipline, "discipline", MAX_DISCIPLINE_LENGTH,
        ))
    if search:
        search = _term_text(search, "search", MAX_SOURCE_LENGTH)
        statement = statement.where(or_(
            TermMemory.source_key.contains(normalize_term_source(search)),
            TermMemory.target.contains(search),
        ))
    return statement


@router.get("/api/admin/term-memory", dependencies=[Depends(current_admin)])
async def admin_list_term_memory(
    search: str = "", discipline: str = "", limit: int = 50, offset: int = 0,
    db: Session = Depends(get_db),
):
    if not 1 <= limit <= MAX_RESULT_LIMIT or offset < 0:
        raise HTTPException(400, "分页参数无效")
    query = _term_query(search, discipline)
    count = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    terms = db.scalars(query.order_by(
        (TermMemory.conflict_count > 0).desc(), TermMemory.locked.desc(),
        TermMemory.conflict_count.desc(), TermMemory.usage_count.desc(),
        TermMemory.updated_at.desc(), TermMemory.id.asc(),
    ).offset(offset).limit(limit)).all()
    return {"terms": [_public_term(term) for term in terms], "count": count,
            "limit": limit, "offset": offset}


def _term_write_error(err: Exception) -> HTTPException:
    if isinstance(err, (DuplicateTermError, ConcurrentTermChangeError)):
        return HTTPException(409, str(err))
    return HTTPException(400, str(err))


@router.post("/api/admin/term-memory", status_code=201)
async def admin_create_term_memory(
    body: dict, db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    try:
        term = create_locked_term(
            db, source=body.get("source"), target=body.get("target"),
            discipline=body.get("discipline", "process"),
            category=body.get("category", "other"), created_by_id=admin.id,
        )
    except (ValueError, RuntimeError) as err:
        raise _term_write_error(err) from err
    db.add(AuditEvent(actor_id=admin.id, action="term_create",
                      metadata_json={"term_id": term.id, "locked": True}))
    return {"term": _public_term(term)}


def _require_term(db: Session, term_id: str) -> TermMemory:
    term = db.get(TermMemory, term_id)
    if not term:
        raise HTTPException(404, "术语不存在")
    return term


@router.put("/api/admin/term-memory/{term_id}")
async def admin_update_term_memory(
    term_id: str, body: dict, db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    allowed = {"source", "target", "discipline", "category"}
    if not body or set(body) - allowed:
        raise HTTPException(400, "更新字段无效")
    try:
        term = update_managed_term(db, term_id, **body)
    except (ValueError, RuntimeError) as err:
        raise _term_write_error(err) from err
    if term is None:
        raise HTTPException(404, "术语不存在")
    db.add(AuditEvent(actor_id=admin.id, action="term_update",
                      metadata_json={"term_id": term.id, "fields": sorted(body)}))
    return {"term": _public_term(term)}


@router.put("/api/admin/term-memory/{term_id}/lock")
async def admin_lock_term_memory(
    term_id: str, body: dict, db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    if type(body.get("locked")) is not bool:
        raise HTTPException(400, "locked 必须是布尔值")
    term = _require_term(db, term_id)
    term.locked = body["locked"]
    term.updated_at = utcnow()
    db.add(AuditEvent(actor_id=admin.id, action="term_lock",
                      metadata_json={"term_id": term.id, "locked": term.locked}))
    return {"term": _public_term(term)}


@router.delete("/api/admin/term-memory/{term_id}")
async def admin_delete_term_memory(
    term_id: str, db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    try:
        term = delete_managed_term(db, term_id)
    except (ValueError, RuntimeError) as err:
        raise _term_write_error(err) from err
    if term is None:
        raise HTTPException(404, "术语不存在")
    db.add(AuditEvent(actor_id=admin.id, action="term_delete",
                      metadata_json={"term_id": term.id, "locked": term.locked}))
    return {"ok": True}


async def _term_import_path(file: UploadFile) -> Path:
    if Path(file.filename or "").suffix.lower() != ".xlsx":
        raise HTTPException(400, "请上传 .xlsx 文件")
    limit = settings.max_upload_mb * 1024 * 1024
    handle = tempfile.NamedTemporaryFile(prefix="term-import-", suffix=".xlsx", delete=False)
    path = Path(handle.name)
    total = 0
    try:
        with handle:
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > limit:
                    raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MB 上限")
                handle.write(chunk)
        if total == 0:
            raise HTTPException(400, "上传文件为空")
        await asyncio.to_thread(scan_workbook, path)
        return path
    except HTTPException:
        path.unlink(missing_ok=True)
        raise
    except Exception as err:
        path.unlink(missing_ok=True)
        raise HTTPException(400, "文件不是有效且受支持的 XLSX 工作簿") from err
    finally:
        await file.close()


@router.post("/api/admin/term-memory/import")
async def admin_import_term_memory(
    file: UploadFile = File(...), discipline: str = "process",
    db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    from openpyxl import load_workbook

    discipline = _term_text(discipline, "discipline", MAX_DISCIPLINE_LENGTH)
    path = await _term_import_path(file)
    created = conflicts = 0
    try:
        book = load_workbook(path, read_only=True, data_only=False)
        if len(book.worksheets) != 1:
            raise HTTPException(400, "术语表必须且只能包含一个工作表")
        sheet = book.active
        if sheet.max_row > _TERM_IMPORT_LIMIT + 1:
            raise HTTPException(400, f"一次最多导入 {_TERM_IMPORT_LIMIT} 条术语")
        if sheet.max_column > 2:
            raise HTTPException(400, "术语表必须只有英文、中文两列")
        values = []
        for row in sheet.iter_rows(max_col=2):
            if any(cell.data_type == "f" for cell in row):
                raise HTTPException(400, "术语表不得包含公式")
            value_row = [cell.value for cell in row]
            if any(value not in (None, "") for value in value_row):
                values.append(value_row)
            if len(values) > _TERM_IMPORT_LIMIT + 1:
                raise HTTPException(400, f"一次最多导入 {_TERM_IMPORT_LIMIT} 条术语")
        if not values:
            raise HTTPException(400, "术语表为空")
        if values and tuple(str(v or "").strip() for v in values[0][:2]) in {
            ("英文", "中文"), ("source", "target"), ("English", "Chinese"),
        }:
            values = values[1:]
        if len(values) > _TERM_IMPORT_LIMIT:
            raise HTTPException(400, f"一次最多导入 {_TERM_IMPORT_LIMIT} 条术语")
        entries = []
        for row in values:
            if len(row) < 2 or any(value not in (None, "") for value in row[2:]):
                raise HTTPException(400, "术语表必须只有英文、中文两列")
            source = _term_text(row[0], "source", MAX_SOURCE_LENGTH)
            target = _term_text(row[1], "target", MAX_TARGET_LENGTH)
            entries.append({"source": source, "target": target,
                            "discipline": discipline, "category": "other"})
        try:
            results = create_locked_terms(
                db, entries, created_by_id=admin.id, ignore_duplicates=True,
            )
        except (ValueError, RuntimeError) as err:
            raise _term_write_error(err) from err
        for term, was_created in results:
            if was_created:
                created += 1
                conflicts += int(term.conflict_count > 0)
                db.add(AuditEvent(actor_id=admin.id, action="term_create",
                                  metadata_json={"term_id": term.id, "locked": True}))
            elif not term.locked:
                term.locked = True
                db.add(AuditEvent(actor_id=admin.id, action="term_lock",
                                  metadata_json={"term_id": term.id, "locked": True,
                                                 "origin": "xlsx_import"}))
        db.flush()
    finally:
        path.unlink(missing_ok=True)
    return {"created": created, "conflicts": conflicts}


def _append_literal_sheet_row(sheet, values: list[str]) -> None:
    """Write exact text values while forcing OOXML string cell semantics."""
    sheet.append(values)
    row_number = sheet.max_row
    for column, value in enumerate(values, start=1):
        cell = sheet.cell(row=row_number, column=column)
        cell.data_type = "s"


@router.get("/api/admin/term-memory/export.xlsx", dependencies=[Depends(current_admin)])
async def admin_export_term_memory(db: Session = Depends(get_db)):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "自动术语记忆"
    _append_literal_sheet_row(sheet, ["英文", "中文"])
    terms = db.scalars(select(TermMemory).order_by(TermMemory.source_key, TermMemory.target)).all()
    for term in terms:
        _append_literal_sheet_row(sheet, [term.source, term.target])
    stream = io.BytesIO()
    book.save(stream)
    stream.seek(0)
    headers = {"Content-Disposition": "attachment; filename=term-memory.xlsx"}
    return StreamingResponse(stream, headers=headers,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@router.post("/api/admin/users/{username}/admin")
async def grant_admin(username: str, db: Session = Depends(get_db), admin: User = Depends(current_admin)):
    target = find_directory_user(db, normalize_username(username))
    if not target:
        raise HTTPException(404, "LDAP中未找到该用户")
    target.is_admin = True
    db.add(AuditEvent(actor_id=admin.id, action="admin_grant", target_user_id=target.id))
    return {"ok": True, "user": {"username": target.username, "display_name": target.display_name,
                                  "is_admin": target.is_admin}}


@router.get("/api/admin/users")
async def admin_search_users(
    search: str = "", db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    del admin
    query = normalize_username(search)
    if len(query) > 255:
        raise HTTPException(400, "用户名过长")
    if query:
        # Exact resolution reaches LDAP through the existing service-account path;
        # local contains matching makes repeated administration convenient.
        try:
            find_directory_user(db, query)
        except Exception as err:
            logging.getLogger("uvicorn.error").info("LDAP管理员搜索失败 type=%s", type(err).__name__)
        statement = select(User).where(or_(
            func.lower(User.username).contains(query),
            func.lower(User.display_name).contains(query),
        ))
    else:
        statement = select(User).where(User.is_admin.is_(True))
    users = db.scalars(statement.order_by(User.username).limit(50)).all()
    bootstrap = set(settings.ldap_admin_users)
    rows = [{
        "username": user.username, "display_name": user.display_name,
        "is_admin": user.is_admin,
        "bootstrap_admin": normalize_username(user.username) in bootstrap,
    } for user in users]
    events = db.scalars(select(AuditEvent).where(
        AuditEvent.action.in_(("admin_grant", "admin_revoke")),
    ).order_by(AuditEvent.created_at.desc()).limit(20)).all()
    user_ids = {value for event in events for value in (event.actor_id, event.target_user_id) if value}
    usernames = {user.id: user.username for user in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
    return {"users": rows, "recent_authorizations": [{
        "action": event.action, "actor_username": usernames.get(event.actor_id, ""),
        "target_username": usernames.get(event.target_user_id, ""),
        "created_at": event.created_at.isoformat(),
    } for event in events]}


@router.delete("/api/admin/users/{username}/admin")
async def revoke_admin(username: str, db: Session = Depends(get_db), admin: User = Depends(current_admin)):
    normalized = normalize_username(username)
    if normalized in settings.ldap_admin_users:
        raise HTTPException(409, "初始管理员不能撤销")
    target = find_directory_user(db, normalized)
    if not target:
        raise HTTPException(404, "LDAP中未找到该用户")
    if normalize_username(target.username) in settings.ldap_admin_users:
        raise HTTPException(409, "初始管理员不能撤销")
    target.is_admin = False
    db.add(AuditEvent(actor_id=admin.id, action="admin_revoke", target_user_id=target.id))
    return {"ok": True, "user": {"username": target.username, "display_name": target.display_name,
                                  "is_admin": target.is_admin}}


@router.get("/api/admin/audit", dependencies=[Depends(current_admin)])
async def admin_audit(db: Session = Depends(get_db)):
    events = db.scalars(select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(1000)).all()
    return {"events": [{"id": e.id, "actor_id": e.actor_id, "action": e.action, "asset_id": e.asset_id,
                        "target_user_id": e.target_user_id, "metadata": e.metadata_json,
                        "created_at": e.created_at.isoformat()} for e in events]}


@router.delete("/api/admin/assets/{asset_id}", dependencies=[Depends(current_admin)])
async def admin_purge_asset(asset_id: str, confirm: bool = False, db: Session = Depends(get_db),
                            admin: User = Depends(current_admin)):
    if not confirm:
        raise HTTPException(400, "物理删除必须显式确认")
    asset = db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "底层资源不存在")
    asset.purge_after = utcnow()
    for doc in db.scalars(select(UserDocument).where(UserDocument.asset_id == asset.id)).all():
        doc.deleted_at = doc.deleted_at or utcnow()
    for grant in db.scalars(select(DocumentGrant).where(DocumentGrant.asset_id == asset.id)).all():
        db.delete(grant)
    db.add(AuditEvent(actor_id=admin.id, action="admin_physical_delete", asset_id=asset.id))
    db.commit()  # phase 1: revoke access while retaining every recoverable path
    if not execute_asset_purge(db, asset):
        raise HTTPException(503, "物理删除未完成，系统将保留路径并可安全重试")
    return {"ok": True}
