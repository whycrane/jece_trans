"""Persistent identities, ACLs, documents, versions, tasks and audit records."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, and_, event, or_, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(255), default="")
    email: Mapped[str] = mapped_column(String(255), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    suffix: Mapped[str] = mapped_column(String(20), default="")
    storage_path: Mapped[str] = mapped_column(Text, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserDocument(Base):
    __tablename__ = "user_documents"
    __table_args__ = (UniqueConstraint("asset_id", "user_id", name="uq_asset_user"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    filename: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    access_source: Mapped[str] = mapped_column(String(30), default="upload")
    asset: Mapped[Asset] = relationship()
    user: Mapped[User] = relationship()


class DocumentGrant(Base):
    __tablename__ = "document_grants"
    # An asset can be independently owned by several users after content-hash
    # deduplication.  A share belongs to the owner that created it.
    __table_args__ = (UniqueConstraint("asset_id", "grantee_id", "granted_by_id", name="uq_asset_grantee_grantor"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), index=True)
    grantee_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    granted_by_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TranslationVersion(Base):
    __tablename__ = "translation_versions"
    __table_args__ = (UniqueConstraint("asset_id", "signature", name="uq_asset_signature"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), index=True)
    created_by_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    signature: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(30), default="queued")
    parser_version: Mapped[str] = mapped_column(String(100), default="")
    model_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    glossary_version: Mapped[str] = mapped_column(String(64), default="")
    ir_path: Mapped[str] = mapped_column(Text, default="", index=True)
    translated_ir_path: Mapped[str] = mapped_column(Text, default="", index=True)
    pdf_path: Mapped[str] = mapped_column(Text, default="", index=True)
    output_path: Mapped[str] = mapped_column(Text, default="", server_default="", index=True)
    package_manifest_path: Mapped[str] = mapped_column(Text, default="", server_default="", index=True)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TermMemory(Base):
    __tablename__ = "term_memories"
    __table_args__ = (
        UniqueConstraint(
            "source_key", "target", "discipline",
            name="uq_term_source_target_discipline",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_term_memory_confidence"),
        CheckConstraint("usage_count >= 0", name="ck_term_memory_usage_count"),
        CheckConstraint("conflict_count >= 0", name="ck_term_memory_conflict_count"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    source: Mapped[str] = mapped_column(String(200))
    source_key: Mapped[str] = mapped_column(String(200), index=True)
    target: Mapped[str] = mapped_column(String(300))
    discipline: Mapped[str] = mapped_column(String(64), index=True)
    category: Mapped[str] = mapped_column(String(64), default="other")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    usage_count: Mapped[int] = mapped_column(Integer, default=1)
    conflict_count: Mapped[int] = mapped_column(Integer, default=0)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TaskRecord(Base):
    __tablename__ = "task_records"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(50))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    document_id: Mapped[str | None] = mapped_column(ForeignKey("user_documents.id"), index=True)
    version_id: Mapped[str | None] = mapped_column(ForeignKey("translation_versions.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="queued")
    stage: Mapped[str] = mapped_column(String(100), default="排队中…")
    done: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ReadingState(Base):
    __tablename__ = "reading_states"
    __table_args__ = (UniqueConstraint("user_id", "asset_id", name="uq_reading_user_asset"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), index=True)
    version_id: Mapped[str | None] = mapped_column(ForeignKey("translation_versions.id"))
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    anchor: Mapped[str] = mapped_column(String(255), default="")
    bookmarks: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    asset_id: Mapped[str | None] = mapped_column(ForeignKey("assets.id"), index=True)
    target_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StorageReference(Base):
    """Indexed canonical path ownership for safe candidate-driven cleanup."""
    __tablename__ = "storage_references"
    __table_args__ = (
        UniqueConstraint(
            "owner_type", "owner_id", "role", "normalized_path_hash",
            name="uq_storage_reference_owner_role_path",
        ),
        Index("ix_storage_references_owner", "owner_type", "owner_id"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    owner_type: Mapped[str] = mapped_column(String(32), index=True)
    owner_id: Mapped[str] = mapped_column(String(32), index=True)
    role: Mapped[str] = mapped_column(String(64))
    normalized_path: Mapped[str] = mapped_column(Text)
    normalized_path_hash: Mapped[str] = mapped_column(String(64), index=True)
    ancestor_path: Mapped[str] = mapped_column(Text)
    ancestor_path_hash: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _desired_storage_references(owner, data_dir):
    from storage_paths import deduplicate_references, extract_task_result_paths, normalize_storage_path

    if isinstance(owner, TaskRecord):
        raw = extract_task_result_paths(owner.result or {}, data_dir)
    elif isinstance(owner, Asset):
        path = normalize_storage_path(owner.storage_path, data_dir)
        raw = (("storage_path", path),) if path else ()
    elif isinstance(owner, TranslationVersion):
        raw = []
        for role in ("ir_path", "translated_ir_path", "pdf_path", "output_path", "package_manifest_path"):
            path = normalize_storage_path(getattr(owner, role, ""), data_dir)
            if path:
                raw.append((role, path))
    else:
        raw = ()
    return tuple(deduplicate_references(raw, data_dir))


@event.listens_for(Session, "before_flush")
def _sync_storage_references(session, _flush_context, _instances) -> None:
    """Bulk-sync refs even when callers assign TaskRecord.result directly."""
    import config as app_config

    owner_classes = (TaskRecord, Asset, TranslationVersion)
    changed = {
        owner for owner in session.new.union(session.dirty)
        if isinstance(owner, owner_classes)
        and (owner in session.new or session.is_modified(owner, include_collections=False))
    }
    deleted = {owner for owner in session.deleted if isinstance(owner, owner_classes)}
    owners = changed | deleted
    if not owners:
        return
    owner_type = {TaskRecord: "task", Asset: "asset", TranslationVersion: "version"}
    targets = {}
    for owner in owners:
        if not owner.id:
            owner.id = new_id()
        key = (owner_type[type(owner)], owner.id)
        targets[key] = () if owner in deleted else _desired_storage_references(owner, app_config.DATA_DIR)

    conditions = [
        and_(StorageReference.owner_type == kind, StorageReference.owner_id == owner_id)
        for kind, owner_id in targets
    ]
    existing = session.scalars(select(StorageReference).where(or_(*conditions))).all()
    by_owner = {}
    for reference in existing:
        by_owner.setdefault((reference.owner_type, reference.owner_id), []).append(reference)
    for key, desired in targets.items():
        desired_map = {
            (item["role"], item["normalized_path_hash"]): item for item in desired
        }
        existing_map = {
            (item.role, item.normalized_path_hash): item for item in by_owner.get(key, ())
        }
        for identity, reference in existing_map.items():
            if identity not in desired_map:
                session.delete(reference)
        for identity, item in desired_map.items():
            reference = existing_map.get(identity)
            if reference is None:
                session.add(StorageReference(owner_type=key[0], owner_id=key[1], **item))
            else:
                reference.normalized_path = item["normalized_path"]
                reference.ancestor_path = item["ancestor_path"]
                reference.ancestor_path_hash = item["ancestor_path_hash"]
