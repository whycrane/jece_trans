import ast
import asyncio
from pathlib import Path

import fitz
import pytest

import core.versioned_translation as versioned_translation
from core.document_export import (
    export_editable_docx,
    export_fixed_layout_pdf,
    _export_reader_pdf_fitz,
    render_html,
)
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.mineru_client import table_html_rows
from core.text_protection import ProtectedText
from core.versioned_translation import _make_batches
from docx import Document


def _sample_pdf(path: Path, text: str = "") -> Path:
    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    if text:
        page.insert_text((20, 40), text)
    doc.save(path)
    doc.close()
    return path


def test_mineru_table_html_is_normalized_to_grid():
    rows = table_html_rows("<table><tr><th>Tag</th><th>Service</th></tr><tr><td>FV-101</td><td>Flow valve</td></tr></table>")
    assert rows == [["Tag", "Service"], ["FV-101", "Flow valve"]]


def test_translation_batches_respect_configured_budget():
    items = {f"b{i}": ProtectedText("x" * 100, {}) for i in range(8)}
    batches = _make_batches(items, 300)
    assert len(batches) >= 3
    assert sorted(key for batch in batches for key in batch) == sorted(items)


def _called_function_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _guarded_branch(
    function: ast.AsyncFunctionDef,
    variable: str,
    required_routed_callable: str,
) -> ast.If:
    candidates = []
    for node in ast.walk(function):
        if not (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == variable
        ):
            continue
        for child in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            if not isinstance(child, ast.Call) or _called_function_name(child) != "to_thread":
                continue
            if (
                child.args
                and isinstance(child.args[0], ast.Name)
                and child.args[0].id == required_routed_callable
            ):
                candidates.append(node)
    assert len(candidates) == 1
    return candidates[0]


def test_new_pdf_worker_routes_only_to_pdf_trans_runtime():
    worker_path = Path(__file__).resolve().parents[1] / "worker.py"
    tree = ast.parse(worker_path.read_text(encoding="utf-8"), filename=str(worker_path))
    functions = [
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "run_document_task_async"
    ]
    assert len(functions) == 1
    function = functions[0]

    pdf_branch = _guarded_branch(function, "pdf_document", "run_pdf_translation")
    function_nodes = list(ast.walk(function))
    non_pdf_nodes = set(ast.walk(ast.Module(body=pdf_branch.orelse, type_ignores=[])))
    legacy_calls = [
        node for node in function_nodes
        if isinstance(node, ast.Call)
        and _called_function_name(node) in {"build_document_ir", "translate_pdf_ir"}
    ]
    assert legacy_calls
    assert all(
        _called_function_name(node) == "build_document_ir"
        and node in non_pdf_nodes
        for node in legacy_calls
    )
    assert not any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "/file_parse" in node.value
        for node in function_nodes
    )

    local_branch = _guarded_branch(function, "local_document", "build_local_document_ir")
    assert local_branch is not pdf_branch
    non_pdf_translation_branches = []
    for node in function_nodes:
        if not (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and isinstance(node.test.operand, ast.Name)
            and node.test.operand.id == "pdf_document"
        ):
            continue
        if any(
            isinstance(child, ast.Call)
            and _called_function_name(child) == "translate_ir"
            for child in ast.walk(ast.Module(body=node.body, type_ignores=[]))
        ):
            non_pdf_translation_branches.append(node)
    assert len(non_pdf_translation_branches) == 1


def test_translation_prompt_version_tracks_protected_token_retry_contract():
    assert versioned_translation.PROMPT_VERSION == "document-ir-v3"


def test_export_never_emits_untrusted_mineru_html(tmp_path: Path):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("t", "table", 0, 0, [0, 0, 1, 1], structured_content={
            "html": '<img src="http://outside.invalid/secret">', "rows": [["Safe"]]
        })
    ])
    output = render_html(ir, base_dir=tmp_path)
    assert "outside.invalid" not in output
    assert "Safe" in output


