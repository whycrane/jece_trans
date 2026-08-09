import asyncio
import inspect
import json
import math
import stat
import threading
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import pytest

from pdf_trans.archive import ArchiveLimits, extract_zip
from pdf_trans.client import MinerUClient, TaskSubmission
from pdf_trans.errors import (
    ArchiveError,
    MinerUClientError,
    MinerUConfigError,
    TranslationClientError,
    sanitize_error_detail,
)
from pdf_trans.formula_protection import FormulaPlaceholderError
from pdf_trans.translation import (
    _log_formula_validation_failure,
    translate_content_list_file,
)
from pdf_trans.translation_client import OpenAICompatibleTranslator
from pdf_trans.workflow import _run_translation, process_pdf


def _zip_bytes(entries, *, compression=None):
    buffer = BytesIO()
    kwargs = {} if compression is None else {"compression": compression}
    with ZipFile(buffer, "w", **kwargs) as archive:
        for name, value in entries:
            if isinstance(name, ZipInfo):
                archive.writestr(name, value)
            else:
                archive.writestr(name, value)
    return buffer.getvalue()


def _submission(*, status_url="/tasks/1", result_url="/tasks/1/result"):
    return {
        "task_id": "task-1",
        "status_url": status_url,
        "result_url": result_url,
    }


def _corrupt_stored_content(archive_bytes, content):
    position = archive_bytes.find(content)
    assert position >= 0
    corrupted = bytearray(archive_bytes)
    corrupted[position] ^= 0xFF
    return bytes(corrupted)


def test_archive_rejects_per_member_limit_before_creating_output(tmp_path):
    output = tmp_path / "output"
    archive = _zip_bytes([("large.bin", b"12345")])

    with pytest.raises(ArchiveError, match="单个文件"):
        extract_zip(
            archive,
            output,
            limits=ArchiveLimits(max_member_bytes=4),
        )

    assert not output.exists()


@pytest.mark.parametrize(
    ("entries", "limits", "message"),
    [
        (
            [("a", b"1"), ("b", b"2")],
            ArchiveLimits(max_members=1),
            "文件数量",
        ),
        (
            [("a", b"12"), ("b", b"34")],
            ArchiveLimits(max_member_bytes=3, max_total_bytes=3),
            "总大小",
        ),
    ],
)
def test_archive_rejects_member_count_and_total_limits(
    tmp_path, entries, limits, message
):
    output = tmp_path / "output"

    with pytest.raises(ArchiveError, match=message):
        extract_zip(_zip_bytes(entries), output, limits=limits)

    assert not output.exists()


def test_archive_rejects_abnormal_compression_ratio(tmp_path):
    output = tmp_path / "output"
    archive = _zip_bytes(
        [("compressed.txt", b"a" * 20_000)],
        compression=ZIP_DEFLATED,
    )

    with pytest.raises(ArchiveError, match="压缩比"):
        extract_zip(archive, output, limits=ArchiveLimits(max_ratio=2.0))

    assert not output.exists()


def test_archive_rejects_unix_symlink(tmp_path):
    output = tmp_path / "output"
    member = ZipInfo("link")
    member.create_system = 3
    member.external_attr = (stat.S_IFLNK | 0o777) << 16

    with pytest.raises(ArchiveError, match="符号链接"):
        extract_zip(_zip_bytes([(member, b"target")]), output)

    assert not output.exists()


def test_archive_validation_is_all_or_nothing_for_late_unsafe_path(tmp_path):
    output = tmp_path / "output"
    archive = _zip_bytes([("safe.txt", b"safe"), ("../escape", b"bad")])

    with pytest.raises(ArchiveError, match="不安全路径"):
        extract_zip(archive, output)

    assert not output.exists()
    assert not (tmp_path / "escape").exists()


def test_archive_read_failure_is_transactional_and_leaves_no_residue(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "existing.txt").write_bytes(b"original")
    (output / "unrelated.txt").write_bytes(b"keep")
    archive = _zip_bytes(
        [("new.txt", b"new-data"), ("existing.txt", b"replacement-data")]
    )
    corrupted = _corrupt_stored_content(archive, b"replacement-data")

    with pytest.raises(ArchiveError):
        extract_zip(corrupted, output)

    assert sorted(path.name for path in output.iterdir()) == [
        "existing.txt",
        "unrelated.txt",
    ]
    assert (output / "existing.txt").read_bytes() == b"original"
    assert (output / "unrelated.txt").read_bytes() == b"keep"
    assert not list(tmp_path.glob(".pdf-trans-extract-*"))


