"""Resolve role-based model profiles while retaining legacy configuration fallback."""
from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager

import config_store
from config import settings

_semaphores: dict[tuple[int, str, int], asyncio.Semaphore] = {}


def get_profile(role: str, cfg: dict | None = None) -> dict:
    return resolve_profile(role, cfg)[1]


def resolve_profile(role: str, cfg: dict | None = None) -> tuple[str, dict]:
    """Return the canonical runtime role and profile without mutating public config."""
    cfg = cfg or config_store.get()
    profile = copy.deepcopy((cfg.get("model_profiles") or {}).get(role) or {})
    if role in {"engineering_context_model", "text_review_model"} and not _complete(profile):
        return "translation_model", _profile_for_role("translation_model", cfg)
    if role == "vision_review_model" and not _complete(profile):
        return "general_vision_model", _profile_for_role("general_vision_model", cfg)
    return role, _profile_for_role(role, cfg, profile)


def _profile_for_role(role: str, cfg: dict, profile: dict | None = None) -> dict:
    profile = copy.deepcopy((cfg.get("model_profiles") or {}).get(role) or {}) if profile is None else profile
    if role == "translation_model" and not profile.get("base_url"):
        profile.update(enabled=not cfg.get("use_mock"), base_url=cfg.get("base_url", ""),
                       api_key=cfg.get("api_key", ""), model=cfg.get("model", ""))
    elif role == "general_vision_model" and not profile.get("base_url") and cfg.get("vision_model"):
        profile.update(enabled=True, base_url=cfg.get("base_url", ""),
                       api_key=cfg.get("api_key", ""), model=cfg.get("vision_model", ""))
    elif role == "unlimited_ocr" and not profile.get("base_url") and cfg.get("ocr_backend") == "unlimited":
        profile.update(enabled=True, base_url=cfg.get("ocr_base_url", ""),
                       api_key=cfg.get("ocr_api_key", ""), model=cfg.get("ocr_model", ""))
    profile.setdefault("enabled", False)
    profile.setdefault("timeout", settings.ocr_timeout if "ocr" in role else settings.timeout)
    profile.setdefault("concurrency", settings.max_concurrency)
    return profile


def _complete(profile: dict) -> bool:
    return bool(profile.get("enabled") and profile.get("base_url") and profile.get("model"))


def public_profiles(cfg: dict | None = None) -> dict:
    cfg = cfg or config_store.get()
    out = {}
    for role, raw in (cfg.get("model_profiles") or {}).items():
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
