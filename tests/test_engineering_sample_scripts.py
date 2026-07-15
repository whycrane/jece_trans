from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import traceback
from types import SimpleNamespace
import zipfile
from pathlib import Path

import pytest
import httpx
from docx import Document
from openpyxl import Workbook
from openpyxl.drawing.image import Image
from lxml import etree as ET

from scripts import qa_engineering_outputs as qa
from scripts import translate_engineering_samples as translate
from scripts.engineering_sample_quality import validate_quality_report
from core.ooxml_docx import patch_docx, scan_docx


def _good_report(kind: str, **overrides):
    if kind == "xlsx":
        value = {
            "failed_cells": 0, "structural_changes": [], "formula_changes": 0,
            "english_residual_cells": [], "term_issues": [],
            "low_confidence_cells": [], "low_confidence_cell_count": 0,
            "render_check": {"status": "ok", "pages": 1},
        }
    else:
        value = {
            "failed_segments": 0, "structural_changes": [],
            "english_residual_paragraph_count": 0, "term_issue_count": 0,
            "low_confidence_paragraph_count": 0,
            "textboxes_before": 0, "textboxes_after": 0,
            "render_check": {"status": "ok", "pages": 1},
        }
    value.update(overrides)
    return value


def test_private_endpoint_rejects_public_literal_and_public_dns():
    with pytest.raises(translate.PreflightBlocked, match="公网"):
        translate.validate_private_endpoint("https://8.8.8.8/v1")

    def public_dns(_host, _port, *, type):
        assert type == socket.SOCK_STREAM
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443))]

    with pytest.raises(translate.PreflightBlocked, match="公网"):
        translate.validate_private_endpoint("https://models.internal/v1", resolver=public_dns)


def test_private_endpoint_accepts_loopback_rfc1918_and_ula():
    for url in (
        "http://127.0.0.1:8000/v1",
        "http://10.20.30.40/v1",
        "http://172.16.5.8/v1",
        "http://192.168.1.9/v1",
        "http://[fd00::1]:8000/v1",
    ):
        result = translate.validate_private_endpoint(url)
        assert result.address_class in {"loopback", "private"}


def test_pinned_backend_cannot_dns_rebind_to_public(monkeypatch):
    private_answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.2.3.4", 443))]
    check = translate.validate_private_endpoint(
        "https://models.internal/v1", resolver=lambda *_args, **_kwargs: private_answer,
    )

    class Delegate:
        def __init__(self): self.hosts = []
        async def connect_tcp(self, host, port, **kwargs):
            self.hosts.append((host, port)); return object()
        async def connect_unix_socket(self, *args, **kwargs): raise AssertionError
        async def sleep(self, _seconds): return None

    delegate = Delegate()
    backend = translate.PinnedNetworkBackend({(check.hostname, check.port): check.addresses}, delegate=delegate)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443)),
    ])
    asyncio.run(backend.connect_tcp("models.internal", 443))
    assert delegate.hosts == [("10.2.3.4", 443)]


def test_pinned_transport_preserves_host_and_tls_sni_without_network():
    events = {"tcp": [], "sni": [], "writes": []}
    class Stream:
        def __init__(self): self.reads = 0
        async def read(self, _max_bytes, timeout=None):
            self.reads += 1
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}" if self.reads == 1 else b""
        async def write(self, buffer, timeout=None): events["writes"].append(buffer)
        async def aclose(self): pass
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            events["sni"].append(server_hostname); return self
        def get_extra_info(self, info): return False if info == "is_readable" else None
    class Delegate:
        async def connect_tcp(self, host, port, **kwargs):
            events["tcp"].append((host, port)); return Stream()
        async def connect_unix_socket(self, *args, **kwargs): raise AssertionError
        async def sleep(self, _seconds): pass
    transport = translate.PinnedAsyncTransport(
        {("models.internal", 443): ("10.3.4.5",)}, delegate=Delegate(),
    )
    async def request():
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.get("https://models.internal/v1/models")
            assert response.status_code == 200
    asyncio.run(request())
    assert events["tcp"] == [("10.3.4.5", 443)]
    assert events["sni"] == ["models.internal"]
    assert b"host: models.internal" in b"".join(events["writes"]).lower()


def test_pinned_transport_reconnects_after_gateway_closes_first_response():
    import httpcore

    events = {"tcp": [], "sni": [], "writes": [], "closed": 0}

    class Stream:
        def __init__(self):
            self.responded = False

        async def read(self, _max_bytes, timeout=None):
            if not self.responded:
                self.responded = True
                return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
            return b""

        async def write(self, buffer, timeout=None):
            if self.responded:
                raise httpcore.WriteError("gateway closed keep-alive connection")
            events["writes"].append(buffer)

        async def aclose(self):
            events["closed"] += 1

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            events["sni"].append(server_hostname)
            return self

        def get_extra_info(self, info):
            return False if info == "is_readable" else None

    class Delegate:
        async def connect_tcp(self, host, port, **kwargs):
            events["tcp"].append((host, port))
            return Stream()

        async def connect_unix_socket(self, *args, **kwargs):
            raise AssertionError

        async def sleep(self, _seconds):
            pass

    transport = translate.PinnedAsyncTransport(
        {("models.internal", 443): ("10.3.4.5",)}, delegate=Delegate(),
    )

    async def requests():
        async with httpx.AsyncClient(transport=transport) as client:
            first = await client.get("https://models.internal/v1/first")
            second = await client.get("https://models.internal/v1/second")
            assert first.status_code == second.status_code == 200

    asyncio.run(requests())
    assert events["tcp"] == [("10.3.4.5", 443), ("10.3.4.5", 443)]
    assert events["sni"] == ["models.internal", "models.internal"]
    writes = b"".join(events["writes"]).lower()
    assert writes.count(b"host: models.internal") == 2
    assert events["closed"] == 2


