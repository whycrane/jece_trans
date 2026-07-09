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
GLOSSARY_PATH = DATA_DIR / "terms.json"
CONFIG_PATH = DATA_DIR / "config.json"
for d in (DATA_DIR, UPLOAD_DIR, OUTPUT_DIR):
    d.mkdir(parents=True, exist_ok=True)


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # 管理员鉴权
    admin_password: str = os.getenv("ADMIN_PASSWORD", "admin")
    session_secret: str = os.getenv("SESSION_SECRET", "change-me-please")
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
}
