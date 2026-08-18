"""Real capability tests for administrator-configured model services."""
from __future__ import annotations

import logging
import asyncio
import json
import re
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import fitz

import config_store
from core.mineru_client import health_check as mineru_health
from core.model_profiles import get_profile
from core.pdf_trans_runtime import (
    build_mineru_client,
    build_translator,
    runtime_from_config,
    translation_runtime_from_config,
)
from pdf_trans.archive import extract_zip, find_content_list

_ROLE_BY_CAPABILITY = {
    ("openai", "connectivity"): "translation_model",
    ("openai", "translation"): "translation_model",
    ("mineru", "health"): "mineru_api",
    ("mineru", "parse"): "mineru_api",
}

_TRANSLATION_SAMPLE = "The design pressure of pump P-101 is 1.6 MPa."
logger = logging.getLogger(__name__)

_SENSITIVE_ERROR_PATTERN = re.compile(
    r"(?i)(api[_ -]?key|authorization|bearer\s+\S+|sk-[a-z0-9_-]+|token\s*[:=])"
)
_HTTP_STATUS_PATTERN = re.compile(r"\b([45]\d\d)\b")


class ModelRequestFailure(RuntimeError):
    """A model-call error with an administrator-safe summary."""


@dataclass(frozen=True)
class CapabilityResult:
    ok: bool
    status: str
    service: str
    capability: str
    latency_ms: int
    summary: str = ""
    error: str = ""
    tested_at: str = ""

    def to_public(self) -> dict:
        return asdict(self)


def profile_role(service: str, capability: str) -> str:
    try:
        return _ROLE_BY_CAPABILITY[(service, capability)]
    except KeyError as err:
        raise ValueError("未知模型服务测试能力") from err


def _safe_gateway_url(base_url: object) -> str:
    """Return a gateway URL suitable for diagnostic logs, without credentials."""
    parsed = urlsplit(str(base_url or ""))
    if not parsed.scheme or not parsed.hostname:
        return ""
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    except ValueError:
        return ""
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _safe_model_request_error(err: Exception) -> str:
    """Summarize a model exception without passing through gateway response text."""
    name = type(err).__name__
    status_code = getattr(err, "status_code", None)
    if not isinstance(status_code, int) or not 400 <= status_code <= 599:
        match = _HTTP_STATUS_PATTERN.search(str(err))
        status_code = int(match.group(1)) if match else None
    if status_code is not None:
        return f"翻译模型请求失败（{name}）：HTTP {status_code}"
    if _SENSITIVE_ERROR_PATTERN.search(str(err)):
        return f"翻译模型请求失败（{name}）"
    return f"翻译模型请求失败（{name}）"


def _safe_capability_error(err: Exception) -> str:
    """Keep stored/public capability errors bounded and free of secret-like text."""
    text = str(err).replace("\n", " ").strip()
    if isinstance(err, ModelRequestFailure):
        return text[:500]
    if _SENSITIVE_ERROR_PATTERN.search(text):
        return f"服务能力测试失败（{type(err).__name__}）"
    return text[:500] or f"服务能力测试失败（{type(err).__name__}）"


def _sample_pdf(path: Path) -> Path:
    doc = fitz.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 70), "Process Design Basis", fontsize=16)
        page.insert_text((50, 100), "The control valve design pressure is 2.5 MPa.", fontsize=11)
        for x in (50, 210, 370, 540):
            page.draw_line((x, 150), (x, 230))
        for y in (150, 190, 230):
            page.draw_line((50, y), (540, y))
        page.insert_text((60, 178), "Tag")
        page.insert_text((220, 178), "Service")
        page.insert_text((380, 178), "Pressure")
        doc.save(path)
    finally:
        doc.close()
    return path


async def _translate_text(source: str, cfg: dict, client) -> str:
    try:
        response = await client.translate_text(source, cfg=cfg)
    except Exception as err:
        raise ModelRequestFailure(_safe_model_request_error(err)) from None
    return str(response or "").strip()


async def _connectivity_test(cfg: dict, client) -> str:
    if not await _translate_text("test", cfg, client):
        raise RuntimeError("翻译模型未返回有效内容")
    return "模型请求成功"


async def _translation_test(cfg: dict, client) -> str:
    translated = await _translate_text(_TRANSLATION_SAMPLE, cfg, client)
    return _validate_translation(translated)


