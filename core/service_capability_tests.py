"""Real capability tests for administrator-configured model services."""
from __future__ import annotations

import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import fitz

import config_store
from core.document_quality import is_real_chinese
from core.engineering_context import DomainProfile, TaskTermPlan
from core.llm_client import llm
from core.mineru_client import health_check as mineru_health
from core.mineru_client import parse_document as parse_mineru_document
from core.model_profiles import get_profile
from core.paddleocr_vl_client import parse_image as parse_paddle_image
from core.text_protection import placeholder_sequence
from core.unlimited_ocr_client import parse_pages as parse_unlimited_pages


_ROLE_BY_CAPABILITY = {
    ("openai", "translation"): "translation_model",
    ("openai", "vision"): "general_vision_model",
    ("mineru", "health"): "mineru_api",
    ("mineru", "parse"): "mineru_api",
    ("paddleocr-vl", "layout"): "paddle_ocr_vl",
    ("unlimited-ocr", "single"): "unlimited_ocr",
    ("unlimited-ocr", "multi"): "unlimited_ocr",
}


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


def _sample_image() -> bytes:
    doc = fitz.open()
    try:
        page = doc.new_page(width=420, height=220)
        page.insert_text((30, 45), "OCR TEST - Pump station inlet", fontsize=18)
        for x in (30, 150, 270, 390):
            page.draw_line((x, 90), (x, 180))
        for y in (90, 135, 180):
            page.draw_line((30, y), (390, y))
        page.insert_text((42, 122), "Tag")
        page.insert_text((162, 122), "Service")
        page.insert_text((282, 122), "Pressure")
        page.insert_text((42, 165), "FV-101")
        page.insert_text((162, 165), "Flow valve")
        page.insert_text((282, 165), "2.5 MPa")
        return page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes("png")
    finally:
        doc.close()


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


async def _translation_test(cfg: dict, client) -> str:
    domain_raw = await client.structured_json(
        (
            "你是化工工程专业识别器。只输出一个严格 JSON 对象，"
            "不得输出 Markdown、代码围栏或解释文字。"
        ),
        """识别样例 control valve datasheet 的工程领域。
必须返回以下全部 7 个英文字段，字段名不得翻译、改名或省略：
{
  "industry": "chemical_engineering",
  "disciplines": ["instrumentation"],
  "document_type": "datasheet",
  "subdomains": ["control_valves"],
  "confidence": 0.95,
  "evidence": ["control valve datasheet"],
  "prompt_profile": "化工工程：仪表与自控"
}
industry、document_type、prompt_profile 必须是非空字符串；
disciplines 必须是非空字符串数组；subdomains、evidence 必须是字符串数组；
confidence 必须是 0 到 1 之间的数字。只输出 JSON 对象。""",
        cfg=cfg,
        role="translation_model",
    )
    try:
        DomainProfile.from_dict(domain_raw)
    except ValueError as err:
        raise RuntimeError(f"领域识别JSON不完整：{err}") from err
    terms_raw = await client.structured_json(
        "你是化工工程术语规划器，只输出严格 JSON。",
        "为 control valve 制定含 source、target、category、confidence、protected、ambiguous 的 terms 数组。",
        cfg=cfg,
        role="translation_model",
    )
    required = {"source", "target", "category", "confidence", "protected", "ambiguous"}
    raw_terms = terms_raw.get("terms") if isinstance(terms_raw, dict) else None
    if not isinstance(raw_terms, list):
        raise RuntimeError("术语计划缺少terms数组")
    for index, raw_term in enumerate(raw_terms):
        if not isinstance(raw_term, dict):
            raise RuntimeError(f"术语计划第{index + 1}项不是JSON对象")
        missing = sorted(required - raw_term.keys())
        if missing:
            raise RuntimeError(f"术语计划第{index + 1}项缺少必需字段：{','.join(missing)}")
    if not TaskTermPlan.from_dict(terms_raw).terms:
        raise RuntimeError("术语计划未返回术语")
    samples = {
        "cap-001": "control valve ⟦KEEP_0000⟧",
        "cap-009": "design pressure ⟦KEEP_0000⟧",
    }
    pairs = await client.translate_engineering_batch(samples, cfg=cfg)
    found = [key for key, value in pairs if isinstance(value, str) and value.strip()]
    if len(found) != 2 or set(found) != {"cap-001", "cap-009"}:
        raise RuntimeError("结构化翻译ID被修改、遗漏、增加、重复或译文为空")
    translated = dict(pairs)
    for key, source in samples.items():
        value = translated[key]
        if placeholder_sequence(value) != placeholder_sequence(source):
            raise RuntimeError(f"结构化翻译{key}的工程占位符被修改或遗漏")
        if not is_real_chinese(source, value):
            raise RuntimeError(f"结构化翻译{key}未返回真实中文译文")
    return "专业识别JSON、术语计划JSON和稳定ID翻译均通过，工程占位符保留通过"


async def _vision_test(cfg: dict, client) -> str:
    image = _sample_image()
    text = (await client.vision_extract(image, cfg)).strip()
    if "Pump" not in text:
        raise RuntimeError("通用视觉模型未识别出测试图片中的Pump")
    rows = await client.vision_table(image, cfg)
    if not rows or not any(any(str(cell).strip() for cell in row) for row in rows):
        raise RuntimeError("通用视觉模型未返回有效表格网格")
    return f"读图与表格网格均通过，共{len(rows)}行"


async def _run(service: str, capability: str, cfg: dict, client) -> str:
    role = profile_role(service, capability)
    profile = get_profile(role, cfg)
    if not profile.get("enabled"):
        raise RuntimeError("该模型或服务尚未启用")
    if service == "openai" and capability == "translation":
        return await _translation_test(cfg, client)
    if service == "openai" and capability == "vision":
        return await _vision_test(cfg, client)
    if service == "mineru" and capability == "health":
        result = await mineru_health(profile)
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
    if service == "paddleocr-vl":
        result = await parse_paddle_image(_sample_image(), profile)
        return f"版面解析成功：{result['pages']}页、{len(result['blocks'])}块"
    if service == "unlimited-ocr":
        images = [_sample_image()] * (2 if capability == "multi" else 1)
        result = await parse_unlimited_pages(images, profile)
        return f"{result['mode']}模式解析成功，共{result['pages']}页"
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
