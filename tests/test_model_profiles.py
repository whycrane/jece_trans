from core.model_profiles import get_profile, public_profiles


def test_profile_secret_is_masked():
    cfg = {"model_profiles": {"translation_model": {
        "enabled": True, "base_url": "http://local/v1", "api_key": "secret", "model": "local-model"
    }}}
    assert get_profile("translation_model", cfg)["model"] == "local-model"
    assert public_profiles(cfg)["translation_model"]["api_key"] == "********"
