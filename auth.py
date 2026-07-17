"""LDAP authentication and request-session authorization."""
from __future__ import annotations

import logging
import ssl
from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request
from ldap3 import NONE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from models import User

logger = logging.getLogger(__name__)


def normalize_username(username: str) -> str:
    return username.strip().lower()


class AuthenticationRequired(HTTPException):
    """A missing or inactive login session, distinct from business-rule 401s."""

    def __init__(self) -> None:
        super().__init__(
            status_code=401,
            detail="请先登录",
            headers={"WWW-Authenticate": "Session"},
        )


class UsernameCollisionError(RuntimeError):
    """Raised when legacy case variants make an LDAP identity ambiguous."""


def _reconcile_local_user(db: Session, username: str) -> tuple[str, User | None]:
    normalized = normalize_username(username)
    matches = db.scalars(select(User).where(func.lower(User.username) == normalized)).all()
    if len(matches) > 1:
        raise UsernameCollisionError(
            f"LDAP用户名 {normalized} 存在多个大小写变体，请管理员合并重复用户后重试"
        )
    user = matches[0] if matches else None
    if user is not None:
        user.username = normalized
    return normalized, user


def _ldap_server() -> Server | None:
    raw = settings.ldap_url.strip()
    parsed = urlparse(raw if "://" in raw else f"ldap://{raw}")
    use_ssl = parsed.scheme.lower() == "ldaps"
    tls = Tls(validate=ssl.CERT_REQUIRED if settings.ldap_validate_cert else ssl.CERT_NONE) \
        if use_ssl or settings.ldap_start_tls else None
    return Server(parsed.hostname or "", port=parsed.port or (636 if use_ssl else 389),
                  use_ssl=use_ssl, get_info=NONE, tls=tls)


def _open_ldap_connection(connection: Connection) -> bool:
    """Open LDAP and negotiate StartTLS before any bind or directory query."""
    try:
        connection.open()
        if connection.closed:
            logger.warning("LDAP连接打开后仍处于关闭状态")
            return False
        if settings.ldap_start_tls and not settings.ldap_url.lower().startswith("ldaps://"):
            ok = bool(connection.start_tls())
            if not ok:
                logger.warning("LDAP StartTLS 协商失败：%s", _ldap_result(connection))
            return ok
        return True
    except (LDAPException, OSError) as exc:
        logger.warning("LDAP连接或 StartTLS 异常：%s；结果=%s", type(exc).__name__, _ldap_result(connection))
        return False


def _ldap_result(connection: Connection) -> str:
    """Return a safe LDAP diagnostic without credentials or bind payloads."""
    result = getattr(connection, "result", None) or {}
    if not isinstance(result, dict):
        return "unknown"
    code = result.get("result", "unknown")
    description = str(result.get("description", ""))[:160]
    return f"code={code}, description={description}"


def _upsert_user(db: Session, username: str, display_name: str = "", email: str = "", admin=False) -> User:
    username, user = _reconcile_local_user(db, username)
    is_bootstrap_admin = username in settings.ldap_admin_users
    if user is None:
        user = User(
            username=username,
            display_name=display_name or username,
            email=email,
            is_admin=admin or is_bootstrap_admin,
        )
        db.add(user)
    else:
        user.display_name = display_name or user.display_name
        user.email = email or user.email
        if admin or is_bootstrap_admin:
            user.is_admin = True
    user.last_login_at = datetime.now(timezone.utc)
    db.flush()
    return user


def authenticate(db: Session, username: str, password: str) -> User | None:
    username = normalize_username(username)
    if not str(password or ""):
        return None
    if settings.local_auth and username == "admin":
        import hmac
        if hmac.compare_digest(password, settings.admin_password):
            return _upsert_user(db, "admin", "系统管理员", admin=True)
    if not settings.ldap_url or not settings.ldap_search_base:
        return None
    server = _ldap_server()
    if not server:
        return None
    service = Connection(server, user=settings.ldap_bind_dn, password=settings.ldap_bind_password, auto_bind=False)
    try:
        if not _open_ldap_connection(service):
            logger.warning("LDAP认证失败：服务账号连接阶段，用户名=%s", username)
            return None
        if not service.bind():
            logger.warning("LDAP认证失败：服务账号绑定阶段，用户名=%s，结果=%s", username, _ldap_result(service))
            return None
        attr = settings.ldap_user_attribute
        filt = f"({attr}={escape_filter_chars(username)})"
        if not service.search(settings.ldap_search_base, filt, attributes=[attr, settings.ldap_mail_attribute, "displayName"]):
            logger.warning("LDAP认证失败：用户搜索阶段，用户名=%s，结果=%s", username, _ldap_result(service))
            return None
        if len(service.entries) != 1:
            logger.warning("LDAP认证失败：用户搜索结果数量=%s，用户名=%s", len(service.entries), username)
            return None
        entry = service.entries[0]
        user_conn = Connection(server, user=entry.entry_dn, password=password, auto_bind=False)
        try:
            if not _open_ldap_connection(user_conn):
                logger.warning("LDAP认证失败：用户连接阶段，用户名=%s", username)
                return None
            if not user_conn.bind():
                logger.warning("LDAP认证失败：用户密码绑定阶段，用户名=%s，结果=%s", username, _ldap_result(user_conn))
                return None
            display = str(getattr(entry, "displayName", "") or username)
            email = str(getattr(entry, settings.ldap_mail_attribute, "") or "")
            return _upsert_user(db, username, display, email)
        finally:
            user_conn.unbind()
    finally:
        service.unbind()


def ensure_system_admin(db: Session) -> User:
    return _upsert_user(db, "admin", "系统管理员", admin=True)


def find_directory_user(db: Session, username: str) -> User | None:
    """Resolve a share target with the service account; no employee password is needed."""
    username, existing = _reconcile_local_user(db, username)
    if existing:
        db.flush()
        return existing
    if not settings.ldap_url or not settings.ldap_search_base:
        return None
    server = _ldap_server()
    if not server:
        return None
    conn = Connection(server, user=settings.ldap_bind_dn, password=settings.ldap_bind_password, auto_bind=False)
    try:
        if not _open_ldap_connection(conn):
            return None
        if not conn.bind():
            return None
        attr = settings.ldap_user_attribute
        conn.search(settings.ldap_search_base, f"({attr}={escape_filter_chars(username)})",
                    attributes=[attr, settings.ldap_mail_attribute, "displayName"])
        if len(conn.entries) != 1:
            return None
        entry = conn.entries[0]
        return _upsert_user(
            db, username, str(getattr(entry, "displayName", "") or username),
            str(getattr(entry, settings.ldap_mail_attribute, "") or ""),
        )
    finally:
        conn.unbind()


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = request.session.get("user_id")
    user = db.get(User, user_id) if user_id else None
    if not user or not user.is_active:
        raise AuthenticationRequired()
    return user


def current_admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "需要管理员权限")
    return user