def test_reader_exports_render_figure_footnote_immediately_after_caption(tmp_path: Path):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "f", "figure", 0, 0, [0, 0, 1, 1],
            source_content="PRIVATE VISUAL SOURCE",
            structured_content={
                "caption": ["Source caption"], "translated_caption": ["中文图注"],
                "footnote": ["Source note"], "translated_footnote": ["中文脚注"],
                "labels": [{"text": "PRIVATE LABEL"}],
                "translated_labels": ["私有标签"],
                "analysis": "PRIVATE ANALYSIS",
                "translated_analysis": "私有分析",
            },
        )
    ])

    rendered = render_html(ir, base_dir=tmp_path)
    assert rendered.index("中文图注") < rendered.index("中文脚注")
    assert "PRIVATE VISUAL SOURCE" not in rendered
    assert "PRIVATE LABEL" not in rendered
    assert "私有标签" not in rendered
    assert "PRIVATE ANALYSIS" not in rendered
    assert "私有分析" not in rendered
    docx = export_editable_docx(ir, tmp_path / "reader.docx", base_dir=tmp_path)
    document = Document(docx)
    paragraphs = [paragraph.text for paragraph in document.paragraphs]
    assert paragraphs.index("中文脚注") == paragraphs.index("中文图注") + 1
    docx_text = "\n".join(paragraphs + [
        cell.text for table in document.tables for row in table.rows for cell in row.cells
    ])
    assert "PRIVATE VISUAL SOURCE" not in docx_text
    assert "PRIVATE LABEL" not in docx_text
    assert "私有标签" not in docx_text
    assert "PRIVATE ANALYSIS" not in docx_text
    assert "私有分析" not in docx_text
    pdf_path = tmp_path / "reader.pdf"
    _export_reader_pdf_fitz(ir, pdf_path, base_dir=tmp_path)
    with fitz.open(pdf_path) as pdf:
        text = "".join(page.get_text() for page in pdf)
    assert text.index("中文图注") < text.index("中文脚注")
    assert "PRIVATE VISUAL SOURCE" not in text
    assert "PRIVATE LABEL" not in text
    assert "私有标签" not in text
    assert "PRIVATE ANALYSIS" not in text
    assert "私有分析" not in text


def test_unparsed_page_reader_shows_original_preview_and_warning(tmp_path: Path):
    preview = tmp_path / "assets" / "page.png"
    preview.parent.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 600, 1800), False)
    pix.clear_with(255)
    pix.save(preview)
    warning = "第1页未提取到有效内容，当前显示原始页面，未翻译"
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100, "failed", [warning])], [
        BlockIR("fallback", "figure", 0, 0, [0, 0, 1000, 1000],
                asset_ref="assets/page.png",
                structured_content={"unparsed_page": True})
    ])

    rendered = render_html(ir, base_dir=tmp_path)
    assert preview.resolve().as_uri() in rendered
    assert warning in rendered
    figure_start = rendered.index("<figure>")
    warning_at = rendered.index(warning)
    preview_at = rendered.index(preview.resolve().as_uri())
    figure_end = rendered.index("</figure>")
    assert figure_start < warning_at < preview_at < figure_end
    assert rendered.count(warning) == 1

    pdf_path = tmp_path / "failed-reader.pdf"
    _export_reader_pdf_fitz(ir, pdf_path, base_dir=tmp_path)
    with fitz.open(pdf_path) as pdf:
        assert pdf.page_count == 1
        page = pdf[0]
        assert warning in page.get_text()
        assert page.get_images(full=True)


def test_fixed_layout_leaves_entire_failed_source_page_untouched(tmp_path: Path):
    source = _sample_pdf(tmp_path / "source-layout.pdf", "Original failed page")
    warning = "第1页未提取到有效内容"
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 300, 200, "failed", [warning])], [
        BlockIR("text", "paragraph", 0, 0, [20, 20, 250, 60],
                source_content="Original failed page", translation="不应覆盖"),
        BlockIR("fallback", "figure", 0, 1, [0, 0, 1000, 1000],
                structured_content={"unparsed_page": True}, warnings=[warning]),
    ])

    result = export_fixed_layout_pdf(ir, source, tmp_path / "fixed.pdf")

    with fitz.open(source) as original, fitz.open(result.path) as exported:
        original_pix = original[0].get_pixmap(alpha=False)
        exported_pix = exported[0].get_pixmap(alpha=False)
        assert exported[0].get_text() == original[0].get_text()
        assert exported_pix.samples == original_pix.samples