def test_archive_commit_failure_restores_preexisting_targets(
    tmp_path, monkeypatch
):
    from pdf_trans import archive as archive_module

    output = tmp_path / "output"
    output.mkdir()
    existing = output / "existing.txt"
    existing.write_bytes(b"original")
    archive = _zip_bytes(
        [("existing.txt", b"replacement"), ("new.txt", b"new")]
    )
    real_replace = archive_module.os.replace
    failed = False

    def fail_new_install(source, target):
        nonlocal failed
        if Path(target) == output / "new.txt" and not failed:
            failed = True
            raise OSError("disk failure")
        real_replace(source, target)

    monkeypatch.setattr(archive_module.os, "replace", fail_new_install)

    with pytest.raises(ArchiveError):
        extract_zip(archive, output)

    assert existing.read_bytes() == b"original"
    assert not (output / "new.txt").exists()
    assert not list(tmp_path.glob(".pdf-trans-extract-*"))


def test_archive_extracts_into_missing_nested_output_directory(tmp_path):
    ancestor = tmp_path / "preexisting"
    ancestor.mkdir()
    output = ancestor / "missing" / "nested" / "out"

    extracted = extract_zip(_zip_bytes([("result.txt", b"result")]), output)

    assert extracted == (output / "result.txt",)
    assert (output / "result.txt").read_bytes() == b"result"


def test_archive_commit_failure_removes_new_nested_output_directories(
    tmp_path, monkeypatch
):
    from pdf_trans import archive as archive_module

    ancestor = tmp_path / "preexisting"
    ancestor.mkdir()
    (ancestor / "keep.txt").write_text("keep", encoding="utf-8")
    output = ancestor / "missing" / "nested" / "out"
    real_replace = archive_module.os.replace

    def fail_install(source, target):
        if Path(target) == output / "result.txt":
            raise OSError("disk failure")
        real_replace(source, target)

    monkeypatch.setattr(archive_module.os, "replace", fail_install)

    with pytest.raises(ArchiveError):
        extract_zip(_zip_bytes([("result.txt", b"result")]), output)

    assert (ancestor / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not (ancestor / "missing").exists()
    assert not list(ancestor.glob(".pdf-trans-extract-*"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_members": True},
        {"max_members": 1.5},
        {"max_members": 0},
        {"max_member_bytes": False},
        {"max_member_bytes": 1.0},
        {"max_member_bytes": -1},
        {"max_total_bytes": True},
        {"max_total_bytes": 1.0},
        {"max_total_bytes": 0},
        {"max_member_bytes": 2, "max_total_bytes": 1},
        {"max_ratio": True},
        {"max_ratio": "1"},
        {"max_ratio": 0},
        {"max_ratio": -1.0},
        {"max_ratio": math.nan},
        {"max_ratio": math.inf},
        {"max_ratio": -math.inf},
    ],
)
def test_archive_limits_reject_invalid_values(kwargs):
    with pytest.raises(ValueError):
        ArchiveLimits(**kwargs)


def test_archive_error_sanitizes_corrupt_member_name(tmp_path):
    unsafe_name = "Bearer secret-token\n" + ("x" * 300)
    archive = _zip_bytes([(unsafe_name, b"corrupt-me")])
    corrupted = _corrupt_stored_content(archive, b"corrupt-me")

    with pytest.raises(ArchiveError) as caught:
        extract_zip(corrupted, tmp_path / "output")

    message = str(caught.value)
    assert len(message) < 300
    assert "\n" not in message
    assert "secret-token" not in message
    assert "Bearer" not in message


@pytest.mark.parametrize(
    "max_chars",
    [True, False, 0, 1, 2, 7, -1, 8.0, "8"],
)
def test_sanitize_error_detail_rejects_invalid_max_chars(max_chars):
    with pytest.raises(ValueError):
        sanitize_error_detail("detail", max_chars=max_chars)


@pytest.mark.parametrize(
    ("value", "kwargs"),
    [
        ("x" * 80, {"max_chars": 8}),
        ("\r\n", {"fallback": "  fallback\nvalue  ", "max_chars": 8}),
        ("Bearer token", {"max_chars": 8}),
        ("prefix AbC suffix", {"sensitive_values": ("aBc",), "max_chars": 8}),
    ],
)
def test_sanitize_error_detail_bounds_valid_results(value, kwargs):
    result = sanitize_error_detail(value, **kwargs)

    assert len(result) <= kwargs["max_chars"]


def test_sanitize_error_detail_redacts_short_case_insensitive_secrets():
    assert sanitize_error_detail(
        "abc", sensitive_values=("ABC",)
    ) == "[已隐藏]"
    assert sanitize_error_detail(
        "failure: xYz leaked", sensitive_values=("XyZ",)
    ) == "[已隐藏]"
    assert sanitize_error_detail(
        "\n", fallback="Bearer short-secret\r\n", max_chars=8
    ) == "[已隐藏]"


@pytest.mark.parametrize(
    ("base_url", "unsafe_url"),
    [
        ("http://mineru.example:7100", "http://evil.example/tasks/1"),
        ("https://mineru.example", "http://mineru.example/tasks/1"),
        ("https://mineru.example", "https://user@mineru.example/tasks/1"),
        ("https://mineru.example", "https://mineru.example:444/tasks/1"),
        ("https://mineru.example", "https://mineru.example:0/tasks/1"),
    ],
)
def test_submit_rejects_untrusted_task_urls(tmp_path, base_url, unsafe_url):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            202,
            json=_submission(status_url=unsafe_url),
        )
    )
    client = MinerUClient(
        svr_url=base_url,
        http_client=httpx.Client(transport=transport),
    )

    with pytest.raises(MinerUClientError, match="不可信"):
        client.submit(pdf)


