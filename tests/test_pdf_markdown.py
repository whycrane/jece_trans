from pathlib import Path

from core.document_ir import BlockIR, DocumentIR, PageIR
from core.pdf_markdown import export_translated_markdown


def _ir(*blocks: BlockIR, pages: list[PageIR] | None = None) -> DocumentIR:
    pages = pages or [PageIR(0, 100, 100)]
    return DocumentIR("mineru", "1", "hash", len(pages), pages, list(blocks))


def test_markdown_is_page_scoped_sorted_and_includes_empty_pages(tmp_path: Path):
    ir = _ir(
        BlockIR("late", "paragraph", 1, 2, [0, 0, 1, 1], source_content="late"),
        BlockIR("title", "title", 0, 0, [0, 0, 1, 1], source_content="Title",
                translation="标题", structured_content={"level": 9}),
        BlockIR("early", "paragraph", 1, 1, [0, 0, 1, 1], source_content="early",
                translation="较早"),
        pages=[PageIR(2, 100, 100), PageIR(0, 100, 100), PageIR(1, 100, 100)],
    )

    path = export_translated_markdown(ir, tmp_path / "中文译文.md")

    content = path.read_text(encoding="utf-8")
    assert content.startswith("<!-- page:1 -->\n\n## 第 1 页\n\n###### 标题")
    assert content.index("<!-- page:1 -->") < content.index("<!-- page:2 -->") < content.index("<!-- page:3 -->")
    assert content.index("较早") < content.index("late")
    assert content.endswith("\n")


def test_markdown_renders_images_failed_page_warnings_and_footnotes(tmp_path: Path):
    block = BlockIR(
        "fallback", "figure", 0, 0, [0, 0, 1000, 1000],
        asset_ref="assets/page preview 1.png",
        warnings=["第1页未提取到有效内容"],
        structured_content={
            "unparsed_page": True,
            "caption": ["Original caption"],
            "translated_caption": ["原始图注"],
            "footnote": ["Original note"],
            "translated_footnote": ["中文脚注"],
        },
    )

    content = export_translated_markdown(
        _ir(block, pages=[PageIR(0, 100, 100, "failed", ["请查看原始页面"])]),
        tmp_path / "out.md",
    ).read_text(encoding="utf-8")

    assert content.index("> ⚠ 第1页未提取到有效内容") < content.index("![原始图片]")
    assert "> ⚠ 请查看原始页面" in content
    assert "![原始图片](../images/original/page%20preview%201.png)" in content
    assert "原始图注" in content
    assert "中文脚注" in content


def test_markdown_visual_renders_original_image_and_surrounding_text_only(tmp_path: Path):
    visual = BlockIR(
        "visual", "drawing", 0, 0, [0, 0, 1, 1],
        source_content="PRIVATE VISUAL SOURCE",
        asset_ref="assets/drawing.png",
        structured_content={
            "caption": ["Source caption"],
            "translated_caption": ["中文图注"],
            "footnote": ["Source footnote"],
            "translated_footnote": ["中文脚注"],
            "labels": [{"text": "PRIVATE LABEL"}],
            "translated_labels": ["私有标签"],
            "analysis": "PRIVATE ANALYSIS",
            "translated_analysis": "私有分析",
            "unknown_visual_field": "PRIVATE UNKNOWN",
        },
    )

    content = export_translated_markdown(_ir(visual), tmp_path / "out.md").read_text(encoding="utf-8")

    assert "![原始图片](../images/original/drawing.png)" in content
    assert "中文图注" in content
    assert "中文脚注" in content
    assert "PRIVATE VISUAL SOURCE" not in content
    assert "PRIVATE LABEL" not in content
    assert "私有标签" not in content
    assert "PRIVATE ANALYSIS" not in content
    assert "私有分析" not in content
    assert "PRIVATE UNKNOWN" not in content


def test_markdown_image_only_page_uses_scope_warning_and_no_overlay_text(tmp_path: Path):
    scope_warning = "本页仅包含图片内容，按当前文本翻译模式未翻译"
    visual = BlockIR(
        "image-only", "figure", 0, 0, [0, 0, 1000, 1000],
        asset_ref="assets/page.png",
        structured_content={
            "image_only_page": True,
            "caption": ["PRIVATE CAPTION"],
            "translated_caption": ["私有图注"],
            "footnote": ["PRIVATE FOOTNOTE"],
            "translated_footnote": ["私有脚注"],
        },
    )

    content = export_translated_markdown(
        _ir(
            visual,
            pages=[PageIR(0, 100, 100, "parsed", [], "image_only_skipped")],
        ),
        tmp_path / "out.md",
    ).read_text(encoding="utf-8")

    assert f"> ⚠ {scope_warning}" in content
    assert content.index(scope_warning) < content.index("![原始图片]")
    assert "未提取到有效内容" not in content
    assert "PRIVATE CAPTION" not in content
    assert "私有图注" not in content
    assert "PRIVATE FOOTNOTE" not in content
    assert "私有脚注" not in content


