"use strict";

const assert = require("node:assert/strict");
const TaskGenerationGate = require("../../web/static/engineering_excel.js");

async function testSlowAResponseCannotOverwriteOrClearB() {
  const gate = new TaskGenerationGate();
  const tokenA = gate.select("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  let releaseA;
  const slowA = new Promise((resolve) => { releaseA = resolve; });

  const tokenB = gate.select("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
  let visibleTask = tokenB.taskId;
  releaseA({ status: 404 });
  const responseA = await slowA;
  if (gate.matches(tokenA.taskId, tokenA.generation) && responseA.status === 404) {
    visibleTask = null;
  }

  assert.equal(gate.matches(tokenA.taskId, tokenA.generation), false);
  assert.equal(gate.matches(tokenB.taskId, tokenB.generation), true);
  assert.equal(visibleTask, tokenB.taskId);
}

testSlowAResponseCannotOverwriteOrClearB();
