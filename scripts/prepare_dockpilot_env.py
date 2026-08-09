#!/usr/bin/env python3
"""Safely create a complete production-only DockPilot environment file."""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import secrets
import stat
import sys
import unicodedata
from io import StringIO
from pathlib import Path
from urllib.parse import quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import dotenv_values
from production import validate_production_environment


_SECRET_KEYS = frozenset({"LDAP_BIND_PASSWORD", "LLM_API_KEY", "MINERU_API_KEY"})
_TRUSTED_SYSTEM_ALIASES = (
    (Path("/var"), Path("/private/var")),
    (Path("/tmp"), Path("/private/tmp")),
)
_DNS_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")

def _required(parser: argparse.ArgumentParser, option: str, help_text: str) -> None:
    parser.add_argument(option, required=True, help=help_text)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成DockPilot生产环境配置")
    _required(parser, "--ldap-url", "LDAP 地址（ldap+StartTLS 或 ldaps）")
    _required(parser, "--ldap-bind-dn", "LDAP 服务账号 DN")
    _required(parser, "--secrets-file", "0600 的 LDAP 和模型密钥文件路径")
    _required(parser, "--ldap-search-base", "LDAP 用户搜索基")
    _required(parser, "--ldap-admin-users", "LDAP 管理员用户名（逗号分隔）")
    _required(parser, "--llm-base-url", "翻译模型 OpenAI 兼容接口地址")
    _required(parser, "--llm-model", "翻译模型部署名")
    _required(parser, "--mineru-api-url", "MinerU /tasks API 地址")
    parser.add_argument(
        "--mineru-backend", choices=("hybrid-engine", "hybrid-http-client"),
        required=True, help="MinerU 后端类型",
    )
    parser.add_argument("--mineru-server-url", default="", help="仅 hybrid-http-client 使用")
    parser.add_argument("--start-tls", action="store_true", help="为 ldap:// 启用 StartTLS")
    parser.add_argument("--output", default=".env.dockpilot")
    parser.add_argument("--force", action="store_true", help="允许替换已有的普通文件")
    return parser.parse_args()


def _read_secrets_file(path: Path) -> dict[str, str]:
    no_follow = getattr(os, "O_NOFOLLOW", None)
    if no_follow is None:
        raise OSError("当前平台不支持安全的密钥文件读取")
    try:
        descriptor = os.open(path, os.O_RDONLY | no_follow)
    except OSError as exc:
        raise ValueError("无法安全读取密钥文件") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ValueError("密钥文件必须是权限 0600 的普通文件")
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 8192):
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    try:
        text = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("密钥文件必须是 UTF-8 文本") from exc
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or key not in _SECRET_KEYS or key in result:
            raise ValueError("密钥文件只允许各一个 LDAP_BIND_PASSWORD、LLM_API_KEY、MINERU_API_KEY")
        result[key] = value
    if set(result) != _SECRET_KEYS:
        raise ValueError("密钥文件必须包含 LDAP_BIND_PASSWORD、LLM_API_KEY、MINERU_API_KEY")
    return result


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value)


def _has_unsafe_url_character(value: str) -> bool:
    return any(
        character == "\\"
        or character.isspace()
        or unicodedata.category(character) in {"Cc", "Cf", "Zl", "Zp", "Zs"}
        for character in value
    )


def _valid_service_hostname(hostname: str) -> bool:
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
        return True
    try:
        ipaddress.IPv4Address(hostname)
        return True
    except ValueError:
        pass
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if ascii_hostname.endswith("."):
        ascii_hostname = ascii_hostname[:-1]
    return bool(
        ascii_hostname
        and len(ascii_hostname) <= 253
        and all(_DNS_LABEL_RE.fullmatch(label) for label in ascii_hostname.split("."))
    )


def _validate_service_url(value: str, label: str, schemes: set[str]) -> None:
    if _has_unsafe_url_character(value) or "?" in value or "#" in value:
        raise ValueError(f"{label} 包含不允许的字符")
    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} 格式无效") from exc
    authority = parsed.netloc
    authority_invalid = False
    if authority.startswith("["):
        closing = authority.find("]")
        suffix = authority[closing + 1:] if closing >= 0 else "invalid"
        authority_invalid = closing < 0 or (suffix and not re.fullmatch(r":[1-9][0-9]*", suffix))
    else:
        authority_invalid = authority.count(":") > 1
        if ":" in authority:
            raw_host, raw_port = authority.rsplit(":", 1)
            authority_invalid = authority_invalid or not raw_host or not raw_port.isdigit()
    if (
        parsed.scheme not in schemes
        or not authority
        or not hostname
        or authority_invalid
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port == 0
        or not _valid_service_hostname(hostname)
    ):
        raise ValueError(f"{label} 必须是无认证信息、无查询参数的有效服务地址")


