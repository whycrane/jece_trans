"""Content-addressed storage and document access helpers."""
from __future__ import annotations

import hashlib
import os
import tempfile
import shutil
from datetime import timedelta
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from config import CONTENT_DIR, PARSE_DIR, settings
from models import Asset, AuditEvent, DocumentGrant, TranslationVersion, User, UserDocument, utcnow


async def store_upload(upload: UploadFile) -> tuple[str, int, Path]:
    """Stream an upload to a temporary file, enforcing the limit before memory grows."""
    digest = hashlib.sha256()
    size = 0
    limit = settings.max_upload_mb * 1024 * 1024
    suffix = Path(upload.filename or "").suffix.lower()
    fd, temp_name = tempfile.mkstemp(prefix="upload-", suffix=suffix, dir=CONTENT_DIR)
    try:
        with os.fdopen(fd, "wb") as out:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MB 上限。")
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        sha = digest.hexdigest()
        dst = CONTENT_DIR / sha[:2] / f"{sha}{suffix}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            Path(temp_name).unlink(missing_ok=True)
        else:
            os.replace(temp_name, dst)
        return sha, size, dst
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise


def register_document(
    db: Session, user: User, filename: str, sha256: str, size: int, path: Path
) -> tuple[UserDocument, bool]:
    if db.bind and db.bind.dialect.name == "postgresql":
        lock_key = int.from_bytes(bytes.fromhex(sha256[:16]), "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    asset = db.scalar(select(Asset).where(Asset.sha256 == sha256))
    reused = asset is not None
    if asset is None:
        asset = Asset(sha256=sha256, size_bytes=size, suffix=path.suffix, storage_path=str(path))
        db.add(asset)
        db.flush()
    else:
        asset.purge_after = None
        asset.size_bytes = size
        asset.suffix = path.suffix
        asset.storage_path = str(path)
    doc = db.scalar(
        select(UserDocument).where(UserDocument.asset_id == asset.id, UserDocument.user_id == user.id)
    )
    if doc is None:
        doc = UserDocument(
            asset_id=asset.id, user_id=user.id, filename=filename,
            access_source="same_file" if reused else "upload",
        )
        db.add(doc)
    else:
        doc.deleted_at = None
        doc.filename = filename
    db.add(AuditEvent(actor_id=user.id, action="upload_reused" if reused else "upload", asset_id=asset.id))
    db.flush()
    return doc, reused


def can_read_asset(db: Session, user: User, asset_id: str) -> bool:
    if user.is_admin:
        return True
    owned = db.scalar(select(UserDocument.id).where(
        UserDocument.asset_id == asset_id,
        UserDocument.user_id == user.id,
        UserDocument.deleted_at.is_(None),
    ))
    if owned:
        return True
    return db.scalar(select(DocumentGrant.id).where(
        DocumentGrant.asset_id == asset_id, DocumentGrant.grantee_id == user.id
    )) is not None


def require_document(db: Session, user: User, document_id: str, *, write: bool = False) -> UserDocument:
    doc = db.get(UserDocument, document_id)
    if not doc or doc.deleted_at is not None:
        raise HTTPException(404, "文档不存在")
    allowed = user.is_admin or (doc.user_id == user.id if write else can_read_asset(db, user, doc.asset_id))
    if not allowed:
        raise HTTPException(403, "无权访问该文档")
    return doc


def soft_delete_document(db: Session, user: User, doc: UserDocument) -> None:
    doc.deleted_at = utcnow()
    db.add(AuditEvent(actor_id=user.id, action="document_delete", asset_id=doc.asset_id))
    for grant in db.scalars(select(DocumentGrant).where(
        DocumentGrant.asset_id == doc.asset_id, DocumentGrant.granted_by_id == user.id
    )).all():
        db.delete(grant)
    remaining = db.scalar(select(UserDocument.id).where(
        UserDocument.asset_id == doc.asset_id,
        UserDocument.deleted_at.is_(None),
        UserDocument.id != doc.id,
    ))
    grants = db.scalar(select(DocumentGrant.id).where(DocumentGrant.asset_id == doc.asset_id))
    if not remaining and not grants:
        asset = db.get(Asset, doc.asset_id)
        if asset:
            asset.purge_after = utcnow() + timedelta(days=settings.recycle_days)
        for version in db.scalars(select(TranslationVersion).where(
            TranslationVersion.asset_id == doc.asset_id, TranslationVersion.created_by_id == user.id,
            TranslationVersion.deleted_at.is_(None),
        )).all():
            version.deleted_at = utcnow()


def purge_expired_content(db: Session) -> int:
    """Physically remove expired blobs/artifacts while retaining audit metadata."""
    assets = db.scalars(select(Asset).where(Asset.purge_after.is_not(None), Asset.purge_after <= utcnow())).all()
    purged = 0
    for asset in assets:
        active = db.scalar(select(UserDocument.id).where(
            UserDocument.asset_id == asset.id, UserDocument.deleted_at.is_(None)
        ))
        granted = db.scalar(select(DocumentGrant.id).where(DocumentGrant.asset_id == asset.id))
        if active or granted:
            asset.purge_after = None
            continue
        if asset.storage_path:
            Path(asset.storage_path).unlink(missing_ok=True)
        shutil.rmtree(PARSE_DIR / asset.id, ignore_errors=True)
        asset.storage_path = ""
        asset.purge_after = None
        purged += 1
    return purged
