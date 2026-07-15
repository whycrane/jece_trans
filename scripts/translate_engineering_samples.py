#!/usr/bin/env python3
"""Translate the three approved engineering-office golden samples safely."""
from __future__ import annotations

import asyncio
import copy
import fcntl
import ipaddress
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
from dataclasses import dataclass
from contextlib import contextmanager
from importlib.metadata import version as package_version
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterable, Mapping
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config_store
from config import settings
import core.engineering_excel_translator as excel_module
from core.engineering_excel_translator import (
    DefaultEngineeringServices, EngineeringExcelResult, translate_engineering_excel,
)
from core.glossary import load_glossary
from core.layout_docx_translator import LayoutDocxResult, translate_layout_docx
from core.llm_client import LLMClient
from core.model_profiles import resolve_profile
from core.ooxml_docx import scan_docx
from core.ooxml_excel import scan_workbook
from scripts.engineering_sample_quality import validate_quality_report


SOURCE_ROOT = Path(
    "/Users/whycrane/Library/Containers/com.tencent.WxWorkMacEntCustomized/Data/Library/"
    "Application Support/com.tencent.wecom/Profiles/CFF54AF918145202589595D18A10C488/"
    "Cache/chat/file/202607"
)
DEFAULT_OUTPUT_DIR = ROOT / "outputs" / "engineering-office-translation-20260714"
SUPPORTED_HTTPX_VERSION = "0.28.1"
SUPPORTED_HTTPCORE_VERSION = "1.0.9"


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


class TranslationQualityBlocked(PreflightBlocked):
    """A completed translator reported fallback units or failed critical QA."""


MODEL_FAILURE_CATEGORIES = frozenset({
    "connect_timeout", "read_timeout", "write_timeout", "pool_timeout",
    "connect_error", "read_error", "write_error", "http_4xx", "http_5xx",
    "protocol", "other",
})


class PrivateModelCallError(RuntimeError):
    """Sanitised model failure carrying only a bounded diagnostic category."""

    def __init__(self, category: str) -> None:
        if category not in MODEL_FAILURE_CATEGORIES:
            raise ValueError("不支持的模型失败类别")
        self.category = category
        super().__init__("私有模型调用失败")


@dataclass(frozen=True)
class EndpointCheck:
    address_class: str
    address_count: int
    hostname: str
    port: int
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class PreflightResult:
    config: dict
    glossary: Mapping[str, str]
    soffice: str
    endpoint_count: int
    pins: Mapping[tuple[str, int], tuple[str, ...]]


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
        parsed.hostname,
        port,
        tuple(str(address) for address in addresses),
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
    validate_http_stack_versions()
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
    pins: dict[tuple[str, int], tuple[str, ...]] = {}
    for profile in _active_model_profiles(cfg):
        endpoint = str(profile["base_url"]).strip()
        if endpoint not in checked:
            check = validate_private_endpoint(endpoint)
            pins[(check.hostname, check.port)] = check.addresses
            checked.add(endpoint)
    glossary = MappingProxyType(dict(load_glossary()))
    return PreflightResult(cfg, glossary, soffice, len(checked), MappingProxyType(pins))


class FrozenEngineeringServices(DefaultEngineeringServices):
    def __init__(self, cfg: dict, glossary: Mapping[str, str]) -> None:
        super().__init__(cfg=cfg)
        self._glossary = MappingProxyType(dict(glossary))

    def locked_terms(self) -> Mapping[str, str]:
        return self._glossary


class PinnedNetworkBackend:
    """Resolve no names: connect original origins only to preflight-approved IPs.

    httpcore continues to use the original origin for the Host header and TLS
    ``server_hostname``; only the TCP destination is replaced by the fixed IP.
    """

    def __init__(self, pins: Mapping[tuple[str, int], tuple[str, ...]], *, delegate=None) -> None:
        from httpcore import AnyIOBackend

        self._pins = {(host.casefold(), int(port)): tuple(values) for (host, port), values in pins.items()}
        self._delegate = delegate or AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, **kwargs):
        addresses = self._pins.get((host.casefold(), int(port)))
        if not addresses:
            raise PreflightBlocked("连接目标不在已固定的内网端点集合")
        # No DNS lookup occurs below: AnyIO receives an approved IP literal.
        return await self._delegate.connect_tcp(addresses[0], port, **kwargs)

    async def connect_unix_socket(self, path: str, **kwargs):
        raise PreflightBlocked("禁止通过 Unix socket 绕过模型端点策略")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


