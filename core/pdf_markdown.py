"""Deterministic, page-scoped Markdown export for translated PDF IR."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from core.document_images import original_image_name_map
from core.document_ir import DocumentIR


_VISUAL_TYPES = {"figure", "chart", "drawing"}
_TEXT_TYPES = {"paragraph", "equation"}
_IMAGE_ONLY_PAGE_WARNING = "本页仅包含图片内容，按当前文本翻译模式未翻译"


def export_translated_markdown(ir: DocumentIR, destination: Path) -> Path:
    """Write translated Markdown while retaining stable PDF page boundaries."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    blocks_by_page: dict[int, list] = {}
    image_names = original_image_name_map(ir)
    for block in sorted(ir.blocks, key=lambda value: (value.page, value.order, value.id)):
        blocks_by_page.setdefault(block.page, []).append(block)

    lines: list[str] = []
    for page in sorted(ir.pages, key=lambda value: value.index):
        number = page.index + 1
        lines.extend([f"<!-- page:{number} -->", "", f"## 第 {number} 页", ""])
        for block in blocks_by_page.get(page.index, []):
            lines.extend(_render_block(block, page, image_names.get(block.id, "")))
        while lines and lines[-1] == "":
            lines.pop()
        lines.extend(["", ""])

    return _write_lines(destination, lines)


def _write_lines(destination: Path, lines: list[str]) -> Path:
    content = "\n".join(lines).rstrip() + "\n" if lines else ""
    destination.write_text(content, encoding="utf-8")
    return destination


def _render_block(block, page=None, image_name: str = "") -> list[str]:
    raw_warnings = list(block.warnings)
    page_warnings = list(getattr(page, "warnings", []) or [])
    image_only_page = bool(
        block.structured_content.get("image_only_page")
        or getattr(page, "translation_disposition", "") == "image_only_skipped"
    )
    if block.structured_content.get("unparsed_page"):
        raw_warnings = list(dict.fromkeys([*page_warnings, *raw_warnings]))
    elif image_only_page:
        raw_warnings = list(dict.fromkeys([
            _IMAGE_ONLY_PAGE_WARNING,
            *page_warnings,
            *raw_warnings,
        ]))
    if block.type not in {"title", "paragraph", "equation", "list", "table", *_VISUAL_TYPES}:
        warnings = _warning_lines(raw_warnings)
        return [*warnings, ""] if warnings else []

    asset_ref = _safe_asset_ref(block.asset_ref)
    has_image = block.type in _VISUAL_TYPES or (block.type == "table" and bool(block.asset_ref))
    if has_image and (not asset_ref or not image_name):
        raw_warnings = list(dict.fromkeys([*raw_warnings, "图片路径不可用"]))
    warnings = _warning_lines(raw_warnings)

    if block.type in _VISUAL_TYPES:
        content: list[str] = []
        if asset_ref and image_name:
            packaged_ref = f"../images/original/{image_name}"
            content.extend([f"![原始图片]({quote(packaged_ref, safe='/')})", ""])
        if not image_only_page:
            content.extend(_text_lines(
                block.structured_content.get("translated_caption")
                or block.structured_content.get("caption")
            ))
            content.extend(_text_lines(
                block.structured_content.get("translated_footnote")
                or block.structured_content.get("footnote")
            ))
        # Failed-page notices must precede the original page preview.
        return [*warnings, "", *content] if warnings else content

    content: list[str] = []
    if warnings:
        content.extend([*warnings, ""])
    if block.type == "title":
        try:
            level = int(block.structured_content.get("level") or 2)
        except (TypeError, ValueError):
            level = 2
        level = min(6, max(1, level))
        content.extend([f"{'#' * level} {_translated_text(block)}", ""])
    elif block.type in _TEXT_TYPES:
        value = _translated_text(block)
        if value:
            content.extend([value, ""])
    elif block.type == "list":
        values = block.structured_content.get("translated_items") or block.structured_content.get("items") or []
        content.extend(f"- {str(value)}" for value in values)
        if values:
            content.append("")
    elif block.type == "table":
        if asset_ref and image_name:
            packaged_ref = f"../images/original/{image_name}"
            content.extend([f"![原始图片]({quote(packaged_ref, safe='/')})", ""])
        content.extend(_text_lines(
            block.structured_content.get("translated_caption")
            or block.structured_content.get("caption")
        ))
        rows = block.structured_content.get("translated_rows") or block.structured_content.get("rows") or []
        content.extend(_markdown_table(rows))
        content.extend(_text_lines(
            block.structured_content.get("translated_footnote")
            or block.structured_content.get("footnote")
        ))
    return content


def _translated_text(block) -> str:
    value = block.translation if block.translation not in (None, "") else block.source_content
    return str(value or "")


def _warning_lines(values) -> list[str]:
    return [f"> ⚠ {str(value).strip()}" for value in (values or []) if str(value).strip()]


def _text_lines(values) -> list[str]:
    if values is None:
        return []
    sequence = values if isinstance(values, (list, tuple)) else [values]
    result: list[str] = []
    for value in sequence:
        text = str(value or "").strip()
        if text:
            result.extend([text, ""])
    return result


def _safe_asset_ref(asset_ref: str) -> str:
    value = str(asset_ref or "").strip()
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts:
        return ""
    return path.as_posix()


def _markdown_table(raw_rows) -> list[str]:
    rows = [list(row) for row in (raw_rows or []) if isinstance(row, (list, tuple))]
    width = max((len(row) for row in rows), default=0)
    if not width:
        return []
    padded = [row + [""] * (width - len(row)) for row in rows]

    def row(values) -> str:
        cells = [str(value or "").replace("|", "&#124;").replace("\r\n", "<br>").replace("\r", "<br>").replace("\n", "<br>") for value in values]
        return "| " + " | ".join(cells) + " |"

    return [row(padded[0]), row(["---"] * width), *(row(values) for values in padded[1:]), ""]
