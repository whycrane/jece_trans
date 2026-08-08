from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import SplitResult, urljoin, urlsplit

import httpx

from pdf_trans.errors import MinerUClientError, MinerUConfigError

DEFAULT_SVR_URL = "http://127.0.0.1:7100"
DEFAULT_MINERU_BACKEND = "hybrid-engine"
REMOTE_MINERU_BACKEND = "hybrid-http-client"
SUPPORTED_MINERU_BACKENDS = (
    DEFAULT_MINERU_BACKEND,
    REMOTE_MINERU_BACKEND,
)
POLL_INTERVAL_SECONDS = 2.0
TASK_TIMEOUT_SECONDS = 30 * 60
MAX_SAFE_SERVER_FIELD_CHARS = 160

BASE_PARSE_FORM = MappingProxyType(
    {
        "parse_method": "auto",
        "effort": "medium",
        "formula_enable": "true",
        "table_enable": "true",
        "image_analysis": "false",
        "return_md": "false",
        "return_middle_json": "false",
        "return_model_output": "false",
        "return_content_list": "true",
        "return_images": "true",
        "response_format_zip": "true",
    }
)


@dataclass(frozen=True)
class MinerUBackendConfig:
    backend: str
    server_url: str | None


def resolve_mineru_backend_config(
    backend: str = DEFAULT_MINERU_BACKEND,
    server_url: str | None = None,
) -> MinerUBackendConfig:
    if backend not in SUPPORTED_MINERU_BACKENDS:
        allowed = ", ".join(SUPPORTED_MINERU_BACKENDS)
        raise MinerUConfigError(
            "PDF_TRANS_MINERU_BACKEND "
            f"必须是以下值之一：{allowed}；当前值：{backend!r}"
        )

    normalized_url = (server_url or "").strip().rstrip("/")
    if backend == REMOTE_MINERU_BACKEND:
        if not normalized_url:
            raise MinerUConfigError(
                "PDF_TRANS_MINERU_SERVER_URL 在 "
                "hybrid-http-client 模式下不能为空"
            )
        return MinerUBackendConfig(backend, normalized_url)
    return MinerUBackendConfig(backend, None)


@dataclass(frozen=True)
class TaskSubmission:
    task_id: str
    status_url: str
    result_url: str


