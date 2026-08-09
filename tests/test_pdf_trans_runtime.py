from __future__ import annotations

import math
from pathlib import Path

import pytest

import core.pdf_trans_runtime as runtime_module
from core.pdf_trans_runtime import (
    PDF_TRANS_PIPELINE_VERSION,
    PDF_TRANS_UPSTREAM_COMMIT,
    PdfTransRuntimeConfig,
    build_mineru_client,
    build_translator,
    run_pdf_translation,
    runtime_from_config,
)


def _cfg() -> dict:
    return {
        "model_profiles": {
            "mineru_api": {
                "enabled": True,
                "base_url": "http://mineru.internal:7100",
                "api_key": "mineru-secret",
                "backend": "hybrid-http-client",
                "server_url": "http://gpu.internal:8000",
                "timeout": 1800,
                "concurrency": 1,
            },
            "translation_model": {
                "enabled": True,
                "base_url": "http://llm.internal/v1",
                "api_key": "llm-secret",
                "model": "qwen",
                "timeout": 120,
                "concurrency": 4,
                "enable_thinking": False,
            },
        }
    }


def test_runtime_uses_separate_mineru_server_url_and_translation_endpoint():
    runtime = runtime_from_config(_cfg())

    assert isinstance(runtime, PdfTransRuntimeConfig)
    assert runtime.mineru_base_url == "http://mineru.internal:7100"
    assert runtime.mineru_server_url == "http://gpu.internal:8000"
    assert runtime.translation_base_url == "http://llm.internal/v1"
    assert runtime.translation_concurrency == 4
    assert PDF_TRANS_UPSTREAM_COMMIT == "0257013a096d2a1157160f6bb038d9207784a874"
    assert PDF_TRANS_PIPELINE_VERSION == "pdf-trans:0257013a096d:pdf-adapter-v1"


def test_runtime_does_not_mutate_config_and_normalizes_hybrid_engine_server_url():
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"].update(
        backend="hybrid-engine", server_url="http://unused.internal:9000"
    )
    before = repr(cfg)

    runtime = runtime_from_config(cfg)

    assert runtime.mineru_server_url is None
    assert repr(cfg) == before


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("mineru_api", "enabled"), False, "启用"),
        (("mineru_api", "base_url"), " ", "base_url"),
        (("mineru_api", "backend"), "other", "backend"),
        (("mineru_api", "timeout"), math.inf, "timeout"),
        (("mineru_api", "concurrency"), True, "concurrency"),
        (("translation_model", "enabled"), False, "启用"),
        (("translation_model", "base_url"), "", "base_url"),
        (("translation_model", "model"), "", "model"),
        (("translation_model", "timeout"), 0, "timeout"),
        (("translation_model", "concurrency"), False, "concurrency"),
        (("translation_model", "enable_thinking"), "false", "enable_thinking"),
    ],
)
def test_runtime_rejects_invalid_active_profile_values(path, value, message):
    cfg = _cfg()
    cfg["model_profiles"][path[0]][path[1]] = value

    with pytest.raises(ValueError, match=message):
        runtime_from_config(cfg)


def test_runtime_requires_server_url_only_for_remote_mineru_backend():
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"]["server_url"] = ""

    with pytest.raises(ValueError, match="server_url"):
        runtime_from_config(cfg)


@pytest.mark.parametrize(
    ("role", "field", "value"),
    [
        ("translation_model", "base_url", "http://user:secret@llm.internal/v1"),
        ("translation_model", "base_url", " http://llm.internal/v1"),
        ("mineru_api", "base_url", "http://mineru.internal:0"),
        ("mineru_api", "server_url", "http://gpu.internal/path?token=secret"),
    ],
)
def test_runtime_rejects_invalid_service_urls_without_echoing_them(role, field, value):
    cfg = _cfg()
    cfg["model_profiles"][role][field] = value

    with pytest.raises(ValueError) as error:
        runtime_from_config(cfg)

    assert "secret" not in str(error.value)
    assert "llm.internal" not in str(error.value)


def test_mineru_client_uses_runtime_values_and_optional_bearer_header(monkeypatch):
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(runtime_module, "MinerUClient", Client)
    runtime = runtime_from_config(_cfg())
    cancelled = lambda: False
    status_callback = lambda status: None

    build_mineru_client(runtime, cancelled=cancelled, status_callback=status_callback)

    assert captured == {
        "svr_url": "http://mineru.internal:7100",
        "backend": "hybrid-http-client",
        "server_url": "http://gpu.internal:8000",
        "task_timeout_seconds": 1800.0,
        "headers": {"Authorization": "Bearer mineru-secret"},
        "cancelled": cancelled,
        "status_callback": status_callback,
    }


def test_mineru_client_omits_bearer_header_for_blank_key(monkeypatch):
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(runtime_module, "MinerUClient", Client)
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"]["api_key"] = "  "

    build_mineru_client(runtime_from_config(cfg), cancelled=lambda: False, status_callback=None)

    assert captured["headers"] == {}


def test_translator_uses_only_runtime_values(monkeypatch):
    captured = {}

    class Translator:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(runtime_module, "OpenAICompatibleTranslator", Translator)

    build_translator(runtime_from_config(_cfg()))

    assert captured == {
        "base_url": "http://llm.internal/v1",
        "api_key": "llm-secret",
        "model": "qwen",
        "timeout_seconds": 120.0,
        "concurrency": 4,
        "enable_thinking": False,
    }


def test_run_pdf_translation_owns_contexts_and_passes_workflow_hooks(monkeypatch, tmp_path: Path):
    calls = {}

    class Resource:
        def __init__(self, name):
            self.name = name
            self.entered = self.exited = False

        def __enter__(self):
            self.entered = True
            return self

        def __exit__(self, *_args):
            self.exited = True

    mineru = Resource("mineru")
    translator = Resource("translator")
    monkeypatch.setattr(runtime_module, "build_mineru_client", lambda *_args, **_kwargs: mineru)
    monkeypatch.setattr(runtime_module, "build_translator", lambda _runtime: translator)

    expected = object()
    def fake_process(source, **kwargs):
        calls["source"] = source
        calls.update(kwargs)
        return expected

    monkeypatch.setattr(runtime_module.workflow, "process_pdf", fake_process)
    progress = lambda stage, done, total: None
    cancelled = lambda: False
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF")

    result = run_pdf_translation(source, tmp_path / "work", _cfg(), progress=progress, cancelled=cancelled)

    assert result is expected
    assert mineru.entered and mineru.exited
    assert translator.entered and translator.exited
    assert calls["source"] == source
    assert calls["client"] is mineru
    assert calls["translator"] is translator
    assert calls["data_dir"] == tmp_path / "work"
    assert calls["translation_concurrency"] == 4
    assert calls["progress"] is progress
    assert calls["cancelled"] is cancelled
