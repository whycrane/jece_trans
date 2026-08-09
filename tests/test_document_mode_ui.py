import asyncio
import inspect
from pathlib import Path
import subprocess

import core.doc_translator as doc_translator
import core.document_export as document_export


ROOT = Path(__file__).resolve().parents[1]


def test_active_docs_describe_full_mineru_plain_text_translation_contract():
    rule_paths = ("AGENTS.md", "CLAUDE.md")
    operator_paths = ("README.md", "docs/DOCKPILOT_DEPLOYMENT.md")
    paths = (*rule_paths, *operator_paths, "web/templates/admin.html")
    documents = {path: (ROOT / path).read_text(encoding="utf-8") for path in paths}

    def has_any(text, *variants):
        return any(variant in text for variant in variants)

    for path in (*rule_paths, *operator_paths):
        text = documents[path]
        assert "`mineru_api`" in text and "`translation_model`" in text
        assert has_any(text, "MinerU 整篇", "MinerU整篇", "整篇解析 PDF")
        assert "英译中纯文本" in text
        assert "不读取图片" in text and "不负责 PDF 解析" in text
        assert "mineru_api" in text and "整篇解析 PDF" in text
        assert has_any(
            text,
            "每次翻译请求都创建新的解析与翻译版本",
            "每次翻译请求都创建全新的解析与翻译版本",
        )
        assert "不检查或复用历史译文" in text
        assert "不共享 PDF 解析缓存" in text

    for path in operator_paths:
        text = documents[path]
        assert has_any(
            text,
            "图片保持原样，不翻译图片",
            "原始图片保持不变",
            "原始图片只展示、不翻译",
        )
        assert "本页未提取到有效内容，当前显示原始页面，未翻译" in text
        assert "其他页面继续处理" in text
        assert "右侧译文" in text and "单向同步到左侧 PDF" in text
        assert all(marker in text for marker in ("Markdown", "页码", "页面状态"))

    for path in rule_paths:
        text = documents[path]
        assert has_any(
            text,
            "图片保持原样，不翻译图片",
            "原始图片保持不变",
            "原始图片只展示、不翻译",
        )
        assert all(marker in text for marker in ("Markdown", "页码", "页面状态"))
        assert "本页未提取到有效内容，当前显示原始页面，未翻译" in text
        assert "其他页面继续处理" in text
        assert "右侧译文" in text and "单向同步到左侧 PDF" in text
        assert "固定英文样例" in text and "工程标记" in text
        assert has_any(text, "不测试视觉能力", "不测试图片输入")

    admin = documents["web/templates/admin.html"]
    assert 'data-service-card="openai"' in admin and "<h3>翻译模型</h3>" in admin
    assert "不处理图片" in admin and "PDF解析" in admin
    assert "测试模型连接" in admin and "测试英译中" in admin

    retired_patterns = (
        "多模态翻译模型",
        "多模态模型翻译",
        "多模态英译中模型",
        "兼具文本、视觉能力",
        "同时承担文本翻译和页面读图",
        "文本翻译/视觉读图",
        "异常页才",
        "无可用文本的异常页",
        "按页读图兜底",
        "PyMuPDF 原生文本",
        "MinerU/GPUStack/OCR 院内端点",
        "四模型自动验收",
        "四模型生产自动验收",
        "翻译和复核模型",
        "裁决模型",
    )
    for phrase in retired_patterns:
        assert all(phrase not in text for text in documents.values()), phrase
    for vendor_name in ("混元", "hy-mt", "Hunyuan", "Qwen"):
        assert all(vendor_name.lower() not in text.lower() for text in documents.values())