def validate_http_stack_versions(
    *, httpx_version: str | None = None, httpcore_version: str | None = None,
) -> None:
    actual_httpx = httpx_version or package_version("httpx")
    actual_httpcore = httpcore_version or package_version("httpcore")
    if (actual_httpx, actual_httpcore) != (SUPPORTED_HTTPX_VERSION, SUPPORTED_HTTPCORE_VERSION):
        raise PreflightBlocked("HTTP 安全传输组件版本不兼容，拒绝连接")


class _HttpcoreResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream) -> None:
        self._stream = stream

    async def __aiter__(self):
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class PinnedAsyncTransport(httpx.AsyncBaseTransport):
    """Public httpx transport backed by a public httpcore connection pool."""

    def __init__(self, pins: Mapping[tuple[str, int], tuple[str, ...]], *, delegate=None) -> None:
        import httpcore

        validate_http_stack_versions()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            max_connections=10,
            max_keepalive_connections=0,
            keepalive_expiry=0,
            retries=0,
            network_backend=PinnedNetworkBackend(pins, delegate=delegate),
        )
        if not callable(getattr(self._pool, "handle_async_request", None)) or not callable(getattr(self._pool, "aclose", None)):
            raise PreflightBlocked("HTTP 安全传输接口不兼容，拒绝连接")

    async def handle_async_request(self, request):
        import httpcore
        import httpx

        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme, host=request.url.raw_host,
                port=request.url.port, target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            response = await self._pool.handle_async_request(core_request)
        except httpcore.ConnectTimeout as exc:
            raise httpx.ConnectTimeout("固定内网端点连接超时", request=request) from exc
        except httpcore.ReadTimeout as exc:
            raise httpx.ReadTimeout("固定内网端点读取超时", request=request) from exc
        except httpcore.WriteTimeout as exc:
            raise httpx.WriteTimeout("固定内网端点写入超时", request=request) from exc
        except httpcore.PoolTimeout as exc:
            raise httpx.PoolTimeout("固定内网连接池超时", request=request) from exc
        except httpcore.ConnectError as exc:
            raise httpx.ConnectError("固定内网端点连接失败", request=request) from exc
        except httpcore.ReadError as exc:
            raise httpx.ReadError("固定内网端点读取失败", request=request) from exc
        except httpcore.WriteError as exc:
            raise httpx.WriteError("固定内网端点写入失败", request=request) from exc
        except httpcore.ProtocolError as exc:
            raise httpx.ProtocolError("固定内网端点协议失败", request=request) from exc
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_HttpcoreResponseStream(response.stream),
            extensions=response.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


class HardenedLLMClient(LLMClient):
    """OpenAI-compatible client that never follows redirects or environment proxies."""

    def __init__(self, pins: Mapping[tuple[str, int], tuple[str, ...]]) -> None:
        super().__init__()
        self._pins = pins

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
                transport=PinnedAsyncTransport(self._pins),
            )
            self._clients[key] = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key or "EMPTY",
                timeout=timeout,
                max_retries=0,
                http_client=transport_client,
            )
        return self._clients[key]

    async def _call(
        self,
        messages: list,
        model: str,
        cfg: dict,
        response_format=None,
        *,
        attempts: int | None = None,
    ) -> str:
        """Preserve typed failures as causes without exposing their details."""
        kwargs = dict(model=model, temperature=cfg["temperature"], messages=messages)
        if response_format:
            kwargs["response_format"] = response_format
        client = self._client(cfg["base_url"], cfg["api_key"], cfg.get("timeout"))
        failure_category = "other"
        total_attempts = max(1, settings.max_retries if attempts is None else attempts)
        for attempt in range(total_attempts):
            try:
                response = await client.chat.completions.create(**kwargs)
                return response.choices[0].message.content or ""
            except Exception as err:
                failure_category = _classify_raw_model_failure(err)
                del err
                await asyncio.sleep(min(2**attempt, 10))
        raise PrivateModelCallError(failure_category) from None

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


