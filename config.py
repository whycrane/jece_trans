"""启动期固定配置：只从环境变量 / .env 读取，禁止在代码中硬编码密钥。

运行时可变的大模型配置（base_url/api_key/model 等）见 config_store.py，
由管理员在界面修改并持久化到 DATA_DIR/config.json。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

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
    "vision_model": os.getenv("LLM_VISION_MODEL", ""),  # qwen-vl 类，空=不启用读图 OCR
    "temperature": float(os.getenv("LLM_TEMPERATURE", "0.2")),
    "json_mode": _bool("LLM_JSON_MODE", False),
    "use_mock": _bool("USE_MOCK", True),
    "enable_document_context": _bool("ENABLE_DOCUMENT_CONTEXT", True),
    "connection_status": "mock" if _bool("USE_MOCK", True) else "unverified",
    "connection_error": "",
    "connected_at": "",
    "ocr_backend": os.getenv("OCR_BACKEND", "vision"),  # vision | unlimited
    "ocr_base_url": os.getenv("OCR_BASE_URL", "http://127.0.0.1:10000/v1"),
    "ocr_api_key": os.getenv("OCR_API_KEY", "EMPTY"),
    "ocr_model": os.getenv("OCR_MODEL", "Unlimited-OCR"),
    "ocr_status": "unverified",
    "ocr_error": "",
    "bbox_backend": os.getenv("BBOX_BACKEND", "none"),  # none | paddleocr
    "bbox_status": "unverified",
    "bbox_error": "",
    "service_test_results": {},
    "four_model_workflow": {
        "mode": "off",
        "canary_user_ids": [],
        "canary_document_kinds": [],
        "mineru_effort": "medium",
        "unlimited_char_budget": 12000,
        "unlimited_max_pages": 4,
        "render_dpi": 300,
        "paddle_enhancement": True,
        "qwen_adjudication": True,
        "restricted_recovery": False,
        "active_component_version": "",
        "component_history": [],
        "cache_invalidation": [],
    },
    "production_acceptance": {
        "status": "unverified",
        "fingerprint": "",
        "tested_at": "",
        "checks": {},
        "metrics": {},
        "baseline": {},
        "fallbacks": [],
        "error": "",
    },
    "model_profiles": {
        "mineru_api": {"enabled": _bool("MINERU_ENABLED", False), "base_url": os.getenv("MINERU_API_URL", ""), "api_key": os.getenv("MINERU_API_KEY", ""), "model": "", "backend": os.getenv("MINERU_BACKEND", "service-default")},
        "mineru_vlm": {"enabled": _bool("MINERU_ENABLED", False), "base_url": os.getenv("MINERU_VLM_URL", ""), "api_key": os.getenv("MINERU_VLM_API_KEY", ""), "model": os.getenv("MINERU_VLM_MODEL", "MinerU2.5-Pro")},
        "paddle_ocr_vl": {"enabled": _bool("PADDLE_OCR_VL_ENABLED", False), "service_kind": "full_pipeline", "base_url": os.getenv("PADDLE_OCR_VL_URL", ""), "api_key": os.getenv("PADDLE_OCR_VL_API_KEY", ""), "model": "", "timeout": 600, "concurrency": 1},
        "unlimited_ocr": {"enabled": _bool("UNLIMITED_OCR_ENABLED", False), "engine": os.getenv("UNLIMITED_OCR_ENGINE", "vllm"), "base_url": os.getenv("OCR_BASE_URL", ""), "api_key": os.getenv("OCR_API_KEY", ""), "model": os.getenv("OCR_MODEL", "Unlimited-OCR"), "timeout": 1200, "concurrency": 1},
        "translation_model": {"enabled": True, "base_url": os.getenv("LLM_BASE_URL", ""), "api_key": os.getenv("LLM_API_KEY", ""), "model": os.getenv("LLM_MODEL", "")},
        "general_vision_model": {"enabled": bool(os.getenv("LLM_VISION_MODEL", "")), "base_url": os.getenv("LLM_BASE_URL", ""), "api_key": os.getenv("LLM_API_KEY", ""), "model": os.getenv("LLM_VISION_MODEL", ""), "timeout": 120, "concurrency": 1},
        "engineering_context_model": {"enabled": _bool("ENGINEERING_CONTEXT_ENABLED", False), "base_url": os.getenv("ENGINEERING_CONTEXT_URL", ""), "api_key": os.getenv("ENGINEERING_CONTEXT_API_KEY", ""), "model": os.getenv("ENGINEERING_CONTEXT_MODEL", "")},
        "vision_review_model": {"enabled": _bool("VISION_REVIEW_ENABLED", False), "base_url": os.getenv("VISION_REVIEW_URL", ""), "api_key": os.getenv("VISION_REVIEW_API_KEY", ""), "model": os.getenv("VISION_REVIEW_MODEL", "")},
        "text_review_model": {"enabled": _bool("TEXT_REVIEW_ENABLED", False), "base_url": os.getenv("TEXT_REVIEW_URL", ""), "api_key": os.getenv("TEXT_REVIEW_API_KEY", ""), "model": os.getenv("TEXT_REVIEW_MODEL", "")},
    },
}
