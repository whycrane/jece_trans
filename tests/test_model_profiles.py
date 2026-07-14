import asyncio

from core.model_profiles import get_profile, public_profiles, resolve_profile, role_limit


def test_profile_secret_is_masked():
    cfg = {"model_profiles": {"translation_model": {
        "enabled": True, "base_url": "http://local/v1", "api_key": "secret", "model": "local-model"
    }}}
    assert get_profile("translation_model", cfg)["model"] == "local-model"
    assert public_profiles(cfg)["translation_model"]["api_key"] == "********"


def test_context_fallback_resolves_to_translation_role_without_public_metadata():
    translation = {
        "enabled": True, "base_url": "http://local/v1", "api_key": "secret",
        "model": "local-model", "concurrency": 1,
    }
    for context in (None, {"enabled": False}, {"enabled": True, "base_url": "", "model": "context"}):
        profiles = {"translation_model": translation}
        if context is not None:
            profiles["engineering_context_model"] = context
        cfg = {"model_profiles": profiles}

        resolved_role, profile = resolve_profile("engineering_context_model", cfg)
        assert resolved_role == "translation_model"
        assert profile["model"] == "local-model"
        assert all(not key.startswith("_") for key in profile)
        assert all(not key.startswith("_") for item in public_profiles(cfg).values() for key in item)


def test_context_fallback_shares_translation_semaphore_but_explicit_profile_is_independent():
    async def peak_concurrency(cfg):
        active = 0
        peak = 0

        async def enter(role):
            nonlocal active, peak
            async with role_limit(role, cfg):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1

        await asyncio.gather(enter("translation_model"), enter("engineering_context_model"))
        return peak

    translation = {
        "enabled": True, "base_url": "http://translation/v1", "api_key": "key",
        "model": "translation", "concurrency": 1,
    }
    fallback_cfg = {"model_profiles": {
        "translation_model": translation,
        "engineering_context_model": {"enabled": True, "base_url": "", "model": "context"},
    }}
    assert asyncio.run(peak_concurrency(fallback_cfg)) == 1

    explicit_cfg = {"model_profiles": {
        "translation_model": translation,
        "engineering_context_model": {
            "enabled": True, "base_url": "http://context/v1", "api_key": "ctx",
            "model": "context", "concurrency": 1,
        },
    }}
    assert resolve_profile("engineering_context_model", explicit_cfg)[0] == "engineering_context_model"
    assert asyncio.run(peak_concurrency(explicit_cfg)) == 2
