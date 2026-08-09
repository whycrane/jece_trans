"""Deterministic PDF delivery projection for authoritative ``pdf_trans`` data.

This module deliberately has no model or task-queue dependency.  It turns the
already translated content list into the compatibility ``DocumentIR`` used by
the existing JCEC exporters.
"""
from __future__ import annotations

import hashlib
import json
import math
import copy
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import fitz

from core.document_ir import BlockIR, DocumentIR, PageIR


FALLBACK_PAGE_TEXT = "本页未提取到有效内容，当前显示原始页面，未翻译"
_TRANSLATION_FIELDS = {
    "translation_status", "translation_error", "translated_text",
    "translated_table_body", "auxiliary_translation",
    "table_translation_partial", "table_translation_success_cell_count",
    "table_translation_fallback_cell_count", "table_translation_fallbacks",
}
_AUXILIARY_FIELDS = {
    "table": (("table_caption", "translated_table_caption"), ("table_footnote", "translated_table_footnote")),
    "image": (("image_caption", "translated_image_caption"), ("image_footnote", "translated_image_footnote")),
    "chart": (("chart_caption", "translated_chart_caption"), ("chart_footnote", "translated_chart_footnote")),
}


class DeliveryProjectionError(ValueError):
    """Input is invalid for safe, deterministic delivery projection."""