class MinerUClient:
    def __init__(
        self,
        *,
        svr_url: str = DEFAULT_SVR_URL,
        backend: str = DEFAULT_MINERU_BACKEND,
        server_url: str | None = None,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        headers: dict[str, str] | None = None,
        task_timeout_seconds: float = TASK_TIMEOUT_SECONDS,
        cancelled: Callable[[], bool] = lambda: False,
        status_callback: Callable[[str], None] | None = None,
    ) -> None:
        self._svr_url = svr_url.rstrip("/")
        self._base_origin = self._origin(urlsplit(self._svr_url))
        if not math.isfinite(task_timeout_seconds) or task_timeout_seconds <= 0:
            raise MinerUConfigError("MinerU 任务超时时间必须是大于 0 的有限数字")
        self._backend_config = resolve_mineru_backend_config(
            backend,
            server_url,
        )
        self._owns_client = http_client is None
        if http_client is None:
            self._http = httpx.Client(
                timeout=httpx.Timeout(
                    connect=10.0,
                    read=60.0,
                    write=60.0,
                    pool=10.0,
                ),
                trust_env=False,
                follow_redirects=False,
            )
        else:
            self._http = http_client
        self._sleep = sleep
        self._clock = clock
        self._headers = dict(headers or {})
        self._task_timeout_seconds = task_timeout_seconds
        self._cancelled = cancelled
        self._status_callback = status_callback

    def __enter__(self) -> "MinerUClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def parse_pdf(self, pdf_path: Path) -> bytes:
        submission = self.submit(pdf_path)
        self.wait_for_completion(submission)
        return self.download_result(submission)

    def _parse_form(self) -> dict[str, str]:
        form = dict(BASE_PARSE_FORM)
        form["backend"] = self._backend_config.backend
        if self._backend_config.server_url is not None:
            form["server_url"] = self._backend_config.server_url
        return form

    @staticmethod
    def _origin(parts: SplitResult) -> tuple[str, str, int]:
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise MinerUConfigError("MinerU 服务地址必须是有效的 HTTP(S) URL")
        if parts.username is not None or parts.password is not None:
            raise MinerUConfigError("MinerU 服务地址不能包含用户凭据")
        try:
            port = parts.port
        except ValueError as exc:
            raise MinerUConfigError("MinerU 服务地址端口无效") from exc
        effective_port = port or (443 if parts.scheme == "https" else 80)
        return parts.scheme, parts.hostname.lower(), effective_port

    def _trusted_url(self, value: str) -> str:
        if any(character.isspace() for character in value) or "\\" in value:
            raise MinerUClientError("MinerU 返回了不可信任务 URL")
        resolved = urljoin(f"{self._svr_url}/", value)
        parts = urlsplit(resolved)
        if parts.fragment:
            raise MinerUClientError("MinerU 返回了不可信任务 URL")
        try:
            origin = self._origin(parts)
        except MinerUConfigError as exc:
            raise MinerUClientError("MinerU 返回了不可信任务 URL") from exc
        if origin != self._base_origin:
            raise MinerUClientError("MinerU 返回了不可信任务 URL")
        return resolved

    def _check_cancelled(self) -> None:
        if self._cancelled():
            raise asyncio.CancelledError

    @staticmethod
    def _require_status(
        response: httpx.Response,
        expected: int,
        label: str,
    ) -> None:
        if 300 <= response.status_code < 400:
            raise MinerUClientError(
                f"{label}失败：服务端返回了未允许的重定向 "
                f"HTTP {response.status_code}"
            )
        if response.status_code != expected:
            raise MinerUClientError(
                f"{label}失败：HTTP {response.status_code}"
            )

    @staticmethod
    def _safe_server_field(value: Any) -> str | None:
        if value is None:
            return None
        raw = value if isinstance(value, str) else str(value)
        without_controls = "".join(
            character for character in raw if character.isprintable()
        )
        normalized = " ".join(without_controls.split())
        if not normalized:
            return None
        lowered = normalized.casefold()
        if any(
            marker in lowered
            for marker in (
                "authorization",
                "api_key",
                "api-key",
                "bearer ",
                "password",
                "secret",
                "token",
            )
        ):
            return "[已隐藏]"
        if len(normalized) <= MAX_SAFE_SERVER_FIELD_CHARS:
            return normalized
        return normalized[: MAX_SAFE_SERVER_FIELD_CHARS - 3] + "..."

    def submit(self, pdf_path: Path) -> TaskSubmission:
        self._check_cancelled()
        try:
            with pdf_path.open("rb") as pdf_file:
                response = self._http.post(
                    f"{self._svr_url}/tasks",
                    data=self._parse_form(),
                    files={
                        "files": (
                            pdf_path.name,
                            pdf_file,
                            "application/pdf",
                        )
                    },
                    headers=self._headers,
                    follow_redirects=False,
                )
        except (OSError, httpx.HTTPError) as exc:
            raise MinerUClientError(
                f"提交 MinerU 任务失败：{exc.__class__.__name__}"
            ) from exc

        self._require_status(response, 202, "提交 MinerU 任务")
        payload = self._json_object(response, "任务提交")
        values = [payload.get(key) for key in ("task_id", "status_url", "result_url")]
        if not all(isinstance(value, str) and value for value in values):
            raise MinerUClientError("MinerU 返回了无效任务响应")
        return TaskSubmission(
            task_id=values[0],
            status_url=self._trusted_url(values[1]),
            result_url=self._trusted_url(values[2]),
        )

    def wait_for_completion(self, submission: TaskSubmission) -> None:
        deadline = self._clock() + self._task_timeout_seconds
        while self._clock() < deadline:
            self._check_cancelled()
            try:
                response = self._http.get(
                    self._trusted_url(submission.status_url),
                    headers=self._headers,
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                raise MinerUClientError(
                    f"查询 MinerU 任务失败：{exc.__class__.__name__}"
                ) from exc
            self._require_status(response, 200, "查询 MinerU 任务")

            payload = self._json_object(response, "任务状态")
            status = payload.get("status")
            if status in {"pending", "processing"}:
                if self._status_callback is not None:
                    self._status_callback(status)
                self._check_cancelled()
                self._sleep(POLL_INTERVAL_SECONDS)
                self._check_cancelled()
                continue
            if status == "completed":
                if self._status_callback is not None:
                    self._status_callback(status)
                return
            if status == "failed":
                detail = self._safe_server_field(payload.get("error"))
                suffix = f"：{detail}" if detail else ""
                raise MinerUClientError(f"MinerU 任务失败{suffix}")
            safe_status = self._safe_server_field(status) or "unknown"
            raise MinerUClientError(
                f"MinerU 返回未知任务状态：{safe_status}"
            )

        safe_task_id = self._safe_server_field(submission.task_id) or "unknown"
        raise MinerUClientError(
            f"等待任务超时：{safe_task_id}，超过 "
            f"{self._task_timeout_seconds} 秒"
        )

    def download_result(self, submission: TaskSubmission) -> bytes:
        self._check_cancelled()
        try:
            response = self._http.get(
                self._trusted_url(submission.result_url),
                headers=self._headers,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise MinerUClientError(
                f"下载 MinerU 结果失败：{exc.__class__.__name__}"
            ) from exc
        self._require_status(response, 200, "下载 MinerU 结果")
        content_type = response.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/zip":
            safe_content_type = (
                self._safe_server_field(content_type) or "unknown"
            )
            raise MinerUClientError(
                "MinerU 结果不是 ZIP："
                f"content-type={safe_content_type}"
            )
        return response.content

    @staticmethod
    def _json_object(response: httpx.Response, label: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise MinerUClientError(f"MinerU {label}响应不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise MinerUClientError(f"MinerU {label}响应必须是 JSON 对象")
        return payload