def _remove_tree(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_publish_journal(path: Path, phase: str) -> None:
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):
            raise RuntimeError("发布 journal 路径不安全")
    except FileNotFoundError:
        pass
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"phase": phase}, handle)
            handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path); _fsync_dir(path.parent)
    finally:
        try: os.unlink(temporary)
        except FileNotFoundError: pass


@contextmanager
def _publication_lock(final: Path):
    lock_path = final.parent / f".{final.name}.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        mode = os.fstat(descriptor).st_mode
        if not stat.S_ISREG(mode): raise RuntimeError("发布锁文件类型不安全")
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try: fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally: os.close(descriptor)


@contextmanager
def artifact_lock(output_dir: Path):
    """Stable suite-wide lock stored beside, never inside, the replaceable tree."""
    lock_path = output_dir.parent / f".{output_dir.name}.artifact.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode): raise RuntimeError("产物总锁类型不安全")
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try: fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally: os.close(descriptor)


def _validate_and_sync_tree(root: Path, parent: Path) -> None:
    root_stat = os.lstat(root)
    if not stat.S_ISDIR(root_stat.st_mode) or root_stat.st_dev != os.lstat(parent).st_dev:
        raise RuntimeError("发布目录不在同一文件系统或类型不安全")
    directories: list[Path] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current); directories.append(current_path)
        for name in (*dirnames, *filenames):
            path = current_path / name; info = os.lstat(path)
            if info.st_dev != root_stat.st_dev or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise RuntimeError("发布树包含符号链接、特殊文件或跨文件系统节点")
            if stat.S_ISREG(info.st_mode):
                descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                try: os.fsync(descriptor)
                finally: os.close(descriptor)
    for directory in reversed(directories): _fsync_dir(directory)
    _fsync_dir(parent)


def _recover_directory_publication_unlocked(final: Path) -> None:
    parent = final.parent
    backup = parent / f".{final.name}.previous"
    journal = parent / f".{final.name}.publish.json"
    try:
        if stat.S_ISLNK(os.lstat(journal).st_mode): raise RuntimeError("发布 journal 路径不安全")
    except FileNotFoundError:
        pass
    if not journal.exists():
        if backup.exists() and not final.exists():
            os.replace(backup, final); _fsync_dir(parent)
        elif backup.exists() and final.exists():
            _remove_tree(backup)
        return
    if final.exists():
        if backup.exists():
            _remove_tree(backup)
    elif backup.exists():
        os.replace(backup, final)
    journal.unlink(missing_ok=True); _fsync_dir(parent)


def recover_directory_publication(final: Path) -> None:
    """Recover one directory while holding its cross-process publication lock."""
    with _publication_lock(final):
        _recover_directory_publication_unlocked(final)


def publish_directory(staging: Path, final: Path) -> None:
    """Publish one complete directory or restore the previous complete version."""
    parent = final.parent
    parent.mkdir(parents=True, exist_ok=True)
    backup = parent / f".{final.name}.previous"
    journal = parent / f".{final.name}.publish.json"
    with _publication_lock(final):
        _recover_directory_publication_unlocked(final)
        if backup.exists() or journal.exists(): raise RuntimeError("目录发布恢复未完成")
        _validate_and_sync_tree(staging, parent)
        if final.exists(): _validate_and_sync_tree(final, parent)
        had_previous = final.exists(); old_moved = False; published = False
        _write_publish_journal(journal, "prepared")
        try:
            if had_previous:
                os.replace(final, backup); old_moved = True; _fsync_dir(parent)
                _write_publish_journal(journal, "old_moved")
            os.replace(staging, final); published = True; _fsync_dir(parent)
            _write_publish_journal(journal, "new_published")
            if backup.exists(): _remove_tree(backup); _fsync_dir(parent)
            journal.unlink(missing_ok=True); _fsync_dir(parent)
        except BaseException:
            if not published:
                if old_moved:
                    if final.exists(): _remove_tree(final)
                    if backup.exists(): os.replace(backup, final)
                journal.unlink(missing_ok=True)
            _fsync_dir(parent)
            raise


