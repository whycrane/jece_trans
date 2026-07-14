#!/usr/bin/env python3
"""Translate the three approved engineering-office golden samples safely."""
from __future__ import annotations

import asyncio
import copy
import ipaddress
import shutil
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterable, Mapping
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config_store
import core.engineering_excel_translator as excel_module
from core.engineering_excel_translator import DefaultEngineeringServices, translate_engineering_excel
from core.glossary import load_glossary
from core.layout_docx_translator import translate_layout_docx
from core.llm_client import LLMClient
from core.model_profiles import resolve_profile
from core.ooxml_docx import scan_docx
from core.ooxml_excel import scan_workbook


SOURCE_ROOT = Path(
    "/Users/whycrane/Library/Containers/com.tencent.WxWorkMacEntCustomized/Data/Library/"
    "Application Support/com.tencent.wecom/Profiles/CFF54AF918145202589595D18A10C488/"
    "Cache/chat/file/202607"
)
DEFAULT_OUTPUT_DIR = ROOT / "outputs" / "engineering-office-translation-20260714"


@dataclass(frozen=True)
class SampleSpec:
    label: str
    source: Path
    output_name: str
    report_name: str
    kind: str


SAMPLE_SPECS = (
    SampleSpec(
        "vortex",
        SOURCE_ROOT / "ETIC-B-1400-10 FT (Vortex)_clean.xlsx",
        "ETIC-B-1400-10 FT (Vortex)_clean_中文.xlsx",
        "vortex-quality-report.json",
        "xlsx",
    ),
    SampleSpec(
        "instrument",
        SOURCE_ROOT / "ETIC-B-1400-3  Instrument Data Sheet_clean_r4_20260607_L(2).xlsx",
        "ETIC-B-1400-3  Instrument Data Sheet_clean_r4_20260607_L(2)_中文.xlsx",
        "instrument-quality-report.json",
        "xlsx",
    ),
    SampleSpec(
        "abbreviations",
        SOURCE_ROOT / "ETIC-B-1400-1  Inst Data Sheet_Gene explanation and abbreviations_clean_L.docx",
        "ETIC-B-1400-1  Inst Data Sheet_Gene explanation and abbreviations_clean_L_中文.docx",
        "abbreviations-quality-report.json",
        "docx",
    ),
)


class PreflightBlocked(RuntimeError):
    """A safety or required-runtime condition prevents real translation."""


@dataclass(frozen=True)
class EndpointCheck:
    address_class: str
    address_count: int


@dataclass(frozen=True)
class PreflightResult:
    config: dict
    glossary: Mapping[str, str]
    soffice: str
    endpoint_count: int


def _address_class(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    if address.is_loopback:
        return "loopback"
    approved = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("fc00::/7"),
    )
    if any(address.version == network.version and address in network for network in approved):
        return "private"
    return None