def test_pinned_transport_keeps_connection_limit_and_closes_pool(monkeypatch):
    import httpcore

    captured = {}

    class Pool:
        async def handle_async_request(self, _request):
            raise AssertionError

        async def aclose(self):
            captured["closed"] = captured.get("closed", 0) + 1

    def pool_factory(**kwargs):
        captured.update(kwargs)
        return Pool()

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", pool_factory)
    transport = translate.PinnedAsyncTransport({("models.internal", 443): ("10.3.4.5",)})
    asyncio.run(transport.aclose())
    assert captured["max_connections"] == 10
    assert captured["max_keepalive_connections"] == 0
    assert captured["keepalive_expiry"] == 0
    assert captured["closed"] == 1


def test_pinned_transport_enforces_ten_connection_concurrency_limit():
    state = {"active": 0, "maximum": 0}

    class Stream:
        def __init__(self):
            self.responded = False

        async def read(self, _max_bytes, timeout=None):
            if not self.responded:
                self.responded = True
                return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
            return b""

        async def write(self, _buffer, timeout=None):
            pass

        async def aclose(self):
            state["active"] -= 1

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            return self

        def get_extra_info(self, info):
            return False if info == "is_readable" else None

    class Delegate:
        def __init__(self, release):
            self.release = release

        async def connect_tcp(self, host, port, **kwargs):
            state["active"] += 1
            state["maximum"] = max(state["maximum"], state["active"])
            if state["active"] == 10:
                self.release.set()
            await asyncio.wait_for(self.release.wait(), timeout=2)
            return Stream()

        async def connect_unix_socket(self, *args, **kwargs):
            raise AssertionError

        async def sleep(self, _seconds):
            pass

    async def requests():
        release = asyncio.Event()
        transport = translate.PinnedAsyncTransport(
            {("models.internal", 80): ("10.3.4.5",)}, delegate=Delegate(release),
        )
        async with httpx.AsyncClient(transport=transport) as client:
            responses = await asyncio.gather(*(
                client.get(f"http://models.internal/v1/{index}") for index in range(12)
            ))
            assert all(response.status_code == 200 for response in responses)

    asyncio.run(requests())
    assert state == {"active": 0, "maximum": 10}


def test_transport_version_mismatch_fails_closed():
    with pytest.raises(translate.PreflightBlocked, match="版本"):
        translate.validate_http_stack_versions(httpx_version="9.9.9", httpcore_version="1.0.9")


def test_transport_interface_mismatch_fails_closed(monkeypatch):
    import httpcore
    monkeypatch.setattr(httpcore, "AsyncConnectionPool", lambda **_kwargs: object())
    with pytest.raises(translate.PreflightBlocked, match="接口"):
        translate.PinnedAsyncTransport({("models.internal", 443): ("10.3.4.5",)})


def test_preflight_rejects_mock_before_network_or_output(tmp_path: Path, monkeypatch):
    source = tmp_path / "source.xlsx"
    source.write_bytes(b"input")
    monkeypatch.setattr(translate, "SAMPLE_SPECS", (
        translate.SampleSpec("one", source, "out.xlsx", "report.json", "xlsx"),
    ))
    monkeypatch.setattr(translate.config_store, "get", lambda: {
        "use_mock": True,
        "model_profiles": {},
    })
    with pytest.raises(translate.PreflightBlocked, match="mock"):
        translate.preflight(tmp_path / "outputs")
    assert not (tmp_path / "outputs").exists()


def test_main_classifies_private_model_runtime_failure_as_blocked(monkeypatch, capsys):
    def unavailable(_coroutine):
        _coroutine.close()
        raise RuntimeError("sensitive endpoint detail")

    monkeypatch.setattr(translate.asyncio, "run", unavailable)
    assert translate.main() == 2
    captured = capsys.readouterr()
    assert "BLOCKED" in captured.err
    assert "sensitive" not in captured.err


def test_model_failure_categories_are_bounded_and_do_not_include_details():
    from openai import APIStatusError

    cases = [
        (httpx.ConnectTimeout("private detail"), "connect_timeout"),
        (httpx.ReadTimeout("private detail"), "read_timeout"),
        (httpx.ConnectError("private detail"), "connect_error"),
        (httpx.RemoteProtocolError("private detail"), "protocol"),
        (APIStatusError(
            "private detail",
            response=httpx.Response(503, request=httpx.Request("POST", "https://example.invalid")),
            body=None,
        ), "http_5xx"),
    ]
    for error, expected in cases:
        assert translate.classify_model_failure(error) == expected


@pytest.mark.parametrize("error,expected", [
    (httpx.WriteTimeout("x"), "write_timeout"), (httpx.PoolTimeout("x"), "pool_timeout"),
    (httpx.ReadError("x"), "read_error"), (httpx.WriteError("x"), "write_error"),
])
def test_extended_transport_errors_never_fall_to_other(error, expected):
    assert translate.classify_model_failure(error) == expected


