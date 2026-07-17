"""运行时大模型配置：持久化到 data/config.json，由管理员界面修改。

只存「运行时可变」项：base_url / api_key / model / temperature / json_mode / use_mock。
首次不存在时用 config.LLM_DEFAULTS 播种。内存缓存 + 文件，进程内单例。
"""
from __future__ import annotations

import json
import hashlib
import os
import tempfile
import threading
from copy import deepcopy
from datetime import datetime, timezone

from config import CONFIG_PATH, LLM_DEFAULTS

_ALLOWED = set(LLM_DEFAULTS.keys())
_lock = threading.Lock()
_cache: dict | None = None
_cache_mtime_ns: int | None = None
_MINERU_BACKENDS = {"service-default", "hybrid-http-client", "vlm-http-client"}

_TEST_FIELDS = (
    "enabled", "service_kind", "engine", "backend", "base_url", "api_key", "model", "timeout",
)
_REQUIRED_CAPABILITIES = {
    "translation_model": ("translation",),
    "general_vision_model": ("vision",),
    "mineru_api": ("health", "parse"),
    "paddle_ocr_vl": ("layout",),
    "unlimited_ocr": ("single", "multi"),
}


def required_capabilities(role: str, profile: dict) -> tuple[str, ...]:
    """Return the tests required for readiness under the active service mode."""
    supported = _REQUIRED_CAPABILITIES.get(role, ())
    backend = str(profile.get("backend") or "service-default").strip()
    if role == "mineru_api" and backend == "service-default":
        return ("parse",)
    return supported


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
        current = _load_current()
        _cache = current
        old = deepcopy(current)
        for k, v in patch.items():
            if k in _ALLOWED and v is not None:
                if k == "production_acceptance":
                    continue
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
        if workflow_fingerprint(old) != workflow_fingerprint(current):
            current["four_model_workflow"]["mode"] = "off"
        requested_mode = (current.get("four_model_workflow") or {}).get("mode", "off")
        old_mode = (old.get("four_model_workflow") or {}).get("mode", "off")
        if requested_mode != old_mode and requested_mode != "off":
            _validate_workflow_activation(current, requested_mode)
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


def mark_ocr(status: str, error: str = "") -> dict:
    """记录最近一次 OCR 服务测试结果。status: connected | failed | unverified。"""
    global _cache
    with _lock:
        current = dict(_cache) if _cache is not None else _load_current()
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
        current = dict(_cache) if _cache is not None else _load_current()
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
    cfg["enable_document_context"] = bool(
        cfg.get("enable_document_context", LLM_DEFAULTS["enable_document_context"])
    )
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
        if role == "paddle_ocr_vl" and item.get("service_kind") not in {
            "full_pipeline", "needs_confirmation",
        }:
            item["service_kind"] = "full_pipeline"
        if role == "unlimited_ocr" and item.get("engine") not in {"vllm", "sglang"}:
            item["engine"] = "vllm"
        merged_profiles[role] = item
    mineru = merged_profiles.get("mineru_api", {})
    if mineru.get("backend") not in _MINERU_BACKENDS:
        mineru["backend"] = "service-default"
    cfg["model_profiles"] = merged_profiles
    if not isinstance(cfg.get("service_test_results"), dict):
        cfg["service_test_results"] = {}
    workflow = cfg.get("four_model_workflow") if isinstance(cfg.get("four_model_workflow"), dict) else {}
    workflow = {**deepcopy(LLM_DEFAULTS["four_model_workflow"]), **workflow}
    if workflow.get("mode") not in {"off", "admin", "canary", "on"}:
        workflow["mode"] = "off"
    workflow["canary_user_ids"] = [str(value)[:64] for value in workflow.get("canary_user_ids", []) if str(value)]
    workflow["canary_document_kinds"] = [str(value)[:64] for value in workflow.get("canary_document_kinds", []) if str(value)]
    workflow["mineru_effort"] = workflow.get("mineru_effort") if workflow.get("mineru_effort") in {"medium", "high"} else "medium"
    workflow["unlimited_char_budget"] = max(1000, int(workflow.get("unlimited_char_budget", 12000)))
    workflow["unlimited_max_pages"] = max(1, min(4, int(workflow.get("unlimited_max_pages", 4))))
    workflow["render_dpi"] = max(72, min(600, int(workflow.get("render_dpi", 300))))
    for key in ("paddle_enhancement", "qwen_adjudication", "restricted_recovery"):
        workflow[key] = bool(workflow.get(key))
    workflow["active_component_version"] = str(
        workflow.get("active_component_version") or ""
    )[:64]
    history = workflow.get("component_history")
    workflow["component_history"] = [
        _safe_component_version(item)
        for item in (history if isinstance(history, list) else [])
        if isinstance(item, dict)
    ][-20:]
    invalidation = workflow.get("cache_invalidation")
    workflow["cache_invalidation"] = [
        value
        for value in (invalidation if isinstance(invalidation, list) else [])
        if value in {"parse", "locked_english", "translation", "export"}
    ]
    cfg["four_model_workflow"] = workflow
    acceptance = cfg.get("production_acceptance") if isinstance(cfg.get("production_acceptance"), dict) else {}
    acceptance = {**deepcopy(LLM_DEFAULTS["production_acceptance"]), **acceptance}
    if acceptance.get("status") not in {"unverified", "running", "passed", "failed", "stale"}:
        acceptance["status"] = "unverified"
    for key in ("fingerprint", "tested_at", "error"):
        acceptance[key] = str(acceptance.get(key) or "")[:1000]
    for key in ("checks", "metrics", "baseline"):
        if not isinstance(acceptance.get(key), dict):
            acceptance[key] = {}
    if not isinstance(acceptance.get("fallbacks"), list):
        acceptance["fallbacks"] = []
    cfg["production_acceptance"] = acceptance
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
    _sync_legacy_aliases(cfg)