def validate_private_endpoint(
    url: str,
    *,
    resolver: Callable[..., Iterable[tuple]] = socket.getaddrinfo,
) -> EndpointCheck:
    """Require HTTP(S), no URL smuggling fields, and private-only DNS results."""
    try:
        parsed = urlsplit(str(url).strip())
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise PreflightBlocked("模型端点格式无效") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PreflightBlocked("模型端点必须是明确的 HTTP(S) 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise PreflightBlocked("模型端点不得包含用户信息、查询参数或片段")
    try:
        literal = ipaddress.ip_address(parsed.hostname)
        addresses = (literal,)
    except ValueError:
        try:
            answers = resolver(parsed.hostname, port, type=socket.SOCK_STREAM)
            addresses = tuple(dict.fromkeys(ipaddress.ip_address(item[4][0]) for item in answers))
        except (OSError, ValueError) as exc:
            raise PreflightBlocked("模型端点无法安全解析") from exc
    if not addresses:
        raise PreflightBlocked("模型端点没有可用解析地址")
    classes = {_address_class(address) for address in addresses}
    if None in classes:
        raise PreflightBlocked("模型端点解析到公网或不允许的网络地址")
    return EndpointCheck(
        "loopback" if classes == {"loopback"} else "private",
        len(addresses),
    )


def _active_model_profiles(cfg: dict) -> tuple[dict, ...]:
    profiles = []
    for role in ("translation_model", "engineering_context_model"):
        _resolved_role, profile = resolve_profile(role, cfg)
        if not profile.get("enabled") or not profile.get("base_url") or not profile.get("model"):
            raise PreflightBlocked(f"必需模型角色未完整配置：{role}")
        profiles.append(profile)
    return tuple(profiles)


def preflight(output_dir: Path = DEFAULT_OUTPUT_DIR) -> PreflightResult:
    """Perform read-only validation; do not create output directories."""
    cfg = copy.deepcopy(config_store.get())
    if cfg.get("use_mock"):
        raise PreflightBlocked("管理员配置仍为 mock，拒绝生成样例译文")
    missing = [spec.label for spec in SAMPLE_SPECS if not spec.source.is_file()]
    if missing:
        raise PreflightBlocked("样例文件缺失：" + ", ".join(missing))
    if output_dir.exists() and not output_dir.is_dir():
        raise PreflightBlocked("输出路径不是目录")
    for spec in SAMPLE_SPECS:
        try:
            scan_workbook(spec.source) if spec.kind == "xlsx" else scan_docx(spec.source)
        except Exception as exc:
            raise PreflightBlocked(f"样例格式预检失败：{spec.label}") from exc
    soffice = shutil.which("soffice")
    if not soffice:
        raise PreflightBlocked("LibreOffice/soffice 不可用")
    checked: set[str] = set()
    for profile in _active_model_profiles(cfg):
        endpoint = str(profile["base_url"]).strip()
        if endpoint not in checked:
            validate_private_endpoint(endpoint)
            checked.add(endpoint)
    glossary = MappingProxyType(dict(load_glossary()))
    return PreflightResult(cfg, glossary, soffice, len(checked))


class FrozenEngineeringServices(DefaultEngineeringServices):
    def __init__(self, cfg: dict, glossary: Mapping[str, str]) -> None:
        super().__init__(cfg=cfg)
        self._glossary = MappingProxyType(dict(glossary))

    def locked_terms(self) -> Mapping[str, str]:
        return self._glossary


class HardenedLLMClient(LLMClient):
    """OpenAI-compatible client that never follows redirects or environment proxies."""

    def _client(self, base_url: str, api_key: str, timeout: float | None = None):
        from openai import AsyncOpenAI
        import httpx

        timeout = float(timeout or 60)
        key = (base_url, api_key, timeout)
        if key not in self._clients:
            transport_client = httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=timeout,
            )
            self._clients[key] = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key or "EMPTY",
                timeout=timeout,
                max_retries=0,
                http_client=transport_client,
            )
        return self._clients[key]

    async def close(self) -> None:
        for client in tuple(self._clients.values()):
            await client.close()
        self._clients.clear()


def _progress(label: str):
    last: tuple[str, int, int] | None = None

    def report(stage: str, done: int, total: int) -> None:
        nonlocal last
        current = (stage, done, total)
        if current != last and (done == 0 or done == total):
            print(f"[{label}] {stage}: {done}/{total}", flush=True)
        last = current

    return report


async def run(output_dir: Path = DEFAULT_OUTPUT_DIR) -> list[Path]:
    result = preflight(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    secure_llm = HardenedLLMClient()
    previous_llm = excel_module.llm
    excel_module.llm = secure_llm
    delivered: list[Path] = []
    try:
        services = FrozenEngineeringServices(result.config, result.glossary)
        for spec in SAMPLE_SPECS:
            output = output_dir / spec.output_name
            report = output_dir / spec.report_name
            print(f"[{spec.label}] 开始真实翻译", flush=True)
            if spec.kind == "xlsx":
                await translate_engineering_excel(
                    spec.source,
                    output,
                    report_path=report,
                    services=services,
                    progress=_progress(spec.label),
                    soffice=result.soffice,
                )
            else:
                await translate_layout_docx(
                    spec.source,
                    output,
                    report_path=report,
                    services=services,
                    progress=_progress(spec.label),
                    soffice=result.soffice,
                )
            delivered.extend((output, report))
            print(f"[{spec.label}] 完成", flush=True)
    finally:
        excel_module.llm = previous_llm
        await secure_llm.close()
    return delivered


def main() -> int:
    try:
        delivered = asyncio.run(run())
    except PreflightBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except RuntimeError:
        print("BLOCKED: 私有模型不可用、响应不可校验或 LibreOffice 运行失败", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("BLOCKED: 用户中止", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"FAILED: {type(exc).__name__}（真实翻译或原子发布失败）", file=sys.stderr)
        return 1
    print(f"DONE: 已原子发布 {len(delivered)} 个译文/报告文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
