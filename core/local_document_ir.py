"""Build a small, trusted ``DocumentIR`` for local text-based documents.

PDF needs a visual parsing pipeline.  DOCX, TXT and Markdown already expose
their visible text safely, so they enter the shared translation and delivery
pipeline through this deliberately simple representation instead.
"""
from __future__ import annotations

import re
from pathlib import Path

from core.document_ir import BlockIR, DocumentIR, PageIR
from core.ooxml_docx import scan_docx


LOCAL_DOCUMENT_PIPELINE_VERSION = "local-document-ir:1"
"""Parser version used for DOCX/TXT/Markdown common delivery jobs."""

# Translation is performed by ``core.versioned_translation.translate_ir``.
# Keep a separate constant so task signatures can distinguish this route from
# the visual PDF parser while sharing its prompt contract.
LOCAL_DOCUMENT_PROMPT_VERSION = "document-ir-v3"
LOCAL_DOCUMENT_SUFFIXES = frozenset({".docx", ".txt", ".md", ".markdown"})

_MARKDOWN_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def is_local_document_suffix(suffix: str) -> bool:
    return suffix.lower() in LOCAL_DOCUMENT_SUFFIXES


def build_local_document_ir(source: Path, source_hash: str) -> DocumentIR:
    """Return locked visible-text blocks for an accepted local document.

    ``scan_docx`` is also the upload validator, so DOCX text only comes from
    the same visible, non-macro, non-external-relation-safe story parts.  Text
    inputs have already been UTF-8 validated by storage; decoding again here
    makes this module independently safe to use in a worker or test.
    """
    suffix = source.suffix.lower()
    if suffix == ".docx":
        blocks = _docx_blocks(source)
    elif suffix in {".txt", ".md", ".markdown"}:
        blocks = _text_blocks(source, markdown=suffix in {".md", ".markdown"})
    else:
        raise ValueError("本地文档类型无效")
    return DocumentIR(
        parser_name="local-document",
        parser_version=LOCAL_DOCUMENT_PIPELINE_VERSION,
        source_hash=source_hash,
        page_count=1,
        pages=[PageIR(0, 595.0, 842.0)],
        blocks=blocks,
        stage_versions={"local_document_ir": LOCAL_DOCUMENT_PIPELINE_VERSION},
    )


def _docx_blocks(source: Path) -> list[BlockIR]:
    scan = scan_docx(source)
    blocks: list[BlockIR] = []
    for order, item in enumerate(scan.items):
        text = item.text.strip()
        if not text:
            continue
        blocks.append(BlockIR(
            id=f"local-{len(blocks):06d}",
            type="paragraph",
            page=0,
            order=len(blocks),
            bbox=[0, float(order), 595, float(order + 1)],
            source="docx-visible-text",
            source_content=text,
            structured_content={
                "source_id": item.id,
                "part": item.part,
                "paragraph_index": item.paragraph_index,
                "segment_index": item.segment_index,
                "in_textbox": item.in_textbox,
            },
            confidence=1.0,
            confidence_level="high",
            locked=True,
            coordinate_space="native",
        ))
    return blocks


def _text_blocks(source: Path, *, markdown: bool) -> list[BlockIR]:
    try:
        content = source.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("TXT/Markdown 文件必须使用 UTF-8 编码。") from exc
    blocks: list[BlockIR] = []
    for paragraph in re.split(r"\n[\t ]*\n+", content.replace("\r\n", "\n").replace("\r", "\n")):
        value = "\n".join(line.strip() for line in paragraph.splitlines()).strip()
        if not value:
            continue
        block_type, structured = "paragraph", {}
        if markdown:
            heading = _MARKDOWN_HEADING.match(value)
            if heading:
                block_type, value = "title", heading.group(2)
                structured["level"] = len(heading.group(1))
        order = len(blocks)
        blocks.append(BlockIR(
            id=f"local-{order:06d}", type=block_type, page=0, order=order,
            bbox=[0, float(order), 595, float(order + 1)], source="utf8-text",
            source_content=value, structured_content=structured, confidence=1.0,
            confidence_level="high", locked=True, coordinate_space="native",
        ))
    return blocks


__all__ = [
    "LOCAL_DOCUMENT_PIPELINE_VERSION", "LOCAL_DOCUMENT_PROMPT_VERSION",
    "LOCAL_DOCUMENT_SUFFIXES", "build_local_document_ir", "is_local_document_suffix",
]
