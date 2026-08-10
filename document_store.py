"""Content-addressed storage and document access helpers."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import shutil
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException, UploadFile
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from config import CONTENT_DIR, OUTPUT_DIR, PARSE_DIR, TRASH_DIR, settings
from core.document_package import validate_legacy_doc
from core.local_document_ir import is_local_document_suffix
from models import Asset, AuditEvent, DocumentGrant, TaskRecord, TranslationVersion, User, UserDocument, utcnow


_CFB_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")


@dataclass
class StoredDocumentUpload:
    sha256: str
    size: int
    path: Path
    suffix: str
    created_blob: bool
    _lock: BinaryIO

    def release(self) -> None:
        if self._lock.closed:
            return
        try:
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_UN)
        finally:
            self._lock.close()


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


async def store_document_upload(upload: UploadFile) -> StoredDocumentUpload:
    """Validate the actual document container before publishing its content blob.

    The client filename and content type are hints only.  A staged upload is
    identified and fully validated first, so a rejected DOCX cannot leave a
    content-addressed orphan behind.
    """
    digest = hashlib.sha256()
    size = 0
    limit = settings.max_upload_mb * 1024 * 1024
    fd, temp_name = tempfile.mkstemp(prefix="document-upload-", suffix=".staged", dir=CONTENT_DIR)
    staged = Path(temp_name)
    lock_handle: BinaryIO | None = None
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
        with staged.open("rb") as source:
            magic = source.read(8)
        requested_suffix = Path(upload.filename or "").suffix.lower()
        if magic.startswith(b"%PDF-"):
            suffix = ".pdf"
            def validate_pdf() -> None:
                import fitz
                try:
                    with fitz.open(staged) as document:
                        if document.needs_pass or document.page_count < 1:
                            raise ValueError
                except Exception as exc:
                    raise HTTPException(400, "PDF 文件已加密或损坏。") from exc
            await asyncio.to_thread(validate_pdf)
        elif magic.startswith(b"PK\x03\x04"):
            suffix = ".docx"
            docx_staged = staged.with_suffix(".docx")
            os.replace(staged, docx_staged)
            staged = docx_staged
            from core.ooxml_docx import scan_docx
            try:
                await asyncio.to_thread(scan_docx, staged)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        elif magic.startswith(_CFB_MAGIC) and requested_suffix == ".doc":
            try:
                await asyncio.to_thread(validate_legacy_doc, staged)
            except ValueError as exc:
                raise HTTPException(400, str(exc) + "。") from exc
            suffix = ".doc"
            doc_staged = staged.with_suffix(".doc")
            os.replace(staged, doc_staged)
            staged = doc_staged
        elif requested_suffix in {".txt", ".md", ".markdown"}:
            suffix = requested_suffix
            try:
                await asyncio.to_thread(staged.read_text, encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(400, "TXT/Markdown 文件必须使用 UTF-8 编码。") from exc
            if not is_local_document_suffix(suffix):  # Keep accepted types centralised.
                raise HTTPException(400, "不支持的本地文档类型。")
        else:
            raise HTTPException(400, "仅支持未加密的 PDF、DOCX、DOC、UTF-8 TXT 或 Markdown 文件。")
        sha = digest.hexdigest()
        lock_dir = CONTENT_DIR / ".locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_handle = (lock_dir / f"{sha}.lock").open("a+b")
        await asyncio.to_thread(fcntl.flock, lock_handle.fileno(), fcntl.LOCK_EX)
        dst = CONTENT_DIR / sha[:2] / f"{sha}{suffix}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        created_blob = not dst.exists()
        if dst.exists():
            staged.unlink(missing_ok=True)
        else:
            os.replace(staged, dst)
        result = StoredDocumentUpload(sha, size, dst, suffix, created_blob, lock_handle)
        lock_handle = None
        return result
    finally:
        staged.unlink(missing_ok=True)
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                lock_handle.close()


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


def can_read_asset(db: Session, user: User, asset_id: str, *, granted_by_id: str | None = None) -> bool:
    if user.is_admin:
        return True
    owned = db.scalar(select(UserDocument.id).where(
        UserDocument.asset_id == asset_id,
        UserDocument.user_id == user.id,
        UserDocument.deleted_at.is_(None),
    ))
    if owned:
        return True
    conditions = [DocumentGrant.asset_id == asset_id, DocumentGrant.grantee_id == user.id]
    if granted_by_id is not None:
        conditions.append(DocumentGrant.granted_by_id == granted_by_id)
    return db.scalar(select(DocumentGrant.id).where(*conditions)) is not None


def require_document(db: Session, user: User, document_id: str, *, write: bool = False) -> UserDocument:
    doc = db.get(UserDocument, document_id)
    if not doc or doc.deleted_at is not None:
        raise HTTPException(404, "文档不存在")
    allowed = user.is_admin or (doc.user_id == user.id if write else can_read_asset(
        db, user, doc.asset_id, granted_by_id=doc.user_id
    ))
    if not allowed:
        # Do not reveal whether a guessed document ID exists.
        raise HTTPException(404, "文档不存在")
    return doc


def soft_delete_document(db: Session, user: User, doc: UserDocument) -> None:
    doc.deleted_at = utcnow()
    db.add(AuditEvent(actor_id=user.id, action="document_delete", asset_id=doc.asset_id))
    for grant in db.scalars(select(DocumentGrant).where(
        DocumentGrant.asset_id == doc.asset_id, DocumentGrant.granted_by_id == doc.user_id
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
            TranslationVersion.asset_id == doc.asset_id, TranslationVersion.created_by_id == doc.user_id,
            TranslationVersion.deleted_at.is_(None),
        )).all():
            version.deleted_at = utcnow()


def _clear_asset_records(db: Session, asset: Asset) -> None:
    versions = db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == asset.id
    )).all()
    version_ids = [version.id for version in versions]
    document_ids = db.scalars(select(UserDocument.id).where(
        UserDocument.asset_id == asset.id
    )).all()
    conditions = []
    if version_ids:
        conditions.append(TaskRecord.version_id.in_(version_ids))
    if document_ids:
        conditions.append(TaskRecord.document_id.in_(document_ids))
    if conditions:
        for task in db.scalars(select(TaskRecord).where(or_(*conditions))).all():
            task.result = {
                "document_id": task.document_id,
                "version_id": task.version_id,
                "download_ready": False,
            }
    deleted_at = utcnow()
    for version in versions:
        version.ir_path = version.translated_ir_path = ""
        version.pdf_path = version.output_path = ""
        version.package_manifest_path = ""
        version.status, version.error = "deleted", ""
        version.deleted_at = version.deleted_at or deleted_at
        version.stats = {}
    asset.storage_path = ""
    asset.purge_after = None


def _purge_paths(asset: Asset) -> list[tuple[Path, str]]:
    paths: list[tuple[Path, str]] = []
    if asset.storage_path:
        source = Path(asset.storage_path)
        try:
            source.resolve(strict=False).relative_to(CONTENT_DIR.resolve(strict=False))
        except ValueError:
            raise ValueError("底层文档路径越界") from None
        paths.append((source, f"source{source.suffix.lower()}"))
    paths.extend((
        (PARSE_DIR / asset.id, "parsed"),
        (OUTPUT_DIR / "documents" / asset.id, "output"),
    ))
    return paths


def _write_manifest(path: Path, mappings: list[tuple[Path, Path]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".manifest-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump([{"source": str(source), "target": str(target)} for source, target in mappings], stream)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _stage_asset_purge(asset: Asset) -> tuple[Path, list[tuple[Path, Path]]]:
    tombstone = TRASH_DIR / "document-purge" / asset.id
    manifest = tombstone / "manifest.json"
    expected = [(source, tombstone / name) for source, name in _purge_paths(asset)]
    if manifest.is_file():
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
            mappings = [(Path(item["source"]), Path(item["target"])) for item in raw]
        except Exception as exc:
            raise ValueError("文档删除 tombstone 损坏") from exc
        if mappings != expected:
            raise ValueError("文档删除 tombstone 与资产不匹配")
    else:
        mappings = expected
        _write_manifest(manifest, mappings)
    moved: list[tuple[Path, Path]] = []
    try:
        for source, target in mappings:
            if target.exists() and not source.exists():
                moved.append((source, target)); continue
            if target.exists() and source.exists():
                raise OSError("tombstone target collision")
            if not source.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
            moved.append((source, target))
        return tombstone, mappings
    except Exception:
        for source, target in reversed(moved):
            if target.exists() and not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                os.replace(target, source)
        shutil.rmtree(tombstone, ignore_errors=True)
        raise


def _restore_asset_purge(tombstone: Path, mappings: list[tuple[Path, Path]]) -> None:
    for source, target in reversed(mappings):
        if target.exists() and not source.exists():
            source.parent.mkdir(parents=True, exist_ok=True)
            os.replace(target, source)
    shutil.rmtree(tombstone, ignore_errors=True)


def execute_asset_purge(db: Session, asset: Asset) -> bool:
    """Move artifacts to a recoverable tombstone, then atomically clear DB refs."""
    asset_id = asset.id
    try:
        tombstone, mappings = _stage_asset_purge(asset)
    except Exception as err:
        logging.getLogger("uvicorn.error").warning(
            "文档 tombstone 创建失败 asset_id=%s type=%s", asset.id, type(err).__name__
        )
        return False
    try:
        _clear_asset_records(db, asset)
        db.commit()
    except Exception:
        db.rollback()
        try:
            with Session(bind=db.bind) as verification:
                committed = verification.get(Asset, asset_id)
                commit_succeeded = bool(
                    committed and not committed.storage_path and committed.purge_after is None
                )
        except Exception:
            # Unknown commit outcome: retain the manifest/tombstone.  The next
            # sweep can safely decide whether to resume or discard it.
            return False
        if not commit_succeeded:
            _restore_asset_purge(tombstone, mappings)
            return False
        try:
            shutil.rmtree(tombstone, ignore_errors=True)
        except OSError:
            pass
        return True
    try:
        shutil.rmtree(tombstone, ignore_errors=True)
    except OSError as err:
        logging.getLogger("uvicorn.error").warning(
            "文档 tombstone 清理失败 asset_id=%s type=%s", asset_id, type(err).__name__
        )
    return True


def _cleanup_committed_tombstones(db: Session) -> None:
    root = TRASH_DIR / "document-purge"
    if not root.is_dir():
        return
    for tombstone in root.iterdir():
        if not tombstone.is_dir() or tombstone.is_symlink():
            continue
        asset = db.get(Asset, tombstone.name)
        if asset is None or (not asset.storage_path and asset.purge_after is None):
            try:
                shutil.rmtree(tombstone, ignore_errors=True)
            except OSError:
                pass


def purge_expired_content(db: Session) -> int:
    """Retry-safe two-phase purge for expired assets."""
    assets = db.scalars(select(Asset).where(Asset.purge_after.is_not(None), Asset.purge_after <= utcnow())).all()
    purged = 0
    for asset in assets:
        active = db.scalar(select(UserDocument.id).where(
            UserDocument.asset_id == asset.id, UserDocument.deleted_at.is_(None)
        ))
        granted = db.scalar(select(DocumentGrant.id).where(DocumentGrant.asset_id == asset.id))
        if active or granted:
            asset.purge_after = None
            db.commit()
            continue
        if execute_asset_purge(db, asset):
            purged += 1
    _cleanup_committed_tombstones(db)
    return purged
