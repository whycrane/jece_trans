"use strict";

const assert = require("node:assert/strict");
const {
  TaskGenerationGate,
  PendingUploadRecovery,
} = require("../../web/static/engineering_excel.js");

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

function testPendingUploadMatchesCompletedTaskByExactNonceOnly() {
  const pending = {
    filename: "plant.xlsx", started_at: "2026-07-15T01:59:00.000Z",
    client_upload_id: "22222222222222222222222222222222",
  };
  const old = {
    id: "11111111111111111111111111111111", status: "done",
    created_at: "2026-07-15T01:59:30.000Z",
    result: {
      original_filename: "plant.xlsx",
      client_upload_id: "11111111111111111111111111111111",
    },
  };
  const completed = {
    id: "22222222222222222222222222222222", status: "done",
    created_at: "2026-07-15T01:40:00.000Z",
    result: {
      original_filename: "plant.xlsx",
      client_upload_id: "22222222222222222222222222222222",
    },
  };
  assert.equal(PendingUploadRecovery.candidate([old, completed], pending), completed);
  assert.equal(PendingUploadRecovery.candidate([old], pending), null);
  assert.equal(PendingUploadRecovery.candidate([completed], null), null);
}

function testOnly4xxClearsPendingMarker() {
  assert.equal(PendingUploadRecovery.clearOnHttpStatus(400), true);
  assert.equal(PendingUploadRecovery.clearOnHttpStatus(422), true);
  assert.equal(PendingUploadRecovery.clearOnHttpStatus(500), false);
  assert.equal(PendingUploadRecovery.clearOnHttpStatus(0), false);
}

testPendingUploadMatchesCompletedTaskByExactNonceOnly();
testOnly4xxClearsPendingMarker();