def test_relative_and_absolute_same_origin_urls_are_resolved_and_headers_sent(
    tmp_path,
):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url), request.headers["x-token"]))
        if request.method == "POST":
            return httpx.Response(
                202,
                json=_submission(
                    status_url="tasks/1",
                    result_url="https://mineru.example:443/api/tasks/1/result",
                ),
            )
        if request.url.path.endswith("/tasks/1"):
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(
            200,
            content=b"PK zip",
            headers={"content-type": "application/zip"},
        )

    client = MinerUClient(
        svr_url="https://mineru.example/api",
        headers={"X-Token": "opaque"},
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.parse_pdf(pdf) == b"PK zip"
    assert seen == [
        ("POST", "https://mineru.example/api/tasks", "opaque"),
        ("GET", "https://mineru.example/api/tasks/1", "opaque"),
        (
            "GET",
            "https://mineru.example/api/tasks/1/result",
            "opaque",
        ),
    ]


@pytest.mark.parametrize("status_code", [302, 500])
def test_unexpected_redirect_and_http_error_body_are_sanitized(
    tmp_path, status_code
):
    pdf = tmp_path / "confidential-name.pdf"
    pdf.write_bytes(b"%PDF secret full source")
    secret = "token-and-full-document-content"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            status_code,
            text=secret * 100,
            headers={"location": "https://evil.example/steal"},
        )
    )
    client = MinerUClient(
        svr_url="https://mineru.example",
        headers={"Authorization": "Bearer private-token"},
        http_client=httpx.Client(transport=transport),
    )

    with pytest.raises(MinerUClientError) as caught:
        client.submit(pdf)

    message = str(caught.value)
    assert str(status_code) in message
    assert secret not in message
    assert "private-token" not in message
    assert "confidential-name.pdf" not in message


def test_injected_redirecting_client_cannot_follow_cross_origin_redirect(
    tmp_path,
):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    requested_urls = []

    def handler(request):
        requested_urls.append(str(request.url))
        if request.url.host == "mineru.example":
            return httpx.Response(
                302,
                headers={"location": "https://evil.example/steal"},
            )
        return httpx.Response(200, json=_submission())

    http_client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    client = MinerUClient(
        svr_url="https://mineru.example",
        http_client=http_client,
    )

    with pytest.raises(MinerUClientError, match="重定向"):
        client.submit(pdf)

    assert requested_urls == ["https://mineru.example/tasks"]


def test_injected_translator_client_cannot_follow_cross_origin_redirect():
    requested_urls = []

    def handler(request):
        requested_urls.append(str(request.url))
        if request.url.host == "translate.example":
            return httpx.Response(
                307,
                headers={"location": "https://evil.example/steal"},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "stolen"}}]},
        )

    http_client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    translator = OpenAICompatibleTranslator(
        base_url="https://translate.example/v1",
        api_key="private-token",
        model="model",
        http_client=http_client,
    )

    with pytest.raises(TranslationClientError, match="翻译请求失败"):
        translator.translate("confidential full source")

    assert requested_urls == [
        "https://translate.example/v1/chat/completions"
    ]