@pytest.mark.parametrize("failure_kind,expected", [
    ("http_4xx", "http_4xx"),
    ("http_5xx", "http_5xx"),
    ("timeout", "connect_timeout"),
    ("connection", "connect_error"),
])
def test_hardened_client_discards_failure_cause_after_safe_classification(
    monkeypatch, failure_kind: str, expected: str,
):
    from openai import APIConnectionError, APIStatusError, APITimeoutError

    request = httpx.Request(
        "POST", "https://secret-key@models.internal/v1/chat/completions",
    )
    if failure_kind.startswith("http_"):
        status = 429 if failure_kind == "http_4xx" else 503
        error = APIStatusError(
            "secret response body: api-key-123",
            response=httpx.Response(status, request=request, text="secret response body"),
            body={"secret": "api-key-123"},
        )
    elif failure_kind == "timeout":
        error = APITimeoutError(request)
    else:
        error = APIConnectionError(message="secret endpoint api-key-123", request=request)

    class Completions:
        async def create(self, **_kwargs):
            raise error

    client = translate.HardenedLLMClient({})
    monkeypatch.setattr(
        client, "_client",
        lambda *_args: SimpleNamespace(chat=SimpleNamespace(completions=Completions())),
    )
    cfg = {
        "base_url": "https://models.internal/v1", "api_key": "api-key-123",
        "temperature": 0.1, "timeout": 1,
    }
    with pytest.raises(translate.PrivateModelCallError) as caught:
        asyncio.run(client._call([], "private-model", cfg, attempts=1))

    assert str(caught.value) == "私有模型调用失败"
    assert translate.classify_model_failure(caught.value) == expected
    assert caught.value.category == expected
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    rendered = "\n".join((
        str(caught.value), repr(caught.value),
        "".join(traceback.format_exception(caught.value)),
    ))
    for secret in ("models.internal", "secret-key", "api-key-123", "secret response body"):
        assert secret not in rendered
    current_tb = caught.value.__traceback__
    while current_tb is not None:
        frame_locals = current_tb.tb_frame.f_locals
        if current_tb.tb_frame.f_code.co_name == "_call":
            assert all(value is not error for value in frame_locals.values())
            assert "last_err" not in frame_locals
            assert "err" not in frame_locals
        current_tb = current_tb.tb_next


def test_private_model_error_rejects_unbounded_category():
    with pytest.raises(ValueError, match="类别"):
        translate.PrivateModelCallError("secret endpoint detail")


def test_hardened_client_keeps_retry_and_response_format_behavior(monkeypatch):
    calls: list[dict] = []
    delays: list[int] = []

    class Completions:
        async def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise httpx.ConnectError("temporary private detail")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            )

    client = translate.HardenedLLMClient({})
    monkeypatch.setattr(
        client, "_client",
        lambda *_args: SimpleNamespace(chat=SimpleNamespace(completions=Completions())),
    )

    async def record_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(translate.asyncio, "sleep", record_sleep)
    result = asyncio.run(client._call(
        [{"role": "user", "content": "x"}], "private-model",
        {
            "base_url": "https://models.internal/v1", "api_key": "secret",
            "temperature": 0.2, "timeout": 3,
        },
        {"type": "json_object"}, attempts=2,
    ))

    assert result == '{"ok": true}'
    assert len(calls) == 2
    assert delays == [1]
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert calls[0]["messages"] == [{"role": "user", "content": "x"}]
    assert calls[0]["model"] == "private-model"


@pytest.mark.parametrize("core_error,httpx_type", [
    ("WriteTimeout", httpx.WriteTimeout), ("PoolTimeout", httpx.PoolTimeout),
    ("ReadError", httpx.ReadError), ("WriteError", httpx.WriteError),
])
def test_pinned_transport_maps_extended_httpcore_errors_offline(core_error: str, httpx_type):
    import httpcore
    transport = translate.PinnedAsyncTransport({("models.internal", 443): ("10.0.0.8",)})
    class Pool:
        async def handle_async_request(self, _request): raise getattr(httpcore, core_error)("private")
        async def aclose(self): pass
    transport._pool = Pool()
    with pytest.raises(httpx_type):
        asyncio.run(transport.handle_async_request(httpx.Request("POST", "https://models.internal/v1")))


@pytest.mark.parametrize("fail_label", ["instrument", "abbreviations"])
def test_translation_batch_failure_preserves_previous_complete_directory(
    tmp_path: Path, monkeypatch, fail_label: str,
):
    final = tmp_path / "golden"
    final.mkdir(); (final / "previous-complete.marker").write_text("old")
    specs = tuple(
        translate.SampleSpec(label, tmp_path / f"{label}.{kind}", f"{label}.{kind}", f"{label}.json", kind)
        for label, kind in (("vortex", "xlsx"), ("instrument", "xlsx"), ("abbreviations", "docx"))
    )
    for spec in specs: spec.source.write_bytes(b"source")
    monkeypatch.setattr(translate, "SAMPLE_SPECS", specs)
    monkeypatch.setattr(translate, "preflight", lambda _out: translate.PreflightResult(
        {}, {}, "soffice", 1, {("internal", 80): ("10.0.0.8",)},
    ))

    class Client:
        async def close(self): pass
    monkeypatch.setattr(translate, "HardenedLLMClient", lambda *_args, **_kwargs: Client())

    async def fake(spec, output, report, **_kwargs):
        if spec.label == fail_label: raise RuntimeError("model unavailable")
        output.write_bytes(b"translated"); report.write_text("{}")
        if spec.kind == "xlsx":
            payload = _good_report("xlsx")
            return translate.EngineeringExcelResult(output, report, payload)
        payload = _good_report("docx")
        return translate.LayoutDocxResult(output, report, payload)
    monkeypatch.setattr(translate, "_translate_sample", fake)
    with pytest.raises(RuntimeError):
        asyncio.run(translate.run(final))
    assert {path.name for path in final.iterdir()} == {"previous-complete.marker"}
    assert not list(tmp_path.glob(".golden.batch-*"))


