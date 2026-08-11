"""Safe comparison projection for local DOCX and converted DOC content lists."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


DOCUMENT_CONTENT_LIST_PIPELINE_VERSION = "docx-content-list:1"
DOCUMENT_COMPARISON_SCHEMA_VERSION = 1
MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES = 4 * 1024 * 1024

_SOURCE_KINDS = frozenset({"docx", "doc"})
_STATUSES = frozenset({"success", "failed", "fallback", "skipped"})
_IMAGE_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".bmp": "image/bmp", ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
_FORBIDDEN_FIELDS = re.compile(
    r"(?:api.?key|authorization|credential|password|secret|token|"
    r"raw.?response|model.?response|raw.?model.?error|absolute.?path)$",
    re.IGNORECASE,
)
_UNSAFE_TEXT = re.compile(
    r"(?:<\s*/?\s*(?:script|img|svg|iframe|object|embed|style|link|meta)\b|"
    r"\bon\w+\s*=|javascript\s*:|data\s*:\s*text/html)",
    re.IGNORECASE,
)
_SAFE_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}")
_IMAGE_NAME = re.compile(r"([0-9a-f]{64})(\.[A-Za-z0-9]{1,8})")
_UNSAFE_ERROR = re.compile(
    r"(?:api[_ -]?key|authorization|bearer\s+\S+|\bsk-[A-Za-z0-9_-]+|"
    r"password|credential|secret|https?://|wss?://|(?:^|\s)/(?:private|users|home|etc|var|tmp)/|"
    r"traceback\s+\(most recent call last\))",
    re.IGNORECASE,
)
_ANCHOR_FIELDS = frozenset({
    "story_part", "paragraph_index", "segment_index", "in_textbox",
    "table_index", "row_index", "cell_index", "equation_index",
    "relationship_id", "occurrence_index", "node_ordinal", "reference_index",
    "note_kind", "note_id", "carrier_kind", "relationship_attribute",
})
_MAX_ITEMS = 100_000
_MAX_TEXT = 200_000
_MAX_ROWS = 512
_MAX_CELLS = 512


class DocumentComparisonError(ValueError):
    """A local document comparison manifest cannot be safely projected."""


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.rows: list[list[str]] = []
        self.current_row: list[str] | None = None
        self.current_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parents = {"table": (), "tbody": ("table",), "tr": ("tbody",), "td": ("tr",)}
        if attrs or tag not in parents:
            raise DocumentComparisonError("表格内容包含不安全标记")
        if tag == "table":
            if self.stack:
                raise DocumentComparisonError("表格内容结构无效")
        elif not self.stack or self.stack[-1] not in parents[tag]:
            raise DocumentComparisonError("表格内容结构无效")
        self.stack.append(tag)
        if tag == "tr":
            self.current_row = []
        elif tag == "td":
            self.current_cell = []

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            raise DocumentComparisonError("表格内容结构无效")
        self.stack.pop()
        if tag == "td":
            if self.current_cell is None or self.current_row is None:
                raise DocumentComparisonError("表格内容结构无效")
            value = "".join(self.current_cell)
            _safe_text(value, "表格单元格")
            self.current_row.append(value)
            self.current_cell = None
        elif tag == "tr":
            if self.current_row is None or len(self.current_row) > _MAX_CELLS:
                raise DocumentComparisonError("表格内容超过安全上限")
            self.rows.append(self.current_row)
            self.current_row = None

    def handle_data(self, data: str) -> None:
        if self.current_cell is None:
            if data.strip():
                raise DocumentComparisonError("表格单元格外包含文本")
            return
        self.current_cell.append(data)

    def handle_comment(self, data: str) -> None:
        raise DocumentComparisonError("表格内容包含不安全标记")

    def close(self) -> None:
        super().close()
        if self.stack or self.current_cell is not None or self.current_row is not None:
            raise DocumentComparisonError("表格内容结构无效")
        if not self.rows or len(self.rows) > _MAX_ROWS:
            raise DocumentComparisonError("表格内容超过安全上限")


def _safe_text(value: Any, label: str, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > _MAX_TEXT:
        raise DocumentComparisonError(f"{label}无效")
    if not allow_empty and not value.strip():
        raise DocumentComparisonError(f"{label}不能为空")
    if _UNSAFE_TEXT.search(value) or "\x00" in value:
        raise DocumentComparisonError(f"{label}包含不安全内容")
    return value


def _safe_identifier(value: Any, label: str) -> str:
    if (
        not isinstance(value, str) or not value or len(value) > 512
        or value != value.strip() or "\\" in value
        or any(unicodedata.category(character).startswith("C") for character in value)
        or _UNSAFE_TEXT.search(value)
    ):
        raise DocumentComparisonError(f"{label}无效")
    return value


def _public_identifier(value: str) -> str:
    """Keep portable IDs readable and deterministically opaque OOXML path IDs."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value):
        return value
    return "document-source-" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_error_detail(value: Any) -> None:
    if value is None:
        return
    if (
        not isinstance(value, str) or not value or len(value) > 160
        or "\x00" in value or _UNSAFE_ERROR.search(value) or _UNSAFE_TEXT.search(value)
    ):
        raise DocumentComparisonError("对比数据包含未经清理的模型错误")


