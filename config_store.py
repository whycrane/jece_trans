"""运行时大模型配置：持久化到 data/config.json，由管理员界面修改。

只存「运行时可变」项：base_url / api_key / model / temperature / json_mode / use_mock。
首次不存在时用 config.LLM_DEFAULTS 播种。内存缓存 + 文件，进程内单例。
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import tempfile
import threading
from copy import deepcopy
from datetime import datetime, timezone

from config import CONFIG_PATH, LLM_DEFAULTS
from core.service_urls import normalize_optional_service_url

_ALLOWED = set(LLM_DEFAULTS.keys())
_lock = threading.Lock()
_cache: dict | None = None
_cache_mtime_ns: int | None = None
_TEST_FIELDS = (
    "enabled", "service_kind", "engine", "backend", "server_url", "base_url", "model",
    "timeout", "concurrency", "enable_thinking", "temperature", "json_mode", "use_mock",
)
_REQUIRED_CAPABILITIES = {
    "mineru_api": ("health", "parse"),
    "translation_model": ("connectivity", "translation"),
}


def required_capabilities(role: str, profile: dict) -> tuple[str, ...]:
    """Return the tests required for readiness under the active service mode."""
    return _REQUIRED_CAPABILITIES.get(role, ())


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
    global _cache, _cache_mtime_ns
    with _lock:
        try:
            mtime_ns = CONFIG_PATH.stat().st_mtime_ns
        except FileNotFoundError:
            mtime_ns = None
        if _cache is None or mtime_ns != _cache_mtime_ns:
            _cache = _load_current()
            if not CONFIG_PATH.exists():
                _write(_cache)
            _cache_mtime_ns = CONFIG_PATH.stat().st_mtime_ns if CONFIG_PATH.exists() else None
        return deepcopy(_cache)


def normalize_runtime(cfg: dict) -> dict:
    """Return a normalized copy of submitted, not-yet-active runtime configuration."""
    current = {k: deepcopy(cfg.get(k, LLM_DEFAULTS[k])) for k in _ALLOWED}
    _normalize(current)
    return current


def save(patch: dict) -> dict:
    """合并更新允许的字段并持久化，返回最新完整配置。"""
    global _cache, _cache_mtime_ns
    with _lock:
        # Work on an isolated candidate so a rejected save cannot poison the
        # in-memory cache or partially replace an already-valid configuration.
        old = _load_current()
        current = deepcopy(old)
        old = deepcopy(old)
        for k, v in patch.items():
            if k in _ALLOWED and v is not None:
                if k == "model_profiles" and isinstance(v, dict):
                    previous_profiles = current.get("model_profiles") or {}
                    merged_profiles = {}
                    for role, default in LLM_DEFAULTS.get("model_profiles", {}).items():
                        old_profile = previous_profiles.get(role)
                        old_profile = old_profile if isinstance(old_profile, dict) else {}
                        supplied = v.get(role)
                        supplied = supplied if isinstance(supplied, dict) else {}
                        profile = {**old_profile, **supplied}
                        if supplied.get("api_key") in {"", "********", None}:
                            profile["api_key"] = old_profile.get("api_key", "")
                        merged_profiles[role] = profile
                    current[k] = merged_profiles
                else:
                    current[k] = v
        current = {k: current.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
        current["temperature"] = float(current["temperature"])
        current["json_mode"] = bool(current["json_mode"])
        current["use_mock"] = bool(current["use_mock"])
        if _connection_inputs_changed(old, current):
            current["connection_status"] = "mock" if current["use_mock"] else "unverified"
            current["connection_error"] = ""
            current["connected_at"] = ""
        _normalize(current)
        _write(current)
        _cache = current
        _cache_mtime_ns = CONFIG_PATH.stat().st_mtime_ns
        return dict(current)


def mark_connection(status: str, error: str = "") -> dict:
    """记录最近一次真实连接测试结果。status: connected | failed | unverified | mock。"""
    global _cache
    with _lock:
        current = dict(_cache) if _cache is not None else _load_current()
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


def _connection_inputs_changed(old: dict, new: dict) -> bool:
    keys = ("base_url", "api_key", "model", "temperature", "json_mode", "use_mock")
    return any(old.get(k) != new.get(k) for k in keys)


def _normalize_timeout(role: str, value: object) -> float:
    if type(value) not in {int, float}:
        raise ValueError(f"{role}.timeout 必须是大于 0 的有限数字")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"{role}.timeout 必须是大于 0 的有限数字")
    return timeout


def _normalize_concurrency(role: str, value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{role}.concurrency 必须是大于 0 的整数")
    return value


def _normalize(cfg: dict) -> None:
    cfg["temperature"] = float(cfg.get("temperature", LLM_DEFAULTS["temperature"]))
    cfg["json_mode"] = bool(cfg.get("json_mode", LLM_DEFAULTS["json_mode"]))
    cfg["use_mock"] = bool(cfg.get("use_mock", LLM_DEFAULTS["use_mock"]))
    cfg["enable_document_context"] = bool(
        cfg.get("enable_document_context", LLM_DEFAULTS["enable_document_context"])
    )
    profiles = cfg.get("model_profiles")
    if not isinstance(profiles, dict):
        profiles = {}
    merged_profiles = {}
    for role, default in LLM_DEFAULTS.get("model_profiles", {}).items():
        raw = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        item = {key: raw.get(key, value) for key, value in default.items()}
        item["enabled"] = bool(item.get("enabled"))
        item["timeout"] = _normalize_timeout(role, item.get("timeout"))
        item["concurrency"] = _normalize_concurrency(role, item.get("concurrency"))
        item["base_url"] = normalize_optional_service_url(
            item.get("base_url"), f"{role}.base_url"
        )
        if role == "mineru_api":
            backend = item.get("backend", "hybrid-engine")
            if backend not in {"hybrid-engine", "hybrid-http-client"}:
                raise ValueError("MinerU backend 仅支持 hybrid-engine 或 hybrid-http-client")
            item["backend"] = backend
            item["server_url"] = normalize_optional_service_url(
                item.get("server_url"), f"{role}.server_url"
            )
            if (
                item["enabled"]
                and backend == "hybrid-http-client"
                and not item["server_url"]
            ):
                raise ValueError("hybrid-http-client 模式下必须填写 MinerU server_url")
            if backend == "hybrid-engine":
                item["server_url"] = ""
        if role == "translation_model":
            thinking = item.get("enable_thinking")
            if thinking is not None and type(thinking) is not bool:
                raise ValueError("enable_thinking 只能是 true、false 或空值")
            item["enable_thinking"] = thinking
        merged_profiles[role] = item
    cfg["model_profiles"] = merged_profiles
    if not isinstance(cfg.get("service_test_results"), dict):
        cfg["service_test_results"] = {}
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
    _sync_legacy_aliases(cfg)


def _load_current() -> dict:
    raw = _read_file()
    merged = {**LLM_DEFAULTS, **raw}
    current = {k: merged.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
    _normalize(current)
    return current


def _sync_legacy_aliases(cfg: dict) -> None:
    profiles = cfg.get("model_profiles") or {}
    translation = profiles.get("translation_model") or {}
    cfg.update(
        base_url=translation.get("base_url", ""),
        api_key=translation.get("api_key", ""),
        model=translation.get("model", ""),
    )


def service_fingerprint(profile: dict) -> str:
    payload = {key: profile.get(key) for key in _TEST_FIELDS}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def workflow_fingerprint(cfg: dict) -> str:
    """Hash only active service identities; historical workflow data is ignored."""
    profiles = cfg.get("model_profiles") if isinstance(cfg.get("model_profiles"), dict) else {}
    roles = ("mineru_api", "translation_model")
    safe_profiles = {}
    for role in roles:
        profile = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        safe_profiles[role] = {
            "enabled": bool(profile.get("enabled")),
            "model": str(profile.get("model") or ""),
            "engine": str(profile.get("engine") or ""),
            "service_kind": str(profile.get("service_kind") or ""),
            "timeout": profile.get("timeout"), "concurrency": profile.get("concurrency"),
            "service_fingerprint": service_fingerprint(profile),
        }
    payload = {"profiles": safe_profiles}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def acceptance_view(cfg: dict | None = None) -> dict:
    """Expose the retired acceptance feature as inert state only."""
    current = workflow_fingerprint(cfg if cfg is not None else get())
    return {"status": "retired", "current_fingerprint": current}


def record_acceptance(result: dict) -> dict:
    raise ValueError("四模型生产自动验收已停用")


def set_workflow_mode(mode: str) -> dict:
    if mode not in {"off", "admin", "canary", "on"}:
        raise ValueError("四模型工作流模式无效")
    if mode != "off":
        raise ValueError("四模型工作流已停用")
    return get()


def last_passing_version(history: list[dict] | None) -> dict | None:
    """Return the newest safe component snapshot that passed acceptance."""
    for item in reversed(history or []):
        if isinstance(item, dict) and item.get("acceptance_status") == "passed":
            return deepcopy(item)
    return None


def rollback_component(version_id: str) -> dict:
    raise ValueError("四模型组件回退已停用")


def _safe_component_version(item: dict) -> dict:
    checks = item.get("checks") if isinstance(item.get("checks"), dict) else {}
    settings = item.get("workflow_settings") if isinstance(item.get("workflow_settings"), dict) else {}
    return {
        "version_id": "".join(
            char for char in str(item.get("version_id") or "")
            if char.isalnum() or char in {"-", "_"}
        )[:64],
        "fingerprint": str(item.get("fingerprint") or "")[:128],
        "tested_at": str(item.get("tested_at") or "")[:64],
        "activated_at": str(item.get("activated_at") or "")[:64],
        "acceptance_status": (
            "passed" if item.get("acceptance_status") == "passed" else "failed"
        ),
        "pipeline_version": str(item.get("pipeline_version") or "")[:128],
        "prompt_version": str(item.get("prompt_version") or "")[:128],
        "template_hashes": {
            str(key)[:128]: str(value)[:128]
            for key, value in (
                item.get("template_hashes")
                if isinstance(item.get("template_hashes"), dict) else {}
            ).items()
        },
        "checks": {
            str(key)[:64]: bool(
                value.get("ok", value.get("passed", False))
                if isinstance(value, dict) else value
            )
            for key, value in checks.items()
        },
        "workflow_settings": {
            key: deepcopy(settings[key])
            for key in (
                "mineru_effort", "unlimited_char_budget", "unlimited_max_pages",
                "render_dpi", "paddle_enhancement", "qwen_adjudication",
                "restricted_recovery",
            )
            if key in settings
        },
    }


def _record_component_snapshot(current: dict, acceptance: dict) -> None:
    from pathlib import Path
    from core.document_pipeline import FOUR_MODEL_PIPELINE_VERSION
    from core.versioned_translation import PROMPT_VERSION

    workflow = current["four_model_workflow"]
    fingerprint = str(acceptance.get("fingerprint") or "")
    version_id = f"release-{fingerprint[:12]}"
    snapshot = _safe_component_version({
        "version_id": version_id,
        "fingerprint": fingerprint,
        "tested_at": acceptance.get("tested_at"),
        "acceptance_status": "passed",
        "checks": acceptance.get("checks"),
        "workflow_settings": workflow,
        "pipeline_version": FOUR_MODEL_PIPELINE_VERSION,
        "prompt_version": PROMPT_VERSION,
        "template_hashes": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (
                Path(__file__).resolve().parent / "core" / "document_export.py",
                Path(__file__).resolve().parent / "web" / "static" / "offline_reader.html",
                Path(__file__).resolve().parent / "web" / "static" / "offline_reader.js",
                Path(__file__).resolve().parent / "web" / "static" / "offline_reader.css",
            )
            if path.is_file()
        },
    })
    history = [
        item for item in workflow.get("component_history", [])
        if item.get("version_id") != version_id
    ]
    history.append(snapshot)
    workflow["component_history"] = history[-20:]
    workflow["active_component_version"] = version_id
    workflow["cache_invalidation"] = []


def record_service_test(role: str, capability: str, profile: dict, result: dict) -> None:
    global _cache
    if role not in _REQUIRED_CAPABILITIES or capability not in _REQUIRED_CAPABILITIES[role]:
        raise ValueError("未知模型服务测试能力")
    status = str(result.get("status") or "failed")
    if status not in {"connected", "failed"}:
        status = "failed"
    allowed = {
        "status": status,
        "latency_ms": max(0, int(result.get("latency_ms") or 0)),
        "tested_at": str(result.get("tested_at") or ""),
        "error": str(result.get("error") or "")[:500],
    }
    with _lock:
        current = deepcopy(_cache) if _cache is not None else _load_current()
        results = dict(current.get("service_test_results") or {})
        fingerprint = service_fingerprint(profile)
        previous = results.get(role) if isinstance(results.get(role), dict) else {}
        capabilities = (
            dict(previous.get("capabilities") or {})
            if previous.get("fingerprint") == fingerprint else {}
        )
        capabilities[capability] = allowed
        results[role] = {"fingerprint": fingerprint, "capabilities": capabilities}
        current["service_test_results"] = results
        _write(current)
        _cache = current


def service_test_view(
    role: str, profile: dict, cfg: dict | None = None,
) -> dict:
    if role not in _REQUIRED_CAPABILITIES:
        return _unverified_test_view()
    current = cfg if cfg is not None else get()
    stored = (current.get("service_test_results") or {}).get(role) or {}
    if stored.get("fingerprint") != service_fingerprint(profile):
        return _unverified_test_view()
    items = stored.get("capabilities") if isinstance(stored.get("capabilities"), dict) else {}
    required = required_capabilities(role, profile)
    passed = [
        name for name in required if (items.get(name) or {}).get("status") == "connected"
    ]
    attempted = [name for name in required if name in items]
    status = (
        "connected" if len(passed) == len(required)
        else "partial" if passed
        else "failed" if attempted
        else "unverified"
    )
    return {
        "status": status,
        "passed_capabilities": passed,
        "latency_ms": sum(int((items.get(name) or {}).get("latency_ms") or 0) for name in attempted),
        "tested_at": max(
            [str((items.get(name) or {}).get("tested_at") or "") for name in attempted],
            default="",
        ),
        "error": "；".join(
            str((items.get(name) or {}).get("error") or "")
            for name in attempted if (items.get(name) or {}).get("error")
        )[:500],
    }


def required_service_tests_ready(cfg: dict | None = None) -> bool:
    from core.model_profiles import capability_fingerprint_profile

    current = deepcopy(cfg) if cfg is not None else get()
    for role in _REQUIRED_CAPABILITIES:
        profile = capability_fingerprint_profile(role, current)
        if not profile.get("enabled"):
            return False
        if service_test_view(role, profile, current)["status"] != "connected":
            return False
    return True


def _validate_workflow_activation(cfg: dict, mode: str) -> None:
    if mode == "admin" and not required_service_tests_ready(cfg):
        raise ValueError(
            "必需模型服务能力测试尚未全部通过，不能启用仅管理员模式"
        )
    if mode in {"canary", "on"} and acceptance_view(cfg)["status"] != "passed":
        raise ValueError("四模型自动验收尚未通过，不能开放生产流量")


def _unverified_test_view() -> dict:
    return {
        "status": "unverified",
        "passed_capabilities": [],
        "latency_ms": 0,
        "tested_at": "",
        "error": "",
    }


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
