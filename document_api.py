"""Authenticated enterprise document library API and pages."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import stat
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import config_store
from config import OUTPUT_DIR, PARSE_DIR, settings
from auth import authenticate, current_admin, current_user, find_directory_user, normalize_username
from core.document_ir import DocumentIR
from core.ooxml_excel import scan_workbook
from core.term_memory import (
    MAX_CATEGORY_LENGTH, MAX_DISCIPLINE_LENGTH, MAX_RESULT_LIMIT, MAX_SOURCE_LENGTH,
    MAX_TARGET_LENGTH, normalize_term_source,
)
from core.versioned_translation import (
    DOCX_PIPELINE_VERSION, DOCX_PROMPT_VERSION, PROMPT_VERSION,
    docx_model_fingerprint, glossary_fingerprint, model_fingerprint,
)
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
    shared_asset_ids = db.scalars(select(DocumentGrant.asset_id).where(DocumentGrant.grantee_id == user.id)).all()
    shared = []
    if shared_asset_ids:
        shared = db.scalars(select(UserDocument).where(
            UserDocument.asset_id.in_(shared_asset_ids), UserDocument.deleted_at.is_(None)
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
    if asset.suffix == ".docx":
        model = docx_model_fingerprint(cfg)
        raw = "|".join([asset.sha256, DOCX_PIPELINE_VERSION, model, glossary, DOCX_PROMPT_VERSION])
    else:
        model = model_fingerprint(cfg)
        raw = "|".join([asset.sha256, "mineru-hybrid-high", model, glossary, PROMPT_VERSION])
    return hashlib.sha256(raw.encode()).hexdigest(), model, glossary


@router.post("/api/documents/{document_id}/translations")
async def create_translation(
    document_id: str, background: BackgroundTasks, force: bool = False,
    db: Session = Depends(get_db), user: User = Depends(current_user),
):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    signature, model_fp, glossary_fp = _provisional_signature(asset)
    # Serialize resurrection of a soft-deleted signature on PostgreSQL.  When
    # no row exists, the unique constraint plus IntegrityError winner path
    # below resolves concurrent inserts.
    existing = db.scalar(select(TranslationVersion).where(
        TranslationVersion.asset_id == asset.id, TranslationVersion.signature == signature,
    ).with_for_update())
    if existing and existing.deleted_at is None and not force and existing.status in {"queued", "running", "done"}:
        db.add(AuditEvent(actor_id=user.id, action="translation_reuse", asset_id=asset.id,
                          metadata_json={"version_id": existing.id}))
        return {"reused": True, "version": _version(existing)}
    resurrect = bool(existing and existing.deleted_at is not None and not force)
    if force or (existing and not resurrect):
        signature = hashlib.sha256(f"{signature}:{user.id}:{new_id()}".encode()).hexdigest()
    if resurrect:
        version = existing
        version.created_by_id, version.created_at = user.id, utcnow()
        version.status, version.deleted_at, version.error = "queued", None, ""
        version.model_fingerprint, version.glossary_version = model_fp, glossary_fp
        version.parser_version = DOCX_PIPELINE_VERSION if asset.suffix == ".docx" else ""
        version.ir_path = version.translated_ir_path = version.pdf_path = version.output_path = ""
        version.stats = {}
    else:
        version = TranslationVersion(
            asset_id=asset.id, created_by_id=user.id, signature=signature, status="queued",
            model_fingerprint=model_fp, glossary_version=glossary_fp,
            parser_version=DOCX_PIPELINE_VERSION if asset.suffix == ".docx" else "",
        )
        db.add(version)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        winner = db.scalar(select(TranslationVersion).where(
            TranslationVersion.asset_id == asset.id,
            TranslationVersion.signature == signature,
        ))
        if winner and winner.deleted_at is None and winner.status in {"queued", "running", "done"}:
            db.add(AuditEvent(actor_id=user.id, action="translation_reuse", asset_id=asset.id,
                              metadata_json={"version_id": winner.id}))
            db.commit()
            return {"reused": True, "version": _version(winner)}
        raise HTTPException(409, "相同翻译版本正在创建，请刷新后重试") from None
    task = create_task(db, kind="document_translation", user_id=user.id, document_id=doc.id, version_id=version.id)
    task.result = {
        "pipeline_version": DOCX_PIPELINE_VERSION if asset.suffix == ".docx" else "mineru-hybrid-high",
        "prompt_version": DOCX_PROMPT_VERSION if asset.suffix == ".docx" else PROMPT_VERSION,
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
        DocumentGrant.asset_id == doc.asset_id, DocumentGrant.grantee_id == target.id
    ))
    if not grant:
        db.add(DocumentGrant(asset_id=doc.asset_id, grantee_id=target.id, granted_by_id=user.id))
    db.add(AuditEvent(actor_id=user.id, action="share", asset_id=doc.asset_id, target_user_id=target.id))
    return {"ok": True, "user": {"username": target.username, "display_name": target.display_name}}


@router.get("/api/documents/{document_id}/shares")
async def list_shares(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id, write=True)
    rows = db.execute(select(DocumentGrant, User).join(User, User.id == DocumentGrant.grantee_id).where(
        DocumentGrant.asset_id == doc.asset_id
    )).all()
    return {"shares": [{"user_id": grant.grantee_id, "username": target.username,
                        "display_name": target.display_name, "created_at": grant.created_at.isoformat()}
                       for grant, target in rows]}


@router.delete("/api/documents/{document_id}/shares/{target_user_id}")
async def revoke_share(document_id: str, target_user_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id, write=True)
    grant = db.scalar(select(DocumentGrant).where(
        DocumentGrant.asset_id == doc.asset_id, DocumentGrant.grantee_id == target_user_id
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
        TranslationVersion.asset_id == doc.asset_id, TranslationVersion.created_by_id == user.id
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
    asset = db.get(Asset, doc.asset_id)
    if asset and asset.suffix == ".docx":
        raise HTTPException(409, "DOCX 翻译保留 Word 版式，请下载译文阅读。")
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or version.status != "done":
        raise HTTPException(404, "翻译版本不存在")
    db.add(AuditEvent(actor_id=user.id, action="reader_open", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id}))
    return _templates(request).TemplateResponse(request, "library_reader.html", {
        "document_id": doc.id, "version_id": version.id, "filename": doc.filename,
        "pdf_ready": bool(version.pdf_path and Path(version.pdf_path).is_file()),
    })


@router.get("/api/documents/{document_id}/read/{version_id}")
async def reader_data(document_id: str, version_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    if asset and asset.suffix == ".docx":
        raise HTTPException(409, "DOCX 不提供网页重排阅读数据，请下载译文。")
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or not version.translated_ir_path:
        raise HTTPException(404, "阅读数据不存在")
    return JSONResponse(DocumentIR.load(Path(version.translated_ir_path)).to_dict())


@router.get("/api/documents/{document_id}/source")
async def source_document(document_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    path = Path(asset.storage_path) if asset and asset.storage_path else None
    if not path or not path.is_file():
        raise HTTPException(404, "原文件已被物理清理")
    db.add(AuditEvent(actor_id=user.id, action="source_view", asset_id=doc.asset_id))
    media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if asset.suffix == ".docx" else "application/pdf"
    return FileResponse(path, media_type=media, filename=Path(doc.filename).name,
                        content_disposition_type="attachment" if asset.suffix == ".docx" else "inline")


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
    if asset.suffix == ".docx":
        root = OUTPUT_DIR / "documents" / asset.id / version.id
        descriptor, size = _open_controlled_version_file(version.output_path, root)
        return descriptor, size, f"{Path(doc.filename).stem}_中文.docx", (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
    if asset.suffix == ".pdf":
        # Never accept another version's artifact merely because it is under
        # the same asset.  Older non-versioned paths are intentionally rejected.
        root = PARSE_DIR / asset.id / "versions" / version.id
        descriptor, size = _open_controlled_version_file(version.pdf_path, root)
        return descriptor, size, f"{Path(doc.filename).stem}_中文.pdf", "application/pdf"
    raise HTTPException(409, "该文档类型暂不支持下载译文")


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
    if not version or version.asset_id != doc.asset_id or not version.translated_ir_path:
        raise HTTPException(404, "资源不存在")
    root = Path(version.translated_ir_path).parent.resolve()
    path = (root / name).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(404, "资源不存在")
    return FileResponse(path)


@router.get("/api/documents/{document_id}/exports/{version_id}/pdf")
async def download_pdf(document_id: str, version_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    if asset and asset.suffix == ".docx":
        raise HTTPException(409, "DOCX 版本请下载 Word 译文。")
    version = db.get(TranslationVersion, version_id)
    descriptor, size, filename, media = _resolve_version_download(doc, version, asset)
    db.add(AuditEvent(actor_id=user.id, action="download_pdf", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id}))
    return _download_response(descriptor, size, filename, media)


@router.post("/api/documents/{document_id}/exports")
async def create_export(document_id: str, body: dict, db: Session = Depends(get_db),
                        user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    if asset and asset.suffix == ".docx":
        raise HTTPException(409, "DOCX 暂不支持 PDF 导出，请下载 Word 译文。")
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
    )
    public_stats = {
        key: stats[key] for key in count_fields
        if type(stats.get(key)) is int and stats[key] >= 0
    }
    if stats.get("export_error"):
        public_stats["export_failed"] = True
    for section, allowed in (
        ("render_check", ("status", "pages", "reason")),
        ("domain", ("industry", "disciplines", "document_type", "confidence", "evidence_count")),
    ):
        source = stats.get(section) if isinstance(stats.get(section), dict) else {}
        public_stats[section] = {
            key: source[key] for key in allowed
            if isinstance(source.get(key), (str, int, float, bool, list))
        }
    return {"id": v.id, "status": v.status, "created_at": v.created_at.isoformat(),
            "stats": public_stats, "error": "翻译失败，请联系管理员查看任务记录" if v.error else "",
            "parser_version": v.parser_version,
            "pdf_ready": bool(v.pdf_path), "download_ready": bool(v.output_path or v.pdf_path)}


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


def _new_locked_term(db: Session, body: dict, admin: User) -> TermMemory:
    source = _term_text(body.get("source"), "source", MAX_SOURCE_LENGTH)
    target = _term_text(body.get("target"), "target", MAX_TARGET_LENGTH)
    discipline = _term_text(body.get("discipline", "process"), "discipline", MAX_DISCIPLINE_LENGTH)
    category = _term_text(body.get("category", "other"), "category", MAX_CATEGORY_LENGTH)
    source_key = normalize_term_source(source)
    if len(source_key) > MAX_SOURCE_LENGTH:
        raise HTTPException(400, f"source_key 最长为 {MAX_SOURCE_LENGTH} 个字符")
    existing = db.scalar(select(TermMemory).where(
        TermMemory.source_key == source_key, TermMemory.target == target,
        TermMemory.discipline == discipline,
    ))
    if existing:
        raise HTTPException(409, "该术语映射已存在")
    alternatives = db.scalars(select(TermMemory).where(
        TermMemory.source_key == source_key, TermMemory.discipline == discipline,
    )).all()
    term = TermMemory(
        source=source, source_key=source_key, target=target, discipline=discipline,
        category=category, confidence=1.0, usage_count=0, conflict_count=len(alternatives),
        locked=True, created_by_id=admin.id,
    )
    for alternative in alternatives:
        alternative.conflict_count += 1
    db.add(term)
    db.flush()
    db.add(AuditEvent(actor_id=admin.id, action="term_create",
                      metadata_json={"term_id": term.id, "locked": True}))
    return term


@router.post("/api/admin/term-memory", status_code=201)
async def admin_create_term_memory(
    body: dict, db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    return {"term": _public_term(_new_locked_term(db, body, admin))}


def _require_term(db: Session, term_id: str) -> TermMemory:
    term = db.get(TermMemory, term_id)
    if not term:
        raise HTTPException(404, "术语不存在")
    return term


@router.put("/api/admin/term-memory/{term_id}")
async def admin_update_term_memory(
    term_id: str, body: dict, db: Session = Depends(get_db), admin: User = Depends(current_admin),
):
    term = _require_term(db, term_id)
    allowed = {"source", "target", "discipline", "category"}
    if not body or set(body) - allowed:
        raise HTTPException(400, "更新字段无效")
    if "source" in body:
        term.source = _term_text(body["source"], "source", MAX_SOURCE_LENGTH)
        term.source_key = normalize_term_source(term.source)
        if len(term.source_key) > MAX_SOURCE_LENGTH:
            raise HTTPException(400, f"source_key 最长为 {MAX_SOURCE_LENGTH} 个字符")
    for field, limit in (("target", MAX_TARGET_LENGTH), ("discipline", MAX_DISCIPLINE_LENGTH),
                         ("category", MAX_CATEGORY_LENGTH)):
        if field in body:
            setattr(term, field, _term_text(body[field], field, limit))
    term.updated_at = utcnow()
    try:
        db.flush()
    except IntegrityError as err:
        raise HTTPException(409, "该术语映射已存在") from err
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
    term = _require_term(db, term_id)
    db.add(AuditEvent(actor_id=admin.id, action="term_delete",
                      metadata_json={"term_id": term.id, "locked": term.locked}))
    db.delete(term)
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
        for row in values:
            if len(row) < 2 or any(value not in (None, "") for value in row[2:]):
                raise HTTPException(400, "术语表必须只有英文、中文两列")
            source = _term_text(row[0], "source", MAX_SOURCE_LENGTH)
            target = _term_text(row[1], "target", MAX_TARGET_LENGTH)
            source_key = normalize_term_source(source)
            alternatives = db.scalars(select(TermMemory).where(
                TermMemory.source_key == source_key, TermMemory.discipline == discipline,
            )).all()
            existing = next((item for item in alternatives if item.target == target), None)
            if existing:
                if not existing.locked:
                    existing.locked = True
                    db.add(AuditEvent(actor_id=admin.id, action="term_lock",
                                      metadata_json={"term_id": existing.id, "locked": True, "origin": "xlsx_import"}))
                continue
            term = _new_locked_term(db, {"source": source, "target": target,
                                         "discipline": discipline, "category": "other"}, admin)
            created += 1
            if alternatives:
                conflicts += 1
        db.flush()
    finally:
        path.unlink(missing_ok=True)
    return {"created": created, "conflicts": conflicts}


def _safe_sheet_text(value: str) -> str:
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


@router.get("/api/admin/term-memory/export.xlsx", dependencies=[Depends(current_admin)])
async def admin_export_term_memory(db: Session = Depends(get_db)):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "自动术语记忆"
    sheet.append(["英文", "中文", "专业", "分类", "锁定", "使用次数", "冲突次数"])
    terms = db.scalars(select(TermMemory).order_by(TermMemory.source_key, TermMemory.target)).all()
    for term in terms:
        sheet.append([_safe_sheet_text(term.source), _safe_sheet_text(term.target), term.discipline,
                      term.category, "是" if term.locked else "否", term.usage_count, term.conflict_count])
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