def test_image_only_page_exports_original_preview_with_scope_warning_only(tmp_path: Path):
    source = _sample_pdf(tmp_path / "image-only-source.pdf", "Original image-only page")
    preview = tmp_path / "assets" / "image-only.png"
    preview.parent.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 600, 400), False)
    pix.clear_with(255)
    pix.save(preview)
    warning = "本页仅包含图片内容，按当前文本翻译模式未翻译"
    ir = DocumentIR(
        "mineru", "1", "hash", 1,
        [PageIR(0, 300, 200, "parsed", [warning], "image_only_skipped")],
        [
            BlockIR(
                "fallback", "figure", 0, 0, [0, 0, 1000, 1000],
                asset_ref="assets/image-only.png",
                structured_content={
                    "image_only_page": True,
                    "caption": ["PRIVATE CAPTION"],
                    "translated_caption": ["私有图注"],
                    "footnote": ["PRIVATE FOOTNOTE"],
                    "translated_footnote": ["私有脚注"],
                },
                warnings=[warning],
            ),
        ],
    )

    rendered = render_html(ir, base_dir=tmp_path)
    assert warning in rendered
    assert rendered.index(warning) < rendered.index(preview.resolve().as_uri())
    assert "PRIVATE CAPTION" not in rendered
    assert "私有图注" not in rendered
    assert "PRIVATE FOOTNOTE" not in rendered
    assert "私有脚注" not in rendered

    docx_path = export_editable_docx(
        ir,
        tmp_path / "image-only.docx",
        base_dir=tmp_path,
    )
    image_only_docx = Document(docx_path)
    docx_text = "\n".join(paragraph.text for paragraph in image_only_docx.paragraphs)
    assert "PRIVATE CAPTION" not in docx_text
    assert "私有图注" not in docx_text
    assert "PRIVATE FOOTNOTE" not in docx_text
    assert "私有脚注" not in docx_text
    assert any(warning in comment.text for comment in image_only_docx.comments)

    reader_path = tmp_path / "image-only-reader.pdf"
    _export_reader_pdf_fitz(ir, reader_path, base_dir=tmp_path)
    with fitz.open(reader_path) as reader:
        text = "".join(page.get_text() for page in reader)
        assert warning in text
        assert reader[0].get_images(full=True)
    assert "PRIVATE CAPTION" not in text
    assert "私有图注" not in text
    assert "PRIVATE FOOTNOTE" not in text
    assert "私有脚注" not in text

    fixed = export_fixed_layout_pdf(ir, source, tmp_path / "image-only-fixed.pdf")
    with fitz.open(source) as original, fitz.open(fixed.path) as exported:
        assert exported[0].get_text() == original[0].get_text()
        assert exported[0].get_pixmap(alpha=False).samples == original[0].get_pixmap(alpha=False).samples


def test_fixed_layout_uses_page_level_image_only_disposition_without_preview_block(tmp_path: Path):
    source = _sample_pdf(tmp_path / "page-level-image-only.pdf", "Original source page")
    ir = DocumentIR(
        "mineru", "1", "hash", 1,
        [PageIR(0, 300, 200, "parsed", [], "image_only_skipped")],
        [
            BlockIR(
                "unexpected-text", "paragraph", 0, 0, [20, 20, 250, 60],
                source_content="Original source page",
                translation="不应覆盖",
            ),
        ],
    )

    result = export_fixed_layout_pdf(ir, source, tmp_path / "page-level-fixed.pdf")

    with fitz.open(source) as original, fitz.open(result.path) as exported:
        assert exported[0].get_text() == original[0].get_text()
        assert exported[0].get_pixmap(alpha=False).samples == original[0].get_pixmap(alpha=False).samples


def test_translation_failure_is_counted_instead_of_succeeding_silently(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="control valve")
    ])

    async def fail_batch(*args, **kwargs):
        raise RuntimeError("model unavailable")

    async def fail_single(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", fail_batch)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", fail_single)
    with pytest.raises(versioned_translation.TranslationIncomplete) as error:
        asyncio.run(versioned_translation.translate_ir(
            ir,
            cfg={"use_mock": False, "model_profiles": {"translation_model": {
                "enabled": True, "base_url": "http://llm/v1", "model": "translate",
                "concurrency": 1,
            }}},
            glossary={},
        ))

    assert error.value.failed_ids == ("p0-b0",)
    assert error.value.failure_rules == {"p0-b0": ("translation_failed",)}


def test_fast_path_keeps_source_and_delivers_when_model_translation_fails(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="control valve")
    ])

    async def fail(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", fail)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", fail)
    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir, cfg=_translation_cfg(), glossary={}, allow_partial_delivery=True,
    ))

    assert stats["partial_delivery"] is True
    assert stats["untranslated"] == 1
    assert translated.blocks[0].translation == "control valve"
    assert "翻译失败，已保留原文" in translated.blocks[0].warnings


