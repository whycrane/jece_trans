"""Authenticated enterprise document library API and pages."""
from __future__ import annotations

import asyncio
import hashlib
import shutil
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

import config_store
from config import PARSE_DIR, settings
from auth import authenticate, current_admin, current_user, find_directory_user, normalize_username
from core.document_ir import DocumentIR
from core.versioned_translation import PROMPT_VERSION, glossary_fingerprint, model_fingerprint
from database import get_db
from document_store import can_read_asset, register_document, require_document, soft_delete_document, store_upload
from models import Asset, AuditEvent, DocumentGrant, ReadingState, TaskRecord, TranslationVersion, User, UserDocument
from task_queue import create_task, enqueue, public_task, request_cancel
from worker import run_document_task_async


router = APIRouter()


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
    if Path(file.filename or "").suffix.lower() != ".pdf":
        raise HTTPException(400, "企业文档库第一阶段仅支持PDF；其他格式请暂用原文档翻译入口。")
    sha, size, path = await store_upload(file)
    doc, reused = register_document(db, user, file.filename or "document.pdf", sha, size, path)
    versions = db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == doc.asset_id, TranslationVersion.deleted_at.is_(None)
    ).order_by(TranslationVersion.created_at.desc())).all()
    return {"document_id": doc.id, "reused": reused, "versions": [_version(v) for v in versions]}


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


def _provisional_signature(asset: Asset) -> str:
    cfg = config_store.get()
    raw = "|".join([asset.sha256, "mineru-hybrid-high", model_fingerprint(cfg), glossary_fingerprint(), PROMPT_VERSION])
    return hashlib.sha256(raw.encode()).hexdigest()


@router.post("/api/documents/{document_id}/translations")
async def create_translation(
    document_id: str, background: BackgroundTasks, force: bool = False,
    db: Session = Depends(get_db), user: User = Depends(current_user),
):
    doc = require_document(db, user, document_id)
    asset = db.get(Asset, doc.asset_id)
    signature = _provisional_signature(asset)
    existing = db.scalar(select(TranslationVersion).where(
        TranslationVersion.asset_id == asset.id, TranslationVersion.signature == signature,
        TranslationVersion.deleted_at.is_(None),
    ))
    if existing and not force:
        return {"reused": True, "version": _version(existing)}
    if force:
        signature = hashlib.sha256(f"{signature}:{user.id}:{asyncio.get_running_loop().time()}".encode()).hexdigest()
    version = TranslationVersion(
        asset_id=asset.id, created_by_id=user.id, signature=signature, status="queued",
        model_fingerprint=model_fingerprint(), glossary_version=glossary_fingerprint(),
    )
    db.add(version)
    db.flush()
    task = create_task(db, kind="document_translation", user_id=user.id, document_id=doc.id, version_id=version.id)
    db.add(AuditEvent(actor_id=user.id, action="translation_create", asset_id=asset.id,
                      metadata_json={"version_id": version.id}))
    # The RQ worker may start immediately in another process; persist before enqueueing.
    db.commit()
    try:
        mode = enqueue(task.id, "worker.run_document_task")
    except Exception as err:
        task.status, task.stage, task.error = "error", "入队失败", str(err)
        version.status, version.error = "error", str(err)
        db.commit()
        raise HTTPException(503, "任务队列不可用，请稍后重试") from err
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
    return FileResponse(path, media_type="application/pdf", content_disposition_type="inline")


@router.get("/api/documents/{document_id}/assets/{version_id}/{name:path}")
async def reader_asset(document_id: str, version_id: str, name: str,
                       db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id:
        raise HTTPException(404, "资源不存在")
    root = Path(version.translated_ir_path).parent.resolve()
    path = (root / name).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(404, "资源不存在")
    return FileResponse(path)


@router.get("/api/documents/{document_id}/exports/{version_id}/pdf")
async def download_pdf(document_id: str, version_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = db.get(TranslationVersion, version_id)
    if not version or version.asset_id != doc.asset_id or not Path(version.pdf_path).is_file():
        raise HTTPException(404, "PDF尚未生成")
    db.add(AuditEvent(actor_id=user.id, action="download_pdf", asset_id=doc.asset_id,
                      metadata_json={"version_id": version.id}))
    return FileResponse(version.pdf_path, filename=f"{Path(doc.filename).stem}_中文.pdf")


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
    return {"id": v.id, "status": v.status, "created_at": v.created_at.isoformat(),
            "stats": v.stats, "error": v.error, "parser_version": v.parser_version,
            "pdf_ready": bool(v.pdf_path)}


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


@router.post("/api/admin/users/{username}/admin")
async def grant_admin(username: str, db: Session = Depends(get_db), admin: User = Depends(current_admin)):
    target = find_directory_user(db, normalize_username(username))
    if not target:
        raise HTTPException(404, "LDAP中未找到该用户")
    target.is_admin = True
    db.add(AuditEvent(actor_id=admin.id, action="admin_grant", target_user_id=target.id))
    return {"ok": True, "user": {"username": target.username, "display_name": target.display_name,
                                  "is_admin": target.is_admin}}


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
    if asset.storage_path:
        Path(asset.storage_path).unlink(missing_ok=True)
    shutil.rmtree(PARSE_DIR / asset.id, ignore_errors=True)
    from models import utcnow
    for doc in db.scalars(select(UserDocument).where(UserDocument.asset_id == asset.id)).all():
        doc.deleted_at = doc.deleted_at or utcnow()
    for grant in db.scalars(select(DocumentGrant).where(DocumentGrant.asset_id == asset.id)).all():
        db.delete(grant)
    for version in db.scalars(select(TranslationVersion).where(TranslationVersion.asset_id == asset.id)).all():
        version.deleted_at = version.deleted_at or utcnow()
        version.status = "deleted"
    asset.storage_path = ""
    asset.purge_after = None
    db.add(AuditEvent(actor_id=admin.id, action="admin_physical_delete", asset_id=asset.id))
    return {"ok": True}