def test_directory_publish_failure_restores_previous_complete_version(tmp_path: Path, monkeypatch):
    final, staging = tmp_path / "final", tmp_path / "staging"
    final.mkdir(); (final / "old").write_text("old")
    staging.mkdir(); (staging / "new").write_text("new")
    real_write = translate._write_publish_journal
    def fail_after_publish(path, phase):
        if phase == "new_published": raise OSError("simulated crash boundary")
        return real_write(path, phase)
    monkeypatch.setattr(translate, "_write_publish_journal", fail_after_publish)
    with pytest.raises(OSError): translate.publish_directory(staging, final)
    assert {path.name for path in final.iterdir()} == {"new"}
    translate.recover_directory_publication(final)
    assert {path.name for path in final.iterdir()} == {"new"}
    assert not (tmp_path / ".final.previous").exists()
    assert not (tmp_path / ".final.publish.json").exists()


def test_directory_publish_failure_before_new_visible_restores_old(tmp_path: Path, monkeypatch):
    final, staging = tmp_path / "final", tmp_path / "staging"
    final.mkdir(); (final / "old").write_text("old")
    staging.mkdir(); (staging / "new").write_text("new")
    real_write = translate._write_publish_journal
    def fail_before_publish(path, phase):
        if phase == "old_moved": raise OSError("simulated pre-publish crash")
        return real_write(path, phase)
    monkeypatch.setattr(translate, "_write_publish_journal", fail_before_publish)
    with pytest.raises(OSError): translate.publish_directory(staging, final)
    assert {path.name for path in final.iterdir()} == {"old"}
    assert staging.is_dir()


def test_directory_publish_first_rename_failure_never_deletes_old_final(tmp_path: Path, monkeypatch):
    final, staging = tmp_path / "final", tmp_path / "staging"
    final.mkdir(); (final / "old").write_text("old")
    staging.mkdir(); (staging / "new").write_text("new")
    real_replace = translate.os.replace
    def fail_first_rename(source, destination):
        if Path(source) == final and Path(destination) == tmp_path / ".final.previous":
            raise OSError("first rename failed")
        return real_replace(source, destination)
    monkeypatch.setattr(translate.os, "replace", fail_first_rename)
    with pytest.raises(OSError): translate.publish_directory(staging, final)
    assert {path.name for path in final.iterdir()} == {"old"}
    assert {path.name for path in staging.iterdir()} == {"new"}


def test_publish_rejects_symlink_and_fsync_failure_before_moving_old(tmp_path: Path, monkeypatch):
    for mode in ("symlink", "fsync"):
        root = tmp_path / mode; root.mkdir()
        final, staging = root / "final", root / "staging"
        final.mkdir(); (final / "old").write_text("old")
        staging.mkdir(); (staging / "new").write_text("new")
        if mode == "symlink": (staging / "link").symlink_to(staging / "new")
        else:
            original = translate._fsync_dir
            monkeypatch.setattr(translate, "_fsync_dir", lambda path: (_ for _ in ()).throw(OSError("fsync")) if path == staging else original(path))
        with pytest.raises((RuntimeError, OSError)): translate.publish_directory(staging, final)
        assert (final / "old").is_file()
        monkeypatch.undo()


def test_publish_rejects_cross_device_and_journal_symlink(tmp_path: Path, monkeypatch):
    final, staging = tmp_path / "final", tmp_path / "staging"
    final.mkdir(); (final / "old").write_text("old"); staging.mkdir(); (staging / "new").write_text("new")
    real_lstat = translate.os.lstat
    def cross(path):
        value = real_lstat(path)
        if Path(path) == staging:
            values = list(value); values[2] += 1; return os.stat_result(values)
        return value
    monkeypatch.setattr(translate.os, "lstat", cross)
    with pytest.raises(RuntimeError): translate.publish_directory(staging, final)
    assert (final / "old").is_file()
    monkeypatch.undo()
    victim = tmp_path / "victim"; victim.write_text("safe")
    (tmp_path / ".final.publish.json").symlink_to(victim)
    with pytest.raises(RuntimeError): translate.publish_directory(staging, final)
    assert victim.read_text() == "safe" and (final / "old").is_file()


def test_publication_lock_serializes_sessions(tmp_path: Path):
    final = tmp_path / "final"; entered = threading.Event(); released = threading.Event()
    def second():
        with translate._publication_lock(final): entered.set()
        released.set()
    with translate._publication_lock(final):
        thread = threading.Thread(target=second); thread.start(); time.sleep(0.05)
        assert not entered.is_set()
    thread.join(timeout=2)
    assert entered.is_set() and released.is_set()


def test_translation_run_recovers_old_moved_before_preflight_failure(tmp_path: Path, monkeypatch):
    final = tmp_path / "golden"; backup = tmp_path / ".golden.previous"
    backup.mkdir(); (backup / "old").write_text("old")
    (tmp_path / ".golden.publish.json").write_text('{"phase":"old_moved"}')
    monkeypatch.setattr(translate, "preflight", lambda _path: (_ for _ in ()).throw(translate.PreflightBlocked("mock")))
    with pytest.raises(translate.PreflightBlocked): asyncio.run(translate.run(final))
    assert (final / "old").is_file() and not backup.exists()


def test_qa_recovers_render_old_moved_before_soffice_failure(tmp_path: Path, monkeypatch):
    output = tmp_path / "out"; output.mkdir()
    backup = output / ".render-check.previous"; backup.mkdir(); (backup / "old").write_text("old")
    (output / ".render-check.publish.json").write_text('{"phase":"old_moved"}')
    monkeypatch.setattr(qa.shutil, "which", lambda _value: None)
    with pytest.raises(RuntimeError): qa.run(output)
    assert (output / "render-check" / "old").is_file() and not backup.exists()