async def _translate_sample(
    spec: SampleSpec, output: Path, report: Path, *, services, soffice: str,
) -> EngineeringExcelResult | LayoutDocxResult:
    if spec.kind == "xlsx":
        return await translate_engineering_excel(
            spec.source, output, report_path=report, services=services,
            progress=_progress(spec.label), soffice=soffice,
        )
    else:
        return await translate_layout_docx(
            spec.source, output, report_path=report, services=services,
            progress=_progress(spec.label), soffice=soffice,
        )


def _validate_translation_result(spec: SampleSpec, result: object) -> None:
    expected_type = EngineeringExcelResult if spec.kind == "xlsx" else LayoutDocxResult
    if not isinstance(result, expected_type):
        raise TranslationQualityBlocked("翻译质量门未取得有效结果")
    if validate_quality_report(spec.kind, result.report).status == "FAIL":
        raise TranslationQualityBlocked("翻译质量门未通过，拒绝发布")


async def run(output_dir: Path = DEFAULT_OUTPUT_DIR) -> list[Path]:
    if output_dir.parent.exists():
        with artifact_lock(output_dir): recover_directory_publication(output_dir)
    result = preflight(output_dir)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}.batch-", dir=output_dir.parent))
    try:
        secure_llm = HardenedLLMClient(result.pins)
        previous_llm = excel_module.llm
        excel_module.llm = secure_llm
        try:
            services = FrozenEngineeringServices(result.config, result.glossary)
            for spec in SAMPLE_SPECS:
                output = staging / spec.output_name
                report = staging / spec.report_name
                print(f"[{spec.label}] 开始真实翻译", flush=True)
                translation_result = await _translate_sample(
                    spec, output, report, services=services, soffice=result.soffice,
                )
                _validate_translation_result(spec, translation_result)
                print(f"[{spec.label}] 完成", flush=True)
        finally:
            excel_module.llm = previous_llm
            await secure_llm.close()
        with artifact_lock(output_dir): publish_directory(staging, output_dir)
    finally:
        if staging.exists():
            _remove_tree(staging)
    return [output_dir / name for spec in SAMPLE_SPECS for name in (spec.output_name, spec.report_name)]


def _classify_raw_model_failure(exc: BaseException) -> str:
    """Immediately reduce an SDK/transport failure to a bounded category."""
    import httpx
    try:
        from openai import APIConnectionError, APITimeoutError, APIStatusError
    except ImportError:  # pragma: no cover
        APIConnectionError = APITimeoutError = APIStatusError = ()  # type: ignore[assignment]
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain:
        chain.append(current); current = current.__cause__ or current.__context__
    if any(isinstance(item, (APITimeoutError, httpx.ConnectTimeout)) for item in chain):
        return "connect_timeout"
    if any(isinstance(item, httpx.ReadTimeout) for item in chain): return "read_timeout"
    if any(isinstance(item, httpx.WriteTimeout) for item in chain): return "write_timeout"
    if any(isinstance(item, httpx.PoolTimeout) for item in chain): return "pool_timeout"
    if any(isinstance(item, (APIConnectionError, httpx.ConnectError)) for item in chain): return "connect_error"
    if any(isinstance(item, httpx.ReadError) for item in chain): return "read_error"
    if any(isinstance(item, httpx.WriteError) for item in chain): return "write_error"
    status = next((item.status_code for item in chain if isinstance(item, APIStatusError)), None)
    if status is not None: return "http_4xx" if 400 <= status < 500 else "http_5xx" if status >= 500 else "protocol"
    if any(isinstance(item, (httpx.ProtocolError, httpx.RemoteProtocolError)) for item in chain): return "protocol"
    return "other"


def classify_model_failure(exc: BaseException) -> str:
    """Return a bounded category without serialising exception messages."""
    if isinstance(exc, PrivateModelCallError):
        return exc.category
    return _classify_raw_model_failure(exc)


def main() -> int:
    try:
        delivered = asyncio.run(run())
    except PreflightBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"BLOCKED: 私有模型或 LibreOffice 运行失败；category={classify_model_failure(exc)}", file=sys.stderr)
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
