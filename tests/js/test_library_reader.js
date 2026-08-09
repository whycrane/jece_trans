"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  sourcePageForUnit, createPdfSynchronizer, renderManifestText, createPaneController,
} = require("../../web/static/library_reader.js");

test("comparison unit uses the first one-based source page", () => {
  assert.equal(sourcePageForUnit({source_pages: [3, 4]}), 3);
  assert.equal(sourcePageForUnit({source_pages: []}), 1);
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

test("legacy equations retain the supplied formula formatter", () => {
  const renderer = require("../../web/static/library_reader.js").createRenderer({format: value => `<formula>${value}</formula>`});
  assert.match(renderer.renderBlock({type:"equation",page:0,source_content:"x",translation:"y",structured_content:{}}), /<formula>y<\/formula>/);
});