def _load_current() -> dict:
    raw = _read_file()
    merged = {**LLM_DEFAULTS, **raw}
    _migrate_legacy(merged, raw)
    current = {k: merged.get(k, LLM_DEFAULTS[k]) for k in _ALLOWED}
    _normalize(current)
    return current


def _migrate_legacy(cfg: dict, raw: dict) -> None:
    """Copy legacy connection fields into canonical profiles without deleting old keys."""
    raw_profiles = raw.get("model_profiles") if isinstance(raw.get("model_profiles"), dict) else {}
    profiles = {k: dict(v) for k, v in raw_profiles.items() if isinstance(v, dict)}

    if "translation_model" not in profiles:
        profiles["translation_model"] = {
            "enabled": not bool(raw.get("use_mock", cfg.get("use_mock", False))),
            "base_url": raw.get("base_url", cfg.get("base_url", "")),
            "api_key": raw.get("api_key", cfg.get("api_key", "")),
            "model": raw.get("model", cfg.get("model", "")),
        }
    if "general_vision_model" not in profiles:
        vision_model = raw.get("vision_model", cfg.get("vision_model", ""))
        profiles["general_vision_model"] = {
            "enabled": bool(vision_model),
            "base_url": raw.get("base_url", cfg.get("base_url", "")),
            "api_key": raw.get("api_key", cfg.get("api_key", "")),
            "model": vision_model,
        }
    if "unlimited_ocr" not in profiles:
        profiles["unlimited_ocr"] = {
            "enabled": raw.get("ocr_backend") == "unlimited",
            "engine": "vllm",
            "base_url": raw.get("ocr_base_url", cfg.get("ocr_base_url", "")),
            "api_key": raw.get("ocr_api_key", cfg.get("ocr_api_key", "")),
            "model": raw.get("ocr_model", cfg.get("ocr_model", "Unlimited-OCR")),
        }
    else:
        profiles["unlimited_ocr"].setdefault("engine", "vllm")

    paddle = profiles.get("paddle_ocr_vl")
    if paddle is not None:
        base_url = str(paddle.get("base_url") or "").rstrip("/")
        paddle.setdefault(
            "service_kind", "needs_confirmation" if base_url.endswith("/v1") else "full_pipeline"
        )
    cfg["model_profiles"] = profiles


def _sync_legacy_aliases(cfg: dict) -> None:
    profiles = cfg.get("model_profiles") or {}
    translation = profiles.get("translation_model") or {}
    vision = profiles.get("general_vision_model") or {}
    unlimited = profiles.get("unlimited_ocr") or {}
    cfg.update(
        base_url=translation.get("base_url", ""),
        api_key=translation.get("api_key", ""),
        model=translation.get("model", ""),
        vision_model=vision.get("model", "") if vision.get("enabled") else "",
        ocr_backend="unlimited" if unlimited.get("enabled") else "vision",
        ocr_base_url=unlimited.get("base_url", ""),
        ocr_api_key=unlimited.get("api_key", ""),
        ocr_model=unlimited.get("model", ""),
    )