def test_polling_reports_status_and_cancels_after_sleep(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    network_calls = []
    statuses = []
    cancellation_checks = 0

    def cancelled():
        nonlocal cancellation_checks
        cancellation_checks += 1
        return cancellation_checks >= 4

    def handler(request):
        network_calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(202, json=_submission())
        return httpx.Response(200, json={"status": "pending"})

    client = MinerUClient(
        svr_url="http://test",
        cancelled=cancelled,
        status_callback=statuses.append,
        sleep=lambda _: None,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(asyncio.CancelledError):
        client.parse_pdf(pdf)

    assert network_calls == ["POST", "GET"]
    assert statuses == ["pending"]


def test_polling_reports_every_accepted_status(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    server_statuses = iter(["pending", "processing", "completed"])
    reported = []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json=_submission())
        if request.url.path == "/tasks/1":
            return httpx.Response(200, json={"status": next(server_statuses)})
        return httpx.Response(
            200,
            content=b"PK zip",
            headers={"content-type": "application/zip"},
        )

    client = MinerUClient(
        svr_url="http://test",
        status_callback=reported.append,
        sleep=lambda _: None,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.parse_pdf(pdf) == b"PK zip"
    assert reported == ["pending", "processing", "completed"]


def test_failed_status_does_not_expose_secret_detail(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json=_submission())
        return httpx.Response(
            200,
            json={"status": "failed", "error": "Bearer top-secret-token"},
        )

    statuses = []
    client = MinerUClient(
        svr_url="http://test",
        status_callback=statuses.append,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(MinerUClientError) as caught:
        client.parse_pdf(pdf)

    assert "top-secret-token" not in str(caught.value)
    assert statuses == ["failed"]


def test_unknown_status_is_bounded_and_secret_redacted(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    unsafe_status = "unknown\n" + ("x" * 1_000) + " Bearer secret-token"

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json=_submission())
        return httpx.Response(200, json={"status": unsafe_status})

    client = MinerUClient(
        svr_url="http://test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(MinerUClientError) as caught:
        client.parse_pdf(pdf)

    message = str(caught.value)
    assert len(message) < 300
    assert "\n" not in message
    assert "secret-token" not in message
    assert "Bearer" not in message


def test_timeout_task_id_is_bounded_and_secret_redacted():
    clock_values = iter([0.0, 2.0])
    client = MinerUClient(
        task_timeout_seconds=1.0,
        clock=lambda: next(clock_values),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: pytest.fail("timeout must not poll")
            )
        ),
    )
    submission = TaskSubmission(
        task_id="api_key=secret-value\n" + ("x" * 1_000),
        status_url="/tasks/1",
        result_url="/tasks/1/result",
    )

    with pytest.raises(MinerUClientError) as caught:
        client.wait_for_completion(submission)

    message = str(caught.value)
    assert len(message) < 300
    assert "\n" not in message
    assert "secret-value" not in message
    assert "api_key" not in message


def test_invalid_content_type_is_bounded_and_secret_redacted(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    unsafe_content_type = (
        "text/plain\napi_key=secret-value; " + ("x" * 1_000)
    )

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json=_submission())
        if request.url.path == "/tasks/1":
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(
            200,
            content=b"not a zip",
            headers={"content-type": unsafe_content_type},
        )

    client = MinerUClient(
        svr_url="http://test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(MinerUClientError) as caught:
        client.parse_pdf(pdf)

    message = str(caught.value)
    assert len(message) < 300
    assert "\n" not in message
    assert "secret-value" not in message
    assert "api_key" not in message


def test_default_http_clients_disable_environment_and_redirects(monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def close(self):
            pass

    monkeypatch.setattr("pdf_trans.client.httpx.Client", FakeClient)
    mineru = MinerUClient()
    mineru.close()
    monkeypatch.setattr("pdf_trans.translation_client.httpx.Client", FakeClient)
    translator = OpenAICompatibleTranslator(
        base_url="https://translate.example/v1",
        api_key="secret",
        model="model",
    )
    translator.close()

    assert calls[0]["trust_env"] is False
    assert calls[0]["follow_redirects"] is False
    assert calls[1]["trust_env"] is False
    assert calls[1]["follow_redirects"] is False


def test_process_pdf_reports_stable_progress_stage_order(tmp_path, monkeypatch):
    from pdf_trans import workflow

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    archive = _zip_bytes(
        [
            (
                "paper/hybrid_auto/paper_content_list.json",
                json.dumps(
                    [
                        {"type": "text", "text": f"source-{index}."}
                        for index in range(9)
                    ]
                ),
            )
        ]
    )
    stages = []

    class Parser:
        def parse_pdf(self, path):
            return archive

    class Translator:
        def translate(self, text, **kwargs):
            return "译文"

    def fake_audit(source, output):
        output.write_text("{}", encoding="utf-8")
        return SimpleNamespace(
            accepted_replacements={},
            stats=SimpleNamespace(
                total_formulas=0,
                invalid_syntax_count=0,
                suspicious_count=0,
            ),
        )

    monkeypatch.setattr(workflow, "audit_content_list_file", fake_audit)

    process_pdf(
        pdf,
        data_dir=tmp_path / "data",
        client=Parser(),
        translator=Translator(),
        progress=lambda stage, done, total: stages.append(
            (stage, done, total)
        ),
    )

    expected = [
        "校验 PDF",
        "调用 MinerU",
        "解压解析结果",
        "公式审计",
        "清洗数据",
        "检测跨页段落",
        "合并跨页段落",
        "翻译正文、表格和附属文本",
        "渲染 Markdown",
    ]
    overall_stages = [event for event in stages if event[0] in expected]
    assert [stage for stage, _, _ in overall_stages] == expected
    assert [(done, total) for _, done, total in overall_stages] == [
        (index, len(expected)) for index in range(1, len(expected) + 1)
    ]
    translation_progress = [
        (done, total)
        for stage, done, total in stages
        if stage == "翻译正文、表格和附属文本：单元进度"
    ]
    assert translation_progress == [
        (done, 9) for done in range(10)
    ]
    for stage_name in {stage for stage, _, _ in stages}:
        coordinates = [
            done for stage, done, _ in stages if stage == stage_name
        ]
        assert coordinates == sorted(coordinates)


def test_internal_pdf_workflow_hooks_are_optional():
    from pdf_trans.workflow import _process_pdf_stages

    parameters = inspect.signature(_process_pdf_stages).parameters

    assert parameters["progress"].default is None
    assert parameters["cancelled"].default is None


def test_translation_cancellation_stops_scheduling_and_raises(tmp_path):
    source = tmp_path / "normalized_content_list.json"
    output = tmp_path / "translated_content_list.json"
    source.write_text(
        json.dumps(
            [{"type": "text", "text": value} for value in "ABCDE"]
        ),
        encoding="utf-8",
    )
    cancelled = threading.Event()

    class Translator:
        def __init__(self):
            self.received = []

        def translate(self, text, **kwargs):
            self.received.append(text)
            cancelled.set()
            return f"译文：{text}"

    translator = Translator()

    with pytest.raises(asyncio.CancelledError):
        translate_content_list_file(
            source,
            output,
            translator,
            concurrency=1,
            cancelled=cancelled.is_set,
        )

    assert translator.received == ["A"]
    assert json.loads(output.read_text(encoding="utf-8"))[1][
        "translation_status"
    ] == "pending"


def test_translation_cancellation_stops_retries_after_running_request(tmp_path):
    source = tmp_path / "normalized_content_list.json"
    output = tmp_path / "translated_content_list.json"
    source.write_text(
        json.dumps([{"type": "text", "text": "A"}]),
        encoding="utf-8",
    )
    cancelled = threading.Event()

    class Translator:
        def __init__(self):
            self.call_count = 0

        def translate(self, text, **kwargs):
            self.call_count += 1
            cancelled.set()
            raise RuntimeError("retryable")

    translator = Translator()

    with pytest.raises(asyncio.CancelledError):
        translate_content_list_file(
            source,
            output,
            translator,
            max_retries=3,
            concurrency=1,
            cancelled=cancelled.is_set,
        )

    assert translator.call_count == 1


def test_owned_translator_is_not_closed_until_cancelled_work_drains(
    tmp_path, monkeypatch
):
    source = tmp_path / "normalized_content_list.json"
    source.write_text(
        json.dumps([{"type": "text", "text": "A"}]),
        encoding="utf-8",
    )
    started = threading.Event()
    release = threading.Event()
    cancelled = threading.Event()
    errors = []

    class BlockingTranslator:
        max_retries = 0
        concurrency = 1

        def __init__(self):
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            self.closed = True

        def translate(self, text, **kwargs):
            started.set()
            assert release.wait(timeout=3)
            return "译文"

    translator = BlockingTranslator()
    monkeypatch.setattr(
        "pdf_trans.workflow.OpenAICompatibleTranslator.from_env",
        lambda: translator,
    )

    def run_translation():
        try:
            _run_translation(
                source,
                translator=None,
                max_retries=None,
                concurrency=None,
                cancelled=cancelled.is_set,
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_translation)
    thread.start()
    assert started.wait(timeout=2)
    cancelled.set()
    time.sleep(0.2)

    assert thread.is_alive()
    assert translator.closed is False

    release.set()
    thread.join(timeout=3)

    assert not thread.is_alive()
    assert translator.closed is True
    assert len(errors) == 1
    assert isinstance(errors[0], asyncio.CancelledError)


def test_translation_errors_are_sanitized_before_logs_and_persistence(
    tmp_path, caplog
):
    source = tmp_path / "normalized_content_list.json"
    output = tmp_path / "translated_content_list.json"
    source_text = "confidential source with $x$"
    unsafe_error = (
        "Bearer secret-token\n" + ("x" * 500) + source_text.upper()
    )
    source.write_text(
        json.dumps([{"type": "text", "text": source_text}]),
        encoding="utf-8",
    )

    class FailingTranslator:
        def translate(self, text, **kwargs):
            raise RuntimeError(unsafe_error)

    translate_content_list_file(
        source,
        output,
        FailingTranslator(),
        max_retries=1,
        concurrency=1,
    )

    item = json.loads(output.read_text(encoding="utf-8"))[0]
    persisted_error = item["translation_error"]
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert len(persisted_error) <= 160
    assert "\n" not in persisted_error
    assert "secret-token" not in persisted_error
    assert source_text not in persisted_error
    assert "secret-token" not in messages
    assert source_text not in messages
    assert source_text.upper() not in persisted_error
    assert source_text.upper() not in messages


def test_formula_validation_logs_do_not_expose_formula_or_page_source(
    monkeypatch,
):
    messages = []
    monkeypatch.setattr(
        "pdf_trans.translation.LOGGER.warning",
        lambda message, *args: messages.append(message % args),
    )
    source = "confidential formula $x + secret$"
    error = FormulaPlaceholderError(
        source,
        expected_placeholders=(source,),
        actual_placeholders=(source,),
        missing_placeholders=(source,),
        duplicate_placeholders=(source,),
        unknown_placeholders=(source,),
        tampered_placeholders=(source,),
    )

    _log_formula_validation_failure(
        log_label="第 1 段",
        index=0,
        page_idx=source,
        error=error,
        phase="normal",
    )

    log_output = "\n".join(messages)
    assert source not in log_output
    assert (
        "期望占位符=1，实际占位符=1，缺失=1，重复=1，未知=1，篡改=1"
        in log_output
    )


def test_table_fallback_errors_are_sanitized_before_persistence(tmp_path):
    source = tmp_path / "normalized_content_list.json"
    output = tmp_path / "translated_content_list.json"
    source.write_text(
        json.dumps(
            [
                {
                    "type": "table",
                    "table_body": "<table><tr><td>alpha</td></tr></table>",
                }
            ]
        ),
        encoding="utf-8",
    )

    class FailingTranslator:
        def translate(self, text, **kwargs):
            raise RuntimeError(
                "api_key=secret-value\n" + ("x" * 500) + text
            )

    translate_content_list_file(
        source,
        output,
        FailingTranslator(),
        max_retries=0,
        concurrency=1,
    )

    item = json.loads(output.read_text(encoding="utf-8"))[0]
    fallback_errors = [
        fallback["error"]
        for fallback in item["table_translation_fallbacks"]
    ]
    assert fallback_errors
    assert all(len(error) <= 160 for error in fallback_errors)
    assert all("\n" not in error for error in fallback_errors)
    assert all("secret-value" not in error for error in fallback_errors)


def test_translation_transport_error_is_sanitized():
    unsafe_error = "token=secret-value\n" + ("x" * 500)
    translator = OpenAICompatibleTranslator(
        base_url="https://translate.example/v1",
        api_key="private",
        model="model",
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: (_ for _ in ()).throw(
                    httpx.ConnectError(unsafe_error, request=request)
                )
            )
        ),
    )

    with pytest.raises(TranslationClientError) as caught:
        translator.translate("confidential source")

    message = str(caught.value)
    assert len(message) < 300
    assert "\n" not in message
    assert "secret-value" not in message