def test_fast_path_keeps_chinese_prose_when_formula_placeholder_is_omitted(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Pressure drop follows $Re=\\rho vd/\\mu$.",
        )
    ])

    async def translated_without_formula(*args, **kwargs):
        return {"p0-b0": "压降按下式计算。"}

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", translated_without_formula)
    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir, cfg=_translation_cfg(), glossary={}, allow_partial_delivery=True,
    ))

    assert stats["untranslated"] == 0
    assert "压降按下式计算" in translated.blocks[0].translation
    assert "$Re=\\rho vd/\\mu$" in translated.blocks[0].translation


def test_invalid_batch_placeholders_trigger_single_item_recovery(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Flow control valve FV-101 should open at 12.5 MPa",
        )
    ])
    calls = {"single": 0}

    async def invalid_batch(*args, **kwargs):
        return {"p0-b0": "流量控制阀 FV-101 应在 12.5 MPa 时开启"}

    async def valid_single(text, *args, **kwargs):
        calls["single"] += 1
        assert text == "Flow control valve ⟦KEEP_0000⟧ should open at ⟦KEEP_0001⟧"
        return "流量控制阀 ⟦KEEP_0000⟧ 应在 ⟦KEEP_0001⟧ 时开启"

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", invalid_batch)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", valid_single)
    translated, _ = asyncio.run(versioned_translation.translate_ir(
        ir,
        cfg=_translation_cfg(),
        glossary={},
    ))

    assert calls["single"] == 1
    assert translated.blocks[0].translation == "流量控制阀 FV-101 应在 12.5 MPa 时开启"
    assert "protected_tokens_missing" not in translated.blocks[0].warnings


def test_placeholder_loss_after_single_item_recovery_still_fails(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Flow control valve FV-101 should open at 12.5 MPa",
        )
    ])

    async def invalid_translation(*args, **kwargs):
        return {"p0-b0": "流量控制阀 FV-101 应在 12.5 MPa 时开启"}

    async def invalid_single(*args, **kwargs):
        return "流量控制阀 FV-101 应在 12.5 MPa 时开启"

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", invalid_translation)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", invalid_single)
    with pytest.raises(versioned_translation.TranslationIncomplete) as error:
        asyncio.run(versioned_translation.translate_ir(
            ir,
            cfg=_translation_cfg(),
            glossary={},
        ))

    assert error.value.failed_ids == ("p0-b0",)
    assert error.value.failure_rules == {"p0-b0": ("translation_failed",)}


def test_translation_context_masks_neighboring_engineering_tokens(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="control valve FV-101"),
        BlockIR("p0-b1", "paragraph", 0, 1, [0, 20, 100, 40], source_content="feed pump P-202"),
    ])
    captured = []

    async def valid_batch(items, glossary_prompt="", **kwargs):
        captured.append(glossary_prompt)
        return {
            "p0-b0": "控制阀 ⟦KEEP_0000⟧",
            "p0-b1": "进料泵 ⟦KEEP_0000⟧",
        }

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", valid_batch)
    asyncio.run(versioned_translation.translate_ir(
        ir,
        cfg=_translation_cfg(),
        glossary={},
    ))

    context_prompt = "\n".join(captured)
    assert "FV-101" not in context_prompt
    assert "P-202" not in context_prompt
    assert "⟦KEEP_0000⟧" in context_prompt


def test_protected_only_units_bypass_model_and_restore_without_missing(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="FV-101",
        ),
        BlockIR(
            "p0-b1", "paragraph", 0, 1, [0, 20, 100, 40],
            source_content="12.5 MPa",
        ),
        BlockIR(
            "p0-b2", "paragraph", 0, 2, [0, 40, 100, 60],
            source_content="GB 150-2011",
        ),
    ])

    async def unexpected(*args, **kwargs):
        raise AssertionError("纯工程标记不应调用翻译模型")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", unexpected)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", unexpected)

    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir,
        cfg=_translation_cfg(),
        glossary={},
    ))

    assert [block.translation for block in translated.blocks] == [
        "FV-101", "12.5 MPa", "GB 150-2011",
    ]
    assert all(
        "protected_tokens_missing" not in block.warnings
        for block in translated.blocks
    )
    assert stats["untranslated"] == 0


def _translation_cfg():
    return {
        "use_mock": False,
        "enable_document_context": False,
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://llm/v1",
            "model": "translate",
            "concurrency": 1,
        }},
    }
