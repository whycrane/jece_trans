"""MinerU REST client and safe ZIP normalizer."""
from __future__ import annotations

import json
import re
import shutil
import zipfile
import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from html.parser import HTMLParser
from pathlib import Path

import httpx

from core.document_ir import BlockIR, DocumentIR, PageIR
from core.document_images import normalize_asset_ref
from core.model_profiles import get_profile, role_limit

_HTTP_CLIENT_BACKENDS = {"hybrid-http-client", "vlm-http-client"}
_ACCESS_MODE_LABELS = {
    "service-default": "完整 MinerU 服务",
    "vlm-http-client": "VLM HTTP Client",
    "hybrid-http-client": "Hybrid HTTP Client",
}
_SECRET_RE = re.compile(
    r"(?i)(authorization|api[_-]?key|access[_-]?token|token)"
    r"(\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+"
)
_BEARER_RE = re.compile(r"(?i)bearer\s+[^\s,;]+")


class MinerUError(RuntimeError):
    pass


def mineru_access_mode_label(backend: str) -> str:
    """Return a stable user-facing label without exposing service addresses."""
    value = str(backend or "service-default").strip()
    return _ACCESS_MODE_LABELS.get(value, value or "未知模式")


def safe_exception_detail(error: BaseException, *, limit: int = 300) -> str:
    """Format an exception for logs/artifacts, including empty-message exceptions."""
    name = type(error).__name__ or "Exception"
    raw = " ".join(str(error).split())
    if not raw:
        return name[:limit]
    cleaned = _SECRET_RE.sub(r"\1\2********", raw)
    cleaned = _BEARER_RE.sub("Bearer ********", cleaned)
    if isinstance(error, MinerUError):
        return cleaned[:limit]
    return f"{name}: {cleaned}"[:limit]


def _request_error_message(
    error: httpx.RequestError,
    *,
    timeout_seconds: float,
    backend: str,
) -> str:
    name = type(error).__name__
    mode = mineru_access_mode_label(backend)
    timeout = f"{timeout_seconds:g}"
    if isinstance(error, httpx.ConnectTimeout):
        reason = f"连接 /file_parse 超时（{name}，连接上限 30 秒，模式：{mode}）"
    elif isinstance(error, httpx.ReadTimeout):
        reason = f"等待 /file_parse 返回超时（{name}，配置超时 {timeout} 秒，模式：{mode}）"
    elif isinstance(error, httpx.WriteTimeout):
        reason = f"上传 PDF 到 /file_parse 超时（{name}，配置超时 {timeout} 秒，模式：{mode}）"
    elif isinstance(error, httpx.PoolTimeout):
        reason = f"等待 MinerU 请求连接超时（{name}，配置超时 {timeout} 秒，模式：{mode}）"
    elif isinstance(error, httpx.ConnectError):
        reason = f"连接 /file_parse 失败（{name}，模式：{mode}）"
    else:
        reason = f"调用 /file_parse 失败（{name}，模式：{mode}）"
    detail = " ".join(str(error).split())
    if detail:
        detail = _SECRET_RE.sub(r"\1\2********", detail)
        detail = _BEARER_RE.sub("Bearer ********", detail)
        reason = f"{reason}：{detail[:180]}"
    return f"MinerU解析失败：{reason}"


