"""Fail-closed Linux exec wrapper that prevents creation of IP sockets.

This module is executed as a separate process.  The seccomp filter is loaded in
that process immediately before ``execve`` so it is inherited by LibreOffice
and every child it starts without using ``preexec_fn`` in the multithreaded
worker.
"""
from __future__ import annotations

import ctypes
import errno
import os
import sys
from collections.abc import Sequence


FAIL_CLOSED_EXIT = 126
_FAILURE_MESSAGE = b"DOC network isolation unavailable\n"
_LIBSECCOMP_SONAME = "libseccomp.so.2"
_PR_SET_NO_NEW_PRIVS = 38
_SCMP_ACT_ALLOW = 0x7FFF0000
_SCMP_ACT_ERRNO = 0x00050000
_SCMP_CMP_MASKED_EQ = 7
_SOCKET_FAMILY_MASK = 0xFFFF_FFFF
_LINUX_IP_SOCKET_FAMILIES = (2, 10)


class _IsolationUnavailable(RuntimeError):
    """Internal-only failure; its details must never be emitted by the wrapper."""


class _ScmpArgCmp(ctypes.Structure):
    _fields_ = [
        ("arg", ctypes.c_uint),
        ("op", ctypes.c_int),
        ("datum_a", ctypes.c_uint64),
        ("datum_b", ctypes.c_uint64),
    ]


def _load_seccomp() -> ctypes.CDLL:
    try:
        library = ctypes.CDLL(_LIBSECCOMP_SONAME, use_errno=True)
        library.seccomp_init.argtypes = [ctypes.c_uint32]
        library.seccomp_init.restype = ctypes.c_void_p
        library.seccomp_release.argtypes = [ctypes.c_void_p]
        library.seccomp_release.restype = None
        library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
        library.seccomp_syscall_resolve_name.restype = ctypes.c_int
        library.seccomp_rule_add_array.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.POINTER(_ScmpArgCmp),
        ]
        library.seccomp_rule_add_array.restype = ctypes.c_int
        library.seccomp_load.argtypes = [ctypes.c_void_p]
        library.seccomp_load.restype = ctypes.c_int
    except (AttributeError, OSError, TypeError) as exc:
        raise _IsolationUnavailable from exc
    return library


def _set_no_new_privileges() -> None:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        libc.prctl.restype = ctypes.c_int
        result = libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    except (AttributeError, OSError, TypeError) as exc:
        raise _IsolationUnavailable from exc
    if result != 0:
        raise _IsolationUnavailable


def _install_filter() -> None:
    """Allow normal local IPC/files while denying AF_INET/AF_INET6 sockets."""
    if sys.platform != "linux":
        raise _IsolationUnavailable
    seccomp = _load_seccomp()
    _set_no_new_privileges()
    context = seccomp.seccomp_init(_SCMP_ACT_ALLOW)
    if not context:
        raise _IsolationUnavailable
    try:
        socket_syscall = seccomp.seccomp_syscall_resolve_name(b"socket")
        if socket_syscall < 0:
            raise _IsolationUnavailable
        action = _SCMP_ACT_ERRNO | errno.EPERM
        # Linux consumes socket(2)'s family as a 32-bit int, while seccomp sees
        # the complete 64-bit register.  Masking prevents high-bit variants of
        # AF_INET/AF_INET6 from bypassing the filter before kernel truncation.
        for family in _LINUX_IP_SOCKET_FAMILIES:
            comparison = _ScmpArgCmp(
                0,
                _SCMP_CMP_MASKED_EQ,
                _SOCKET_FAMILY_MASK,
                family,
            )
            result = seccomp.seccomp_rule_add_array(
                context,
                action,
                socket_syscall,
                1,
                ctypes.pointer(comparison),
            )
            if result != 0:
                raise _IsolationUnavailable
        if seccomp.seccomp_load(context) != 0:
            raise _IsolationUnavailable
    finally:
        seccomp.seccomp_release(context)


def _validated_command(arguments: Sequence[str]) -> list[str]:
    if len(arguments) < 2 or arguments[0] != "--":
        raise _IsolationUnavailable
    command = list(arguments[1:])
    if any(not isinstance(value, str) or not value or "\0" in value for value in command):
        raise _IsolationUnavailable
    if not os.path.isabs(command[0]):
        raise _IsolationUnavailable
    return command


def _report_failure() -> None:
    try:
        os.write(2, _FAILURE_MESSAGE)
    except OSError:
        pass


def main(arguments: Sequence[str] | None = None) -> int:
    """Install enforcement and replace this wrapper with the exact argv."""
    try:
        command = _validated_command(sys.argv[1:] if arguments is None else arguments)
        _install_filter()
        os.execve(command[0], command, os.environ.copy())
    except Exception:
        _report_failure()
        return FAIL_CLOSED_EXIT
    _report_failure()
    return FAIL_CLOSED_EXIT


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["FAIL_CLOSED_EXIT", "main"]
