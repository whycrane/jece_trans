"""Translate local DOCX/DOC content lists through the vendored PDF kernel.

The PDF kernel owns formula and table-cell protection. This adapter adds the
existing engineering-token protection before submission and validates its
restoration after completion. The caller's canonical result is published only
after the completed list has been checked against immutable local structure.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Protocol

from pdf_trans.errors import TranslationContentError, sanitize_error_detail
from pdf_trans.translation import TranslationStats, translate_content_list_file
from core.engineering_protection import (
    ProtectedText as EngineeringProtectedText,
    protect_engineering_text,
    restore_engineering_text,
    validate_placeholders,
)


ProgressCallback = Callable[[str, int, int], None]
CancelledCallback = Callable[[], bool]
_TEXT_TYPES = frozenset({"text", "title", "heading"})
_KNOWN_STATUSES = frozenset({"success", "failed", "fallback", "skipped", "unknown"})
_AUXILIARY_FIELDS = {
    "table": (("table_caption", "translated_table_caption"), ("table_footnote", "translated_table_footnote")),
    "image": (("image_caption", "translated_image_caption"), ("image_footnote", "translated_image_footnote")),
    "chart": (("chart_caption", "translated_chart_caption"), ("chart_footnote", "translated_chart_footnote")),
}
_DYNAMIC_TABLE_FIELDS = (
    "translated_table_body",
    "translation_status",
    "translation_error",
    "table_translation_partial",
    "table_translation_success_cell_count",
    "table_translation_fallback_cell_count",
    "table_translation_fallbacks",
)
_SOURCE_RESULT_FIELDS = (
    "translated_text",
    "translated_table_body",
    "translation_error",
    *_DYNAMIC_TABLE_FIELDS,
)
_FORMULA_LITERAL = re.compile(r"\$\$.*?\$\$|\$[^$\n]+\$", re.DOTALL)
_ProtectionKey = tuple[int, str, int | None]
_TABLE_CELL_CONTENT = re.compile(r"<(td|th)>(.*?)</\1>", re.DOTALL | re.IGNORECASE)
_MAX_CONTENT_LIST_BYTES = 16 * 1024 * 1024
_MAX_CONTENT_LIST_ITEMS = 100_000
_MAX_CONTENT_LIST_NODES = 1_000_000
_MAX_CONTENT_LIST_DEPTH = 64


class TextTranslator(Protocol):
    def translate(self, text: str, *, response_format: dict[str, Any] | None = None) -> str:
        ...


@dataclass(frozen=True)
class ContentListTranslationStats:
    """Bounded, serialisable counts for a completed local content list."""

    total_count: int
    translated_unit_count: int
    success_count: int
    failed_count: int
    skipped_count: int
    fallback_count: int
    equation_count: int
    table_count: int
    table_failed_count: int
    auxiliary_count: int
    model_call_count: int


@dataclass(frozen=True)
class ContentListTranslationResult:
    source_path: Path
    translated_path: Path
    stats: ContentListTranslationStats
    kernel_stats: TranslationStats


@dataclass(frozen=True)
class _TableEngineeringProtection:
    cells: tuple[EngineeringProtectedText, ...]


_ProtectionValue = EngineeringProtectedText | _TableEngineeringProtection


class _TableShapeParser(HTMLParser):
    """Accept the deliberately small table markup emitted by the DOCX adapter."""

    _TABLE_GROUPS = frozenset({"thead", "tbody", "tfoot"})
    _ALLOWED_TAGS = frozenset({"table", "thead", "tbody", "tfoot", "tr", "td", "th"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.rows: list[int] = []
        self._stack: list[str] = []
        self._saw_table = False
        self._closed_table = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in self._ALLOWED_TAGS or attrs:
            raise ValueError("包含不受支持的表格标记")
        if not self._stack:
            if tag != "table" or self._saw_table:
                raise ValueError("表格必须只有一个根 table 标签")
            self._saw_table = True
        else:
            parent = self._stack[-1]
            if tag == "table":
                raise ValueError("不支持嵌套表格")
            if tag in self._TABLE_GROUPS and parent != "table":
                raise ValueError("表格分组位置无效")
            if tag == "tr" and parent not in {"table", *self._TABLE_GROUPS}:
                raise ValueError("表格行位置无效")
            if tag in {"td", "th"} and parent != "tr":
                raise ValueError("表格单元格位置无效")
        self._stack.append(tag)
        if tag == "tr":
            self.rows.append(0)
        elif tag in {"td", "th"}:
            self.rows[-1] += 1

    def handle_endtag(self, tag: str) -> None:
        if not self._stack or self._stack[-1] != tag:
            raise ValueError("表格 HTML 标签不匹配")
        self._stack.pop()
        if tag == "table":
            self._closed_table = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raise ValueError("表格不允许自闭合标记")

    def handle_data(self, data: str) -> None:
        if not self._stack or self._stack[-1] not in {"td", "th"}:
            if data.strip():
                raise ValueError("表格单元格外不能包含文本")

    def handle_entityref(self, name: str) -> None:
        if not self._stack or self._stack[-1] not in {"td", "th"}:
            raise ValueError("表格单元格外不能包含文本")

    def handle_charref(self, name: str) -> None:
        if not self._stack or self._stack[-1] not in {"td", "th"}:
            raise ValueError("表格单元格外不能包含文本")

    def handle_comment(self, data: str) -> None:
        raise ValueError("表格不允许注释")

    def handle_decl(self, decl: str) -> None:
        raise ValueError("表格不允许声明")

    def handle_pi(self, data: str) -> None:
        raise ValueError("表格不允许处理指令")

    def unknown_decl(self, data: str) -> None:
        raise ValueError("表格不允许未知声明")


def _check_cancelled(cancelled: CancelledCallback | None) -> None:
    if cancelled is not None and cancelled():
        raise asyncio.CancelledError


def _read_source(path: Path) -> list[dict[str, Any]]:
    def reject_non_finite(_: str) -> None:
        raise ValueError("JSON 中不允许非有限数值")

    try:
        if path.stat().st_size > _MAX_CONTENT_LIST_BYTES:
            raise ValueError("内容清单超过安全大小上限")
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=reject_non_finite,
        )
    except (OSError, ValueError) as exc:
        raise TranslationContentError("无法读取本地内容清单") from exc
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise TranslationContentError("本地内容清单的 JSON 顶层必须是对象数组")
    if len(raw) > _MAX_CONTENT_LIST_ITEMS:
        raise TranslationContentError("本地内容清单对象数量超过安全上限")
    _validate_json_shape(raw)
    return raw


def _validate_json_shape(value: Any) -> None:
    nodes = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > _MAX_CONTENT_LIST_NODES or depth > _MAX_CONTENT_LIST_DEPTH:
            raise TranslationContentError("本地内容清单结构超过安全上限")
        if isinstance(current, dict):
            stack.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)


def _validate_source(items: list[dict[str, Any]]) -> None:
    seen_ids: set[str] = set()
    for index, item in enumerate(items):
        source_id = item.get("source_id")
        kind = item.get("type")
        if not isinstance(source_id, str) or not source_id.strip():
            raise TranslationContentError(f"本地内容清单第 {index} 项缺少稳定 source_id")
        if source_id in seen_ids:
            raise TranslationContentError("本地内容清单包含重复 source_id")
        seen_ids.add(source_id)
        if not isinstance(kind, str) or not kind.strip():
            raise TranslationContentError(f"本地内容清单第 {index} 项 type 无效")
        if "translatable" in item and type(item["translatable"]) is not bool:
            raise TranslationContentError(f"本地内容清单第 {index} 项 translatable 无效")
        if kind in _TEXT_TYPES and not isinstance(item.get("text"), str):
            raise TranslationContentError(f"本地内容清单第 {index} 项文本无效")
        if kind == "table":
            if not isinstance(item.get("table_body"), str):
                raise TranslationContentError(f"本地内容清单第 {index} 项表格无效")
            shape = _table_shape(item["table_body"])
            _validate_rows(item.get("rows"), index, seen_ids, shape)
        for source_field, _ in _AUXILIARY_FIELDS.get(kind, ()):
            value = item.get(source_field)
            if value is not None and not isinstance(value, list):
                raise TranslationContentError(f"本地内容清单第 {index} 项附属文本无效")


def _validate_rows(
    rows: Any,
    index: int,
    seen_ids: set[str],
    table_shape: tuple[int, ...],
) -> None:
    if not isinstance(rows, list):
        raise TranslationContentError(f"本地内容清单第 {index} 项表格行无效")
    row_shape: list[int] = []
    for row in rows:
        row_id = row.get("source_id") if isinstance(row, dict) else None
        if not isinstance(row, dict) or not isinstance(row_id, str) or not row_id.strip():
            raise TranslationContentError(f"本地内容清单第 {index} 项表格行无效")
        if row_id in seen_ids or not isinstance(row.get("cells"), list):
            raise TranslationContentError(f"本地内容清单第 {index} 项表格行无效")
        seen_ids.add(row_id)
        row_shape.append(len(row["cells"]))
        for cell in row["cells"]:
            cell_id = cell.get("source_id") if isinstance(cell, dict) else None
            if (
                not isinstance(cell, dict)
                or not isinstance(cell_id, str)
                or not cell_id.strip()
                or not isinstance(cell.get("text"), str)
            ):
                raise TranslationContentError(f"本地内容清单第 {index} 项表格单元格无效")
            if cell_id in seen_ids:
                raise TranslationContentError(f"本地内容清单第 {index} 项表格单元格重复")
            if (
                type(cell.get("translatable")) is not bool
                or type(cell.get("writeback_safe")) is not bool
                or (cell["writeback_safe"] and not cell["translatable"])
            ):
                raise TranslationContentError(
                    f"本地内容清单第 {index} 项表格单元格回写合同无效"
                )
            seen_ids.add(cell_id)
    if tuple(row_shape) != table_shape:
        raise TranslationContentError(f"本地内容清单第 {index} 项表格行列与 HTML 不一致")


def _normalise_statuses(value: Any) -> None:
    if isinstance(value, dict):
        status = value.get("translation_status")
        if status is not None and (not isinstance(status, str) or status not in _KNOWN_STATUSES):
            value["translation_status"] = "unknown"
        for child in value.values():
            _normalise_statuses(child)
    elif isinstance(value, list):
        for child in value:
            _normalise_statuses(child)


def _inactive_status(source_status: Any) -> str:
    if source_status is None:
        return "skipped"
    if source_status == "unknown" or not isinstance(source_status, str):
        return "unknown"
    return "skipped"


def _strip_source_translation_results(items: list[dict[str, Any]]) -> None:
    """Prevent stale source checkpoints from becoming a completed result."""
    for item in items:
        kind = item["type"]
        source_status = item.get("translation_status")
        for field in _SOURCE_RESULT_FIELDS:
            item.pop(field, None)
        for _source_field, translated_field in _AUXILIARY_FIELDS.get(kind, ()):
            item.pop(translated_field, None)
        item.pop("auxiliary_translation", None)
        active_main = (
            (kind in _TEXT_TYPES or kind == "table")
            and item.get("translatable") is not False
        )
        if active_main:
            continue
        item["translation_status"] = _inactive_status(source_status)
        if kind in _TEXT_TYPES:
            item["translated_text"] = None


def _kernel_type(item: dict[str, Any]) -> str:
    kind = item["type"]
    if kind in _TEXT_TYPES:
        return "__local_non_translatable__" if item.get("translatable") is False else "text"
    if kind == "table" and item.get("translatable") is False:
        return "__local_non_translatable__"
    return kind


def _protect_value(
    value: str,
    key: _ProtectionKey,
    protections: dict[_ProtectionKey, _ProtectionValue],
) -> str:
    protected = protect_engineering_text(value)
    protections[key] = protected
    return protected.text


def _scope_table_cell_protection(
    protected: EngineeringProtectedText,
    cell_index: int,
) -> EngineeringProtectedText:
    replacements: dict[str, str] = {}
    scoped_tokens: list[tuple[str, str]] = []
    for token_index, (placeholder, value) in enumerate(protected.tokens, start=1):
        scoped = f"{{{{P{cell_index:04d}{token_index:04d}}}}}"
        replacements[placeholder] = scoped
        scoped_tokens.append((scoped, value))
    scoped_text = protected.text
    for placeholder, scoped in replacements.items():
        scoped_text = scoped_text.replace(placeholder, scoped)
    return EngineeringProtectedText(
        original=protected.original,
        text=scoped_text,
        tokens=tuple(scoped_tokens),
    )


def _protect_table_value(value: str) -> tuple[str, _TableEngineeringProtection]:
    expected_cell_count = sum(_table_shape(value))
    matches = tuple(_TABLE_CELL_CONTENT.finditer(value))
    if len(matches) != expected_cell_count:
        raise TranslationContentError("表格单元格结构无效")
    chunks: list[str] = []
    protections: list[EngineeringProtectedText] = []
    cursor = 0
    for cell_index, match in enumerate(matches, start=1):
        chunks.append(value[cursor : match.start(2)])
        protected = _scope_table_cell_protection(
            protect_engineering_text(match.group(2)), cell_index
        )
        chunks.append(protected.text)
        cursor = match.end(2)
        protections.append(protected)
    chunks.append(value[cursor:])
    return "".join(chunks), _TableEngineeringProtection(tuple(protections))


def _restore_table_value(
    value: str,
    protected: _TableEngineeringProtection,
) -> str:
    _table_shape(value)
    matches = tuple(_TABLE_CELL_CONTENT.finditer(value))
    if len(matches) != len(protected.cells):
        raise ValueError("表格单元格数量发生变化")
    chunks: list[str] = []
    cursor = 0
    for match, cell_protection in zip(matches, protected.cells):
        chunks.append(value[cursor : match.start(2)])
        chunks.append(_restore_protected_value(match.group(2), cell_protection))
        cursor = match.end(2)
    chunks.append(value[cursor:])
    return "".join(chunks)


def _kernel_items(
    source: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[_ProtectionKey, _ProtectionValue]]:
    prepared = copy.deepcopy(source)
    protections: dict[_ProtectionKey, _ProtectionValue] = {}
    for index, item in enumerate(prepared):
        kind = item["type"]
        active_main = (
            (kind in _TEXT_TYPES or kind == "table")
            and item.get("translatable") is not False
        )
        if active_main:
            field = "text" if kind in _TEXT_TYPES else "table_body"
            if field == "table_body":
                item[field], table_protection = _protect_table_value(item[field])
                protections[(index, field, None)] = table_protection
            else:
                item[field] = _protect_value(
                    item[field], (index, field, None), protections
                )
        if not (kind == "table" and item.get("translatable") is False):
            for source_field, _translated_field in _AUXILIARY_FIELDS.get(kind, ()):
                values = item.get(source_field)
                if not isinstance(values, list):
                    continue
                for value_index, value in enumerate(values):
                    if isinstance(value, str):
                        values[value_index] = _protect_value(
                            value,
                            (index, source_field, value_index),
                            protections,
                        )
        item["type"] = _kernel_type(item)
    return prepared, protections


def _restore_protected_value(
    value: str,
    protected: EngineeringProtectedText,
) -> str:
    if not validate_placeholders(protected, value):
        raise ValueError("工程标记占位符校验失败")
    return restore_engineering_text(value, protected.tokens)


def _table_shape(value: str) -> tuple[int, ...]:
    parser = _TableShapeParser()
    try:
        parser.feed(value)
        parser.close()
    except Exception as exc:
        raise TranslationContentError("表格 HTML 结构无效") from exc
    if parser._stack or not parser._saw_table or not parser._closed_table:
        raise TranslationContentError("表格 HTML 结构无效")
    return tuple(parser.rows)


def _safe_error(value: Any, source_values: tuple[str, ...] = ()) -> str:
    return sanitize_error_detail(value, sensitive_values=source_values, fallback="翻译失败")


def _absolute_path(value: Path) -> Path:
    return Path(os.path.abspath(os.fspath(value)))


def _validate_safe_parent(path: Path) -> None:
    current = path.parent
    while True:
        try:
            current_stat = current.lstat()
        except FileNotFoundError:
            if current == current.parent:
                raise TranslationContentError("输出目录无效")
        except OSError as exc:
            raise TranslationContentError("输出目录无法安全访问") from exc
        else:
            if stat.S_ISLNK(current_stat.st_mode) or not stat.S_ISDIR(
                current_stat.st_mode
            ):
                raise TranslationContentError("输出目录不得包含符号链接或特殊文件")
        if current == current.parent:
            return
        current = current.parent


def _validate_regular_file(path: Path, description: str) -> os.stat_result:
    try:
        entry = path.lstat()
    except OSError as exc:
        raise TranslationContentError(f"{description}无法安全读取") from exc
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
        raise TranslationContentError(f"{description}必须是非符号链接的常规文件")
    return entry


def _secure_paths(source_path: Path, translated_path: Path) -> tuple[Path, Path]:
    source = _absolute_path(source_path)
    output = _absolute_path(translated_path)
    _validate_safe_parent(source)
    _validate_safe_parent(output)
    _validate_regular_file(source, "源内容清单")
    try:
        output_entry = output.lstat()
    except FileNotFoundError:
        output_entry = None
    except OSError as exc:
        raise TranslationContentError("译文路径无法安全访问") from exc
    if output_entry is not None and (
        stat.S_ISLNK(output_entry.st_mode) or not stat.S_ISREG(output_entry.st_mode)
    ):
        raise TranslationContentError("译文路径必须是非符号链接的常规文件")
    try:
        source_resolved = source.resolve(strict=True)
        output_resolved = output.resolve(strict=False)
    except OSError as exc:
        raise TranslationContentError("内容清单路径无法安全解析") from exc
    if source_resolved == output_resolved or (
        output_entry is not None and os.path.samefile(source, output)
    ):
        raise TranslationContentError("源内容清单和译文路径不能相同")
    return source, output


def _fsync_directory(path: Path) -> None:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        os.fsync(descriptor)
    except OSError as exc:
        raise TranslationContentError("译文目录无法安全同步") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _snapshot_prior_output(output: Path, backup: Path) -> Path | None:
    try:
        entry = output.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TranslationContentError("译文路径无法安全访问") from exc
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
        raise TranslationContentError("译文路径必须是非符号链接的常规文件")
    source_descriptor: int | None = None
    destination_descriptor: int | None = None
    try:
        source_descriptor = os.open(
            output,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        source_stat = os.fstat(source_descriptor)
        if not stat.S_ISREG(source_stat.st_mode):
            raise TranslationContentError("译文路径必须是非符号链接的常规文件")
        destination_descriptor = os.open(
            backup,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        with os.fdopen(source_descriptor, "rb", closefd=True) as source_stream, os.fdopen(
            destination_descriptor, "wb", closefd=True
        ) as destination_stream:
            source_descriptor = None
            destination_descriptor = None
            shutil.copyfileobj(source_stream, destination_stream, length=65536)
            destination_stream.flush()
            os.fsync(destination_stream.fileno())
            os.fchmod(destination_stream.fileno(), stat.S_IMODE(source_stat.st_mode))
        return backup
    except TranslationContentError:
        raise
    except OSError as exc:
        raise TranslationContentError("无法安全备份已有译文") from exc
    finally:
        if source_descriptor is not None:
            os.close(source_descriptor)
        if destination_descriptor is not None:
            os.close(destination_descriptor)


def _remove_published_output(output: Path) -> None:
    try:
        entry = output.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise TranslationContentError("无法安全回滚译文") from exc
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
        raise TranslationContentError("无法安全回滚译文")
    try:
        output.unlink()
    except OSError as exc:
        raise TranslationContentError("无法安全回滚译文") from exc


def _rollback_published_output(output: Path, backup: Path | None) -> None:
    if backup is not None:
        try:
            os.replace(backup, output)
        except OSError as exc:
            raise TranslationContentError("无法安全回滚译文") from exc
        return
    _remove_published_output(output)


def _mark_retained_stage(stage: Path) -> None:
    """Leave a private, content-free marker when rollback recovery needs help."""
    marker = stage / "retained_cleanup_pending"
    try:
        with marker.open("x", encoding="utf-8") as stream:
            stream.write("rollback_cleanup_pending\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(marker, 0o600)
    except OSError:
        pass


def _copy_text_outcome(
    source: dict[str, Any],
    produced: dict[str, Any],
    target: dict[str, Any],
    protected: EngineeringProtectedText,
) -> None:
    status = produced.get("translation_status")
    text = source["text"]
    protected_valid = True
    if status == "success" and isinstance(produced.get("translated_text"), str):
        try:
            translated = _restore_protected_value(
                produced["translated_text"], protected
            )
        except ValueError:
            protected_valid = False
            translated = ""
        if translated.strip() and translated != text:
            target["translated_text"] = translated
            target["translation_status"] = "success"
            target.pop("translation_error", None)
            return
    target["translated_text"] = None
    target["translation_status"] = "failed"
    target["translation_error"] = (
        "工程标记校验失败"
        if status == "success" and not protected_valid
        else (
            "译文与原文相同，未写入成功译文"
            if status == "success"
            else _safe_error(produced.get("translation_error"), (text,))
        )
    )


def _safe_table_metadata(
    source: dict[str, Any],
    produced: dict[str, Any],
) -> tuple[bool, int, int, list[dict[str, str]]]:
    cell_count = sum(len(row["cells"]) for row in source["rows"])
    partial = produced.get("table_translation_partial")
    success_count = produced.get("table_translation_success_cell_count")
    fallback_count = produced.get("table_translation_fallback_cell_count")
    fallbacks = produced.get("table_translation_fallbacks")
    if (
        type(partial) is not bool
        or type(success_count) is not int
        or type(fallback_count) is not int
        or success_count < 0
        or fallback_count < 0
        or success_count > cell_count
        or fallback_count > cell_count
        or success_count + fallback_count > cell_count
        or partial != (fallback_count > 0)
        or not isinstance(fallbacks, list)
        or len(fallbacks) != fallback_count
    ):
        raise TranslationContentError("表格翻译元数据无效")
    expected_ids = {f"cell-{index:04d}" for index in range(1, cell_count + 1)}
    clean_fallbacks: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for fallback in fallbacks:
        if (
            not isinstance(fallback, dict)
            or set(fallback) != {"cell_id", "error"}
            or not isinstance(fallback.get("cell_id"), str)
            or fallback["cell_id"] not in expected_ids
            or fallback["cell_id"] in seen_ids
            or not isinstance(fallback.get("error"), str)
            or not fallback["error"].strip()
        ):
            raise TranslationContentError("表格翻译元数据无效")
        seen_ids.add(fallback["cell_id"])
        clean_fallbacks.append(
            {
                "cell_id": fallback["cell_id"],
                "error": _safe_error(fallback["error"], (source["table_body"],)),
            }
        )
    return partial, success_count, fallback_count, clean_fallbacks


def _table_cell_matches(value: str) -> tuple[re.Match[str], ...]:
    expected = sum(_table_shape(value))
    matches = tuple(_TABLE_CELL_CONTENT.finditer(value))
    if len(matches) != expected:
        raise TranslationContentError("表格单元格结构无效")
    return matches


def _replace_table_cell_contents(
    body: str,
    replacements: dict[int, str],
) -> str:
    matches = _table_cell_matches(body)
    chunks: list[str] = []
    cursor = 0
    for ordinal, match in enumerate(matches, start=1):
        chunks.append(body[cursor:match.start(2)])
        chunks.append(replacements.get(ordinal, match.group(2)))
        cursor = match.end(2)
    chunks.append(body[cursor:])
    return "".join(chunks)


def _force_unsafe_table_cell_fallbacks(
    source: dict[str, Any],
    translated: str,
    success_count: int,
    fallbacks: list[dict[str, str]],
) -> tuple[str, bool, int, int, list[dict[str, str]]]:
    cells = [cell for row in source["rows"] for cell in row["cells"]]
    source_matches = _table_cell_matches(source["table_body"])
    translated_matches = _table_cell_matches(translated)
    if len(cells) != len(source_matches) or len(cells) != len(translated_matches):
        raise TranslationContentError("表格单元格结构无效")

    fallback_by_id = {entry["cell_id"]: entry for entry in fallbacks}
    replacements: dict[int, str] = {}
    for ordinal, (cell, source_match) in enumerate(
        zip(cells, source_matches), start=1
    ):
        if cell["writeback_safe"]:
            continue
        replacements[ordinal] = source_match.group(2)
        if not cell["translatable"]:
            continue
        cell_id = f"cell-{ordinal:04d}"
        if cell_id in fallback_by_id:
            continue
        fallback_by_id[cell_id] = {
            "cell_id": cell_id,
            "error": "单元格无法安全回写，已保留原文",
        }
        success_count = max(0, success_count - 1)

    if replacements:
        translated = _replace_table_cell_contents(translated, replacements)
    ordered_fallbacks = [fallback_by_id[key] for key in sorted(fallback_by_id)]
    fallback_count = len(ordered_fallbacks)
    if success_count + fallback_count > len(cells):
        raise TranslationContentError("表格翻译元数据无效")
    return (
        translated,
        fallback_count > 0,
        success_count,
        fallback_count,
        ordered_fallbacks,
    )


def _copy_table_outcome(
    source: dict[str, Any],
    produced: dict[str, Any],
    target: dict[str, Any],
    protected: _TableEngineeringProtection,
) -> None:
    status = produced.get("translation_status")
    translated = produced.get("translated_table_body")
    source_body = source["table_body"]
    if status == "success" and isinstance(translated, str):
        try:
            translated = _restore_table_value(translated, protected)
        except ValueError:
            translated = None
    structurally_valid = (
        status == "success"
        and isinstance(translated, str)
        and bool(translated.strip())
        and _table_shape(translated) == _table_shape(source_body)
        and all(formula in translated for formula in _FORMULA_LITERAL.findall(source_body))
    )
    partial = False
    success_count = 0
    fallback_count = 0
    fallbacks: list[dict[str, str]] = []
    if structurally_valid:
        partial, success_count, fallback_count, fallbacks = _safe_table_metadata(
            source, produced
        )
        translated, partial, success_count, fallback_count, fallbacks = (
            _force_unsafe_table_cell_fallbacks(
                source, translated, success_count, fallbacks
            )
        )
    valid = (
        structurally_valid
        and isinstance(translated, str)
        and _table_shape(translated) == _table_shape(source_body)
        and all(formula in translated for formula in _FORMULA_LITERAL.findall(source_body))
        and (translated != source_body or fallback_count > 0)
    )
    if valid:
        target["translated_table_body"] = translated
        target["translation_status"] = "success"
        target["table_translation_partial"] = partial
        target["table_translation_success_cell_count"] = success_count
        target["table_translation_fallback_cell_count"] = fallback_count
        target["table_translation_fallbacks"] = fallbacks
        target.pop("translation_error", None)
        return
    for field in _DYNAMIC_TABLE_FIELDS:
        target.pop(field, None)
    target["translation_status"] = "failed"
    target["translation_error"] = (
        "译文与原文相同，未写入成功译文"
        if status == "success" and translated == source_body
        else _safe_error(produced.get("translation_error"), (source_body,))
    )


def _copy_auxiliary_outcomes(
    source: dict[str, Any],
    produced: dict[str, Any],
    target: dict[str, Any],
    index: int,
    protections: dict[_ProtectionKey, _ProtectionValue],
) -> None:
    specs = _AUXILIARY_FIELDS.get(source["type"], ())
    if not specs:
        return
    produced_state = produced.get("auxiliary_translation", {})
    state: dict[str, list[dict[str, str | None]]] = {}
    for source_field, translated_field in specs:
        values = source.get(source_field)
        if not isinstance(values, list):
            continue
        translated_values = produced.get(translated_field)
        entries = produced_state.get(source_field) if isinstance(produced_state, dict) else None
        if not isinstance(translated_values, list) or not isinstance(entries, list) or len(translated_values) != len(values) or len(entries) != len(values):
            raise TranslationContentError("附属文本译文与源内容长度不一致")
        clean_values: list[str | None] = []
        clean_entries: list[dict[str, str | None]] = []
        for value_index, (value, translated, entry) in enumerate(
            zip(values, translated_values, entries)
        ):
            status = entry.get("translation_status") if isinstance(entry, dict) else None
            protected = protections.get((index, source_field, value_index))
            try:
                restored = (
                    _restore_protected_value(translated, protected)
                    if status == "success"
                    and isinstance(translated, str)
                    and protected is not None
                    else None
                )
            except ValueError:
                restored = None
            if status == "success" and isinstance(restored, str) and restored.strip() and restored != value:
                clean_values.append(restored)
                clean_entries.append({"translation_status": "success", "translation_error": None})
            else:
                clean_values.append(None)
                error = "译文与原文相同，未写入成功译文" if status == "success" else _safe_error(
                    entry.get("translation_error") if isinstance(entry, dict) else None,
                    (value,) if isinstance(value, str) else (),
                )
                clean_entries.append({"translation_status": "failed", "translation_error": error})
        target[translated_field] = clean_values
        state[source_field] = clean_entries
    if state:
        target["auxiliary_translation"] = state


def _merge_and_validate(
    source: list[dict[str, Any]],
    produced: list[dict[str, Any]],
    protections: dict[_ProtectionKey, _ProtectionValue],
    cancelled: CancelledCallback | None,
) -> list[dict[str, Any]]:
    if len(source) != len(produced):
        raise TranslationContentError("译文内容清单的对象数量发生变化")
    result: list[dict[str, Any]] = []
    for index, (original, item) in enumerate(zip(source, produced)):
        _check_cancelled(cancelled)
        if original.get("source_id") != item.get("source_id"):
            raise TranslationContentError("译文内容清单的 source_id 发生变化")
        expected_type = _kernel_type(original)
        if item.get("type") != expected_type:
            raise TranslationContentError("译文内容清单的对象类型发生变化")
        target = copy.deepcopy(original)
        kind = original["type"]
        if kind in _TEXT_TYPES and original.get("translatable") is not False:
            _copy_text_outcome(
                original, item, target, protections[(index, "text", None)]
            )
        elif kind == "table" and original.get("translatable") is not False:
            table_protection = protections[(index, "table_body", None)]
            if not isinstance(table_protection, _TableEngineeringProtection):
                raise TranslationContentError("表格工程标记保护状态无效")
            _copy_table_outcome(
                original,
                item,
                target,
                table_protection,
            )
        if not (kind == "table" and original.get("translatable") is False):
            _copy_auxiliary_outcomes(original, item, target, index, protections)
        _normalise_statuses(target)
        result.append(target)
    return result


def _build_stats(items: list[dict[str, Any]], kernel_stats: TranslationStats) -> ContentListTranslationStats:
    item_statuses = [
        item.get("translation_status")
        for item in items
    ]
    auxiliary_entries = [
        entry
        for item in items
        for entries in (item.get("auxiliary_translation") or {}).values()
        if isinstance(entries, list)
        for entry in entries
        if isinstance(entry, dict)
    ]
    eligible_items = sum(
        item.get("type") in _TEXT_TYPES | {"table"} and item.get("translatable") is not False
        for item in items
    )
    auxiliary_count = len(auxiliary_entries)
    success_count = sum(status == "success" for status in item_statuses) + sum(entry.get("translation_status") == "success" for entry in auxiliary_entries)
    failed_count = sum(status == "failed" for status in item_statuses) + sum(entry.get("translation_status") == "failed" for entry in auxiliary_entries)
    skipped_count = sum(status == "skipped" for status in item_statuses)
    return ContentListTranslationStats(
        total_count=len(items),
        translated_unit_count=eligible_items + auxiliary_count,
        success_count=success_count,
        failed_count=failed_count,
        skipped_count=skipped_count,
        fallback_count=sum(item.get("table_translation_fallback_cell_count", 0) for item in items if type(item.get("table_translation_fallback_cell_count", 0)) is int),
        equation_count=sum(item.get("type") == "equation" for item in items),
        table_count=sum(item.get("type") == "table" for item in items),
        table_failed_count=sum(item.get("type") == "table" and item.get("translation_status") == "failed" for item in items),
        auxiliary_count=auxiliary_count,
        model_call_count=kernel_stats.model_call_count,
    )


def translate_content_list(
    source_path: Path,
    translated_path: Path,
    *,
    translator: TextTranslator,
    progress: ProgressCallback | None = None,
    cancelled: CancelledCallback | None = None,
    concurrency: int,
    max_retries: int,
) -> ContentListTranslationResult:
    """Translate local content-list text with protected, atomic JSON output."""
    if type(concurrency) is not int or concurrency <= 0:
        raise TranslationContentError("concurrency 必须是大于 0 的整数")
    if type(max_retries) is not int or max_retries <= 0:
        raise TranslationContentError("max_retries 必须是大于 0 的整数")
    source, output = _secure_paths(source_path, translated_path)
    _check_cancelled(cancelled)
    source_items = _read_source(source)
    _validate_source(source_items)
    _normalise_statuses(source_items)
    _strip_source_translation_results(source_items)
    _check_cancelled(cancelled)

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output_parent = output.parent.resolve(strict=True)
    except OSError as exc:
        raise TranslationContentError("译文目录无法安全创建") from exc
    temporary_root = Path(
        tempfile.mkdtemp(prefix=f".{output.name}.translation-", dir=output_parent)
    )
    retain_temporary_root = False
    try:
        try:
            temporary_root.resolve(strict=True).relative_to(output_parent)
        except ValueError as exc:
            raise TranslationContentError("翻译临时目录越出输出目录") from exc
        kernel_source = temporary_root / "content_list.json"
        kernel_output = temporary_root / "translated_content_list.json"
        kernel_items, protections = _kernel_items(source_items)
        kernel_source.write_text(
            json.dumps(kernel_items, ensure_ascii=False, allow_nan=False),
            encoding="utf-8",
        )
        kernel_stats = translate_content_list_file(
            kernel_source,
            kernel_output,
            translator,
            progress=progress,
            cancelled=cancelled,
            concurrency=concurrency,
            max_retries=max_retries,
        )
        _check_cancelled(cancelled)
        produced = _read_source(kernel_output)
        translated_items = _merge_and_validate(
            source_items, produced, protections, cancelled
        )
        _check_cancelled(cancelled)
        payload = json.dumps(translated_items, ensure_ascii=False, indent=2, allow_nan=False)
        temporary_output = temporary_root / "final.json"
        temporary_output.write_text(payload + "\n", encoding="utf-8")
        os.chmod(temporary_output, 0o600)
        with temporary_output.open("rb") as stream:
            os.fsync(stream.fileno())
        _check_cancelled(cancelled)
        try:
            output_entry = output.lstat()
        except FileNotFoundError:
            output_entry = None
        if output_entry is not None and (
            stat.S_ISLNK(output_entry.st_mode)
            or not stat.S_ISREG(output_entry.st_mode)
        ):
            raise TranslationContentError("译文路径必须是非符号链接的常规文件")
        previous_output = _snapshot_prior_output(
            output, temporary_root / "previous-output.json"
        )
        os.replace(temporary_output, output)
        try:
            _fsync_directory(output_parent)
            _check_cancelled(cancelled)
        except (TranslationContentError, asyncio.CancelledError) as publication_error:
            try:
                _rollback_published_output(output, previous_output)
            except TranslationContentError as rollback_error:
                retain_temporary_root = True
                _mark_retained_stage(temporary_root)
                publication_error.cleanup_pending = True
                raise publication_error from rollback_error
            raise
        return ContentListTranslationResult(
            source_path=source,
            translated_path=output,
            stats=_build_stats(translated_items, kernel_stats),
            kernel_stats=kernel_stats,
        )
    finally:
        if not retain_temporary_root:
            shutil.rmtree(temporary_root, ignore_errors=True)