@pytest.mark.parametrize("kind,bad_report", [
    ("xlsx", _good_report("xlsx", failed_cells=1)),
    ("xlsx", _good_report("xlsx", structural_changes=["merge"])),
    ("docx", _good_report("docx", failed_segments=1)),
    ("docx", _good_report("docx", structural_changes=["part"])),
])
def test_translation_quality_gate_rejects_fallback_or_structure_before_publish(
    tmp_path: Path, monkeypatch, kind: str, bad_report: dict,
):
    final = tmp_path / "golden"; final.mkdir(); (final / "old").write_text("old")
    spec = translate.SampleSpec("sample", tmp_path / f"source.{kind}", f"out.{kind}", "quality.json", kind)
    spec.source.write_bytes(b"source")
    monkeypatch.setattr(translate, "SAMPLE_SPECS", (spec,))
    monkeypatch.setattr(translate, "preflight", lambda _out: translate.PreflightResult(
        {}, {}, "soffice", 1, {("internal", 80): ("10.0.0.8",)},
    ))
    class Client:
        async def close(self): pass
    monkeypatch.setattr(translate, "HardenedLLMClient", lambda *_args, **_kwargs: Client())
    async def fake(_spec, output, report, **_kwargs):
        output.write_bytes(b"translated"); report.write_text("{}")
        cls = translate.EngineeringExcelResult if kind == "xlsx" else translate.LayoutDocxResult
        return cls(output, report, bad_report)
    monkeypatch.setattr(translate, "_translate_sample", fake)
    with pytest.raises(translate.TranslationQualityBlocked): asyncio.run(translate.run(final))
    assert {path.name for path in final.iterdir()} == {"old"}


def test_docx_result_quality_gate_accepts_real_visible_textbox_zero_count(tmp_path: Path):
    spec = translate.SampleSpec("docx", tmp_path / "source.docx", "out.docx", "quality.json", "docx")
    output, report_path = tmp_path / "out.docx", tmp_path / "quality.json"
    result = translate.LayoutDocxResult(output, report_path, _good_report("docx"))
    translate._validate_translation_result(spec, result)


def test_docx_result_quality_gate_rejects_visible_textbox_count_change(tmp_path: Path):
    spec = translate.SampleSpec("docx", tmp_path / "source.docx", "out.docx", "quality.json", "docx")
    result = translate.LayoutDocxResult(
        tmp_path / "out.docx", tmp_path / "quality.json", _good_report("docx", textboxes_after=1),
    )
    with pytest.raises(translate.TranslationQualityBlocked):
        translate._validate_translation_result(spec, result)


@pytest.mark.parametrize("before,after", [(-1, -1), ("0", "0"), (None, None), (True, True)])
def test_docx_result_quality_gate_requires_present_nonnegative_integer_textbox_counts(
    tmp_path: Path, before, after,
):
    spec = translate.SampleSpec("docx", tmp_path / "source.docx", "out.docx", "quality.json", "docx")
    result = translate.LayoutDocxResult(
        tmp_path / "out.docx", tmp_path / "quality.json",
        _good_report("docx", textboxes_before=before, textboxes_after=after),
    )
    with pytest.raises(translate.TranslationQualityBlocked):
        translate._validate_translation_result(spec, result)


def _xlsx(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "SheetA"
    sheet["A1"] = "Flow at FI-101 is 12 MPa"
    sheet["A2"] = 12
    sheet["A3"] = "=A2*2"
    sheet.merge_cells("A4:B4")
    sheet["A5"] = "#DIV/0!"; sheet["A5"].data_type = "e"
    sheet.page_setup.orientation = "landscape"
    image_path = path.with_suffix(".png")
    image_path.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    ))
    sheet.add_image(Image(image_path), "C1")
    book.save(path)
    image_path.unlink()


def test_excel_qa_detects_formula_change_and_protected_token_loss(tmp_path: Path):
    source = tmp_path / "source.xlsx"
    output = tmp_path / "output.xlsx"
    _xlsx(source)
    shutil.copy2(source, output)

    clean = qa.compare_xlsx(source, output)
    assert clean["status"] == "PASS"
    assert clean["counts"]["protected_token_mismatches"] == 0

    book = qa.load_workbook(output, data_only=False)
    sheet = book["SheetA"]
    sheet["A1"] = "流量为 12 MPa"
    sheet["A3"] = "=A2*3"
    book.save(output)
    failed = qa.compare_xlsx(source, output)
    assert failed["status"] == "FAIL"
    failed_names = {item["name"] for item in failed["checks"] if item["status"] == "FAIL"}
    assert {"formulas", "engineering_tokens"} <= failed_names
    assert all("Flow at" not in json.dumps(item, ensure_ascii=False) for item in failed["checks"])


@pytest.mark.parametrize("kind,check_name", [
    ("number", "numbers_and_errors"),
    ("error", "numbers_and_errors"),
    ("merge", "merged_ranges"),
    ("image", "image_parts"),
    ("print", "print_settings"),
])
def test_excel_qa_rejects_each_critical_structure_change(tmp_path: Path, kind: str, check_name: str):
    source, output = tmp_path / "source.xlsx", tmp_path / "output.xlsx"
    _xlsx(source); shutil.copy2(source, output)
    book = qa.load_workbook(output, data_only=False); sheet = book["SheetA"]
    if kind == "number": sheet["A2"] = 13
    elif kind == "error": sheet["A5"] = "#N/A"; sheet["A5"].data_type = "e"
    elif kind == "merge": sheet.unmerge_cells("A4:B4")
    elif kind == "image": sheet._images.clear()
    elif kind == "print": sheet.page_setup.orientation = "portrait"
    book.save(output)
    result = qa.compare_xlsx(source, output)
    assert result["status"] == "FAIL"
    assert any(check["name"] == check_name and check["status"] == "FAIL" for check in result["checks"])