def _safe_json_list(path: Path, label: str) -> list[dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DeliveryProjectionError(f"无法读取{label}，请重新生成任务产物") from exc
    if not isinstance(value, list):
        raise DeliveryProjectionError(f"{label}的 JSON 顶层必须是数组")
    if not all(isinstance(item, dict) for item in value):
        raise DeliveryProjectionError(f"{label}必须只包含对象")
    return value


def _pdf_pages(source_pdf: Path) -> list[PageIR]:
    try:
        document = fitz.open(source_pdf)
        try:
            if document.needs_pass:
                raise DeliveryProjectionError("PDF受密码保护，无法生成交付数据")
            return [PageIR(index, float(page.rect.width), float(page.rect.height)) for index, page in enumerate(document)]
        finally:
            document.close()
    except DeliveryProjectionError:
        raise
    except Exception as exc:
        raise DeliveryProjectionError("无法读取源 PDF 页信息") from exc


def _valid_int(value: Any) -> bool:
    return type(value) is int


def _validate_bbox(value: Any, *, page_count: int, label: str) -> list[float] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise DeliveryProjectionError(f"{label}的 bbox 必须是四个数值")
    result: list[float] = []
    for component in value:
        if type(component) not in (int, float) or not math.isfinite(float(component)):
            raise DeliveryProjectionError(f"{label}的 bbox 必须是有限数值")
        result.append(float(component))
    return result


def _validate_item(item: dict[str, Any], *, page_count: int, label: str) -> None:
    item_type = item.get("type")
    if not isinstance(item_type, str) or not item_type:
        raise DeliveryProjectionError(f"{label}缺少有效 type")
    page_idx = item.get("page_idx")
    if page_idx is not None:
        if not _valid_int(page_idx) or not 0 <= page_idx < page_count:
            raise DeliveryProjectionError(f"{label}的 page_idx 超出源 PDF 范围")
    _validate_bbox(item.get("bbox"), page_count=page_count, label=label)
    if "text_level" in item and (not _valid_int(item["text_level"]) or not 1 <= item["text_level"] <= 9):
        raise DeliveryProjectionError(f"{label}的 text_level 无效")
    pages = item.get("source_page_indices")
    if pages is not None:
        if not isinstance(pages, list) or not pages or any(not _valid_int(page) or not 0 <= page < page_count for page in pages):
            raise DeliveryProjectionError(f"{label}的 source_page_indices 无效")
    source_bboxes = item.get("source_bboxes")
    if source_bboxes is not None:
        if not isinstance(source_bboxes, list):
            raise DeliveryProjectionError(f"{label}的 source_bboxes 无效")
        if pages is not None and len(source_bboxes) != len(pages):
            raise DeliveryProjectionError(f"{label}的 source_bboxes 与页码数量不一致")
        for bbox in source_bboxes:
            _validate_bbox(bbox, page_count=page_count, label=label)


def _source_value(item: dict[str, Any]) -> str:
    item_type = item.get("type")
    if item_type in {"text", "equation"}:
        value = item.get("text", "")
    elif item_type == "table":
        value = item.get("table_body", "")
    elif item_type in {"image", "chart"}:
        value = item.get("img_path", "")
    else:
        value = item.get("text", "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DeliveryProjectionError("content list 的源内容必须是字符串")
    return value


def _filtered_by_normalizer(item: dict[str, Any]) -> bool:
    """Mirror the fixed upstream cleaner so candidate indexes remain auditable."""
    if item.get("type") in {"header", "footer", "page_number"}:
        return True
    return item.get("type") == "text" and isinstance(item.get("text"), str) and not item["text"].strip()


def _same_normalized_source(source: dict[str, Any], normalized: dict[str, Any]) -> bool:
    """The current cleaner only filters entries; it never rewrites surviving ones."""
    return source == normalized


def _identity_signature(item: dict[str, Any]) -> str:
    """Use only upstream identity fields, never translated or diagnostic fields."""
    identity = {
        key: value
        for key, value in item.items()
        if key not in _TRANSLATION_FIELDS and not key.startswith("translated_")
    }
    try:
        encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise DeliveryProjectionError("content list 包含不可序列化的身份字段") from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _stable_source_id(index: int, item: dict[str, Any]) -> str:
    payload = {"index": index, "type": item.get("type"), "page_idx": item.get("page_idx"), "bbox": item.get("bbox"), "content": _source_value(item)}
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return f"pdf-source-{index:06d}-{digest[:24]}"


def _candidate_chains(source: list[dict[str, Any]], candidates: list[dict[str, Any]], page_count: int) -> list[list[int]]:
    successor: dict[int, int] = {}
    predecessor: dict[int, int] = {}
    for position, candidate in enumerate(candidates):
        previous = candidate.get("previous_index")
        following = candidate.get("next_index")
        if not _valid_int(previous) or not _valid_int(following):
            raise DeliveryProjectionError("跨页候选索引必须是整数")
        if not (0 <= previous < len(source) and 0 <= following < len(source)):
            raise DeliveryProjectionError("跨页候选索引越界")
        if following != previous + 1:
            raise DeliveryProjectionError("跨页候选必须连接相邻原始项")
        if previous in successor or following in predecessor:
            raise DeliveryProjectionError("跨页候选存在歧义或重复")
        left, right = source[previous], source[following]
        if left.get("type") != "text" or right.get("type") != "text":
            raise DeliveryProjectionError("跨页候选只能连接文本项")
        _validate_item(left, page_count=page_count, label="原始 content list")
        _validate_item(right, page_count=page_count, label="原始 content list")
        if left.get("page_idx") is None or right.get("page_idx") != left["page_idx"] + 1:
            raise DeliveryProjectionError("跨页候选页面必须连续")
        successor[previous] = following
        predecessor[following] = previous
    chains: list[list[int]] = []
    visited_edges: set[tuple[int, int]] = set()
    for start in sorted(index for index in successor if index not in predecessor):
        chain = [start]
        while chain[-1] in successor:
            next_index = successor[chain[-1]]
            edge = (chain[-1], next_index)
            if edge in visited_edges or next_index in chain:
                raise DeliveryProjectionError("跨页候选形成环")
            visited_edges.add(edge)
            chain.append(next_index)
        chains.append(chain)
    if len(visited_edges) != len(successor):
        raise DeliveryProjectionError("跨页候选形成环")
    return chains


def _expected_unit_indexes(source_count: int, chains: list[list[int]]) -> list[list[int]]:
    by_start = {chain[0]: chain for chain in chains}
    removed = {index for chain in chains for index in chain[1:]}
    result: list[list[int]] = []
    for index in range(source_count):
        if index in by_start:
            result.append(by_start[index])
        elif index not in removed:
            result.append([index])
    return result


def build_pdf_source_map(
    *,
    source_pdf: Path,
    source_content_list: Path,
    normalized_content_list: Path,
    candidates_path: Path,
) -> dict:
    """Create stable source IDs and preserve every verified cross-page edge."""
    pages = _pdf_pages(source_pdf)
    source = _safe_json_list(source_content_list, "原始 content list")
    normalized = _safe_json_list(normalized_content_list, "规范化 content list")
    candidates = _safe_json_list(candidates_path, "跨页候选")
    for index, item in enumerate(source):
        _validate_item(item, page_count=len(pages), label=f"原始 content list 第 {index + 1} 项")
    for index, item in enumerate(normalized):
        _validate_item(item, page_count=len(pages), label=f"规范化 content list 第 {index + 1} 项")
    # Candidates are generated from pdf_trans's cleaned list.  Keep their
    # indexes in that coordinate space and convert every edge back to its raw
    # original index before emitting source IDs.
    cleaned_original_indexes = [index for index, item in enumerate(source) if not _filtered_by_normalizer(item)]
    cleaned_source = [source[index] for index in cleaned_original_indexes]
    chains = _candidate_chains(cleaned_source, candidates, len(pages))
    expected = _expected_unit_indexes(len(cleaned_source), chains)
    if len(expected) != len(normalized):
        raise DeliveryProjectionError("规范化 content list 与跨页候选数量不一致")

    source_records = []
    for index, item in enumerate(source):
        source_records.append({
            "source_id": _stable_source_id(index, item), "original_index": index,
            "type": item["type"], "page_idx": item.get("page_idx"),
            "bbox": _validate_bbox(item.get("bbox"), page_count=len(pages), label="原始 content list") or [],
            "source_content": _source_value(item), "asset_ref": item.get("img_path", "") if item.get("type") in {"image", "chart"} else "",
        })

    units = []
    for normalized_index, (item, original_indexes) in enumerate(zip(normalized, expected)):
        first = cleaned_source[original_indexes[0]]
        if item.get("type") != first.get("type"):
            raise DeliveryProjectionError("规范化 content list 与原始类型不一致")
        expected_pages = [cleaned_source[index].get("page_idx") for index in original_indexes]
        if any(page is None for page in expected_pages):
            raise DeliveryProjectionError("原始 content list 缺少有效 page_idx")
        actual_pages = item.get("source_page_indices")
        if len(original_indexes) > 1:
            expected_merged = copy.deepcopy(first)
            expected_text = expected_merged.get("text", "")
            for source_index in original_indexes[1:]:
                expected_text = expected_text.rstrip() + " " + cleaned_source[source_index].get("text", "").lstrip()
            expected_merged.update({
                "text": expected_text,
                "source_page_indices": expected_pages,
                "source_bboxes": [cleaned_source[index].get("bbox") for index in original_indexes],
                "merged_cross_page": True,
            })
            if actual_pages != expected_pages or item.get("merged_cross_page") is not True:
                raise DeliveryProjectionError("规范化 content list 的跨页映射不一致")
            if item != expected_merged:
                raise DeliveryProjectionError("规范化 content list 的跨页坐标不一致")
        elif actual_pages is not None and actual_pages != expected_pages:
            raise DeliveryProjectionError("规范化 content list 的来源页不一致")
        elif not _same_normalized_source(first, item):
            raise DeliveryProjectionError("规范化 content list 与原始内容不一致")
        raw_original_indexes = [cleaned_original_indexes[index] for index in original_indexes]
        source_ids = [source_records[index]["source_id"] for index in raw_original_indexes]
        unit_payload = {
            "normalized_index": normalized_index, "original_indices": raw_original_indexes,
            "source_ids": source_ids, "type": item["type"],
            "source_page_indices": actual_pages or expected_pages,
            "source_bboxes": item.get("source_bboxes") or [cleaned_source[index].get("bbox") for index in original_indexes],
            "page_idx": item.get("page_idx", expected_pages[0]),
            "bbox": _validate_bbox(item.get("bbox"), page_count=len(pages), label="规范化 content list") or [],
            "source_content": _source_value(item), "asset_ref": item.get("img_path", "") if item.get("type") in {"image", "chart"} else "",
            "identity_signature": _identity_signature(item),
            "text_level": item.get("text_level"),
        }
        unit_digest = hashlib.sha256(json.dumps({"index": normalized_index, "ids": source_ids}, sort_keys=True).encode("utf-8")).hexdigest()[:20]
        unit_payload["unit_id"] = f"pdf-unit-{normalized_index:06d}-{unit_digest}"
        units.append(unit_payload)
    return {"schema_version": 1, "source_kind": "pdf", "page_count": len(pages), "sources": source_records, "units": units}


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[tuple[str, int, int]]] = []
        self._current: list[tuple[str, int, int]] | None = None
        self._cell: list[str] | None = None
        self._rowspan = 1
        self._colspan = 1
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip_depth += 1
        elif self._skip_depth:
            return
        elif tag == "tr":
            self._current = []
        elif tag in {"td", "th"} and self._current is not None:
            values = dict(attrs)
            self._cell = []
            self._rowspan = _span(values.get("rowspan"))
            self._colspan = _span(values.get("colspan"))

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in {"script", "style"} and self._skip_depth:
            self._skip_depth -= 1
        elif self._skip_depth:
            return
        elif tag in {"td", "th"} and self._cell is not None and self._current is not None:
            self._current.append(("".join(self._cell).strip(), self._rowspan, self._colspan))
            self._cell = None
        elif tag == "tr" and self._current is not None:
            self.rows.append(self._current)
            self._current = None

    def handle_data(self, data: str):
        if self._cell is not None and not self._skip_depth:
            self._cell.append(data)


def _span(value: Any) -> int:
    try:
        return min(100, max(1, int(str(value))))
    except (TypeError, ValueError):
        return 1


def _table_rows(value: Any) -> list[list[str]]:
    if not isinstance(value, str) or not value.strip():
        return []
    parser = _TableParser()
    try:
        parser.feed(value)
        parser.close()
    except Exception:
        return []
    rows: list[list[str]] = []
    active: dict[int, tuple[str, int]] = {}
    for source_row in parser.rows:
        row: list[str] = []
        column = 0
        for value, rowspan, colspan in source_row:
            while column in active:
                text, remaining = active[column]
                row.append(text)
                if remaining <= 1:
                    del active[column]
                else:
                    active[column] = (text, remaining - 1)
                column += 1
            for _ in range(colspan):
                row.append(value)
                if rowspan > 1:
                    active[column] = (value, rowspan - 1)
                column += 1
        while column in active:
            text, remaining = active[column]
            row.append(text)
            if remaining <= 1:
                del active[column]
            else:
                active[column] = (text, remaining - 1)
            column += 1
        rows.append(row)
    return rows


def _safe_asset_ref(asset_root: Path, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    candidate = Path(value)
    if candidate.is_absolute() or ".." in candidate.parts:
        return ""
    try:
        if asset_root.is_symlink():
            return ""
        root = asset_root.resolve(strict=True)
        if not root.is_dir():
            return ""
        current = root
        for part in candidate.parts:
            current = current / part
            if current.is_symlink():
                return ""
        resolved = (root / candidate).resolve(strict=True)
        if root not in resolved.parents or not resolved.is_file():
            return ""
    except OSError:
        return ""
    return candidate.as_posix()


def _translated_auxiliary(item: dict[str, Any], item_type: str) -> tuple[dict[str, list[str]], list[str]]:
    result: dict[str, list[str]] = {}
    warnings: list[str] = []
    state = item.get("auxiliary_translation")
    state = state if isinstance(state, dict) else {}
    for source_field, translated_field in _AUXILIARY_FIELDS.get(item_type, ()):
        source_values = item.get(source_field)
        if not isinstance(source_values, list):
            continue
        source_clean = [value if isinstance(value, str) else "" for value in source_values]
        if len(source_clean) != len(source_values) or any(not isinstance(value, str) for value in source_values):
            warnings.append("附属文本源内容无效，已保留安全空位")
        result[source_field.removeprefix(f"{item_type}_")] = source_clean
        entries = state.get(source_field)
        translated_values = item.get(translated_field)
        translated: list[str] = []
        if isinstance(entries, list) and isinstance(translated_values, list) and len(entries) == len(source_values) == len(translated_values):
            for entry, value in zip(entries, translated_values):
                if isinstance(entry, dict) and entry.get("translation_status") == "success" and isinstance(value, str):
                    translated.append(value)
                else:
                    translated.append("")
                    if isinstance(entry, dict):
                        warnings.append("附属文本翻译未成功，已保留原文对照")
                    else:
                        warnings.append("附属文本翻译状态无效，未发布译文")
        elif source_values:
            translated = [""] * len(source_values)
            if entries is not None or translated_values is not None:
                warnings.append("附属文本翻译状态无效，未发布译文")
        result[f"translated_{source_field.removeprefix(f'{item_type}_')}"] = translated
    return result, list(dict.fromkeys(warnings))


def _status_warning(status: Any) -> str | None:
    if status == "success":
        return None
    if status == "failed":
        return "翻译失败"
    if status == "skipped":
        return "翻译已跳过"
    if status == "pending":
        return "翻译尚未完成"
    return "翻译状态未知"


def _safe_status(value: Any) -> str:
    return value if isinstance(value, str) and value in {"success", "failed", "skipped", "pending", "unknown"} else "unknown"


def _unit_pages(unit: dict[str, Any], page_count: int) -> list[int]:
    value = unit.get("source_page_indices")
    if isinstance(value, list) and value and all(_valid_int(item) and 0 <= item < page_count for item in value):
        return value
    page_idx = unit.get("page_idx")
    if _valid_int(page_idx) and 0 <= page_idx < page_count:
        return [page_idx]
    raise DeliveryProjectionError("源映射缺少有效来源页")


def project_pdf_delivery(
    *,
    source_pdf: Path,
    source_hash: str,
    translated_items: list[dict],
    source_map: dict,
    asset_root: Path,
) -> DocumentIR:
    """Build a derived export/read model after translation has completed."""
    if not isinstance(translated_items, list) or not all(isinstance(item, dict) for item in translated_items):
        raise DeliveryProjectionError("权威译文 content list 必须是对象数组")
    if not isinstance(source_map, dict) or not isinstance(source_map.get("units"), list):
        raise DeliveryProjectionError("源映射格式无效")
    pages = _pdf_pages(source_pdf)
    units = source_map["units"]
    if len(units) != len(translated_items):
        raise DeliveryProjectionError("权威译文与源映射的对象数量不一致")
    blocks: list[BlockIR] = []
    for index, (item, unit) in enumerate(zip(translated_items, units)):
        if not isinstance(unit, dict) or item.get("type") != unit.get("type"):
            raise DeliveryProjectionError("权威译文与源映射的类型不一致")
        _validate_item(item, page_count=len(pages), label="权威译文 content list")
        if _identity_signature(item) != unit.get("identity_signature"):
            raise DeliveryProjectionError("权威译文与源映射的身份字段不一致")
        page_indices = _unit_pages(unit, len(pages))
        item_type = item["type"]
        status = "success" if item_type == "equation" and "translation_status" not in item else _safe_status(item.get("translation_status"))
        warnings: list[str] = []
        status_warning = _status_warning(status)
        if status_warning and item_type in {"text", "table", "equation"}:
            warnings.append(status_warning)
        structured: dict[str, Any] = {
            "source_stable_ids": list(unit.get("source_ids") or []),
            "source_page_indices": page_indices,
            "source_bboxes": list(unit.get("source_bboxes") or []),
        }
        source_content = str(unit.get("source_content") or "")
        translation = ""
        asset_ref = ""
        block_type = "paragraph"
        if item_type == "text":
            block_type = "title" if item.get("text_level") is not None else "paragraph"
            if block_type == "title":
                structured["level"] = item.get("text_level")
            if status == "success" and isinstance(item.get("translated_text"), str):
                translation = item["translated_text"]
            elif status == "success":
                warnings.append("译文内容无效，未发布译文")
        elif item_type == "table":
            block_type = "table"
            source_rows = _table_rows(source_content)
            translated_rows = _table_rows(item.get("translated_table_body")) if status == "success" else []
            structured.update({"source_rows": source_rows, "translated_rows": translated_rows})
            auxiliary, auxiliary_warnings = _translated_auxiliary(item, "table")
            structured.update(auxiliary)
            warnings.extend(auxiliary_warnings)
            if status == "success" and not isinstance(item.get("translated_table_body"), str):
                warnings.append("表格译文无效，未发布译文")
            source_content = "\n".join(" | ".join(row) for row in source_rows)
            translation = "\n".join(" | ".join(row) for row in translated_rows) if status == "success" else ""
        elif item_type in {"image", "chart"}:
            block_type = "figure" if item_type == "image" else "chart"
            asset_ref = _safe_asset_ref(asset_root, unit.get("asset_ref"))
            if unit.get("asset_ref") and not asset_ref:
                warnings.append("原始图片资源不可用或不在受信目录内")
            auxiliary, auxiliary_warnings = _translated_auxiliary(item, item_type)
            structured.update(auxiliary)
            warnings.extend(auxiliary_warnings)
            source_content = ""
        elif item_type == "equation":
            block_type = "equation"
            if status == "success":
                # Formulas are protected, non-linguistic structures.  Even a
                # malformed content list must not replace the exact source
                # formula with an unverified translated_text field.
                translation = source_content
        else:
            block_type = "paragraph"
            if status == "success" and isinstance(item.get("translated_text"), str):
                translation = item["translated_text"]
        block = BlockIR(
            id=str(unit.get("unit_id") or f"pdf-unit-{index:06d}"), type=block_type,
            page=page_indices[0], order=index,
            bbox=list(unit.get("bbox") or [0, 0, 0, 0]), source="pdf-trans",
            source_content=source_content, structured_content=structured,
            asset_ref=asset_ref, warnings=list(dict.fromkeys(warnings)), translation=translation,
            translation_status=status, final_source="pdf-trans",
            coordinate_space="native",
        )
        blocks.append(block)
    covered_pages = {
        page for block in blocks for page in block.structured_content.get("source_page_indices", [])
        if block.source_content or block.type in {"table", "figure", "chart", "equation"}
    }
    for page in pages:
        if page.index in covered_pages:
            continue
        page.parse_status = "failed"
        page.translation_disposition = "parse_failed"
        page.warnings = list(dict.fromkeys([*page.warnings, FALLBACK_PAGE_TEXT]))
        blocks.append(BlockIR(
            id=f"pdf-fallback-page-{page.index + 1}", type="paragraph", page=page.index,
            order=10_000_000 + page.index, bbox=[0, 0, page.width, page.height], source="pdf-trans",
            source_content=FALLBACK_PAGE_TEXT, structured_content={"unparsed_page": True, "source_page_indices": [page.index], "source_stable_ids": []},
            warnings=[FALLBACK_PAGE_TEXT], translation="", translation_status="failed", final_source="pdf-trans",
            coordinate_space="native",
        ))
    blocks.sort(key=lambda block: (block.page, block.order, block.id))
    return DocumentIR(
        parser_name="pdf-trans", parser_version="1", source_hash=str(source_hash), page_count=len(pages),
        pages=pages, blocks=blocks, stage_versions={"delivery_projection": "pdf-trans"},
    )
