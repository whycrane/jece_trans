"""Real capability tests for administrator-configured model services."""
from __future__ import annotations

import re
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import fitz

import config_store
from core.llm_client import llm
from core.mineru_client import health_check as mineru_health
from core.mineru_client import parse_document as parse_mineru_document
from core.model_profiles import get_profile

_ROLE_BY_CAPABILITY = {
    ("openai", "connectivity"): "translation_model",
    ("openai", "translation"): "translation_model",
    ("mineru", "health"): "mineru_api",
    ("mineru", "parse"): "mineru_api",
}

_TRANSLATION_SAMPLE = "The design pressure of pump P-101 is 1.6 MPa."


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
        raise RuntimeError("翻译模型请求失败") from err
    return str(response or "").strip()


async def _connectivity_test(cfg: dict, client) -> str:
    if not await _translate_text("test", cfg, client):
        raise RuntimeError("翻译模型未返回有效内容")
    return "模型请求成功"


async def _translation_test(cfg: dict, client) -> str:
    translated = await _translate_text(_TRANSLATION_SAMPLE, cfg, client)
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
        ("MPa", "单位 MPa"),
    )
    for token, label in protected:
        if token not in translated:
            raise RuntimeError(f"译文未完整保留{label}")
    return "英译中通过，工程位号、数值和单位保留"


async def _run(service: str, capability: str, cfg: dict, client) -> str:
    role = profile_role(service, capability)
    profile = get_profile(role, cfg)
    if not profile.get("enabled"):
        raise RuntimeError("该模型或服务尚未启用")
    if service == "openai" and capability == "connectivity":
        return await _connectivity_test(cfg, client)
    if service == "openai" and capability == "translation":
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
            ir = await parse_mineru_document(
                _sample_pdf(root / "capability.pdf"), root / "result", "capability-test", cfg
            )
        kinds = {block.type for block in ir.blocks}
        if not ir.blocks or "paragraph" not in kinds or "table" not in kinds:
            raise RuntimeError("MinerU真实解析未同时返回段落和表格结构")
        return f"真实解析成功：{ir.page_count}页、{len(ir.blocks)}块"
    raise ValueError("未知模型服务测试能力")


async def run_capability(
    service: str,
    capability: str,
    cfg: dict,
    *,
    client=llm,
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
        return CapabilityResult(
            False,
            "failed",
            service,
            capability,
            max(0, int((time.perf_counter() - started) * 1000)),
            "",
            str(err)[:500],
            tested_at,
        )
