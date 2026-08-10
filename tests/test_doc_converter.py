from __future__ import annotations

import base64
import ctypes
import errno
import gzip
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import core.doc_converter as converter
from core.doc_converter import convert_doc_to_docx


FIXTURES = Path(__file__).with_name("fixtures")


def _legacy_doc_bytes() -> bytes:
    fixture = FIXTURES / "minimal_word97.doc.gz.b64"
    return gzip.decompress(base64.b64decode(fixture.read_bytes()))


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


def test_linux_isolation_command_does_not_depend_on_unshare_or_capabilities(monkeypatch):
    monkeypatch.setattr(converter.platform, "system", lambda: "Linux")

    def no_host_helper(name: str):
        if name == "unshare":
            raise AssertionError("Linux DOC conversion must not require a network namespace")
        return None

    monkeypatch.setattr(converter.shutil, "which", no_host_helper)
    command = converter._network_isolated_command(["/usr/bin/soffice", "--headless"])

    assert command[-3:] == ["--", "/usr/bin/soffice", "--headless"]
    assert "unshare" not in command
    assert Path(command[0]).is_absolute()


def test_macos_isolation_denies_only_ip_outbound_and_keeps_local_ipc(monkeypatch):
    monkeypatch.setattr(converter.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(converter.shutil, "which", lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None)

    command = converter._network_isolated_command(["/usr/bin/soffice", "--headless"])

    policy = command[2]
    assert "(deny network-outbound (remote ip))" in policy
    assert "(deny network*)" not in policy
    assert command[3:] == ["/usr/bin/soffice", "--headless"]


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS Seatbelt smoke")
def test_macos_real_isolation_allows_unix_ipc_and_denies_ip_outbound():
    if not shutil.which("sandbox-exec"):
        pytest.skip("sandbox-exec is unavailable")
    script = (
        "import errno,os,socket,tempfile; "
        "path=tempfile.mktemp(); "
        "server=socket.socket(socket.AF_UNIX); server.bind(path); server.close(); os.unlink(path); "
        "client=socket.socket(socket.AF_INET); "
        "code=client.connect_ex(('127.0.0.1', 9)); "
        "raise SystemExit(0 if code in (errno.EPERM, errno.EACCES) else 41)"
    )
    command = converter._network_isolated_command([sys.executable, "-c", script])

    completed = subprocess.run(command, capture_output=True, timeout=10, check=False)

    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")


@pytest.mark.skipif(platform.system() != "Darwin", reason="real macOS LibreOffice smoke")
def test_macos_real_soffice_converts_word97_under_ip_only_isolation(tmp_path: Path):
    if not shutil.which("soffice") or not shutil.which("sandbox-exec"):
        pytest.skip("LibreOffice or sandbox-exec is unavailable")
    source = tmp_path / "minimal.doc"
    source.write_bytes(_legacy_doc_bytes())

    result = convert_doc_to_docx(source, tmp_path / "work", timeout_seconds=30)

    assert converter.scan_docx(result).items
    assert stat.S_IMODE(result.stat().st_mode) == 0o600
    assert source.read_bytes() == _legacy_doc_bytes()
    assert not list((tmp_path / "work").glob(".doc-convert-*"))


@pytest.mark.skipif(platform.system() != "Linux", reason="Linux seccomp smoke")
def test_linux_seccomp_wrapper_blocks_ip_allows_unix_files_and_is_inherited(tmp_path: Path):
    if os.geteuid() == 0:
        pytest.skip("the deployment smoke must run as a non-root user")
    wrapper = Path(converter.__file__).with_name("network_isolation_exec.py")
    output = tmp_path / "ordinary-file"
    script = r'''
import ctypes
import errno
import os
import socket
import subprocess
import sys

with open(sys.argv[1], "w", encoding="utf-8") as stream:
    stream.write("allowed")
left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
left.sendall(b"ok")
assert right.recv(2) == b"ok"
left.close()
right.close()
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        socket.socket(family, socket.SOCK_STREAM)
    except OSError as exc:
        assert exc.errno in (errno.EPERM, errno.EACCES), exc
    else:
        raise AssertionError(f"IP socket family {family} was not blocked")
seccomp = ctypes.CDLL("libseccomp.so.2")
seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
seccomp.seccomp_syscall_resolve_name.restype = ctypes.c_int
socket_syscall = seccomp.seccomp_syscall_resolve_name(b"socket")
assert socket_syscall >= 0
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
for family in (0x1_0000_0002, 0x1_0000_000A):
    ctypes.set_errno(0)
    result = libc.syscall(
        ctypes.c_long(socket_syscall),
        ctypes.c_uint64(family),
        ctypes.c_long(socket.SOCK_STREAM),
        ctypes.c_long(0),
    )
    if result >= 0:
        os.close(result)
        raise AssertionError(f"high-bit IP socket family {family:#x} was not blocked")
    assert ctypes.get_errno() in (errno.EPERM, errno.EACCES)
child = subprocess.run(
    [sys.executable, "-c", "import errno,socket;\ntry: socket.socket(socket.AF_INET,socket.SOCK_STREAM)\nexcept OSError as e: raise SystemExit(0 if e.errno in (errno.EPERM,errno.EACCES) else 2)\nraise SystemExit(3)"],
    check=False,
)
assert child.returncode == 0
'''

    completed = subprocess.run(
        [sys.executable, str(wrapper), "--", sys.executable, "-c", script, str(output)],
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    assert output.read_text(encoding="utf-8") == "allowed"


def test_network_wrapper_fails_closed_without_leaking_command_or_internal_errors(monkeypatch, capfd):
    from core import network_isolation_exec as network_exec

    secret = "/private/source-secret.doc"
    for failure in (OSError("library-secret"), RuntimeError("syscall-secret")):
        monkeypatch.setattr(network_exec, "_install_filter", lambda failure=failure: (_ for _ in ()).throw(failure))
        assert network_exec.main(["--", secret]) == network_exec.FAIL_CLOSED_EXIT
        captured = capfd.readouterr()
        assert secret not in captured.err
        assert str(failure) not in captured.err

    assert network_exec.main([secret]) == network_exec.FAIL_CLOSED_EXIT
    captured = capfd.readouterr()
    assert secret not in captured.err


def test_network_wrapper_rejects_ambiguous_argument_boundaries_before_enforcement(monkeypatch, capfd):
    from core import network_isolation_exec as network_exec

    monkeypatch.setattr(
        network_exec,
        "_install_filter",
        lambda: pytest.fail("invalid argv must fail before installing the filter"),
    )
    invalid_arguments = (
        [],
        ["--"],
        ["relative-command"],
        ["--", "relative-command"],
        ["--", "/usr/bin/true", ""],
        ["--", "/usr/bin/true", "nul\0argument"],
    )

    for arguments in invalid_arguments:
        assert network_exec.main(arguments) == network_exec.FAIL_CLOSED_EXIT
        assert capfd.readouterr().err == "DOC network isolation unavailable\n"


def test_network_wrapper_fails_closed_when_library_or_socket_syscall_is_unavailable(monkeypatch):
    from core import network_isolation_exec as network_exec

    monkeypatch.setattr(network_exec.ctypes, "CDLL", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("missing")))
    with pytest.raises(network_exec._IsolationUnavailable):
        network_exec._load_seccomp()

    class MissingSocketSyscall:
        released = False

        def seccomp_init(self, _action):
            return 1

        def seccomp_syscall_resolve_name(self, _name):
            return -1

        def seccomp_release(self, _context):
            self.released = True

    library = MissingSocketSyscall()
    monkeypatch.setattr(network_exec.sys, "platform", "linux")
    monkeypatch.setattr(network_exec, "_load_seccomp", lambda: library)
    monkeypatch.setattr(network_exec, "_set_no_new_privileges", lambda: None)

    with pytest.raises(network_exec._IsolationUnavailable):
        network_exec._install_filter()
    assert library.released is True


def test_network_filter_masks_socket_family_to_kernel_int_width(monkeypatch):
    from core import network_isolation_exec as network_exec

    class RecordingSeccomp:
        def __init__(self):
            self.comparisons = []
            self.released = False

        def seccomp_init(self, _action):
            return 1

        def seccomp_syscall_resolve_name(self, _name):
            return 41

        def seccomp_rule_add_array(self, _context, _action, _syscall, _count, comparison):
            value = comparison.contents
            self.comparisons.append((value.arg, value.op, value.datum_a, value.datum_b))
            return 0

        def seccomp_load(self, _context):
            return 0

        def seccomp_release(self, _context):
            self.released = True

    library = RecordingSeccomp()
    monkeypatch.setattr(network_exec.sys, "platform", "linux")
    monkeypatch.setattr(network_exec, "_load_seccomp", lambda: library)
    monkeypatch.setattr(network_exec, "_set_no_new_privileges", lambda: None)

    network_exec._install_filter()

    assert library.comparisons == [
        (0, 7, 0xFFFF_FFFF, 2),
        (0, 7, 0xFFFF_FFFF, 10),
    ]
    assert library.released is True


@pytest.mark.parametrize("failure_stage", ["rule", "load"])
def test_network_wrapper_rule_and_load_failures_are_closed_sanitized_and_release(
    failure_stage, monkeypatch, capfd,
):
    from core import network_isolation_exec as network_exec

    class FailingSeccomp:
        def __init__(self):
            self.released = False

        def seccomp_init(self, _action):
            return 1

        def seccomp_syscall_resolve_name(self, _name):
            return 41

        def seccomp_rule_add_array(self, *_args):
            return -errno.EINVAL if failure_stage == "rule" else 0

        def seccomp_load(self, _context):
            return -errno.EACCES if failure_stage == "load" else 0

        def seccomp_release(self, _context):
            self.released = True

    library = FailingSeccomp()
    monkeypatch.setattr(network_exec.sys, "platform", "linux")
    monkeypatch.setattr(network_exec, "_load_seccomp", lambda: library)
    monkeypatch.setattr(network_exec, "_set_no_new_privileges", lambda: None)
    monkeypatch.setattr(
        network_exec.os,
        "execve",
        lambda *_args: pytest.fail("execve must not run after enforcement failure"),
    )

    result = network_exec.main(["--", "/usr/bin/false", "argv-secret"])

    assert result == network_exec.FAIL_CLOSED_EXIT
    assert library.released is True
    captured = capfd.readouterr()
    assert captured.err == "DOC network isolation unavailable\n"
    assert "argv-secret" not in captured.err
    assert failure_stage not in captured.err


def test_network_wrapper_exec_failure_is_fail_closed(monkeypatch, capfd):
    from core import network_isolation_exec as network_exec

    monkeypatch.setattr(network_exec, "_install_filter", lambda: None)
    monkeypatch.setattr(network_exec.os, "execve", lambda *_args: (_ for _ in ()).throw(OSError("exec-secret")))

    assert network_exec.main(["--", "/usr/bin/false", "argument-secret"]) == network_exec.FAIL_CLOSED_EXIT
    captured = capfd.readouterr()
    assert "exec-secret" not in captured.err
    assert "argument-secret" not in captured.err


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