def _headers(profile: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {profile['api_key']}"} if profile.get("api_key") else {}


async def health_check(profile: dict, *, transport=None) -> dict:
    """Validate a MinerU API root through its official health endpoint."""
    if not profile.get("enabled") or not profile.get("base_url"):
        raise MinerUError("MinerU服务未配置")
    url = profile["base_url"].rstrip("/") + "/health"
    timeout = httpx.Timeout(float(profile.get("timeout") or 60), connect=30)
    try:
        async with httpx.AsyncClient(
            timeout=timeout, transport=transport, trust_env=False,
        ) as client:
            response = await client.get(url, headers=_headers(profile))
        # Some standalone MinerU deployments expose /file_parse but intentionally
        # omit /health.  A successful real-PDF capability test remains the
        # authoritative availability check in that case.
        if response.status_code == 404:
            return {
                "protocol_version": "未提供健康接口",
                "processing_window_size": None,
                "max_concurrent_requests": None,
                "health_endpoint": False,
            }
        if response.status_code >= 400:
            raise MinerUError(
                f"MinerU健康检查失败：HTTP {response.status_code} {response.text[:300]}"
            )
        payload = response.json()
    except MinerUError:
        raise
    except Exception as err:
        raise MinerUError(f"MinerU健康检查失败：{safe_exception_detail(err)}") from err
    required = {"protocol_version", "processing_window_size", "max_concurrent_requests"}
    if not isinstance(payload, dict) or not required.issubset(payload):
        raise MinerUError("MinerU /health 返回缺少协议能力字段")
    return {**payload, "health_endpoint": True}


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "tr":
            self._row = []
        elif tag.lower() in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        if tag.lower() in {"td", "th"} and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag.lower() == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


def table_html_rows(value: str) -> list[list[str]]:
    parser = _TableParser()
    parser.feed(value or "")
    return parser.rows


async def parse_document(
    src: Path,
    out_dir: Path,
    source_hash: str,
    cfg: dict | None = None,
    *,
    effort: str = "medium",
    transport=None,
    cancelled: Callable[[], bool] | None = None,
) -> DocumentIR:
    if effort not in {"medium", "high"}:
        raise MinerUError("MinerU effort 必须是 medium 或 high")
    api = get_profile("mineru_api", cfg)
    translation_model = get_profile("translation_model", cfg)
    if not api.get("enabled") or not api.get("base_url"):
        raise MinerUError("MinerU服务未配置")
    out_dir.mkdir(parents=True, exist_ok=True)
    url = api["base_url"].rstrip("/") + "/file_parse"
    data = {
        "parse_method": "auto", "method": "auto", "effort": effort,
        "formula_enable": "true", "table_enable": "true", "image_analysis": "false",
        "return_md": "false", "return_middle_json": "true", "return_content_list": "true",
        "response_format_zip": "true",
    }
    backend = str(api.get("backend") or "service-default").strip()
    if backend in _HTTP_CLIENT_BACKENDS:
        server_url = str(translation_model.get("base_url") or "").strip()
        if not server_url:
            raise MinerUError("MinerU HTTP 客户端后端缺少模型服务地址（server_url）")
        data["backend"] = backend
        data["server_url"] = server_url
    timeout_seconds = float(api.get("timeout") or 7200)
    timeout = httpx.Timeout(timeout_seconds, connect=30)
    async def request() -> httpx.Response:
        async with role_limit("mineru_api", cfg):
            async with httpx.AsyncClient(
                timeout=timeout, transport=transport, trust_env=False,
            ) as client:
                with src.open("rb") as handle:
                    return await client.post(
                        url,
                        data=data,
                        files={"files": (src.name, handle, "application/pdf")},
                        headers=_headers(api),
                    )

    try:
        response = await _await_or_cancel(request(), cancelled)
    except asyncio.CancelledError:
        (out_dir / "mineru-raw.zip").unlink(missing_ok=True)
        shutil.rmtree(out_dir / "mineru", ignore_errors=True)
        raise
    except httpx.RequestError as err:
        raise MinerUError(_request_error_message(
            err,
            timeout_seconds=timeout_seconds,
            backend=backend,
        )) from err
    if response.status_code >= 400:
        raise MinerUError(f"MinerU解析失败：HTTP {response.status_code} {response.text[:300]}")
    archive = out_dir / "mineru-raw.zip"
    try:
        archive.write_bytes(response.content)
    except OSError as err:
        raise MinerUError(
            f"MinerU结果保存失败：{safe_exception_detail(err)}"
        ) from err
    extracted = out_dir / "mineru"
    _safe_extract(archive, extracted)
    try:
        return normalize_output(extracted, source_hash)
    except MinerUError:
        raise
    except Exception as err:
        raise MinerUError(
            f"MinerU结果归一化失败：{safe_exception_detail(err)}"
        ) from err


async def _await_or_cancel(
    operation: Coroutine[object, object, httpx.Response],
    cancelled: Callable[[], bool] | None,
    *, poll_seconds: float = 0.25,
) -> httpx.Response:
    """Cancel a pending synchronous MinerU HTTP call without stopping the worker."""
    task = asyncio.create_task(operation)
    try:
        while not task.done():
            if cancelled and cancelled():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                raise asyncio.CancelledError
            await asyncio.wait({task}, timeout=poll_seconds)
        return await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def _safe_extract(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > 20000:
                raise MinerUError("MinerU返回ZIP文件成员数超限")
            total_size = 0
            for info in infos:
                dst = (target / info.filename).resolve()
                if root not in dst.parents and dst != root:
                    raise MinerUError("MinerU返回了非法ZIP路径")
                if info.file_size > 100 * 1024 * 1024:
                    raise MinerUError("MinerU返回ZIP单文件过大")
                total_size += info.file_size
                if total_size > 512 * 1024 * 1024:
                    raise MinerUError("MinerU返回ZIP解压总大小超限")
                if info.compress_size and info.file_size / info.compress_size > 1000:
                    raise MinerUError("MinerU返回ZIP压缩比异常")
            zf.extractall(target)
    except zipfile.BadZipFile as err:
        raise MinerUError("MinerU未返回有效ZIP结果") from err


def _first(root: Path, suffix: str) -> Path | None:
    return next(iter(sorted(root.rglob(f"*{suffix}"))), None)


def normalize_output(root: Path, source_hash: str) -> DocumentIR:
    content_path = _first(root, "_content_list.json")
    middle_path = _first(root, "_middle.json")
    if not content_path:
        raise MinerUError("MinerU结果缺少content_list.json")
    content = json.loads(content_path.read_text(encoding="utf-8"))
    middle = json.loads(middle_path.read_text(encoding="utf-8")) if middle_path else {}
    version = str(middle.get("_version_name") or "unknown")
    page_info = middle.get("pdf_info") or []
    middle_boxes = _middle_bbox_index(middle)
    pages = []
    for idx, page in enumerate(page_info):
        size = page.get("page_size") or [0, 0]
        pages.append(PageIR(index=int(page.get("page_idx", idx)), width=float(size[0]), height=float(size[1])))
    pages_by_index = {page.index: page for page in pages}
    blocks = []
    type_map = {"text": "paragraph", "image": "figure", "equation": "equation", "code": "paragraph"}
    for order, item in enumerate(content if isinstance(content, list) else []):
        typ = item.get("type", "text")
        if typ in {"header", "footer", "page_number", "aside_text", "page_footnote"}:
            continue
        block_type = "title" if typ == "text" and item.get("text_level") else type_map.get(typ, typ)
        visual_kind = str(item.get("image_type") or item.get("category") or "").lower()
        if typ == "image" and (item.get("chart_caption") or "chart" in visual_kind or "plot" in visual_kind):
            block_type = "chart"
        elif typ == "image" and any(word in visual_kind for word in ("drawing", "diagram", "engineering")):
            block_type = "drawing"
        if block_type not in {"title", "paragraph", "list", "table", "figure", "chart", "equation", "drawing"}:
            block_type = "paragraph"
        text = item.get("text") or item.get("content") or ""
        structured = {}
        asset_ref = item.get("img_path") or ""
        asset_warning = ""
        if block_type == "table":
            table_html = item.get("table_body") or ""
            structured = {"html": table_html, "rows": table_html_rows(table_html),
                          "caption": item.get("table_caption") or []}
        elif block_type in {"figure", "chart", "drawing"}:
            structured = {
                "caption": item.get("image_caption") or item.get("chart_caption") or [],
                "footnote": item.get("image_footnote") or item.get("chart_footnote") or [],
                "analysis": item.get("content") or "",
            }
        elif block_type == "list":
            structured = {"items": item.get("list_items") or []}
        if block_type == "title":
            structured["level"] = item.get("text_level") or 1
        page_no = int(item.get("page_idx", 0))
        bbox = item.get("bbox") or middle_boxes.get(" ".join(str(text).split())) or [0, 0, 0, 0]
        page = pages_by_index.get(page_no)
        if page and page.width and page.height:
            bbox = [bbox[0] / page.width * 1000, bbox[1] / page.height * 1000,
                    bbox[2] / page.width * 1000, bbox[3] / page.height * 1000]
        if asset_ref:
            try:
                asset_ref = normalize_asset_ref(root, str(asset_ref))
            except (ValueError, OSError):
                asset_ref = ""
                asset_warning = "MinerU图片资源引用无效或缺失"
        blocks.append(BlockIR(
            id=f"p{page_no}-b{order}", type=block_type,
            page=page_no, order=order, bbox=bbox,
            source="mineru", confidence=item.get("score"), source_content=str(text),
            structured_content=structured, asset_ref=asset_ref,
            warnings=[asset_warning] if asset_warning else [],
            coordinate_space="normalized",
        ))
    page_count = max(
        max([b.page for b in blocks], default=-1),
        max([page.index for page in pages], default=-1),
    ) + 1
    if not pages:
        pages = [PageIR(index=i, width=0, height=0) for i in range(page_count)]
    return DocumentIR("mineru", version, source_hash, max(page_count, len(pages)), pages, blocks)


def _middle_bbox_index(value) -> dict[str, list[float]]:
    found: dict[str, list[float]] = {}
    def walk(node):
        if isinstance(node, dict):
            text = node.get("content") or node.get("text")
            bbox = node.get("bbox")
            if isinstance(text, str) and isinstance(bbox, list) and len(bbox) >= 4:
                found.setdefault(" ".join(text.split()), bbox[:4])
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(value)
    return found