def _docx_with_alternate_textboxes(path: Path) -> None:
    doc = Document(); doc.add_paragraph("FI-101 12 MPa")
    image = path.with_suffix(".png")
    image.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    ))
    doc.add_picture(str(image)); doc.save(path); image.unlink()
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    with zipfile.ZipFile(path) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    with zipfile.ZipFile(path, "w") as archive:
        for info, payload in members:
            if info.filename == "word/document.xml":
                root = ET.fromstring(payload); body = root.find(f"{{{W}}}body")
                for index in range(21):
                    alt = ET.Element(f"{{{MC}}}AlternateContent")
                    for branch_name in ("Choice", "Fallback"):
                        branch = ET.SubElement(alt, f"{{{MC}}}{branch_name}")
                        p = ET.SubElement(branch, f"{{{W}}}p")
                        box = ET.SubElement(p, f"{{{W}}}txbxContent")
                        inner = ET.SubElement(box, f"{{{W}}}p"); run = ET.SubElement(inner, f"{{{W}}}r")
                        ET.SubElement(run, f"{{{W}}}t").text = f"Box {index}"
                    body.insert(len(body) - 1, alt)
                payload = ET.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
            archive.writestr(info, payload)


def test_docx_qa_strictly_validates_raw_and_logical_textboxes(tmp_path: Path):
    source = tmp_path / "source.docx"
    output = tmp_path / "output.docx"
    _docx_with_alternate_textboxes(source)
    output.write_bytes(source.read_bytes())

    result = qa.compare_docx(source, output)
    assert result["status"] == "PASS"
    assert result["counts"]["textboxes"] == {
        "raw": 42, "choice": 21, "fallback": 21, "logical": 21,
    }

    with zipfile.ZipFile(output) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    with zipfile.ZipFile(output, "w") as archive:
        for info, payload in members:
            if info.filename == "word/document.xml":
                payload = payload.replace(b"<w:txbxContent>", b"<w:removed>", 1).replace(
                    b"</w:txbxContent>", b"</w:removed>", 1
                )
            archive.writestr(info, payload)
    failed = qa.compare_docx(source, output, expected_textboxes=42)
    assert failed["status"] == "FAIL"
    assert any(item["name"] == "alternate_textboxes" and item["status"] == "FAIL" for item in failed["checks"])


def test_docx_token_check_reads_chinese_output_at_source_segment_location(tmp_path: Path):
    source, output = tmp_path / "source.docx", tmp_path / "output.docx"
    doc = Document(); doc.add_paragraph("Flow FI-101 at 12 MPa"); doc.save(source)
    scan = scan_docx(source)
    patch_docx(source, output, {item.id: "中文 FI-101，数值 12 MPa" for item in scan.items}, scan=scan)
    assert qa._docx_token_mismatches(source, output) == []
    patch_docx(source, output, {item.id: "中文数值" for item in scan.items}, scan=scan)
    assert qa._docx_token_mismatches(source, output)


@pytest.mark.parametrize("kind,patch", [
    ("xlsx", {}), ("xlsx", {"formula_changes": 1}),
    ("xlsx", {"render_check": {"status": "warning"}}),
    ("docx", {}), ("docx", {"textboxes_after": 1}),
])
def test_shared_quality_schema_fails_closed_for_missing_or_bad_fields(kind: str, patch: dict):
    report = {} if not patch else _good_report(kind, **patch)
    assert validate_quality_report(kind, report).status == "FAIL"


def test_shared_quality_schema_surfaces_low_confidence_as_warn():
    report = _good_report("xlsx", low_confidence_cells=["Sheet#A1"], low_confidence_cell_count=1)
    assert validate_quality_report("xlsx", report).status == "WARN"