def _reject_private_fields(value: Any) -> None:
    stack = [value]
    nodes = 0
    while stack:
        current = stack.pop()
        nodes += 1
        if nodes > 1_000_000:
            raise DocumentComparisonError("对比数据超过安全上限")
        if isinstance(current, dict):
            for key, child in current.items():
                if not isinstance(key, str) or _FORBIDDEN_FIELDS.search(key):
                    raise DocumentComparisonError("对比数据包含私有字段")
                if key in {"translation_error", "error"}:
                    _safe_error_detail(child)
                stack.append(child)
        elif isinstance(current, list):
            stack.extend(current)


def _safe_anchor(value: Any) -> dict[str, str | int | bool]:
    if not isinstance(value, dict):
        raise DocumentComparisonError("来源锚点无效")
    output: dict[str, str | int | bool] = {}
    for key in _ANCHOR_FIELDS:
        if key not in value:
            continue
        item = value[key]
        if key == "in_textbox":
            if type(item) is not bool:
                raise DocumentComparisonError("来源锚点无效")
        elif key.endswith("_index") or key in {"node_ordinal", "reference_index"}:
            if type(item) is not int or item < 0:
                raise DocumentComparisonError("来源锚点无效")
        else:
            item = _safe_text(item, "来源锚点", allow_empty=False)
            if Path(item).is_absolute() or ".." in Path(item).parts:
                raise DocumentComparisonError("来源锚点包含绝对或越界路径")
        output[key] = item
    if not output:
        raise DocumentComparisonError("来源锚点无效")
    return output


