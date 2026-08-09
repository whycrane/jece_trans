"""JCEC-owned runtime configuration for the vendored ``pdf_trans`` workflow.

This adapter deliberately consumes only the saved runtime configuration.  It
does not use environment-backed convenience constructors, so a queued task
cannot silently switch endpoints or credentials after it has been configured.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pdf_trans.client import MinerUClient
from pdf_trans.translation_client import (
    DEFAULT_TRANSLATION_MAX_RETRIES,
    OpenAICompatibleTranslator,
    TRANSLATION_SYSTEM_PROMPT,
)
from pdf_trans import workflow
from pdf_trans.workflow import WorkflowResult
from core.service_urls import normalize_service_url

PDF_TRANS_UPSTREAM_COMMIT = "0257013a096d2a1157160f6bb038d9207784a874"
PDF_TRANS_PIPELINE_VERSION = (
    f"pdf-trans:{PDF_TRANS_UPSTREAM_COMMIT[:12]}:pdf-adapter-v1"
)
# The prompt text is part of the translation contract.  Deriving this marker
# from the vendored prompt makes a new PDF version distinguishable whenever the
# upstream prompt changes, without storing prompt content in persistent data.
PDF_TRANS_PROMPT_VERSION = (
    "pdf-trans-prompt:"
    f"{hashlib.sha256(TRANSLATION_SYSTEM_PROMPT.encode('utf-8')).hexdigest()[:12]}"
)


@dataclass(frozen=True)
class PdfTransRuntimeConfig:
    mineru_base_url: str
    mineru_api_key: str
    mineru_backend: str
    mineru_server_url: str | None
    mineru_timeout: float
    mineru_concurrency: int
    translation_base_url: str
    translation_api_key: str
    translation_model: str
    translation_timeout: float
    translation_concurrency: int
    translation_enable_thinking: bool | None


@dataclass(frozen=True)
class TranslationRuntimeConfig:
    """The translation half of the PDF runtime, usable for its own readiness test."""

    translation_base_url: str
    translation_api_key: str
    translation_model: str
    translation_timeout: float
    translation_concurrency: int
    translation_enable_thinking: bool | None


def _profile(cfg: dict, role: str) -> dict:
    profiles = cfg.get("model_profiles")
    if not isinstance(profiles, dict) or not isinstance(profiles.get(role), dict):
        raise ValueError(f"缺少 {role} 配置")
    return profiles[role]


def _required_text(profile: dict, field: str) -> str:
    value = profile.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 不能为空")
    return value.strip().rstrip("/")


def _required_url(profile: dict, field: str, label: str) -> str:
    value = profile.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 不能为空")
    return normalize_service_url(value, label)


def _positive_timeout(profile: dict, field: str) -> float:
    value = profile.get(field)
    if isinstance(value, bool):
        raise ValueError(f"{field} 必须是大于 0 的有限数字")
    try:
        timeout = float(value)
    except (TypeError, ValueError) as err:
        raise ValueError(f"{field} 必须是大于 0 的有限数字") from err
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"{field} 必须是大于 0 的有限数字")
    return timeout


def _positive_concurrency(profile: dict, field: str) -> int:
    value = profile.get(field)
    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} 必须是大于 0 的整数")
    return value


def translation_runtime_from_config(cfg: dict) -> TranslationRuntimeConfig:
    """Validate only the active translation role without requiring MinerU readiness."""
    translation = _profile(cfg, "translation_model")
    if translation.get("enabled") is not True:
        raise ValueError("翻译模型必须启用")
    thinking = translation.get("enable_thinking")
    if thinking is not None and type(thinking) is not bool:
        raise ValueError("enable_thinking 只能是 bool 或 None")
    return TranslationRuntimeConfig(
        translation_base_url=_required_url(
            translation, "base_url", "translation_model.base_url"
        ),
        translation_api_key=str(translation.get("api_key") or "").strip(),
        translation_model=_required_text(translation, "model"),
        translation_timeout=_positive_timeout(translation, "timeout"),
        translation_concurrency=_positive_concurrency(translation, "concurrency"),
        translation_enable_thinking=thinking,
    )


def runtime_from_config(cfg: dict) -> PdfTransRuntimeConfig:
    """Validate and freeze the two active runtime profiles without mutation."""
    mineru = _profile(cfg, "mineru_api")
    if mineru.get("enabled") is not True:
        raise ValueError("MinerU 和翻译模型必须启用")
    translation_runtime = translation_runtime_from_config(cfg)

    mineru_backend = mineru.get("backend")
    if mineru_backend not in {"hybrid-engine", "hybrid-http-client"}:
        raise ValueError("backend 仅支持 hybrid-engine 或 hybrid-http-client")
    server_url = mineru.get("server_url")
    if mineru_backend == "hybrid-http-client":
        if not isinstance(server_url, str) or not server_url.strip():
            raise ValueError("hybrid-http-client 模式下 server_url 不能为空")
        normalized_server_url: str | None = normalize_service_url(
            server_url, "mineru_api.server_url"
        )
    else:
        normalized_server_url = None

    return PdfTransRuntimeConfig(
        mineru_base_url=_required_url(mineru, "base_url", "mineru_api.base_url"),
        mineru_api_key=str(mineru.get("api_key") or "").strip(),
        mineru_backend=mineru_backend,
        mineru_server_url=normalized_server_url,
        mineru_timeout=_positive_timeout(mineru, "timeout"),
        mineru_concurrency=_positive_concurrency(mineru, "concurrency"),
        translation_base_url=translation_runtime.translation_base_url,
        translation_api_key=translation_runtime.translation_api_key,
        translation_model=translation_runtime.translation_model,
        translation_timeout=translation_runtime.translation_timeout,
        translation_concurrency=translation_runtime.translation_concurrency,
        translation_enable_thinking=translation_runtime.translation_enable_thinking,
    )


def build_mineru_client(
    runtime: PdfTransRuntimeConfig,
    *,
    cancelled: Callable[[], bool],
    status_callback: Callable[[str], None] | None,
) -> MinerUClient:
    """Build the vendored MinerU ``/tasks`` client from frozen runtime values."""
    headers = (
        {"Authorization": f"Bearer {runtime.mineru_api_key}"}
        if runtime.mineru_api_key
        else {}
    )
    return MinerUClient(
        svr_url=runtime.mineru_base_url,
        backend=runtime.mineru_backend,
        server_url=runtime.mineru_server_url,
        task_timeout_seconds=runtime.mineru_timeout,
        headers=headers,
        cancelled=cancelled,
        status_callback=status_callback,
    )


def build_translator(
    runtime: PdfTransRuntimeConfig | TranslationRuntimeConfig,
) -> OpenAICompatibleTranslator:
    """Build the vendored OpenAI-compatible text translator."""
    return OpenAICompatibleTranslator(
        base_url=runtime.translation_base_url,
        api_key=runtime.translation_api_key,
        model=runtime.translation_model,
        timeout_seconds=runtime.translation_timeout,
        concurrency=runtime.translation_concurrency,
        enable_thinking=runtime.translation_enable_thinking,
    )


def run_pdf_translation(
    source: Path,
    work_dir: Path,
    cfg: dict,
    *,
    progress: Callable[[str, int, int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> WorkflowResult:
    """Run the vendored workflow with clients owned by this invocation."""
    runtime = runtime_from_config(cfg)
    cancelled_callback = cancelled or (lambda: False)
    status_callback = (
        lambda status: progress(f"MinerU 任务：{status}", 0, 1)
        if progress is not None
        else None
    )
    with build_mineru_client(
        runtime,
        cancelled=cancelled_callback,
        status_callback=status_callback,
    ) as mineru_client, build_translator(runtime) as translator:
        return workflow.process_pdf(
            source,
            data_dir=work_dir,
            client=mineru_client,
            translator=translator,
            translation_max_retries=DEFAULT_TRANSLATION_MAX_RETRIES,
            translation_concurrency=runtime.translation_concurrency,
            progress=progress,
            cancelled=cancelled_callback,
        )
