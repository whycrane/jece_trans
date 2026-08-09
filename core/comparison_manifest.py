"""Sanitized, read-only projection for PDF source/translation comparison."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from core.document_ir import DocumentIR


COMPARISON_SCHEMA_VERSION = 1


class ComparisonManifestError(ValueError):
    """A comparison manifest cannot be safely created or published."""


def _relative_asset_ref(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    candidate = Path(value)
    if candidate.is_absolute() or ".." in candidate.parts:
        return ""
    return candidate.as_posix()


def _string_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []


_SAFE_WARNINGS = {
    "翻译失败", "翻译已跳过", "翻译尚未完成", "翻译状态未知", "译文内容无效，未发布译文",
    "表格译文无效，未发布译文", "附属文本翻译未成功，已保留原文对照",
    "附属文本翻译状态无效，未发布译文", "原始图片资源不可用或不在受信目录内",
    "本页未提取到有效内容，当前显示原始页面，未翻译",
}


def _safe_warnings(value: Any) -> list[str]:
    return [item for item in _string_list(value) if item in _SAFE_WARNINGS]


def _safe_upstream_commit(value: Any) -> str:
    candidate = str(value or "")
    return candidate if re.fullmatch(r"[0-9a-f]{7,64}", candidate) else ""


def _safe_status(value: Any) -> str:
    return value if isinstance(value, str) and value in {"success", "failed", "skipped", "pending", "unknown"} else "unknown"


def _rows(value: Any) -> list[list[str]]:
    if not isinstance(value, list):
        return []
    return [[str(cell) for cell in row] for row in value if isinstance(row, list)]


def _bbox(value: Any, *, label: str) -> list[float]:
    if not isinstance(value, list) or len(value) != 4:
        raise ComparisonManifestError(f"{label}必须是四个有限数值")
    result: list[float] = []
    for component in value:
        if type(component) not in (int, float) or not math.isfinite(float(component)):
            raise ComparisonManifestError(f"{label}必须是四个有限数值")
        result.append(float(component))
    return result


def _structured_content(block, *, page_count: int) -> dict[str, Any]:
    source = block.structured_content if isinstance(block.structured_content, dict) else {}
    output: dict[str, Any] = {}
    if isinstance(source.get("level"), int):
        output["level"] = min(9, max(1, source["level"]))
    for field in ("source_stable_ids", "source_page_indices"):
        values = source.get(field)
        if values is None:
            continue
        if not isinstance(values, list):
            raise ComparisonManifestError("对比清单结构字段无效")
        if field == "source_page_indices":
            if not values or any(type(value) is not int or not 0 <= value < page_count for value in values):
                raise ComparisonManifestError("对比清单来源页码无效")
        elif not all(isinstance(value, str) for value in values):
            raise ComparisonManifestError("对比清单稳定标识无效")
        output[field] = list(values)
    if isinstance(source.get("source_bboxes"), list):
        output["source_bboxes"] = [None if value is None else _bbox(value, label="对比清单来源坐标") for value in source["source_bboxes"]]
        pages = output.get("source_page_indices")
        if isinstance(pages, list) and len(output["source_bboxes"]) != len(pages):
            raise ComparisonManifestError("对比清单来源坐标与页码数量不一致")
    elif source.get("source_bboxes") is not None:
        raise ComparisonManifestError("对比清单来源坐标无效")
    for field in ("source_rows", "translated_rows"):
        rows = _rows(source.get(field))
        if rows:
            output[field] = rows
    for source_field in ("caption", "footnote"):
        translated_field = f"translated_{source_field}"
        source_values = source.get(source_field)
        translated_values = source.get(translated_field)
        if source_values is not None:
            if not isinstance(source_values, list) or not all(isinstance(value, str) for value in source_values):
                raise ComparisonManifestError("对比清单附属文本无效")
            output[source_field] = list(source_values)
        if translated_values is not None:
            if (
                not isinstance(source_values, list)
                or not isinstance(translated_values, list)
                or len(translated_values) != len(source_values)
                or not all(isinstance(value, str) for value in translated_values)
            ):
                raise ComparisonManifestError("对比清单附属译文与原文不一致")
            output[translated_field] = list(translated_values)
    if source.get("unparsed_page") is True:
        output["unparsed_page"] = True
    return output


def _source_pages(block, structured: dict[str, Any]) -> list[int]:
    pages = structured.get("source_page_indices")
    if isinstance(pages, list) and pages:
        return sorted(dict.fromkeys(page + 1 for page in pages if type(page) is int and page >= 0))
    return [block.page + 1] if type(block.page) is int and block.page >= 0 else []


def build_pdf_comparison_manifest(ir: DocumentIR, *, upstream_commit: str) -> dict:
    """Return a JSON-serializable, path-free PDF comparison manifest."""
    if not isinstance(ir, DocumentIR):
        raise ComparisonManifestError("对比数据必须来自有效的文档中间表示")
    if type(ir.page_count) is not int or ir.page_count < 0:
        raise ComparisonManifestError("对比清单页数无效")
    units = []
    for block in sorted(ir.blocks, key=lambda value: (value.page, value.order, value.id)):
        if type(block.page) is not int or not 0 <= block.page < ir.page_count:
            raise ComparisonManifestError("对比清单来源页码无效")
        structured = _structured_content(block, page_count=ir.page_count)
        translation_status = _safe_status(block.translation_status)
        translated = block.translation if translation_status == "success" and isinstance(block.translation, str) else ""
        units.append({
            "id": str(block.id), "type": str(block.type), "order": int(block.order),
            "source_pages": _source_pages(block, structured),
            "bbox": _bbox(block.bbox, label="对比清单坐标"),
            "source_content": str(block.source_content or ""),
            "translated_content": translated,
            "translation_status": translation_status,
            "warnings": _safe_warnings(block.warnings),
            "asset_ref": _relative_asset_ref(block.asset_ref),
            "structured_content": structured,
        })
    failed_pages = [page.index + 1 for page in ir.pages if page.parse_status == "failed"]
    try:
        return {
        "schema_version": COMPARISON_SCHEMA_VERSION, "engine": "pdf_trans",
        "upstream_commit": _safe_upstream_commit(upstream_commit), "source_kind": "pdf",
        "page_count": int(ir.page_count), "failed_pages": failed_pages, "units": units,
        }
    except (TypeError, ValueError) as exc:
        raise ComparisonManifestError("对比清单数据无效") from exc


def write_comparison_manifest(path: Path, manifest: dict) -> Path:
    """Atomically write a manifest into one already-existing version directory."""
    destination = Path(path)
    parent = destination.parent
    if not isinstance(manifest, dict):
        raise ComparisonManifestError("对比清单必须是对象")
    try:
        if ".." in destination.parts:
            raise ComparisonManifestError("对比清单目标路径无效")
        if not parent.exists() or not parent.is_dir() or parent.is_symlink():
            raise ComparisonManifestError("对比清单版本目录不存在或不可用")
        if destination.exists() and (destination.is_symlink() or not destination.is_file()):
            raise ComparisonManifestError("对比清单目标不能是符号链接")
        encoded = (json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    except ComparisonManifestError:
        raise
    except (TypeError, ValueError, OSError) as exc:
        raise ComparisonManifestError("对比清单无法安全序列化") from exc
    temporary: Path | None = None
    descriptor: int | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=parent)
        temporary = Path(temporary_name)
        handle = os.fdopen(descriptor, "wb")
        descriptor = None
        with handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        temporary = None
        try:
            directory_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
        return destination
    except ComparisonManifestError:
        raise
    except OSError as exc:
        raise ComparisonManifestError("对比清单写入失败") from exc
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
