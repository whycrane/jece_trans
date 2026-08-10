"""Isolated, fail-closed DOC to DOCX conversion.

Legacy binary DOC files are only ever handed to a private LibreOffice Writer
process.  Its generated DOCX is validated before it can enter the DOCX content
list pipeline; the original DOC is neither modified nor copied into output.
"""
from __future__ import annotations

import math
import os
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Callable

from core.ooxml_docx import scan_docx


CancelledCb = Callable[[], bool]
_POLL_SECONDS = 0.1
_MAX_SOURCE_BYTES = 1024 * 1024 * 1024
_MACOS_NETWORK_PROFILE = "(version 1) (allow default) (deny network-outbound (remote ip))"


def _cancelled(callback: CancelledCb | None) -> None:
    if callback is not None and callback():
        raise InterruptedError("DOC 转换已取消")


def _regular(path: Path, label: str) -> os.stat_result:
    try:
        entry = path.lstat()
    except OSError as exc:
        raise ValueError(f"{label}无法安全读取") from exc
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
        raise ValueError(f"{label}必须是非符号链接的常规文件")
    return entry


def _safe_directory(path: Path, label: str, *, create: bool = False) -> Path:
    value = Path(path)
    if ".." in value.parts:
        raise ValueError(f"{label}路径不得包含上级目录")
    if create:
        pending: list[Path] = []
        current = value.absolute()
        while True:
            try:
                current.lstat()
                break
            except FileNotFoundError:
                pending.append(current)
                if current == current.parent:
                    raise ValueError(f"{label}目录无法创建")
                current = current.parent
            except OSError as exc:
                raise ValueError(f"{label}目录无法创建") from exc
        _safe_directory(current, label)
        try:
            for directory in reversed(pending):
                directory.mkdir(mode=0o700)
                entry = directory.lstat()
                if stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
                    raise ValueError(f"{label}目录不得包含符号链接或特殊文件")
        except OSError as exc:
            raise ValueError(f"{label}目录无法创建") from exc
    current = value.absolute()
    while True:
        try:
            entry = current.lstat()
        except OSError as exc:
            raise ValueError(f"{label}目录无法安全访问") from exc
        if stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
            raise ValueError(f"{label}目录不得包含符号链接或特殊文件")
        if current == current.parent:
            return value.absolute()
        current = current.parent


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return


def _freeze_source(source: Path, destination: Path, cancelled: CancelledCb | None) -> None:
    source_fd: int | None = None
    try:
        source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        if not stat.S_ISREG(os.fstat(source_fd).st_mode): raise ValueError("DOC 源文件必须是非符号链接的常规文件")
        if os.fstat(source_fd).st_size > _MAX_SOURCE_BYTES: raise ValueError("DOC 源文件超过安全上限")
        with os.fdopen(source_fd, "rb", closefd=True) as input_stream, destination.open("xb") as output_stream:
            source_fd = None
            size = 0
            while chunk := input_stream.read(65536):
                _cancelled(cancelled); size += len(chunk)
                if size > _MAX_SOURCE_BYTES: raise ValueError("DOC 源文件超过安全上限")
                output_stream.write(chunk)
            output_stream.flush(); os.fsync(output_stream.fileno())
        os.chmod(destination, 0o600)
    except InterruptedError:
        raise
    except OSError as exc:
        raise ValueError("DOC 源文件无法安全冻结") from exc
    finally:
        if source_fd is not None: os.close(source_fd)


