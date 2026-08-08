import asyncio
import json
import stat
import threading
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import pytest

from pdf_trans.archive import ArchiveLimits, extract_zip
from pdf_trans.client import MinerUClient
from pdf_trans.errors import ArchiveError, MinerUClientError
from pdf_trans.translation import translate_content_list_file
from pdf_trans.translation_client import OpenAICompatibleTranslator
from pdf_trans.workflow import process_pdf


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
            ArchiveLimits(max_total_bytes=3),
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


@pytest.mark.parametrize(
    ("base_url", "unsafe_url"),
    [
        ("http://mineru.example:7100", "http://evil.example/tasks/1"),
        ("https://mineru.example", "http://mineru.example/tasks/1"),
        ("https://mineru.example", "https://user@mineru.example/tasks/1"),
        ("https://mineru.example", "https://mineru.example:444/tasks/1"),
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

    client = MinerUClient(
        svr_url="http://test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(MinerUClientError) as caught:
        client.parse_pdf(pdf)

    assert "top-secret-token" not in str(caught.value)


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
                json.dumps([{"type": "text", "text": "source"}]),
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
    assert [stage for stage, _, _ in stages] == expected
    assert [(done, total) for _, done, total in stages] == [
        (index, len(expected)) for index in range(1, len(expected) + 1)
    ]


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
