"""运行时大模型配置：持久化到 data/config.json，由管理员界面修改。

只存「运行时可变」项：base_url / api_key / model / temperature / json_mode / use_mock。
首次不存在时用 config.LLM_DEFAULTS 播种。内存缓存 + 文件，进程内单例。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone

from config import CONFIG_PATH, LLM_DEFAULTS

_ALLOWED = set(LLM_DEFAULTS.keys())
_lock = threading.Lock()
_cache: dict | None = None


def _read_file() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {}


def get() -> dict:
    """返回当前运行时配置（缺项用默认补全）。"""
    global _cache
    with _lock:
        if _cache is None:
            merged = {**LLM_DEFAULTS, **_read_file()}
            _cache = {k: merged[k] for k in _ALLOWED}
            _normalize(_cache)
            if not CONFIG_PATH.exists():
                _write(_cache)
        return dict(_cache)


def save(patch: dict) -> dict:
    """合并更新允许的字段并持久化，返回最新完整配置。"""
    global _cache
    with _lock:
        current = dict(_cache) if _cache is not None else {**LLM_DEFAULTS, **_read_file()}
        old = dict(current)
        for k, v in patch.items():
            if k in _ALLOWED and v is not None:
                current[k] = v
        current = {k: current.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
        current["temperature"] = float(current["temperature"])
        current["json_mode"] = bool(current["json_mode"])
        current["use_mock"] = bool(current["use_mock"])
        if _connection_inputs_changed(old, current):
            current["connection_status"] = "mock" if current["use_mock"] else "unverified"
            current["connection_error"] = ""
            current["connected_at"] = ""
        if _ocr_inputs_changed(old, current):
            current["ocr_status"] = "unverified"
            current["ocr_error"] = ""
        if _bbox_inputs_changed(old, current):
            current["bbox_status"] = "unverified"
            current["bbox_error"] = ""
        _normalize(current)
        _write(current)
        _cache = current
        return dict(current)


def mark_connection(status: str, error: str = "") -> dict:
    """记录最近一次真实连接测试结果。status: connected | failed | unverified | mock。"""
    global _cache
    with _lock:
        current = dict(_cache) if _cache is not None else {**LLM_DEFAULTS, **_read_file()}
        current = {k: current.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
        current["connection_status"] = status
        current["connection_error"] = error or ""
        current["connected_at"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds") if status == "connected" else ""
        )
        _normalize(current)
        _write(current)
        _cache = current
        return dict(current)


def mark_ocr(status: str, error: str = "") -> dict:
    """记录最近一次 OCR 服务测试结果。status: connected | failed | unverified。"""
    global _cache
    with _lock:
        current = dict(_cache) if _cache is not None else {**LLM_DEFAULTS, **_read_file()}
        current = {k: current.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
        current["ocr_status"] = status
        current["ocr_error"] = error or ""
        _normalize(current)
        _write(current)
        _cache = current
        return dict(current)


def mark_bbox(status: str, error: str = "") -> dict:
    """记录最近一次 BBox 检测测试结果。status: connected | failed | unverified。"""
    global _cache
    with _lock:
        current = dict(_cache) if _cache is not None else {**LLM_DEFAULTS, **_read_file()}
        current = {k: current.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
        current["bbox_status"] = status
        current["bbox_error"] = error or ""
        _normalize(current)
        _write(current)
        _cache = current
        return dict(current)


def _connection_inputs_changed(old: dict, new: dict) -> bool:
    keys = ("base_url", "api_key", "model", "temperature", "json_mode", "use_mock")
    return any(old.get(k) != new.get(k) for k in keys)


def _ocr_inputs_changed(old: dict, new: dict) -> bool:
    keys = ("ocr_backend", "ocr_base_url", "ocr_api_key", "ocr_model")
    return any(old.get(k) != new.get(k) for k in keys)


def _bbox_inputs_changed(old: dict, new: dict) -> bool:
    return old.get("bbox_backend") != new.get("bbox_backend")


def _normalize(cfg: dict) -> None:
    cfg["temperature"] = float(cfg.get("temperature", LLM_DEFAULTS["temperature"]))
    cfg["json_mode"] = bool(cfg.get("json_mode", LLM_DEFAULTS["json_mode"]))
    cfg["use_mock"] = bool(cfg.get("use_mock", LLM_DEFAULTS["use_mock"]))
    profiles = cfg.get("model_profiles")
    if not isinstance(profiles, dict):
        profiles = {}
    merged_profiles = {}
    for role, default in LLM_DEFAULTS.get("model_profiles", {}).items():
        raw = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        item = {**default, **raw}
        item["enabled"] = bool(item.get("enabled"))
        item["timeout"] = float(item.get("timeout", 600 if "ocr" in role else 60))
        item["concurrency"] = max(1, int(item.get("concurrency", 1)))
        merged_profiles[role] = item
    cfg["model_profiles"] = merged_profiles
    if cfg.get("ocr_backend") not in {"vision", "unlimited"}:
        cfg["ocr_backend"] = "vision"
    if cfg.get("bbox_backend") not in {"none", "paddleocr"}:
        cfg["bbox_backend"] = "none"
    if cfg["bbox_backend"] != "paddleocr":
        cfg["bbox_status"] = "unverified"
        cfg["bbox_error"] = ""
    status = cfg.get("connection_status") or ("mock" if cfg["use_mock"] else "unverified")
    if cfg["use_mock"]:
        status = "mock"
    elif status == "mock":
        # Backward compatibility: old config files did not store connection_status,
        # so they inherited the default MOCK status even when use_mock was false.
        status = "unverified"
    if status not in {"mock", "unverified", "connected", "failed"}:
        status = "unverified"
    cfg["connection_status"] = status
    if status != "failed":
        cfg["connection_error"] = ""
    if status != "connected":
        cfg["connected_at"] = ""
    ocr_status = cfg.get("ocr_status") or "unverified"
    if ocr_status not in {"unverified", "connected", "failed"}:
        ocr_status = "unverified"
    cfg["ocr_status"] = ocr_status
    if ocr_status != "failed":
        cfg["ocr_error"] = ""
    bbox_status = cfg.get("bbox_status") or "unverified"
    if bbox_status not in {"unverified", "connected", "failed"}:
        bbox_status = "unverified"
    cfg["bbox_status"] = bbox_status
    if bbox_status != "failed":
        cfg["bbox_error"] = ""


def _write(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="config-", suffix=".json", dir=CONFIG_PATH.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, CONFIG_PATH)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