@pytest.mark.parametrize("kind,check_name", [("relationship", "relationships"), ("part", "parts"), ("image", "image_relationships")])
def test_docx_qa_rejects_relationship_part_and_image_changes(tmp_path: Path, kind: str, check_name: str):
    source, output = tmp_path / "source.docx", tmp_path / "output.docx"
    _docx_with_alternate_textboxes(source); shutil.copy2(source, output)
    with zipfile.ZipFile(output) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    with zipfile.ZipFile(output, "w") as archive:
        for info, payload in members:
            if kind in {"relationship", "image"} and info.filename == "word/_rels/document.xml.rels":
                needle = b"relationships/image" if kind == "image" else b"styles.xml"
                replacement = b"relationships/custom" if kind == "image" else b"other.xml"
                payload = payload.replace(needle, replacement, 1)
            archive.writestr(info, payload)
        if kind == "part": archive.writestr("word/extra.bin", b"extra")
    result = qa.compare_docx(source, output)
    assert result["status"] == "FAIL"
    assert any(check["name"] == check_name and check["status"] == "FAIL" for check in result["checks"])


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("soffice", 1), KeyboardInterrupt()])
def test_soffice_always_terminates_and_waits_on_base_exception(tmp_path: Path, monkeypatch, failure):
    events = []
    class Process:
        pid = 4321; returncode = None
        def communicate(self, timeout=None): events.append(("communicate", timeout)); raise failure
        def poll(self): return None
        def wait(self, timeout=None): events.append(("wait", timeout)); self.returncode = -15; return self.returncode
    monkeypatch.setattr(qa.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(qa.os, "killpg", lambda _pid, sig: events.append(("kill", sig)))
    with pytest.raises((RuntimeError, KeyboardInterrupt)):
        qa._run_soffice(tmp_path / "a.docx", tmp_path / "pdf", "soffice", 1)
    assert ("kill", qa.signal.SIGTERM) in events
    assert any(event[0] == "wait" for event in events)


def test_soffice_escalates_to_kill_and_wait(tmp_path: Path, monkeypatch):
    events = []
    class Process:
        pid = 4321; returncode = None
        def communicate(self, timeout=None): raise subprocess.TimeoutExpired("soffice", timeout)
        def poll(self): return None
        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if timeout is not None: raise subprocess.TimeoutExpired("soffice", timeout)
            self.returncode = -9; return self.returncode
    monkeypatch.setattr(qa.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(qa.os, "killpg", lambda _pid, sig: events.append(("kill", sig)))
    with pytest.raises(RuntimeError):
        qa._run_soffice(tmp_path / "a.docx", tmp_path / "pdf", "soffice", 1)
    assert [("kill", qa.signal.SIGTERM), ("kill", qa.signal.SIGKILL)] == [
        event for event in events if event[0] == "kill"
    ]
    assert events[-1] == ("wait", None)


def test_failed_render_keeps_old_complete_render_set(tmp_path: Path, monkeypatch):
    output_dir = tmp_path / "out"; output_dir.mkdir()
    old = output_dir / "render-check"; old.mkdir(); (old / "old.marker").write_text("old")
    spec = translate.SampleSpec("one", tmp_path / "source.xlsx", "out.xlsx", "quality.json", "xlsx")
    _xlsx(spec.source); shutil.copy2(spec.source, output_dir / spec.output_name)
    (output_dir / spec.report_name).write_text(json.dumps(_good_report("xlsx")))
    monkeypatch.setattr(qa, "SAMPLE_SPECS", (spec,))
    monkeypatch.setattr(qa.shutil, "which", lambda _value: "/bin/true")
    monkeypatch.setattr(qa, "render_xlsx_sheets", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("fail")))
    report = qa.run(output_dir)
    assert report["status"] == "FAIL"
    assert report["render_run"]["canonical_current"] is False
    assert "旧 canonical" in report["manual_visual_review"]["message"]
    assert {path.name for path in old.iterdir()} == {"old.marker"}
    assert not list(output_dir.glob(".render-check-*"))


def test_xlsx_render_requires_each_sheet_pages_to_match_and_be_positive(tmp_path: Path, monkeypatch):
    output_dir = tmp_path / "out"; output_dir.mkdir()
    spec = translate.SampleSpec("one", tmp_path / "source.xlsx", "out.xlsx", "quality.json", "xlsx")
    _xlsx(spec.source); shutil.copy2(spec.source, output_dir / spec.output_name)
    (output_dir / spec.report_name).write_text(json.dumps(_good_report("xlsx")))
    monkeypatch.setattr(qa, "SAMPLE_SPECS", (spec,)); monkeypatch.setattr(qa.shutil, "which", lambda _: "/bin/true")
    values = iter([
        {"status": "PASS", "sheet_count": 2, "sheets": [{"index": 1, "name": "A", "pages": 1}, {"index": 2, "name": "B", "pages": 2}], "pages": 3},
        {"status": "PASS", "sheet_count": 2, "sheets": [{"index": 1, "name": "A", "pages": 2}, {"index": 2, "name": "B", "pages": 1}], "pages": 3},
    ])
    monkeypatch.setattr(qa, "render_xlsx_sheets", lambda *_args: next(values))
    report = qa.run(output_dir)
    assert report["status"] == "FAIL" and report["render_run"]["canonical_current"] is False


def test_successful_render_atomically_replaces_old_set_with_source_output_manifest(tmp_path: Path, monkeypatch):
    output_dir = tmp_path / "out"; output_dir.mkdir()
    old = output_dir / "render-check"; old.mkdir(); (old / "old.marker").write_text("old")
    spec = translate.SampleSpec("one", tmp_path / "source.xlsx", "out.xlsx", "quality.json", "xlsx")
    _xlsx(spec.source); shutil.copy2(spec.source, output_dir / spec.output_name)
    (output_dir / spec.report_name).write_text(json.dumps(_good_report("xlsx")))
    monkeypatch.setattr(qa, "SAMPLE_SPECS", (spec,))
    monkeypatch.setattr(qa.shutil, "which", lambda _value: "/bin/true")
    def render(_source, destination, _binary):
        page = destination / "sheet-001" / "page-001.png"
        page.parent.mkdir(parents=True); page.write_bytes(b"png")
        return {"status": "PASS", "sheet_count": 1, "sheets": [{"index": 1, "pages": 1}], "pages": 1}
    monkeypatch.setattr(qa, "render_xlsx_sheets", render)
    report = qa.run(output_dir)
    assert report["status"] == "WARN"
    assert report["manual_visual_review"]["status"] == "WARN"
    assert (old / "one" / "source" / "sheet-001" / "page-001.png").is_file()
    assert (old / "one" / "output" / "sheet-001" / "page-001.png").is_file()
    manifest = json.loads((old / "manifest.json").read_text())
    assert manifest["status"] == "PASS" and manifest["samples"][0]["label"] == "one"
    assert manifest["canonical_current"] is True and len(manifest["run_id"]) == 32
    assert len(manifest["samples"][0]["digests"]["source_sha256"]) == 64
    assert report["render_run"]["canonical_current"] is True
    assert not (old / "old.marker").exists()
    statuses = []
    def collect(value):
        if isinstance(value, dict):
            if "status" in value: statuses.append(value["status"])
            for child in value.values(): collect(child)
        elif isinstance(value, list):
            for child in value: collect(child)
    collect(report)
    assert set(statuses) <= {"PASS", "FAIL", "WARN"}


def test_render_publish_first_rename_failure_preserves_old_render_set(tmp_path: Path, monkeypatch):
    output_dir = tmp_path / "out"; output_dir.mkdir()
    old = output_dir / "render-check"; old.mkdir(); (old / "old.marker").write_text("old")
    spec = translate.SampleSpec("one", tmp_path / "source.xlsx", "out.xlsx", "quality.json", "xlsx")
    _xlsx(spec.source); shutil.copy2(spec.source, output_dir / spec.output_name)
    (output_dir / spec.report_name).write_text(json.dumps(_good_report("xlsx")))
    monkeypatch.setattr(qa, "SAMPLE_SPECS", (spec,))
    monkeypatch.setattr(qa.shutil, "which", lambda _value: "/bin/true")
    def render(_source, destination, _binary):
        page = destination / "sheet-001" / "page-001.png"
        page.parent.mkdir(parents=True); page.write_bytes(b"png")
        return {"status": "PASS", "sheet_count": 1, "sheets": [{"index": 1, "pages": 1}], "pages": 1}
    monkeypatch.setattr(qa, "render_xlsx_sheets", render)
    real_replace = translate.os.replace
    def fail_render_rename(source, destination):
        if Path(source) == old and Path(destination) == output_dir / ".render-check.previous":
            raise OSError("render rename failed")
        return real_replace(source, destination)
    monkeypatch.setattr(translate.os, "replace", fail_render_rename)
    with pytest.raises(OSError): qa.run(output_dir)
    assert {path.name for path in old.iterdir()} == {"old.marker"}
    assert not list(output_dir.glob(".render-check-*"))


def _qa_concurrency_fixture(tmp_path: Path, monkeypatch):
    output = tmp_path / "out"; output.mkdir()
    spec = translate.SampleSpec("one", tmp_path / "source.xlsx", "out.xlsx", "quality.json", "xlsx")
    _xlsx(spec.source); shutil.copy2(spec.source, output / spec.output_name)
    (output / spec.report_name).write_text(json.dumps(_good_report("xlsx")))
    monkeypatch.setattr(qa, "SAMPLE_SPECS", (spec,)); monkeypatch.setattr(qa.shutil, "which", lambda _: "/bin/true")
    def render(_source, destination, _binary):
        page = destination / "sheet-001" / "page-001.png"; page.parent.mkdir(parents=True); page.write_bytes(b"png")
        return {"status": "PASS", "sheet_count": 1, "sheets": [{"index": 1, "name": "SheetA", "pages": 1}], "pages": 1}
    monkeypatch.setattr(qa, "render_xlsx_sheets", render)
    return output


def test_concurrent_qa_runs_finish_with_matching_manifest_and_root_report(tmp_path: Path, monkeypatch):
    output = _qa_concurrency_fixture(tmp_path, monkeypatch)
    results = []
    threads = [threading.Thread(target=lambda: results.append(qa.run(output))) for _ in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(timeout=10)
    assert len(results) == 2
    manifest = json.loads((output / "render-check" / "manifest.json").read_text())
    report = json.loads((output / "golden-qa-report.json").read_text())
    assert manifest["run_id"] == report["render_run"]["run_id"]
    assert manifest["qa_report"] == report


def test_translation_publish_waits_for_qa_artifact_lock_and_cannot_mix_inputs(tmp_path: Path, monkeypatch):
    output = _qa_concurrency_fixture(tmp_path, monkeypatch)
    entered, release, published = threading.Event(), threading.Event(), threading.Event()
    original = qa.render_xlsx_sheets
    def slow_render(*args):
        entered.set(); release.wait(timeout=5); return original(*args)
    monkeypatch.setattr(qa, "render_xlsx_sheets", slow_render)
    qa_thread = threading.Thread(target=lambda: qa.run(output)); qa_thread.start(); assert entered.wait(timeout=2)
    staging = tmp_path / "translation-stage"; staging.mkdir(); (staging / "new-complete.marker").write_text("new")
    def publisher():
        with translate.artifact_lock(output): translate.publish_directory(staging, output)
        published.set()
    publish_thread = threading.Thread(target=publisher); publish_thread.start(); time.sleep(0.05)
    assert not published.is_set() and staging.is_dir()
    release.set(); qa_thread.join(timeout=10); publish_thread.join(timeout=10)
    assert published.is_set() and {path.name for path in output.iterdir()} == {"new-complete.marker"}


def test_canonical_manifest_repairs_root_report_after_commit_gap(tmp_path: Path, monkeypatch):
    output = _qa_concurrency_fixture(tmp_path, monkeypatch)
    real_atomic = qa._atomic_json; fail_root = {"enabled": True}
    def crash_gap(path, payload):
        if fail_root["enabled"] and path == output / "golden-qa-report.json": raise OSError("crash gap")
        return real_atomic(path, payload)
    monkeypatch.setattr(qa, "_atomic_json", crash_gap)
    with pytest.raises(OSError): qa.run(output)
    manifest = json.loads((output / "render-check" / "manifest.json").read_text())
    fail_root["enabled"] = False; monkeypatch.setattr(qa.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError): qa.run(output)
    repaired = json.loads((output / "golden-qa-report.json").read_text())
    assert repaired == manifest["qa_report"]
    assert repaired["render_run"]["run_id"] == manifest["run_id"]


def test_artifact_lock_refuses_symlink(tmp_path: Path):
    output = tmp_path / "out"; victim = tmp_path / "victim"; victim.write_text("safe")
    (tmp_path / ".out.artifact.lock").symlink_to(victim)
    with pytest.raises(OSError):
        with translate.artifact_lock(output): pass
    assert victim.read_text() == "safe"
