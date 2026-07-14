"""Production deployment validation and readiness probes."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import text

from config import DATA_DIR, settings
from database import SessionLocal


PLACEHOLDERS = {"", "admin", "change-me-please", "change-this-password",
                "please-generate-a-long-random-string", "please-generate-a-strong-database-password"}


def production_errors(env: dict[str, str] | None = None) -> list[str]:
    env = dict(os.environ if env is None else env)
    if env.get("PRODUCTION_MODE", "false").lower() not in {"1", "true", "yes", "on"}:
        return []
    errors: list[str] = []
    admin = env.get("ADMIN_PASSWORD", "")
    session = env.get("SESSION_SECRET", "")
    database_password = env.get("POSTGRES_PASSWORD", "")
    if admin in PLACEHOLDERS or len(admin) < 12:
        errors.append("ADMIN_PASSWORD 必须是至少12位的非默认密码")
    if session in PLACEHOLDERS or len(session) < 32:
        errors.append("SESSION_SECRET 必须是至少32位的随机字符串")
    if database_password in PLACEHOLDERS or len(database_password) < 16:
        errors.append("POSTGRES_PASSWORD 必须是至少16位的非默认密码")
    if env.get("LOCAL_AUTH", "true").lower() in {"1", "true", "yes", "on"}:
        errors.append("生产环境必须设置 LOCAL_AUTH=false")
    if env.get("USE_INLINE_TASKS", "true").lower() in {"1", "true", "yes", "on"}:
        errors.append("生产环境必须设置 USE_INLINE_TASKS=false")
    ldap_url = env.get("LDAP_URL", "").strip()
    parsed = urlparse(ldap_url)
    start_tls = env.get("LDAP_START_TLS", "false").lower() in {"1", "true", "yes", "on"}
    if parsed.scheme != "ldaps" and not (parsed.scheme == "ldap" and start_tls):
        errors.append("LDAP_URL 必须使用 ldaps://，或 ldap:// 配合 LDAP_START_TLS=true")
    if env.get("LDAP_VALIDATE_CERT", "false").lower() not in {"1", "true", "yes", "on"}:
        errors.append("生产环境必须设置 LDAP_VALIDATE_CERT=true")
    for key in ("LDAP_BIND_DN", "LDAP_BIND_PASSWORD", "LDAP_SEARCH_BASE"):
        if not env.get(key, "").strip() or "replace" in env.get(key, "").lower():
            errors.append(f"{key} 未填写有效值")
    if not env.get("DATABASE_URL", "").startswith("postgresql+"):
        errors.append("DATABASE_URL 必须指向 PostgreSQL")
    if not env.get("REDIS_URL", "").startswith(("redis://", "rediss://")):
        errors.append("REDIS_URL 必须指向 Redis")
    return errors


def validate_production_environment(env: dict[str, str] | None = None) -> None:
    errors = production_errors(env)
    if errors:
        raise RuntimeError("生产配置检查失败：\n- " + "\n- ".join(errors))


def readiness() -> dict[str, bool]:
    result = {"database": False, "redis": False, "storage": False}
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        result["database"] = True
    except Exception:
        pass
    try:
        from redis import Redis
        result["redis"] = bool(Redis.from_url(settings.redis_url, socket_timeout=2).ping())
    except Exception:
        pass
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe = DATA_DIR / f".ready-{secrets.token_hex(6)}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        result["storage"] = True
    except Exception:
        pass
    return result


if __name__ == "__main__":
    validate_production_environment()
    print("生产配置检查通过")