def _validate_ldap_url(value: str, start_tls: bool) -> None:
    _validate_service_url(value, "LDAP_URL", {"ldap", "ldaps"})
    parsed = urlparse(value)
    if parsed.scheme == "ldap" and not start_tls:
        raise ValueError("ldap:// 必须启用 --start-tls；不允许明文 LDAP")
    if parsed.scheme == "ldaps" and start_tls:
        raise ValueError("ldaps:// 不得同时启用 --start-tls")


def _validate_arguments(args: argparse.Namespace, secret_values: dict[str, str]) -> None:
    _validate_ldap_url(args.ldap_url, args.start_tls)
    _validate_service_url(args.llm_base_url, "LLM_BASE_URL", {"http", "https"})
    _validate_service_url(args.mineru_api_url, "MINERU_API_URL", {"http", "https"})
    if args.mineru_backend == "hybrid-engine" and args.mineru_server_url:
        raise ValueError("hybrid-engine 不得设置 --mineru-server-url")
    if args.mineru_backend == "hybrid-http-client":
        if not args.mineru_server_url:
            raise ValueError("hybrid-http-client 必须设置 --mineru-server-url")
        _validate_service_url(args.mineru_server_url, "MINERU_SERVER_URL", {"http", "https"})
    for label, value in (
        ("LDAP_BIND_DN", args.ldap_bind_dn),
        ("LDAP_SEARCH_BASE", args.ldap_search_base),
        ("LDAP_ADMIN_USERS", args.ldap_admin_users),
        ("LLM_MODEL", args.llm_model),
        *(secret_values.items()),
    ):
        if not value.strip() or _has_control_characters(value):
            raise ValueError(f"{label} 必须填写且不得包含控制字符")


def _environment_values(args: argparse.Namespace, secret_values: dict[str, str]) -> dict[str, str]:
    admin_password = secrets.token_urlsafe(24)
    session_secret = secrets.token_urlsafe(48)
    postgres_password = secrets.token_urlsafe(24)
    return {
        "PRODUCTION_MODE": "true", "ADMIN_PASSWORD": admin_password,
        "SESSION_SECRET": session_secret,
        "SESSION_HTTPS_ONLY": "true",
        "POSTGRES_DB": "protrans", "POSTGRES_USER": "protrans",
        "POSTGRES_PASSWORD": postgres_password,
        "DATABASE_URL": (
            "postgresql+psycopg://protrans:"
            f"{quote(postgres_password, safe='')}@postgres:5432/protrans"
        ),
        "REDIS_URL": "redis://redis:6379/0", "TASK_QUEUE": "documents",
        "USE_INLINE_TASKS": "false", "LOCAL_AUTH": "false",
        "LDAP_URL": args.ldap_url, "LDAP_BIND_DN": args.ldap_bind_dn,
        "LDAP_BIND_PASSWORD": secret_values["LDAP_BIND_PASSWORD"],
        "LDAP_SEARCH_BASE": args.ldap_search_base,
        "LDAP_USER_ATTRIBUTE": "cn", "LDAP_MAIL_ATTRIBUTE": "mail",
        "LDAP_ADMIN_USERS": args.ldap_admin_users,
        "LDAP_START_TLS": str(args.start_tls).lower(),
        "LDAP_VALIDATE_CERT": "true", "RECYCLE_DAYS": "30",
        "MAX_UPLOAD_MB": "500", "USE_MOCK": "false",
        "LLM_BASE_URL": args.llm_base_url, "LLM_API_KEY": secret_values["LLM_API_KEY"],
        "LLM_MODEL": args.llm_model, "MINERU_ENABLED": "true",
        "MINERU_API_URL": args.mineru_api_url,
        "MINERU_API_KEY": secret_values["MINERU_API_KEY"],
        "MINERU_BACKEND": args.mineru_backend,
        "MINERU_SERVER_URL": args.mineru_server_url,
    }


def _quote_env(value: str) -> str:
    if _has_control_characters(value):
        raise ValueError("环境变量值不得包含控制字符")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    return f'"{escaped}"'


