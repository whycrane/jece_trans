import asyncio
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest
from pdf_trans.client import MinerUClient

import core.service_capability_tests as capability_module
from core.service_capability_tests import (
    CapabilityResult,
    _safe_gateway_url,
    profile_role,
    run_capability,
)


TRANSLATION_SAMPLE = "The design pressure of pump P-101 is 1.6 MPa."


def _cfg():
    base = {
        "enabled": True,
        "base_url": "http://service",
        "api_key": "key",
        "model": "configured-model",
    }
    return {
        "use_mock": False,
        "model_profiles": {
            "translation_model": {**base, "base_url": "http://llm/v1"},
            "mineru_api": {**base, "model": ""},
        },
    }


class _TextOnlyClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def translate_text(self, source, cfg=None):
        self.calls.append((source, cfg))
        return self.replies.pop(0)


class _FailingTextClient:
    async def translate_text(self, source, cfg=None):
        raise RuntimeError(
            "401 Unauthorized; bearer sk-test-secret; "
            "body=The design pressure of pump P-101 is 1.6 MPa."
        )


def test_capability_result_public_shape():
    result = CapabilityResult(
        True, "connected", "mineru", "health", 25, "协议 1", "",
        "2026-07-15T00:00:00+00:00",
    )
    assert result.to_public() == {
        "ok": True,
        "status": "connected",
        "service": "mineru",
        "capability": "health",
        "latency_ms": 25,
        "summary": "协议 1",
        "error": "",
        "tested_at": "2026-07-15T00:00:00+00:00",
    }


def test_profile_role_allowlist_uses_generic_translation_capabilities():
    assert profile_role("openai", "connectivity") == "translation_model"
    assert profile_role("openai", "translation") == "translation_model"
    assert profile_role("mineru", "health") == "mineru_api"
    assert profile_role("mineru", "parse") == "mineru_api"
    with pytest.raises(ValueError, match="未知模型服务测试能力"):
        profile_role("openai", "vision")


def test_connectivity_uses_only_translate_text_with_test_source_and_configured_model():
    client = _TextOnlyClient(["ok"])

    result = asyncio.run(
        run_capability("openai", "connectivity", _cfg(), client=client)
    )

    assert result.ok is True
    assert result.summary == "模型请求成功"
    assert len(client.calls) == 1
    source, cfg = client.calls[0]
    assert source == "test"
    assert cfg["model_profiles"]["translation_model"]["model"] == "configured-model"


@pytest.mark.parametrize("reply", ["", "   "])
def test_connectivity_rejects_empty_response_without_echoing_it(reply):
    result = asyncio.run(
        run_capability("openai", "connectivity", _cfg(), client=_TextOnlyClient([reply]))
    )

    assert result.ok is False
    assert result.status == "failed"
    assert result.error == "翻译模型未返回有效内容"


def test_model_request_failure_returns_safe_summary_and_logs_context(caplog):
    caplog.set_level("ERROR", logger="core.service_capability_tests")

    result = asyncio.run(
        run_capability("openai", "connectivity", _cfg(), client=_FailingTextClient())
    )

    assert result.ok is False
    assert "RuntimeError" in result.error
    assert "401" in result.error
    assert "sk-test-secret" not in result.error
    assert TRANSLATION_SAMPLE not in result.error
    assert "service=openai" in caplog.text
    assert "capability=connectivity" in caplog.text
    assert "model=configured-model" in caplog.text
    assert "base_url=http://llm/v1" in caplog.text
    assert "sk-test-secret" not in caplog.text
    assert TRANSLATION_SAMPLE not in caplog.text


def test_safe_gateway_url_removes_userinfo_query_and_fragment():
    assert _safe_gateway_url(
        "http://name:secret@example.test/v1?api_key=hidden#fragment"
    ) == "http://example.test/v1"


def test_translation_uses_fixed_english_sample_and_preserves_engineering_tokens():
    client = _TextOnlyClient(["泵 P-101 的设计压力为 1.6 MPa。"])

    result = asyncio.run(
        run_capability("openai", "translation", _cfg(), client=client)
    )

    assert result.ok is True
    assert result.summary == "英译中通过，工程位号、数值和压力单位识别正常"
    assert [source for source, _cfg_value in client.calls] == [TRANSLATION_SAMPLE]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("", "翻译模型未返回有效内容"),
        ("   ", "翻译模型未返回有效内容"),
        (TRANSLATION_SAMPLE, "翻译模型未生成译文"),
        ("Pump P-101 design pressure is 1.6 MPa.", "译文未包含中文内容"),
        (
            "抱歉，无法翻译；请人工处理 P-101、1.6、MPa。",
            "翻译模型未生成有效译文",
        ),
        (
            "今天设备运行正常，记录为 P-101、1.6、MPa。",
            "译文未体现原文中的泵和设计压力含义",
        ),
        ("泵 P-102 的设计压力为 1.6 MPa。", "译文未完整保留工程位号 P-101"),
        ("泵 P-101 的设计压力为 1.7 MPa。", "译文未完整保留数值 1.6"),
        ("泵 P-101 的设计压力为 1.6 bar。", "译文未体现压力单位 MPa/兆帕"),
    ],
)
def test_translation_rejects_invalid_output_with_safe_error(reply, error):
    result = asyncio.run(
        run_capability("openai", "translation", _cfg(), client=_TextOnlyClient([reply]))
    )

    assert result.ok is False
    assert result.status == "failed"
    assert result.error == error
    if reply.strip():
        assert reply not in result.error


