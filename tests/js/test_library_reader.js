"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  sourcePageForUnit, createPdfSynchronizer, renderManifestText, createPaneController,
  comparisonAsReaderData, isComparisonManifest,
  bindManifestCrossPane, isRiskBlock, comparisonWarning,
} = require("../../web/static/library_reader.js");

test("comparison unit uses the first one-based source page", () => {
  assert.equal(sourcePageForUnit({source_pages: [3, 4]}), 3);
  assert.equal(sourcePageForUnit({source_pages: []}), 1);
});

test("DOCX and DOC manifests enter the same nonblank comparison reader path", () => {
  for (const source_kind of ["pdf", "docx", "doc"]) {
    const manifest = {
      source_kind, page_count: 1, failed_pages: [],
      units: [{id: "source-1", type: "paragraph", order: 0, source_pages: [1],
        bbox: [0,0,1,1], source_content: "Flow meter", translated_content: "流量计",
        translation_status: "success", warnings: [], asset_ref: "", structured_content: {}}],
    };
    assert.equal(isComparisonManifest(manifest), true);
    const reader = comparisonAsReaderData(manifest);
    assert.equal(reader.blocks.length, 1);
    assert.equal(reader.blocks[0].source_content, "Flow meter");
    assert.equal(reader.blocks[0].translation, "流量计");
  }
  assert.equal(isComparisonManifest({source_kind: "txt", units: []}), false);
});

test("non-PDF translation drives source by stable ID but source never drives translation", () => {
  const makeItem = id => {
    const classes = new Set();
    return {dataset:{blockId:id},listeners:{},classList:{add:x=>classes.add(x),remove:x=>classes.delete(x)},
      addEventListener(name,fn){this.listeners[name]=fn;},scrollIntoView(){this.scrolled=true;},classes};
  };
  const source = makeItem("stable-1"), translated = makeItem("stable-1");
  const root = item => ({querySelectorAll(selector){return selector.includes("linked")?(item.classes.has("linked")?[item]:[]):[item];}});
  const selected=[];
  bindManifestCrossPane(root(source),root(translated),pane=>selected.push(pane));
  source.listeners.click();
  assert.equal(source.classes.has("linked"),true);
  assert.equal(translated.classes.has("linked"),false);
  assert.equal(translated.scrolled,undefined);
  assert.equal(selected.length,0);
  translated.listeners.click();
  assert.equal(selected.at(-1),"source");
  assert.equal(source.scrolled,true);
});

test("mobile tabs only change pane visibility and do not reload the source iframe", () => {
  const source = {hidden: false, src: "/api/documents/doc/source#page=3"};
  const translation = {hidden: false};
  const button = pane => ({dataset: {readerPane: pane}, setAttribute() {}, tabIndex: 0});
  const controller = createPaneController(source, translation, [button("source"), button("translation")], () => true);
  controller.select("translation");
  assert.equal(source.hidden, true);
  assert.equal(translation.hidden, false);
  assert.equal(source.src, "/api/documents/doc/source#page=3");
  controller.select("source");
  const desktop = createPaneController(source, translation, [button("source"), button("translation")], () => false);
  desktop.select("translation");
  assert.equal(source.hidden, false);
  assert.equal(translation.hidden, false);
});

test("new PDF target cancels a stale debounced target", () => {
  const pending = [];
  const timers = {setTimeout: fn => (pending.push(fn), pending.length), clearTimeout: () => { pending.length = 0; }};
  const iframe = {src: "/api/documents/doc/source#page=1"};
  const sync = createPdfSynchronizer(iframe, "doc", timers);
  sync.showPdfPage(4);
  sync.showPdfPage(1);
  for (const callback of pending.splice(0)) callback();
  assert.equal(iframe.src, "/api/documents/doc/source#page=2");
  sync.showPdfPage(1);
  assert.equal(pending.length, 0);
});

test("right-side navigation writes a PDF fragment once and has no reverse driver", () => {
  const timers = {setTimeout: fn => (fn(), 1), clearTimeout: () => {}};
  const iframe = {src: "/api/documents/doc/source#page=1"};
  const sync = createPdfSynchronizer(iframe, "doc", timers);
  sync.showPdfPage(2, true);
  assert.match(iframe.src, /#page=3$/);
  const once = iframe.src;
  sync.showPdfPage(2, true);
  assert.equal(iframe.src, once);
  assert.equal(Object.hasOwn(sync, "onSourceScroll"), false);
});

test("malicious comparison text remains text and failed content is not presented as translation", () => {
  const html = renderManifestText({
    units: [{id: "x", type: "paragraph", source_pages: [1], source_content: "<img onerror=alert(1)>", translated_content: "same", translation_status: "failed", warnings: []}],
  });
  assert.match(html, /&lt;img onerror=alert\(1\)&gt;/);
  assert.equal(html.includes("<img onerror"), false);
  assert.match(html, /翻译失败，未提供译文/);
});

test("skipped and fallback units preserve source semantics without false failure text", () => {
  const html = renderManifestText({units: [
    {translation_status:"skipped",source_pages:[1],source_content:"x + 1",translated_content:""},
    {translation_status:"fallback",source_pages:[1],source_content:"Flow meter",translated_content:""},
  ]});
  assert.equal(html.includes("翻译失败，未提供译文"), false);
  assert.match(html, /x \+ 1/);
  assert.match(html, /Flow meter/);
  assert.equal(isRiskBlock({translation_status:"skipped",warnings:[]}), false);
  assert.equal(isRiskBlock({translation_status:"fallback",warnings:["翻译未完成，已保留原文"]}), true);
});

test("partial successful table keeps translated rows and shows its bounded warning", () => {
  const unit = {
    type:"table", translation_status:"success",
    warnings:["表格有 1 个单元格未翻译，已保留原文"],
    structured_content:{
      source_rows:[["Tag","Service"]],
      translated_rows:[["位号","Service"]],
      translation_partial:true, success_cell_count:1, fallback_cell_count:1,
    },
  };
  const block = comparisonAsReaderData({source_kind:"docx",page_count:1,units:[unit]}).blocks[0];
  assert.deepEqual(block.structured_content.translated_rows, [["位号","Service"]]);
  assert.equal(comparisonWarning(block), "表格有 1 个单元格未翻译，已保留原文");
  assert.equal(isRiskBlock(block), true);
  const fallbackHtml = renderManifestText({units:[unit]});
  assert.match(fallbackHtml, /表格有 1 个单元格未翻译，已保留原文/);
});

test("legacy equations retain the supplied formula formatter", () => {
  const renderer = require("../../web/static/library_reader.js").createRenderer({format: value => `<formula>${value}</formula>`});
  assert.match(renderer.renderBlock({type:"equation",page:0,source_content:"x",translation:"y",structured_content:{}}), /<formula>y<\/formula>/);
});
