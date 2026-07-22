"""Resolve the active role-based model profiles."""
from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager

import config_store
from config import settings

_semaphores: dict[tuple[int, str, int], asyncio.Semaphore] = {}
_ACTIVE_ROLES = {"mineru_api", "translation_model"}
_TRANSLATION_ALIASES = {"engineering_context_model", "text_review_model"}


def get_profile(role: str, cfg: dict | None = None) -> dict:
    return resolve_profile(role, cfg)[1]


def capability_fingerprint_profile(role: str, cfg: dict | None = None) -> dict:
    """Return the normalized inputs that determine capability-test validity."""
    current = cfg or config_store.get()
    profile = get_profile(role, current)
    if role != "translation_model":
        return profile
    raw_temperature = current.get("temperature", 0.2)
    raw_json_mode = current.get("json_mode", False)
    raw_use_mock = current.get("use_mock", False)
    json_mode = (
        raw_json_mode.strip().lower() in {"1", "true", "yes", "on"}
        if isinstance(raw_json_mode, str)
        else bool(raw_json_mode)
    )
    use_mock = (
        raw_use_mock.strip().lower() in {"1", "true", "yes", "on"}
        if isinstance(raw_use_mock, str)
        else bool(raw_use_mock)
    )
    return {
        **profile,
        "temperature": float(
            0.2 if raw_temperature in {None, ""} else raw_temperature
        ),
        "json_mode": json_mode,
        "use_mock": use_mock,
    }


def resolve_profile(role: str, cfg: dict | None = None) -> tuple[str, dict]:
    """Return the canonical runtime role and profile without mutating public config."""
    cfg = cfg or config_store.get()
    if role in _TRANSLATION_ALIASES:
        return "translation_model", _profile_for_role("translation_model", cfg)
    if role not in _ACTIVE_ROLES:
        return role, _inactive_profile(role)
    profile = copy.deepcopy((cfg.get("model_profiles") or {}).get(role) or {})
    return role, _profile_for_role(role, cfg, profile)


def _profile_for_role(role: str, cfg: dict, profile: dict | None = None) -> dict:
    profile = copy.deepcopy((cfg.get("model_profiles") or {}).get(role) or {}) if profile is None else profile
    profile.setdefault("enabled", False)
    profile.setdefault("timeout", settings.ocr_timeout if "ocr" in role else settings.timeout)
    profile.setdefault("concurrency", settings.max_concurrency)
    return profile


def _inactive_profile(role: str) -> dict:
    return {
        "enabled": False,
        "base_url": "",
        "api_key": "",
        "model": "",
        "timeout": settings.ocr_timeout if "ocr" in role else settings.timeout,
        "concurrency": settings.max_concurrency,
    }


def public_profiles(cfg: dict | None = None) -> dict:
    cfg = cfg or config_store.get()
    out = {}
    for role in _ACTIVE_ROLES:
        raw = (cfg.get("model_profiles") or {}).get(role) or {}
        item = dict(raw)
        item["api_key"] = "********" if item.get("api_key") else ""
        out[role] = item
    return out


@asynccontextmanager
async def role_limit(role: str, cfg: dict | None = None):
    """Enforce each role's configured process-local concurrency limit."""
    canonical_role, profile = resolve_profile(role, cfg)
    limit = max(1, int(profile.get("concurrency") or 1))
    loop = asyncio.get_running_loop()
    key = (id(loop), canonical_role, limit)
    sem = _semaphores.setdefault(key, asyncio.Semaphore(limit))
    async with sem:
        yield