def _validate_translation(translated: str) -> str:
    if not translated:
        raise RuntimeError("翻译模型未返回有效内容")
    if translated == _TRANSLATION_SAMPLE:
        raise RuntimeError("翻译模型未生成译文")
    if not re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", translated):
        raise RuntimeError("译文未包含中文内容")
    if re.search(r"抱歉|无法翻译|不能翻译|人工处理|无法提供", translated):
        raise RuntimeError("翻译模型未生成有效译文")
    has_pump = bool(re.search(r"泵(?:浦)?", translated))
    has_design_pressure = bool(re.search(r"设计\s*压力", translated))
    if not (has_pump and has_design_pressure):
        raise RuntimeError("译文未体现原文中的泵和设计压力含义")
    protected = (
        ("P-101", "工程位号 P-101"),
        ("1.6", "数值 1.6"),
    )
    for token, label in protected:
        if token not in translated:
            raise RuntimeError(f"译文未完整保留{label}")
    # The unit may be translated to its standard Chinese name.  Production
    # document translation still protects engineering tokens with placeholders;
    # this capability check should verify translation ability, not reject a
    # valid “MPa” -> “兆帕” rendering.
    if "MPa" not in translated and not re.search(r"兆\s*帕", translated):
        raise RuntimeError("译文未体现压力单位 MPa/兆帕")
    return "英译中通过，工程位号、数值和压力单位识别正常"


def _runtime_translation_test(cfg: dict, capability: str) -> str:
    """Run the same vendored translator configured for production PDF work."""
    source = "test" if capability == "connectivity" else _TRANSLATION_SAMPLE
    try:
        with build_translator(translation_runtime_from_config(cfg)) as translator:
            translated = str(translator.translate(source) or "").strip()
    except Exception as err:
        raise ModelRequestFailure(_safe_model_request_error(err)) from None
    if capability == "connectivity":
        if not translated:
            raise RuntimeError("翻译模型未返回有效内容")
        return "模型请求成功"
    return _validate_translation(translated)


def _tasks_parse_test(source: Path, output_dir: Path, cfg: dict) -> int:
    """Exercise the active vendored submit→poll→ZIP protocol once.

    The legacy ``/file_parse`` adapter remains available only for historical
    paths; an administrator's authoritative PDF capability test must use the
    same ``/tasks`` client and saved backend settings as new PDF work.
    """
    runtime = runtime_from_config(cfg)
    with build_mineru_client(
        runtime,
        cancelled=lambda: False,
        status_callback=None,
    ) as mineru_client:
        archive = mineru_client.parse_pdf(source)
    extracted = extract_zip(archive, output_dir)
    content_list = find_content_list(extracted)
    try:
        payload = json.loads(content_list.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise RuntimeError("MinerU content list 不是有效 JSON") from err
    if not isinstance(payload, list):
        raise RuntimeError("MinerU content list 必须是 JSON 数组")
    return len(payload)


async def _run(service: str, capability: str, cfg: dict, client) -> str:
    role = profile_role(service, capability)
    profile = get_profile(role, cfg)
    if not profile.get("enabled"):
        raise RuntimeError("该模型或服务尚未启用")
    if service == "openai" and cfg.get("use_mock"):
        raise RuntimeError("模拟模式不能用于判定 PDF 翻译生产就绪")
    if service == "openai" and capability == "connectivity":
        if client is None:
            return await asyncio.to_thread(_runtime_translation_test, cfg, capability)
        return await _connectivity_test(cfg, client)
    if service == "openai" and capability == "translation":
        if client is None:
            return await asyncio.to_thread(_runtime_translation_test, cfg, capability)
        return await _translation_test(cfg, client)
    if service == "mineru" and capability == "health":
        result = await mineru_health(profile)
        if not result.get("health_endpoint", True):
            return "服务未提供 /health；真实 PDF 解析将作为可用性验证"
        return (
            f"协议{result.get('protocol_version')}，最大并发"
            f"{result.get('max_concurrent_requests')}"
        )
    if service == "mineru" and capability == "parse":
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item_count = await asyncio.to_thread(
                _tasks_parse_test,
                _sample_pdf(root / "capability.pdf"),
                root / "result",
                cfg,
            )
        return f"真实解析成功：1 个 content list、{item_count} 项"
    raise ValueError("未知模型服务测试能力")


async def run_capability(
    service: str,
    capability: str,
    cfg: dict,
    *,
    client=None,
) -> CapabilityResult:
    profile_role(service, capability)
    normalized = config_store.normalize_runtime(cfg)
    started = time.perf_counter()
    tested_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        summary = await _run(service, capability, normalized, client)
        return CapabilityResult(
            True,
            "connected",
            service,
            capability,
            max(0, int((time.perf_counter() - started) * 1000)),
            summary,
            "",
            tested_at,
        )
    except Exception as err:  # capability errors are returned to the administrator card
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        role = profile_role(service, capability)
        profile = get_profile(role, normalized)
        error = _safe_capability_error(err)
        safe_exception = RuntimeError(error)
        # Uvicorn/TestClient logging reconfiguration may disable module loggers;
        # administrator diagnostics must remain available without exposing secrets.
        logger.disabled = False
        logger.error(
            "管理员服务能力测试失败 service=%s capability=%s model=%s base_url=%s latency_ms=%s",
            service,
            capability,
            profile.get("model") or "",
            _safe_gateway_url(profile.get("base_url")),
            latency_ms,
            exc_info=(type(safe_exception), safe_exception, err.__traceback__),
        )
        return CapabilityResult(
            False,
            "failed",
            service,
            capability,
            latency_ms,
            "",
            error,
            tested_at,
        )
