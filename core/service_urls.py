"""Validation shared by saved service profiles and runtime adapters."""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


def normalize_service_url(value: object, label: str = "服务地址") -> str:
    """Return a safe normalized HTTP(S) service URL without echoing input."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label}必须是非空 HTTP(S) 地址")
    if any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError(f"{label}不能包含空白或控制字符")
    if "\\" in value:
        raise ValueError(f"{label}格式无效")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
    except ValueError as err:
        raise ValueError(f"{label}格式无效") from err
    if parsed.scheme.lower() not in {"http", "https"} or not hostname:
        raise ValueError(f"{label}必须是有效 HTTP(S) 地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label}不能包含用户凭据")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label}不能包含查询参数或片段")
    try:
        port = parsed.port
    except ValueError as err:
        raise ValueError(f"{label}端口无效") from err
    if port == 0:
        raise ValueError(f"{label}端口不能为 0")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))


def normalize_optional_service_url(value: object, label: str = "服务地址") -> str:
    """Normalize an optional saved value while retaining an intentionally blank field."""
    if not isinstance(value, str):
        raise ValueError(f"{label}必须是字符串")
    if not value:
        return ""
    return normalize_service_url(value, label)