def _run(command: list[str], env: dict[str, str], timeout: float, cancelled: CancelledCb | None) -> None:
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        while True:
            _cancelled(cancelled)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("DOC 转换超时")
            try:
                process.communicate(timeout=min(_POLL_SECONDS, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode != 0:
            raise ValueError("LibreOffice DOC 转换失败")
    except FileNotFoundError as exc:
        raise ValueError("服务器未安装 LibreOffice Writer") from exc
    finally:
        if process is not None and process.poll() is None:
            _stop(process)


def _network_isolated_command(command: list[str]) -> list[str]:
    """Return an OS-enforced no-network invocation, or fail closed."""
    if (
        not command
        or any(not isinstance(value, str) or not value or "\0" in value for value in command)
        or not Path(command[0]).is_absolute()
    ):
        raise ValueError("DOC 转换隔离命令无效")
    system = platform.system()
    if system == "Linux":
        wrapper = Path(__file__).with_name("network_isolation_exec.py")
        try:
            wrapper_entry = wrapper.lstat()
            interpreter = Path(sys.executable).resolve(strict=True)
            interpreter_entry = interpreter.stat()
        except OSError as exc:
            raise ValueError("当前运行环境不支持无网络隔离的 DOC 转换") from exc
        if (
            stat.S_ISLNK(wrapper_entry.st_mode)
            or not stat.S_ISREG(wrapper_entry.st_mode)
            or not stat.S_ISREG(interpreter_entry.st_mode)
            or not os.access(interpreter, os.X_OK)
        ):
            raise ValueError("当前运行环境不支持无网络隔离的 DOC 转换")
        return [str(interpreter), str(wrapper), "--", *command]
    elif system == "Darwin":
        binary = shutil.which("sandbox-exec")
        if binary:
            return [binary, "-p", _MACOS_NETWORK_PROFILE, *command]
    raise ValueError("当前运行环境不支持无网络隔离的 DOC 转换")


def _validate_conversion_output(output_dir: Path, expected: Path) -> Path:
    try:
        entries = list(output_dir.iterdir())
    except OSError as exc:
        raise ValueError("DOC 转换输出无法读取") from exc
    if len(entries) != 1 or entries[0].name != expected.name:
        raise ValueError("DOC 转换输出不符合白名单")
    candidate = entries[0]
    if candidate.suffix.casefold() != ".docx":
        raise ValueError("DOC 转换输出不是 DOCX")
    _regular(candidate, "DOC 转换输出")
    _validate_zip_entry_modes(candidate)
    try:
        scan_docx(candidate)
    except (ValueError, OSError) as exc:
        raise ValueError("DOC 转换输出不是安全 DOCX") from exc
    return candidate


def _validate_zip_entry_modes(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                kind = stat.S_IFMT(info.external_attr >> 16)
                if kind not in {0, stat.S_IFREG}:
                    raise ValueError("DOCX 包含不安全的特殊成员")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError("DOCX 文件无法安全读取") from exc


def _cleanup_stage(stage: Path) -> None:
    """Remove private conversion state, retaining only a content-free marker on failure."""
    try:
        shutil.rmtree(stage)
    except OSError:
        marker = stage / "retained_cleanup_pending"
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.write(fd, b"cleanup_pending\n"); os.fsync(fd); os.close(fd)
        except OSError:
            pass


def convert_doc_to_docx(
    source_doc: Path,
    work_dir: Path,
    *,
    timeout_seconds: float,
    cancelled: CancelledCb | None = None,
) -> Path:
    """Convert one DOC in a private LibreOffice profile and return safe DOCX."""
    if isinstance(timeout_seconds, bool):
        raise ValueError("DOC 转换超时必须是大于 0 的有限数字")
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("DOC 转换超时必须是大于 0 的有限数字") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("DOC 转换超时必须是大于 0 的有限数字")
    source = Path(source_doc)
    if source.suffix.casefold() != ".doc":
        raise ValueError("仅支持 .doc 源文件")
    _regular(source, "DOC 源文件")
    _safe_directory(source.parent, "DOC 源")
    _cancelled(cancelled)
    root = _safe_directory(Path(work_dir), "DOC 工作", create=True)
    destination = root / f"{source.stem}.docx"
    try:
        existing = destination.lstat()
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise ValueError("DOC 转换目标无法安全访问") from exc
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise ValueError("DOC 转换目标必须是非符号链接的常规文件")
        raise ValueError("DOC 转换目标已存在")
    binary = shutil.which("soffice")
    if not binary:
        raise ValueError("服务器未安装 LibreOffice Writer")
    stage: Path | None = None
    parent_fd: int | None = None
    output_fd: int | None = None
    try:
        stage = Path(tempfile.mkdtemp(prefix=".doc-convert-", dir=root))
        parent_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        profile, home, runtime_tmp, output = (stage / "profile", stage / "home", stage / "tmp", stage / "output")
        xdg_config, xdg_data, xdg_cache = stage / "xdg-config", stage / "xdg-data", stage / "xdg-cache"
        for directory in (profile, home, runtime_tmp, output, xdg_config, xdg_data, xdg_cache):
            directory.mkdir(mode=0o700)
        frozen = stage / source.name; _freeze_source(source, frozen, cancelled)
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "TMPDIR": str(runtime_tmp),
            "XDG_CONFIG_HOME": str(xdg_config), "XDG_DATA_HOME": str(xdg_data), "XDG_CACHE_HOME": str(xdg_cache), "XDG_RUNTIME_DIR": str(runtime_tmp), "LANG": "C", "LC_ALL": "C"}
        command = _network_isolated_command([
            binary, "--headless", "--nologo", "--nodefault", "--nolockcheck",
            "--norestore", "--nofirststartwizard", "--safe-mode", f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to", "docx", "--outdir", str(output), str(frozen),
        ])
        _run(command, environment, timeout, cancelled)
        _cancelled(cancelled)
        candidate = _validate_conversion_output(output, output / f"{source.stem}.docx")
        _cancelled(cancelled)
        os.chmod(candidate, 0o600)
        output_fd = os.open(output, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        os.replace(candidate.name, destination.name, src_dir_fd=output_fd, dst_dir_fd=parent_fd)
        return destination
    except InterruptedError:
        raise
    except TimeoutError as exc:
        raise ValueError("DOC 转换超时") from exc
    except ValueError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("DOC 转换失败") from exc
    finally:
        if output_fd is not None: os.close(output_fd)
        if parent_fd is not None: os.close(parent_fd)
        if stage is not None:
            _cleanup_stage(stage)


__all__ = ["convert_doc_to_docx"]