def service_fingerprint(profile: dict) -> str:
    payload = {key: profile.get(key) for key in _TEST_FIELDS}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def workflow_fingerprint(cfg: dict) -> str:
    """Hash only safe labels and opaque service fingerprints; never serialize secrets."""
    from core.document_ir import IR_SCHEMA_VERSION
    from core.document_pipeline import FOUR_MODEL_PIPELINE_VERSION
    from core.versioned_translation import PROMPT_VERSION
    from pathlib import Path

    profiles = cfg.get("model_profiles") if isinstance(cfg.get("model_profiles"), dict) else {}
    roles = (
        "mineru_api", "mineru_vlm", "paddle_ocr_vl", "unlimited_ocr", "general_vision_model",
        "vision_review_model", "translation_model", "engineering_context_model",
        "text_review_model",
    )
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
    workflow = cfg.get("four_model_workflow") if isinstance(cfg.get("four_model_workflow"), dict) else {}
    parsing = {
        key: workflow.get(key)
        for key in (
            "mineru_effort", "unlimited_char_budget", "unlimited_max_pages",
            "render_dpi", "paddle_enhancement", "qwen_adjudication",
            "restricted_recovery",
        )
    }
    root = Path(__file__).resolve().parent
    template_files = (
        root / "core" / "production_acceptance.py",
        root / "core" / "document_export.py",
        root / "web" / "static" / "offline_reader.html",
        root / "web" / "static" / "offline_reader.js",
        root / "web" / "static" / "offline_reader.css",
    )
    template_hashes = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in template_files if path.is_file()
    }
    payload = {
        "profiles": safe_profiles, "parsing": parsing,
        "versions": {
            "pipeline": FOUR_MODEL_PIPELINE_VERSION,
            "prompt": PROMPT_VERSION, "ir_schema": IR_SCHEMA_VERSION,
            "acceptance_seed": 20260715,
        },
        "templates": template_hashes,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def acceptance_view(cfg: dict | None = None) -> dict:
    cfg = deepcopy(cfg) if cfg is not None else get()
    stored = cfg.get("production_acceptance") if isinstance(cfg.get("production_acceptance"), dict) else {}
    view = {**deepcopy(LLM_DEFAULTS["production_acceptance"]), **deepcopy(stored)}
    current = workflow_fingerprint(cfg)
    if view.get("status") == "passed" and view.get("fingerprint") != current:
        view["status"] = "stale"
    view["current_fingerprint"] = current
    return view


def record_acceptance(result: dict) -> dict:
    global _cache, _cache_mtime_ns
    with _lock:
        current = _load_current()
        safe = {
            key: deepcopy(result.get(key, LLM_DEFAULTS["production_acceptance"].get(key)))
            for key in LLM_DEFAULTS["production_acceptance"]
        }
        current["production_acceptance"] = safe
        passed_current = (
            safe.get("status") == "passed"
            and safe.get("fingerprint") == workflow_fingerprint(current)
        )
        mode = current["four_model_workflow"]["mode"]
        if passed_current:
            _record_component_snapshot(current, safe)
        elif mode in {"canary", "on"}:
            current["four_model_workflow"]["mode"] = "off"
        elif mode == "admin" and not required_service_tests_ready(current):
            current["four_model_workflow"]["mode"] = "off"
        _normalize(current)
        _write(current)
        _cache = current
        _cache_mtime_ns = CONFIG_PATH.stat().st_mtime_ns
        return deepcopy(current)


def set_workflow_mode(mode: str) -> dict:
    global _cache
    if mode not in {"off", "admin", "canary", "on"}:
        raise ValueError("四模型工作流模式无效")
    with _lock:
        current = deepcopy(_cache) if _cache is not None else _load_current()
        if mode != "off":
            _validate_workflow_activation(current, mode)
        current["four_model_workflow"]["mode"] = mode
        if mode != "off":
            active = current["four_model_workflow"].get("active_component_version")
            for item in current["four_model_workflow"].get("component_history", []):
                if item.get("version_id") == active:
                    item["activated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _normalize(current)
        _write(current)
        _cache = current
        return deepcopy(current)


def last_passing_version(history: list[dict] | None) -> dict | None:
    """Return the newest safe component snapshot that passed acceptance."""
    for item in reversed(history or []):
        if isinstance(item, dict) and item.get("acceptance_status") == "passed":
            return deepcopy(item)
    return None


def rollback_component(version_id: str) -> dict:
    """Select a passed release and force fresh acceptance before traffic resumes."""
    global _cache
    requested = str(version_id or "")[:64]
    with _lock:
        current = deepcopy(_cache) if _cache is not None else _load_current()
        workflow = current["four_model_workflow"]
        selected = next((
            item for item in workflow.get("component_history", [])
            if item.get("version_id") == requested
            and item.get("acceptance_status") == "passed"
        ), None)
        if selected is None:
            raise ValueError("只能回退到曾通过自动验收的组件版本")
        settings = selected.get("workflow_settings") or {}
        for key in (
            "mineru_effort", "unlimited_char_budget", "unlimited_max_pages",
            "render_dpi", "paddle_enhancement", "qwen_adjudication",
            "restricted_recovery",
        ):
            if key in settings:
                workflow[key] = deepcopy(settings[key])
        workflow["active_component_version"] = requested
        workflow["mode"] = "off"
        workflow["cache_invalidation"] = [
            "parse", "locked_english", "translation", "export",
        ]
        current["production_acceptance"]["status"] = "stale"
        current["production_acceptance"]["error"] = "组件已回退，必须重新运行自动验收"
        _normalize(current)
        _write(current)
        _cache = current
        return deepcopy(current)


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
        if (
            current["four_model_workflow"]["mode"] != "off"
            and not required_service_tests_ready(current)
        ):
            current["four_model_workflow"]["mode"] = "off"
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
    from core.model_profiles import get_profile

    current = deepcopy(cfg) if cfg is not None else get()
    for role in _REQUIRED_CAPABILITIES:
        profile = get_profile(role, current)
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
