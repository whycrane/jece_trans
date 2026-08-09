"""启动期固定配置：只从环境变量 / .env 读取，禁止在代码中硬编码密钥。

运行时可变的大模型配置（base_url/api_key/model 等）见 config_store.py，
由管理员在界面修改并持久化到 DATA_DIR/config.json。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _read_app_version(manifest_path: Path | None = None) -> str:
    """Read the public release version without making startup depend on the manifest."""
    path = manifest_path or BASE_DIR / "dockpilot.yml"
    try:
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        version = str(manifest.get("version", "")).strip()
    except (AttributeError, OSError, TypeError, ValueError, yaml.YAMLError):
        return "未知"
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,63}", version):
        return "未知"
    return version


APP_VERSION = _read_app_version()

# 所有运行时数据集中到 data/，便于 Docker 单卷持久化
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
CONTENT_DIR = DATA_DIR / "content"
PARSE_DIR = DATA_DIR / "parsed"
ACCEPTANCE_DIR = DATA_DIR / "acceptance"
TRASH_DIR = DATA_DIR / "trash"
GLOSSARY_PATH = DATA_DIR / "terms.json"
CONFIG_PATH = DATA_DIR / "config.json"
for d in (DATA_DIR, UPLOAD_DIR, OUTPUT_DIR, CONTENT_DIR, PARSE_DIR, ACCEPTANCE_DIR, TRASH_DIR):
    d.mkdir(parents=True, exist_ok=True)


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _optional_bool(name: str) -> bool | None:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return None
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} 只能是 true、false 或不配置")


def _csv(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(value.strip().lower() for value in os.getenv(name, default).split(",") if value.strip())


@dataclass(frozen=True)
class Settings:
    production_mode: bool = _bool("PRODUCTION_MODE", False)
    # 管理员鉴权
    admin_password: str = os.getenv("ADMIN_PASSWORD", "admin")
    session_secret: str = os.getenv("SESSION_SECRET", "change-me-please")
    session_https_only: bool = _bool("SESSION_HTTPS_ONLY", False)
    # 连接/重试（重启才变）
    timeout: float = float(os.getenv("LLM_TIMEOUT", "60"))
    max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "3"))
    ocr_timeout: float = float(os.getenv("OCR_TIMEOUT", "600"))
    ocr_max_retries: int = int(os.getenv("OCR_MAX_RETRIES", "2"))
    # 批量与并发（重启才变）
    excel_batch_size: int = int(os.getenv("EXCEL_BATCH_SIZE", "20"))
    max_concurrency: int = int(os.getenv("MAX_CONCURRENCY", "5"))
    doc_chunk_chars: int = int(os.getenv("DOC_CHUNK_CHARS", "2000"))
    # 上传与清理
    max_upload_mb: int = int(os.getenv("MAX_UPLOAD_MB", "50"))
    clean_retention_hours: int = int(os.getenv("CLEAN_RETENTION_HOURS", "24"))
    database_url: str = os.getenv("DATABASE_URL", f"sqlite:///{DATA_DIR / 'app.db'}")
    redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    task_queue: str = os.getenv("TASK_QUEUE", "documents")
    use_inline_tasks: bool = _bool("USE_INLINE_TASKS", True)
    local_auth: bool = _bool("LOCAL_AUTH", True)
    ldap_url: str = os.getenv("LDAP_URL", "")
    ldap_bind_dn: str = os.getenv("LDAP_BIND_DN", "")
    ldap_bind_password: str = os.getenv("LDAP_BIND_PASSWORD", "")
    ldap_search_base: str = os.getenv("LDAP_SEARCH_BASE", "")
    ldap_user_attribute: str = os.getenv("LDAP_USER_ATTRIBUTE", "cn")
    ldap_mail_attribute: str = os.getenv("LDAP_MAIL_ATTRIBUTE", "mail")
    ldap_admin_users: tuple[str, ...] = _csv("LDAP_ADMIN_USERS", "wangheyao")
    ldap_start_tls: bool = _bool("LDAP_START_TLS", True)
    ldap_validate_cert: bool = _bool("LDAP_VALIDATE_CERT", True)
    recycle_days: int = int(os.getenv("RECYCLE_DAYS", "30"))
    production_acceptance_seed: int = int(os.getenv("PRODUCTION_ACCEPTANCE_SEED", "20260715"))


settings = Settings()

# 运行时可变项的初始播种默认值（仅首次创建 config.json 时使用）
LLM_DEFAULTS: dict = {
    "base_url": os.getenv("LLM_BASE_URL", "http://localhost/v1"),
    "api_key": os.getenv("LLM_API_KEY", "EMPTY"),
    "model": os.getenv("LLM_MODEL", "default"),
    "temperature": float(os.getenv("LLM_TEMPERATURE", "0.2")),
    "json_mode": _bool("LLM_JSON_MODE", False),
    "use_mock": _bool("USE_MOCK", True),
    "enable_document_context": _bool("ENABLE_DOCUMENT_CONTEXT", True),
    "connection_status": "mock" if _bool("USE_MOCK", True) else "unverified",
    "connection_error": "",
    "connected_at": "",
    "service_test_results": {},
    "model_profiles": {
        "mineru_api": {
            "enabled": _bool("MINERU_ENABLED", False),
            "base_url": os.getenv("MINERU_API_URL", ""),
            "api_key": os.getenv("MINERU_API_KEY", ""),
            "model": "",
            "backend": os.getenv("MINERU_BACKEND", "hybrid-engine"),
            "server_url": os.getenv("MINERU_SERVER_URL", ""),
            "timeout": 1800,
            "concurrency": 1,
        },
        "translation_model": {
            "enabled": True,
            "base_url": os.getenv("LLM_BASE_URL", ""),
            "api_key": os.getenv("LLM_API_KEY", ""),
            "model": os.getenv("LLM_MODEL", ""),
            "timeout": float(os.getenv("TRANSLATION_TIMEOUT_SECONDS", "120")),
            "concurrency": int(os.getenv("TRANSLATION_CONCURRENCY", "5")),
            "enable_thinking": _optional_bool("TRANSLATION_ENABLE_THINKING"),
        },
    },
}