def test_active_docs_keep_non_pdf_phase_one_contract_accurate():
    for relative in ("README.md", "docs/DOCKPILOT_DEPLOYMENT.md", "AGENTS.md", "CLAUDE.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert "DOCX/TXT/MD" in text
        assert "现有本地 DocumentIR 路径" in text
        assert "右侧译文" in text and "左侧" in text
        assert "图片" in text and "不翻译" in text


def test_docx_has_single_layout_word_contract_and_pdf_modes_are_grouped():
    template = (ROOT / "web/templates/document.html").read_text(encoding="utf-8")
    script = (ROOT / "web/static/app.js").read_text(encoding="utf-8")

    assert 'data-pdf-modes' in template
    assert 'data-docx-mode-note' in template
    assert "保版式中文 Word" in template
    assert 'value="reader"' in template
    assert 'value="layout"' in template
    assert 'value="pure"' in template
    assert 'value="images"' not in template
    assert "PDF 请使用文档库；图片及图片内文字保持原样" in template
    assert 'images: "⤓ 翻译图片 ZIP"' not in script
    assert 'endsWith(".docx")' in script
    assert 'pdfModes.hidden = isDocx' in script
    assert 'docxModeNote.hidden = !isDocx' in script
    assert 'fd.append("mode", "reader")' in script


def test_reader_exposes_risk_filter_without_translated_image_modes():
    html = (ROOT / "web/templates/library_reader.html").read_text(encoding="utf-8")
    css = (ROOT / "web/static/app.css").read_text(encoding="utf-8")

    assert 'id="reader-risk-only"' in html
    assert "reader-image-tabs" not in html
    assert "data-image-mode" not in html
    assert "reader-image-tabs" not in css
    assert "data-image-mode" not in css


def test_reader_groups_every_page_and_uses_original_images_only():
    script = (ROOT / "web/static/library_reader.js").read_text(encoding="utf-8")

    assert "new Map" in script
    assert "data.pages" in script
    assert 'class="reader-page"' in script
    assert 'data-page="${page.index}"' in script
    assert "第 ${page.index+1} 页" in script
    assert "original_image_url" in script
    assert "safeAssetRef" in script
    assert "translated_image_url" not in script
    assert "translated_asset_ref" not in script
    assert "imageMode" not in script
    assert "translated_labels" not in script


def test_active_exports_and_offline_reader_have_no_visual_translation_modes():
    export_renderers = "\n".join(
        inspect.getsource(renderer)
        for renderer in (
            document_export.render_html,
            document_export._append_docx_block,
            document_export._export_reader_pdf_fitz,
        )
    )
    script = (ROOT / "web/static/offline_reader.js").read_text(encoding="utf-8")
    html = (ROOT / "web/static/offline_reader.html").read_text(encoding="utf-8")

    for derived_field in (
        "translated_asset_ref",
        "translated_labels",
        "translated_analysis",
    ):
        assert derived_field not in script
    assert 'id="image-mode"' not in html
    assert 'value="translated"' not in html
    assert 'value="labels"' not in html
    assert "原图" in html
    assert "translated_labels" not in export_renderers
    assert "translated_analysis" not in export_renderers


def test_offline_reader_preview_kind_uses_page_state_and_parse_failure_precedence():
    script_path = ROOT / "web/static/offline_reader.js"
    harness = r'''
const assert = require("assert");
const reader = require(process.argv[1]);
const pages = reader.buildPageMap([
  {index:1,parse_status:"parsed",translation_disposition:"image_only_skipped"},
  {index:2,parse_status:"failed",translation_disposition:"image_only_skipped"},
  {index:3,parse_status:"parsed",translation_disposition:"parse_failed"},
]);
const pageOnlySkip = {page:1,warnings:["scope"],confidence_level:"high",structured_content:{}};
const scopeOnlySkip = {page:1,warnings:["本页仅包含图片内容，按当前文本翻译模式未翻译"],confidence_level:"high",structured_content:{}};
const missingPreview = {page:1,warnings:[
  "本页仅包含图片内容，按当前文本翻译模式未翻译",
  "原始图片资源不可用，已省略图片预览",
],confidence_level:"high",structured_content:{}};
const conflict = {page:2,warnings:["scope"],confidence_level:"high",structured_content:{image_only_page:true}};
const dispositionFailure = {page:3,warnings:[],confidence_level:"high",structured_content:{}};
const blockFailure = {page:1,warnings:[],confidence_level:"high",structured_content:{unparsed_page:true}};
assert.strictEqual(reader.previewKind(pageOnlySkip,pages),"image_only");
assert.strictEqual(reader.previewKind(conflict,pages),"parse_failed");
assert.strictEqual(reader.previewKind(dispositionFailure,pages),"parse_failed");
assert.strictEqual(reader.previewKind(blockFailure,pages),"parse_failed");
assert(reader.previewWarning(pageOnlySkip,pages).includes("仅包含图片内容"));
assert(reader.previewWarning(conflict,pages).includes("未提取到有效内容"));
assert.strictEqual(reader.isRiskBlock(scopeOnlySkip,pages),false);
assert.deepStrictEqual(reader.reviewWarnings(scopeOnlySkip,pages),[]);
assert.strictEqual(reader.isRiskBlock(missingPreview,pages),true);
assert.deepStrictEqual(reader.reviewWarnings(missingPreview,pages),["原始图片资源不可用，已省略图片预览"]);
assert.strictEqual(reader.isRiskBlock(conflict,pages),true);
'''
    result = subprocess.run(
        ["node", "-e", harness, str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_reader_failed_page_warns_before_original_preview_and_banner_is_safe():
    script = (ROOT / "web/static/library_reader.js").read_text(encoding="utf-8")

    assert "unparsed_page" in script
    assert "unparsed-page" in script
    assert "reader-page-warning" in script
    warning = script.index("本页未提取到有效内容")
    preview = script.index("renderBlock(b)", warning)
    assert warning < preview
    assert "本次未生成有效译文，右侧显示原始页面" in script
    assert "部分页面未完整解析，已显示原页或保留原文" in script
    assert "部分内容翻译失败，已保留原文" in script
    assert "fallback_events" not in script


def test_reader_scroll_and_click_sync_pdf_in_one_direction():
    script = (ROOT / "web/static/library_reader.js").read_text(encoding="utf-8")

    assert "new IntersectionObserver" in script
    assert "[0.25,0.5,0.75]" in script.replace(" ", "")
    assert "setTimeout" in script and "200" in script
    assert "showPdfPage" in script
    assert "source#page=${page+1}" in script
    assert "showPdfPage(Number(el.dataset.page||0),true)" in script.replace(" ", "")
    assert "sourcePdf.addEventListener" not in script


def test_reader_javascript_behavior_with_fake_dom():
    script_path = ROOT / "web/static/library_reader.js"
    harness = r'''
const assert = require("assert");
const reader = require(process.argv[1]);
const blocks = [
  {id:"late",type:"table",page:0,order:9,source_content:"Late",asset_ref:"assets/table.png",structured_content:{rows:[["Late"]]}},
  {id:"early",type:"title",page:0,order:1,source_content:"Early",structured_content:{}},
  {id:"image-only",type:"figure",page:1,order:0,asset_ref:"assets/figure.png",
   structured_content:{image_only_page:true,caption:["Original caption"],translated_caption:["译文图注"],
     labels:[{text:"PRIVATE LABEL"}],translated_labels:["私有标签"],analysis:"PRIVATE ANALYSIS",translated_analysis:"私有分析"}},
  {id:"fallback",type:"figure",page:2,order:0,asset_ref:"assets/page.png",
   warnings:["本页未提取到有效内容，当前显示原始页面，未翻译"],
   structured_content:{unparsed_page:true}},
];
const data = {
  pages:[
    {index:0,parse_status:"parsed",translation_disposition:"translated"},
    {index:1,parse_status:"parsed",translation_disposition:"image_only_skipped"},
    {index:2,parse_status:"failed",translation_disposition:"parse_failed"},
  ],
  blocks,
};
const renderer = reader.createRenderer({doc:"doc",version:"version"});
const html = renderer.renderPages(data, blocks);
assert.strictEqual((html.match(/class="reader-page"/g)||[]).length, 3);
assert(html.includes('aria-labelledby="reader-page-heading-1"'));
assert(html.includes('<h2 id="reader-page-heading-1" class="reader-page-heading">第 2 页</h2>'));
assert(html.indexOf('id="early"') < html.indexOf('id="late"'));
assert(html.includes('<h2><span class="zh">Early</span>'));
assert(html.includes('<table><tr><td>'));
assert(html.includes('/assets/version/assets/table.png'));
assert(html.indexOf('/assets/version/assets/table.png') < html.indexOf('<table><tr><td>'));
assert(html.indexOf('</h2>') < html.indexOf('class="reader-source-link"',html.indexOf('id="early"')));
assert(html.indexOf('</table>') < html.indexOf('class="reader-source-link"',html.indexOf('id="late"')));
const warning = "本页未提取到有效内容，当前显示原始页面，未翻译";
assert.strictEqual(html.split(warning).length - 1, 1);
assert(html.indexOf(warning) < html.indexOf('/assets/version/assets/page.png'));
const imageOnlyWarning = "本页仅包含图片内容，按当前文本翻译模式未翻译";
assert.strictEqual(html.split(imageOnlyWarning).length - 1, 1);
assert(html.indexOf(imageOnlyWarning) < html.indexOf('/assets/version/assets/figure.png'));
assert(html.includes("译文图注"));
assert(html.includes("Original caption"));
assert(!html.includes("PRIVATE LABEL"));
assert(!html.includes("私有标签"));
assert(!html.includes("PRIVATE ANALYSIS"));
assert(!html.includes("私有分析"));
assert(html.includes('loading="lazy" decoding="async"'));
assert.strictEqual((html.match(/class="reader-source-link"/g)||[]).length,4);
assert(html.includes('<button type="button" class="reader-source-link"'));
assert(html.includes('aria-label="查看第 1 页原文"'));
assert(!html.includes('role="button"'));
assert(!html.includes('tabindex='));
assert(!html.includes("translated_image_url"));

const visualFallbacks = [
  {id:"absent",type:"figure",page:0,structured_content:{
    caption:["Absent <caption>"],footnote:["Absent & footnote"],
  }},
  {id:"blank",type:"figure",page:0,structured_content:{
    caption:["Blank caption"],translated_caption:["   "],
    footnote:["Blank footnote"],translated_footnote:[""],
  }},
  {id:"shorter",type:"figure",page:0,structured_content:{
    caption:["Caption one","Caption two"],translated_caption:["图注一"],
    footnote:["Footnote one","Footnote two"],translated_footnote:["脚注一"],
  }},
  {id:"non-array",type:"figure",page:0,structured_content:{
    caption:["Safe caption"],translated_caption:"错误形状",
    footnote:["Safe footnote"],translated_footnote:{value:"错误形状"},
  }},
].map(block=>renderer.renderBlock(block)).join("");
assert(visualFallbacks.includes('<span class="reader-source-fallback">Absent &lt;caption&gt;</span>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Absent &amp; footnote</span>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Blank caption</span>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Blank footnote</span>'));
assert(visualFallbacks.includes('<strong><span class="zh">图注一</span><span class="en">Caption one</span></strong>'));
assert(visualFallbacks.includes('<small><span class="zh">脚注一</span><span class="en">Footnote one</span></small>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Caption two</span>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Footnote two</span>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Safe caption</span>'));
assert(visualFallbacks.includes('<span class="reader-source-fallback">Safe footnote</span>'));
assert(!visualFallbacks.includes("错误形状"));
const englishModeVisible = visualFallbacks.replace(/<span class="zh">.*?<\/span>/g,"");
assert(englishModeVisible.includes('<span class="reader-source-fallback">Blank caption</span>'));
assert(englishModeVisible.includes('<span class="reader-source-fallback">Caption two</span>'));
assert(englishModeVisible.includes('<span class="reader-source-fallback">Footnote two</span>'));

const fallbackPages=new Set();
assert.strictEqual(reader.shouldHideBlock({confidence_level:"low"},"",true,fallbackPages),false);
assert.strictEqual(reader.shouldHideBlock({confidence_level:"failed"},"",true,fallbackPages),false);
assert.strictEqual(reader.shouldHideBlock({confidence_level:"high"},"",true,fallbackPages),true);

assert(reader.banner({no_effective_translation:true,page_summary:{failed:[1]},untranslated:2}).includes("本次未生成有效译文"));
assert(reader.banner({page_summary:{failed:[1]},untranslated:2}).includes("部分页面未完整解析"));
assert(reader.banner({page_summary:{failed:[],partial:[]},untranslated:2}).includes("部分内容翻译失败"));

const timers=[];
const timerApi={
  setTimeout(fn,delay){timers.push({fn,delay,cancelled:false});return timers.length-1;},
  clearTimeout(id){if(timers[id])timers[id].cancelled=true;},
};
let iframeSrc="/api/documents/doc/source#page=1",iframeAssignments=0;
const iframe={get src(){return iframeSrc;},set src(value){iframeAssignments+=1;iframeSrc=value;}};
const sync=reader.createPdfSynchronizer(iframe,"doc",timerApi);
const sections=[0,1].map(page=>({dataset:{page:String(page)}}));
const flow={querySelectorAll(selector){assert.strictEqual(selector,".reader-page");return sections;}};
class FakeObserver {
  constructor(callback,options){this.callback=callback;this.options=options;FakeObserver.instance=this;}
  observe(section){(this.observed||(this.observed=[])).push(section);}
}
reader.connectPageSync(flow,sync.showPdfPage,FakeObserver);
assert.strictEqual(iframe.src,"/api/documents/doc/source#page=1");
assert.strictEqual(iframeAssignments,0);
assert.deepStrictEqual(FakeObserver.instance.options.threshold,[0.25,0.5,0.75]);
FakeObserver.instance.callback([{target:sections[0],isIntersecting:true,intersectionRatio:0.75}]);
assert.strictEqual(timers.length,0);
assert.strictEqual(iframeAssignments,0);
FakeObserver.instance.callback([
  {target:sections[0],isIntersecting:false,intersectionRatio:0},
  {target:sections[1],isIntersecting:true,intersectionRatio:0.75},
]);
assert.strictEqual(timers.at(-1).delay,200);
assert.strictEqual(iframe.src,"/api/documents/doc/source#page=1");
timers.at(-1).fn();
assert.strictEqual(iframe.src,"/api/documents/doc/source#page=2");

const handlers={},buttonHandlers={};
const sourceButton={addEventListener(type,handler){buttonHandlers[type]=handler;}};
const block={dataset:{page:"2"},classList:{add(value){this.value=value;}},querySelector(selector){assert.strictEqual(selector,".reader-source-link");return sourceButton;},addEventListener(type,handler){handlers[type]=handler;}};
const clickFlow={querySelectorAll(selector){return selector===".ir-block"?[block]:[];}};
reader.bindBlockClicks(clickFlow,sync.showPdfPage);
handlers.click({target:{closest(){return null;}}});
assert.strictEqual(iframe.src,"/api/documents/doc/source#page=3");
assert.strictEqual(block.classList.value,"linked");
assert.strictEqual(handlers.keydown,undefined);
iframeSrc="/api/documents/doc/source#page=1";
const keyboardSync=reader.createPdfSynchronizer(iframe,"doc",timerApi);
reader.bindBlockClicks(clickFlow,keyboardSync.showPdfPage);
let stopped=false;
buttonHandlers.click({stopPropagation(){stopped=true;}});
assert(stopped);
assert.strictEqual(iframe.src,"/api/documents/doc/source#page=3");

let blankSrc="",blankAssignments=0;
const blankIframe={get src(){return blankSrc;},set src(value){blankAssignments+=1;blankSrc=value;}};
const blankSync=reader.createPdfSynchronizer(blankIframe,"doc",timerApi);
reader.connectPageSync(flow,blankSync.showPdfPage,null);
assert.strictEqual(blankAssignments,1);
assert.strictEqual(blankIframe.src,"/api/documents/doc/source#page=1");
'''
    completed = subprocess.run(
        ["node", "-e", harness, str(script_path)],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_library_offers_all_verified_result_formats():
    script = (ROOT / "web/static/library.js").read_text(encoding="utf-8")

    for role in ("layout-pdf", "reader-pdf", "word", "images", "quality-html", "package"):
        assert f"/${{v.id}}/{role}" in script


def test_pdf_visual_reading_uses_the_translation_model_without_legacy_vision_model(monkeypatch):
    cfg = {
        "use_mock": False,
        "vision_model": "",
        "ocr_backend": "vision",
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://intranet/v1",
            "api_key": "secret",
            "model": "multimodal",
        }},
    }

    class FakeLLM:
        async def ocr_extract(self, _png, _cfg):
            return "Pump station"

        async def vision_table(self, _png, _cfg):
            return [["Tag", "Service"], ["FV-101", "Flow valve"]]

    monkeypatch.setattr(doc_translator.config_store, "get", lambda: cfg)
    monkeypatch.setattr(doc_translator, "llm", FakeLLM())
    items = []
    asyncio.run(doc_translator._ocr_into_items(
        items, [{"page": 0, "rect": {"page": 0, "x": 0, "y": 0, "w": 100, "h": 100}, "png": b"image"}], None,
    ))
    table_items = [{"type": "table", "rows": [["fallback"]], "png": b"table"}]
    asyncio.run(doc_translator._vlm_read_tables(table_items, None))

    assert items[0]["text"] == "Pump station"
    assert table_items[0]["rows"] == [["Tag", "Service"], ["FV-101", "Flow valve"]]


def test_legacy_bbox_configuration_never_invokes_paddleocr(monkeypatch):
    cfg = {
        "use_mock": False,
        "bbox_backend": "paddleocr",
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://intranet/v1",
            "api_key": "secret",
            "model": "multimodal",
        }},
    }
    paddle_called = False

    def unexpected_paddle(*_args, **_kwargs):
        nonlocal paddle_called
        paddle_called = True
        raise AssertionError("legacy PaddleOCR must not be called")

    class FakeLLM:
        async def ocr_extract(self, _png, _cfg):
            return "Pump station"

        async def translate_batch(self, texts, _glossary):
            return {key: f"译 {value}" for key, value in texts.items()}

        async def translate_text(self, text, _glossary):
            return f"译 {text}"

    monkeypatch.setattr(doc_translator.config_store, "get", lambda: cfg)
    monkeypatch.setattr(doc_translator, "llm", FakeLLM())
    monkeypatch.setattr(doc_translator, "detect_text_boxes", unexpected_paddle, raising=False)
    item = {
        "type": "figure",
        "png": b"image",
        "rect": {"page": 0, "x": 0, "y": 0, "w": 100, "h": 100},
    }

    asyncio.run(doc_translator._translate_items([item], None))

    assert paddle_called is False
    assert item["ocr_lines"][0]["bbox_source"] == "estimated"