def _serialize(values: dict[str, str]) -> bytes:
    return "".join(f"{key}={_quote_env(value)}\n" for key, value in values.items()).encode("utf-8")


def _decode_compose_dollars(value: str) -> str:
    decoded: list[str] = []
    index = 0
    while index < len(value):
        if value[index:index + 2] == "$$":
            decoded.append("$")
            index += 2
        else:
            decoded.append(value[index])
            index += 1
    return "".join(decoded)


def _parse_serialized_environment(content: bytes) -> dict[str, str]:
    try:
        text = content.decode("utf-8")
        actual: dict[str, str] = {}
        for line in text.splitlines():
            parsed = dotenv_values(stream=StringIO(line), interpolate=False)
            if len(parsed) != 1:
                raise ValueError("invalid dotenv assignment")
            key, value = next(iter(parsed.items()))
            if value is None or key in actual:
                raise ValueError("invalid dotenv assignment")
            actual[key] = _decode_compose_dollars(value)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("环境文件序列化校验失败") from exc
    return actual


def _validate_serialized_environment(content: bytes, expected: dict[str, str]) -> None:
    actual = _parse_serialized_environment(content)
    if actual != expected:
        raise ValueError("环境文件序列化校验失败")


def _canonicalize_trusted_system_alias(path: Path) -> Path:
    if sys.platform != "darwin":
        return path
    for alias, target in _TRUSTED_SYSTEM_ALIASES:
        if path == alias or alias in path.parents:
            if os.path.islink(alias) and os.path.realpath(alias) == str(target) and target.is_dir():
                return target / path.relative_to(alias)
    return path


def _open_secure_output_directory(path: Path, force: bool) -> tuple[int, str]:
    if ".." in path.parts:
        raise ValueError("输出路径不得包含 ..")
    absolute = _canonicalize_trusted_system_alias(path.absolute())
    if not absolute.name:
        raise ValueError("输出路径必须是文件")
    no_follow = getattr(os, "O_NOFOLLOW", None)
    if no_follow is None:
        raise OSError("当前平台不支持安全的无符号链接输出")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    parent_fd = os.open(absolute.anchor, directory_flags)
    try:
        for component in absolute.parts[1:-1]:
            child_fd = os.open(
                component, directory_flags | no_follow, dir_fd=parent_fd
            )
            os.close(parent_fd)
            parent_fd = child_fd
        try:
            destination_mode = os.stat(
                absolute.name, dir_fd=parent_fd, follow_symlinks=False
            ).st_mode
        except FileNotFoundError:
            destination_mode = None
        if destination_mode is not None:
            if stat.S_ISLNK(destination_mode):
                raise ValueError("输出文件不得是符号链接")
            if not stat.S_ISREG(destination_mode):
                raise ValueError("输出文件必须是普通文件")
            if not force:
                raise ValueError("输出文件已存在；如需替换请显式使用 --force")
        return parent_fd, absolute.name
    except BaseException:
        os.close(parent_fd)
        raise


def _write_atomically(path: Path, content: bytes, force: bool) -> None:
    parent_fd, name = _open_secure_output_directory(path, force)
    temporary_name = f".{name}.{secrets.token_hex(12)}.tmp"
    temporary_fd: int | None = None
    try:
        temporary_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        temporary_fd = os.open(temporary_name, temporary_flags, 0o600, dir_fd=parent_fd)
        os.fchmod(temporary_fd, 0o600)
        offset = 0
        while offset < len(content):
            written = os.write(temporary_fd, content[offset:])
            if written <= 0:
                raise OSError("无法完整写入临时环境文件")
            offset += written
        os.fsync(temporary_fd)
        os.close(temporary_fd)
        temporary_fd = None
        if force:
            os.replace(temporary_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        else:
            os.link(temporary_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.unlink(temporary_name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        if temporary_fd is not None:
            os.close(temporary_fd)
        try:
            os.unlink(temporary_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(parent_fd)


def _publish_environment(path: Path, values: dict[str, str], force: bool) -> None:
    content = _serialize(values)
    _validate_serialized_environment(content, values)
    _write_atomically(path, content, force)


def main() -> None:
    args = _parse_args()
    try:
        secret_values = _read_secrets_file(Path(args.secrets_file))
        _validate_arguments(args, secret_values)
        values = _environment_values(args, secret_values)
        validate_production_environment(values)
        _publish_environment(Path(args.output), values, args.force)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print("已生成 DockPilot 环境文件（权限 0600）")


if __name__ == "__main__":
    main()
