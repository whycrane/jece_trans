from __future__ import annotations

import os
import stat
import zipfile
from pathlib import Path

import pytest

from core.doc_converter import convert_doc_to_docx


def _fake_soffice(path: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        "profile=''\nout=''\nsource=''\nwant_out=0\n"
        "for arg in \"$@\"; do\n"
        "  if [ \"$want_out\" = 1 ]; then out=$arg; want_out=0; continue; fi\n"
        "  case \"$arg\" in -env:UserInstallation=*) profile=${arg#*=} ;; --outdir) want_out=1 ;; *.doc) source=$arg ;; esac\n"
        "done\n"
        "test -n \"$profile\" && test -n \"$out\" && test -n \"$source\" || exit 9\n"
        "case \"$profile\" in file://*) ;; *) exit 8 ;; esac\n"
        "mkdir -p \"$out\"\n"
        "python3 - \"$out/$(basename \"${source%.doc}\").docx\" <<'PY'\n"
        "import sys, zipfile\n"
        "with zipfile.ZipFile(sys.argv[1], 'w') as z:\n"
        " z.writestr('[Content_Types].xml', '<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\"><Override PartName=\"/word/document.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml\"/></Types>')\n"
        " z.writestr('word/document.xml', '<w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\"><w:body><w:p><w:r><w:t>English</w:t></w:r></w:p><w:sectPr/></w:body></w:document>')\n"
        "PY\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_converts_in_private_profile_and_returns_valid_docx(tmp_path: Path, monkeypatch):
    source = tmp_path / "legacy.doc"
    source.write_bytes(b"not sent to MinerU")
    fake = _fake_soffice(tmp_path / "soffice")
    monkeypatch.setattr("core.doc_converter.shutil.which", lambda _: str(fake))
    monkeypatch.setattr("core.doc_converter._network_isolated_command", lambda command: command)
    work = tmp_path / "work"

    result = convert_doc_to_docx(source, work, timeout_seconds=5)

    assert result == work / "legacy.docx"
    assert result.is_file() and source.read_bytes() == b"not sent to MinerU"
    assert not list(work.glob(".doc-convert-*"))


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), True])
def test_converter_rejects_invalid_timeouts_and_cancel_keeps_work_clean(tmp_path: Path, timeout):
    source = tmp_path / "legacy.doc"; source.write_bytes(b"doc")
    with pytest.raises(ValueError, match="超时"):
        convert_doc_to_docx(source, tmp_path / "work", timeout_seconds=timeout)
    with pytest.raises(InterruptedError):
        convert_doc_to_docx(source, tmp_path / "work", timeout_seconds=1, cancelled=lambda: True)
    assert not (tmp_path / "work").exists() or not list((tmp_path / "work").glob(".doc-convert-*"))


def test_converter_rejects_foreign_macro_or_unexpected_output_and_preserves_existing(tmp_path: Path, monkeypatch):
    source = tmp_path / "legacy.doc"; source.write_bytes(b"doc")
    fake = _fake_soffice(tmp_path / "soffice")
    fake.write_text(fake.read_text().replace("PY\n", "PY\ntouch \"$out/foreign.html\"\n"), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr("core.doc_converter.shutil.which", lambda _: str(fake))
    monkeypatch.setattr("core.doc_converter._network_isolated_command", lambda command: command)
    work = tmp_path / "work"; work.mkdir()
    old = work / "legacy.docx"; old.write_bytes(b"old")
    with pytest.raises(ValueError, match="已存在|输出"):
        convert_doc_to_docx(source, work, timeout_seconds=5)
    assert old.read_bytes() == b"old"

    old.unlink()
    with pytest.raises(ValueError, match="输出"):
        convert_doc_to_docx(source, work, timeout_seconds=5)
    assert not list(work.glob(".doc-convert-*"))


def test_converter_terminates_timeout_and_midrun_cancellation_and_rejects_unsafe_paths(tmp_path: Path, monkeypatch):
    source = tmp_path / "legacy.doc"; source.write_bytes(b"doc")
    fake = _fake_soffice(tmp_path / "soffice")
    fake.write_text(fake.read_text().replace("python3 -", "sleep 1\npython3 -"), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr("core.doc_converter.shutil.which", lambda _: str(fake))
    monkeypatch.setattr("core.doc_converter._network_isolated_command", lambda command: command)
    work = tmp_path / "work"
    with pytest.raises(ValueError, match="超时"):
        convert_doc_to_docx(source, work, timeout_seconds=0.01)
    calls = 0
    def cancelled():
        nonlocal calls
        calls += 1
        return calls > 1
    with pytest.raises(InterruptedError):
        convert_doc_to_docx(source, work, timeout_seconds=5, cancelled=cancelled)
    assert not list(work.glob(".doc-convert-*"))
    link = tmp_path / "link.doc"; link.symlink_to(source)
    with pytest.raises(ValueError, match="符号链接"):
        convert_doc_to_docx(link, work, timeout_seconds=1)
    with pytest.raises(ValueError, match="上级目录"):
        convert_doc_to_docx(source, work / "safe" / ".." / "bad", timeout_seconds=1)


def test_converter_rejects_macro_docx_and_retains_cleanup_marker(tmp_path: Path, monkeypatch):
    source = tmp_path / "legacy.doc"; source.write_bytes(b"doc")
    fake = _fake_soffice(tmp_path / "soffice")
    fake.write_text(fake.read_text().replace(
        "wordprocessingml.document.main+xml", "wordprocessingml.document.macroEnabled.main+xml"
    ), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr("core.doc_converter.shutil.which", lambda _: str(fake))
    work = tmp_path / "work"
    with pytest.raises(ValueError, match="安全 DOCX"):
        convert_doc_to_docx(source, work, timeout_seconds=5)
    assert not list(work.glob(".doc-convert-*"))

    clean_fake = _fake_soffice(tmp_path / "clean-soffice")
    monkeypatch.setattr("core.doc_converter.shutil.which", lambda _: str(clean_fake))
    import core.doc_converter as converter
    monkeypatch.setattr(converter.shutil, "rmtree", lambda _path: (_ for _ in ()).throw(OSError("injected")))
    assert convert_doc_to_docx(source, work, timeout_seconds=5).is_file()
    stages = list(work.glob(".doc-convert-*"))
    assert len(stages) == 1 and (stages[0] / "retained_cleanup_pending").read_text() == "cleanup_pending\n"