def _source_rows(item: dict[str, Any], seen_ids: set[str]) -> list[list[str]]:
    rows = item.get("rows")
    if not isinstance(rows, list) or not rows or len(rows) > _MAX_ROWS:
        raise DocumentComparisonError("表格来源行无效")
    output: list[list[str]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise DocumentComparisonError("表格来源行无效")
        row_id = _safe_identifier(row.get("source_id"), "表格行 source_id")
        if row_id in seen_ids:
            raise DocumentComparisonError("对比数据包含重复 source_id")
        seen_ids.add(row_id)
        cells = row.get("cells")
        if not isinstance(cells, list) or not cells or len(cells) > _MAX_CELLS:
            raise DocumentComparisonError("表格来源单元格无效")
        output_row: list[str] = []
        for cell in cells:
            if not isinstance(cell, dict):
                raise DocumentComparisonError("表格来源单元格无效")
            cell_id = _safe_identifier(cell.get("source_id"), "表格单元格 source_id")
            if cell_id in seen_ids:
                raise DocumentComparisonError("对比数据包含重复 source_id")
            seen_ids.add(cell_id)
            output_row.append(_safe_text(cell.get("text"), "表格单元格"))
        output.append(output_row)
    return output


def _translated_rows(value: Any, source_rows: list[list[str]]) -> list[list[str]]:
    if not isinstance(value, str):
        raise DocumentComparisonError("表格译文无效")
    parser = _TableParser()
    try:
        parser.feed(value)
        parser.close()
    except DocumentComparisonError:
        raise
    except Exception as exc:
        raise DocumentComparisonError("表格译文无效") from exc
    if [len(row) for row in parser.rows] != [len(row) for row in source_rows]:
        raise DocumentComparisonError("表格译文与来源结构不一致")
    return parser.rows


def _table_partial_metadata(
    item: dict[str, Any],
    source_rows: list[list[str]],
    translated_rows: list[list[str]],
) -> tuple[int, int] | None:
    names = {
        "table_translation_partial",
        "table_translation_success_cell_count",
        "table_translation_fallback_cell_count",
        "table_translation_fallbacks",
    }
    present = names & set(item)
    if not present:
        return None
    if present != names:
        raise DocumentComparisonError("表格部分翻译元数据无效")
    partial = item["table_translation_partial"]
    success_count = item["table_translation_success_cell_count"]
    fallback_count = item["table_translation_fallback_cell_count"]
    fallbacks = item["table_translation_fallbacks"]
    cell_count = sum(len(row) for row in source_rows)
    if (
        type(partial) is not bool
        or type(success_count) is not int
        or type(fallback_count) is not int
        or success_count < 0
        or fallback_count < 0
        or success_count + fallback_count > cell_count
        or partial != (fallback_count > 0)
        or not isinstance(fallbacks, list)
        or len(fallbacks) != fallback_count
    ):
        raise DocumentComparisonError("表格部分翻译元数据无效")
    expected_ids = {f"cell-{index:04d}" for index in range(1, cell_count + 1)}
    flat_source = [cell for row in source_rows for cell in row]
    flat_translated = [cell for row in translated_rows for cell in row]
    seen: set[str] = set()
    for fallback in fallbacks:
        if (
            not isinstance(fallback, dict)
            or set(fallback) != {"cell_id", "error"}
            or fallback.get("cell_id") not in expected_ids
            or fallback["cell_id"] in seen
            or not isinstance(fallback.get("error"), str)
            or not fallback["error"].strip()
        ):
            raise DocumentComparisonError("表格部分翻译元数据无效")
        ordinal = int(fallback["cell_id"].removeprefix("cell-"))
        if flat_translated[ordinal - 1] != flat_source[ordinal - 1]:
            raise DocumentComparisonError("表格 fallback 单元格未保留原文")
        seen.add(fallback["cell_id"])
    return (success_count, fallback_count) if partial else None


def _asset(value: Any) -> tuple[str, dict[str, str]]:
    if not isinstance(value, str) or value != value.strip() or "\\" in value:
        raise DocumentComparisonError("图片资源引用无效")
    path = Path(value)
    if path.is_absolute() or path.parts[:1] != ("assets",) or len(path.parts) != 2 or ".." in path.parts:
        raise DocumentComparisonError("图片资源引用必须是安全相对路径")
    match = _IMAGE_NAME.fullmatch(path.name)
    suffix = path.suffix.casefold()
    if match is None or suffix not in _IMAGE_MEDIA_TYPES:
        raise DocumentComparisonError("图片资源引用无效")
    return path.as_posix(), {"sha256": match.group(1), "media_type": _IMAGE_MEDIA_TYPES[suffix]}


def _warning(status: str) -> list[str]:
    return {
        "success": [],
        "failed": ["翻译失败，未提供译文"],
        "fallback": ["翻译未完成，已保留原文"],
        "skipped": [],
    }[status]


def build_document_comparison_manifest(
    translated_items: list[dict], *, source_kind: str, engine: str, pipeline_version: str
) -> dict:
    """Build one whitelisted, path-free source/translation comparison manifest."""
    if source_kind not in _SOURCE_KINDS:
        raise DocumentComparisonError("文档来源类型无效")
    if not isinstance(engine, str) or not _SAFE_VERSION.fullmatch(engine):
        raise DocumentComparisonError("对比引擎标识无效")
    if not isinstance(pipeline_version, str) or not _SAFE_VERSION.fullmatch(pipeline_version):
        raise DocumentComparisonError("管线版本无效")
    if not isinstance(translated_items, list) or len(translated_items) > _MAX_ITEMS:
        raise DocumentComparisonError("译文内容清单无效")
    if not all(isinstance(item, dict) for item in translated_items):
        raise DocumentComparisonError("译文内容清单必须只包含对象")
    _reject_private_fields(translated_items)

    source_ids = [_safe_identifier(item.get("source_id"), "source_id") for item in translated_items]
    if len(source_ids) != len(set(source_ids)):
        raise DocumentComparisonError("对比数据包含重复 source_id")
    public_ids = {source_id: _public_identifier(source_id) for source_id in source_ids}
    if len(set(public_ids.values())) != len(public_ids):
        raise DocumentComparisonError("对比数据投影后包含重复 source_id")
    units: list[dict[str, Any]] = []
    seen_ids: set[str] = set(source_ids)
    max_page = 0
    for order, item in enumerate(translated_items):
        source_id = source_ids[order]
        for alias in ("id", "translated_source_id"):
            if alias in item and item[alias] != source_id:
                raise DocumentComparisonError("译文 source_id 与来源不一致")
        status = item.get("translation_status")
        if status not in _STATUSES:
            raise DocumentComparisonError("翻译状态无效或尚未终结")
        page_idx = item.get("page_idx", 0)
        story_index = item.get("story_index", order)
        if type(page_idx) is not int or page_idx < 0 or type(story_index) is not int or story_index < 0:
            raise DocumentComparisonError("来源页码或故事顺序无效")
        max_page = max(max_page, page_idx)
        anchor = _safe_anchor(item.get("source_anchor"))
        kind = item.get("type")
        if item.get("translatable") is False and status != "skipped":
            raise DocumentComparisonError("不可翻译内容必须保持跳过状态")
        if kind in {"equation", "image"} and status != "skipped":
            raise DocumentComparisonError("公式和图片必须保持跳过状态")
        structured: dict[str, Any] = {"source_anchor": anchor, "story_index": story_index}
        asset_ref = ""
        translated_content = ""
        warnings = _warning(status)

        if kind == "text":
            source_content = _safe_text(item.get("text"), "来源文本")
            level = item.get("text_level")
            role = item.get("role")
            story_kind = item.get("story_kind")
            if role == "caption":
                unit_type = "caption"
            elif role in {"footnote", "endnote"}:
                unit_type = "footnote"
            else:
                unit_type = "title" if type(level) is int and 1 <= level <= 9 else "paragraph"
            if unit_type == "title":
                structured["level"] = level
            if story_kind is not None:
                structured["story_kind"] = _safe_text(story_kind, "故事类型", allow_empty=False)
            associated = item.get("associated_source_id")
            if associated is not None:
                associated = _safe_identifier(associated, "关联 source_id")
                if role == "caption" and associated not in public_ids:
                    raise DocumentComparisonError("图注关联 source_id 与来源不一致")
                structured["associated_source_id"] = public_ids.get(
                    associated, _public_identifier(associated)
                )
                structured["association_kind"] = (
                    "content_unit" if associated in public_ids else "story_reference"
                )
            if status == "success":
                translated_content = _safe_text(item.get("translated_text"), "译文文本", allow_empty=False)
        elif kind == "table":
            unit_type = "table"
            source_rows = _source_rows(item, seen_ids)
            structured["source_rows"] = source_rows
            source_content = "\n".join("\t".join(row) for row in source_rows)
            if status != "success" and any(
                key.startswith("table_translation_") for key in item
            ):
                raise DocumentComparisonError("非成功表格不能包含部分翻译元数据")
            if status == "success":
                translated_rows = _translated_rows(
                    item.get("translated_table_body"), source_rows
                )
                structured["translated_rows"] = translated_rows
                partial = _table_partial_metadata(
                    item, source_rows, translated_rows
                )
                if partial is not None:
                    success_count, fallback_count = partial
                    structured.update({
                        "translation_partial": True,
                        "success_cell_count": success_count,
                        "fallback_cell_count": fallback_count,
                    })
                    warnings = [
                        f"表格有 {fallback_count} 个单元格未翻译，已保留原文"
                    ]
        elif kind == "equation":
            unit_type = "equation"
            source_content = _safe_text(item.get("formula_text"), "公式显示文本", allow_empty=False)
            equation_index = anchor.get("equation_index")
            structured["formula"] = {
                "equation_index": equation_index, "display_text": source_content,
            } if type(equation_index) is int else {"display_text": source_content}
        elif kind == "image":
            unit_type = "image"
            source_content = ""
            asset_ref, image = _asset(item.get("image_ref"))
            structured["image"] = image
        else:
            raise DocumentComparisonError("内容清单项目类型无效")

        units.append({
            "id": public_ids[source_id],
            "type": unit_type,
            "order": story_index,
            "source_pages": [page_idx + 1],
            "bbox": [0.0, float(story_index), 1.0, float(story_index + 1)],
            "source_content": source_content,
            "translated_content": translated_content,
            "translation_status": status,
            "warnings": warnings,
            "asset_ref": asset_ref,
            "structured_content": structured,
        })

    units.sort(key=lambda unit: (unit["source_pages"], unit["order"], unit["id"]))
    manifest = {
        "schema_version": DOCUMENT_COMPARISON_SCHEMA_VERSION,
        "engine": engine,
        "pipeline_version": pipeline_version,
        "source_kind": source_kind,
        "page_count": max_page + 1,
        "failed_pages": [],
        "units": units,
    }
    encoded = (
        json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    if len(encoded) > MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES:
        raise DocumentComparisonError("对比清单超过安全发布大小上限")
    return manifest


__all__ = [
    "DOCUMENT_CONTENT_LIST_PIPELINE_VERSION",
    "MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES",
    "DocumentComparisonError",
    "build_document_comparison_manifest",
]