@pytest.mark.parametrize(
    "reply",
    [
        "泵 P-101 的设计压力为 1.6 MPa。",
        "泵P-101的设计压力为1.6兆帕。",
        "P-101 泵浦的设计压力：1.6 MPa。",
        "设计压力为 1.6 MPa 的泵（P-101）。",
    ],
)
def test_translation_semantic_anchors_accept_reasonable_chinese_structure(reply):
    result = asyncio.run(
        run_capability("openai", "translation", _cfg(), client=_TextOnlyClient([reply]))
    )

    assert result.ok is True


def test_mineru_health_dispatches_official_client(monkeypatch):
    observed = {}

    async def fake_health(profile):
        observed.update(profile)
        return {"protocol_version": "1", "max_concurrent_requests": 2}

    monkeypatch.setattr(capability_module, "mineru_health", fake_health)
    result = asyncio.run(run_capability("mineru", "health", _cfg()))

    assert result.ok is True
    assert result.status == "connected"
    assert "协议" in result.summary
    assert observed["base_url"] == "http://service"


def test_mineru_parse_uses_vendored_tasks_client_with_saved_remote_backend(monkeypatch):
    observed = {}
    archive = BytesIO()
    with ZipFile(archive, "w") as result:
        result.writestr("result_content_list.json", "[]")

    class TasksClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            observed["closed"] = True

        def parse_pdf(self, source):
            observed["source"] = source
            return archive.getvalue()

    def build(runtime, *, cancelled, status_callback):
        observed["runtime"] = runtime
        observed["cancelled"] = cancelled
        observed["status_callback"] = status_callback
        return TasksClient()

    monkeypatch.setattr(capability_module, "build_mineru_client", build)
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"].update(
        base_url="http://mineru-api:7100",
        backend="hybrid-http-client",
        server_url="http://gpu-inference:8000",
        timeout=1800,
        concurrency=1,
    )
    cfg["model_profiles"]["translation_model"].update(
        timeout=120, concurrency=2, enable_thinking=None,
    )

    result = asyncio.run(run_capability("mineru", "parse", cfg))

    assert result.ok is True
    assert "1 个 content list" in result.summary
    assert observed["runtime"].mineru_base_url == "http://mineru-api:7100"
    assert observed["runtime"].mineru_server_url == "http://gpu-inference:8000"
    assert observed["closed"] is True
    assert not hasattr(capability_module, "parse_mineru_document")


def test_default_translation_capability_uses_pdf_trans_translator_and_closes_it(monkeypatch):
    observed = {}

    class Translator:
        def __enter__(self):
            observed["entered"] = True
            return self

        def __exit__(self, *_args):
            observed["closed"] = True

        def translate(self, source):
            observed.setdefault("sources", []).append(source)
            return "泵 P-101 的设计压力为 1.6 MPa。" if source != "test" else "连接成功"

    monkeypatch.setattr(capability_module, "build_translator", lambda runtime: Translator())
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"]["enabled"] = False
    result = asyncio.run(run_capability("openai", "translation", cfg))

    assert result.ok is True
    assert observed["entered"] and observed["closed"]
    assert observed["sources"] == [TRANSLATION_SAMPLE]


def test_mock_mode_cannot_mark_pdf_translation_capability_ready():
    client = _TextOnlyClient(["不应调用"])
    cfg = _cfg()
    cfg["use_mock"] = True

    result = asyncio.run(run_capability("openai", "translation", cfg, client=client))

    assert result.ok is False
    assert "模拟模式" in result.error
    assert client.calls == []


def test_mineru_parse_runs_actual_vendored_tasks_transport(monkeypatch):
    archive = BytesIO()
    with ZipFile(archive, "w") as result:
        result.writestr("result_content_list.json", "[]")
    statuses = iter(["processing", "completed"])
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, request.read()))
        if request.method == "POST":
            body = requests[-1][2]
            assert request.url.path == "/tasks"
            assert b'hybrid-http-client' in body
            assert b'http://gpu.internal:8000' in body
            return httpx.Response(202, json={
                "task_id": "capability-task",
                "status_url": "http://mineru.internal:7100/tasks/capability-task",
                "result_url": "http://mineru.internal:7100/tasks/capability-task/result",
            })
        if request.url.path.endswith("/result"):
            return httpx.Response(200, content=archive.getvalue(), headers={"content-type": "application/zip"})
        return httpx.Response(200, json={"status": next(statuses)})

    def build(runtime, *, cancelled, status_callback):
        return MinerUClient(
            svr_url=runtime.mineru_base_url,
            backend=runtime.mineru_backend,
            server_url=runtime.mineru_server_url,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            sleep=lambda _seconds: None,
            headers={"Authorization": f"Bearer {runtime.mineru_api_key}"},
            cancelled=cancelled,
            status_callback=status_callback,
            task_timeout_seconds=runtime.mineru_timeout,
        )

    monkeypatch.setattr(capability_module, "build_mineru_client", build)
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"].update(
        base_url="http://mineru.internal:7100",
        backend="hybrid-http-client",
        server_url="http://gpu.internal:8000",
        timeout=1800,
        concurrency=1,
    )
    cfg["model_profiles"]["translation_model"].update(timeout=120, concurrency=2)

    result = asyncio.run(run_capability("mineru", "parse", cfg))

    assert result.ok is True
    assert [(method, path) for method, path, _body in requests] == [
        ("POST", "/tasks"),
        ("GET", "/tasks/capability-task"),
        ("GET", "/tasks/capability-task"),
        ("GET", "/tasks/capability-task/result"),
    ]


def test_capability_failure_is_safe_and_bounded(monkeypatch):
    async def fail(profile):
        raise RuntimeError("secret detail " + "x" * 1000)

    monkeypatch.setattr(capability_module, "mineru_health", fail)
    result = asyncio.run(run_capability("mineru", "health", _cfg()))

    assert result.ok is False
    assert result.status == "failed"
    assert len(result.error) <= 500