def test_markdown_table_is_rectangular_and_escapes_pipe_and_newline(tmp_path: Path):
    table = BlockIR(
        "table", "table", 0, 0, [0, 0, 1, 1],
        structured_content={"translated_rows": [["A|B", "line 1\nline 2"], ["only"]]},
    )

    content = export_translated_markdown(_ir(table), tmp_path / "out.md").read_text(encoding="utf-8")

    assert "| A&#124;B | line 1<br>line 2 |" in content
    assert "| --- | --- |" in content
    assert "| only |  |" in content
    assert "![原始图片]" not in content


def test_asset_backed_table_renders_original_image_caption_and_rows(tmp_path: Path):
    table = BlockIR(
        "table-image", "table", 0, 0, [0, 0, 1, 1],
        asset_ref="assets/table scan.png",
        structured_content={
            "caption": ["Original table"],
            "translated_caption": ["原始表格"],
            "rows": [["Tag", "Value"]],
            "translated_rows": [["位号", "数值"]],
        },
    )

    content = export_translated_markdown(_ir(table), tmp_path / "out.md").read_text(encoding="utf-8")

    assert "![原始图片](../images/original/table%20scan.png)" in content
    assert "原始表格" in content
    assert "| 位号 | 数值 |" in content


def test_markdown_table_preserves_technical_backslash_pipe_without_new_column(tmp_path: Path):
    table = BlockIR(
        "table", "table", 0, 0, [0, 0, 1, 1],
        structured_content={"rows": [[r"pattern \| branch", "value"], ["left", "right"]]},
    )

    content = export_translated_markdown(_ir(table), tmp_path / "out.md").read_text(encoding="utf-8")
    table_lines = [line for line in content.splitlines() if line.startswith("|")]

    assert r"pattern \&#124; branch" in table_lines[0]
    assert all(line.count(" |") == 2 for line in table_lines)


def test_markdown_equations_and_lists_use_translation_then_source_fallback(tmp_path: Path):
    ir = _ir(
        BlockIR("eq-zh", "equation", 0, 0, [0, 0, 1, 1],
                source_content="E = mc^2", translation="E = mc^2（能量方程）"),
        BlockIR("eq-source", "equation", 0, 1, [0, 0, 1, 1],
                source_content="pV = nRT"),
        BlockIR("list-zh", "list", 0, 2, [0, 0, 1, 1], structured_content={
            "items": ["Open valve", "Start pump"],
            "translated_items": ["打开阀门", "启动泵"],
        }),
        BlockIR("list-source", "list", 0, 3, [0, 0, 1, 1], structured_content={
            "items": ["FV-101"],
        }),
    )

    content = export_translated_markdown(ir, tmp_path / "out.md").read_text(encoding="utf-8")

    assert "E = mc^2（能量方程）" in content
    assert "pV = nRT" in content
    assert "- 打开阀门\n- 启动泵" in content
    assert "Open valve" not in content and "Start pump" not in content
    assert "- FV-101" in content


def test_markdown_rejects_unsafe_image_reference_and_unknown_blocks_emit_only_warning(tmp_path: Path):
    unsafe = BlockIR(
        "unsafe", "figure", 0, 0, [0, 0, 1, 1],
        asset_ref="../secret.png", warnings=["图片路径不可用"],
        structured_content={"caption": ["保留图注"]},
    )
    unknown = BlockIR("unknown", "paragraph", 0, 1, [0, 0, 1, 1], source_content="unknown source must not render")
    unknown.type = "custom"
    unknown.warnings = ["未知内容块"]

    content = export_translated_markdown(_ir(unsafe, unknown), tmp_path / "out.md").read_text(encoding="utf-8")

    assert "secret.png" not in content
    assert "保留图注" in content
    assert "unknown source must not render" not in content
    assert "> ⚠ 图片路径不可用" in content
    assert "> ⚠ 未知内容块" in content
