(function () {
  "use strict";

  const byId = (id) => document.getElementById(id);
  if (!byId("model-service-console")) return;

  let activeConfig = { model_profiles: {}, service_statuses: {} };
  const statusLabels = {
    connected: "已通过",
    partial: "部分通过",
    failed: "测试失败",
    unverified: "未验证",
  };
  const capabilityLabels = {
    "openai/translation": "翻译",
    "openai/vision": "读图与表格",
    "mineru/health": "健康检查",
    "mineru/parse": "PDF 解析",
  };

  function message(text, ok) {
    const node = byId("msg");
    node.textContent = text;
    node.className = "msg " + (ok ? "ok" : "err");
  }

  async function post(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || response.status);
    return payload;
  }

  function value(id) { return byId(id).value.trim(); }
  function numberValue(id, fallback) { return Number(byId(id).value) || fallback; }
  function profile(role) { return (activeConfig.model_profiles || {})[role] || {}; }
  function keepKey(id) { return byId(id).value || "********"; }

  function collectConfig() {
    return {
      ...activeConfig,
      temperature: numberValue("temperature", 0.2),
      json_mode: byId("json-mode").checked,
      use_mock: byId("use-mock").checked,
      model_profiles: {
        translation_model: {
          ...profile("translation_model"),
          enabled: true,
          base_url: value("openai-url"),
          api_key: keepKey("openai-key"),
          model: value("translation-model"),
        },
        mineru_api: {
          ...profile("mineru_api"),
          enabled: byId("mineru-enabled").checked,
          base_url: value("mineru-url"),
          api_key: keepKey("mineru-key"),
          model: "",
          timeout: numberValue("mineru-timeout", 7200),
          concurrency: numberValue("mineru-concurrency", 1),
        },
      },
    };
  }

  function setSelect(id, selected, models) {
    const select = byId(id);
    const values = [...new Set([selected, ...(models || [])].filter(Boolean))];
    select.replaceChildren();
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "请选择";
    select.appendChild(empty);
    values.forEach((model) => {
      const option = document.createElement("option");
      option.value = model;
      option.textContent = model;
      select.appendChild(option);
    });
    select.value = selected || "";
  }

  function setKeyPlaceholder(id, configured) {
    const input = byId(id);
    input.value = "";
    input.placeholder = configured ? "已配置，留空不修改" : "无鉴权可留空";
  }

  function renderStatuses(config) {
    const statuses = config.service_statuses || {};
    document.querySelectorAll("[data-status-role]").forEach((node) => {
      const status = (statuses[node.dataset.statusRole] || {}).status || "unverified";
      node.textContent = statusLabels[status] || "未验证";
      node.dataset.state = status;
    });
    const overview = [
      ["translation_model", "多模态翻译"],
      ["mineru_api", "MinerU"],
    ];
    byId("service-overview").innerHTML = overview.map(([role, label]) => {
      const state = (statuses[role] || {}).status || "unverified";
      return `<span class="overview-item" data-state="${state}">${label} · ${statusLabels[state] || "未验证"}</span>`;
    }).join("");
  }

  function applyConfig(config, models) {
    activeConfig = config || activeConfig;
    const translation = profile("translation_model");
    const mineru = profile("mineru_api");
    byId("openai-url").value = translation.base_url || "";
    setKeyPlaceholder("openai-key", !!translation.api_key);
    setSelect("translation-model", translation.model || "", models);
    byId("temperature").value = activeConfig.temperature ?? 0.2;
    byId("json-mode").checked = !!activeConfig.json_mode;
    byId("use-mock").checked = !!activeConfig.use_mock;
    byId("mineru-enabled").checked = !!mineru.enabled;
    byId("mineru-url").value = mineru.base_url || "";
    setKeyPlaceholder("mineru-key", !!mineru.api_key);
    byId("mineru-timeout").value = mineru.timeout || 7200;
    byId("mineru-concurrency").value = mineru.concurrency || 1;
    renderStatuses(activeConfig);
  }

  async function testCapability(button) {
    const service = button.dataset.service;
    const capability = button.dataset.capability;
    const key = `${service}/${capability}`;
    const resultNode = document.querySelector(`[data-capability-result="${key}"]`);
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "测试中…";
    resultNode.textContent = `${capabilityLabels[key]}：测试中…`;
    resultNode.dataset.state = "testing";
    try {
      const result = await post(`/api/admin/service-test/${service}/${capability}`, collectConfig());
      if (result.config) activeConfig = result.config;
      const detail = result.ok ? result.summary : result.error;
      resultNode.textContent = `${capabilityLabels[key]}：${result.ok ? "通过" : "失败"}${detail ? " · " + detail : ""}`;
      resultNode.dataset.state = result.ok ? "connected" : "failed";
      renderStatuses(activeConfig);
      return result.ok;
    } catch (error) {
      resultNode.textContent = `${capabilityLabels[key]}：失败 · ${error.message}`;
      resultNode.dataset.state = "failed";
      return false;
    } finally {
      button.disabled = false;
      button.textContent = original;
    }
  }

  document.querySelectorAll(".capability-test").forEach((button) => {
    button.addEventListener("click", async () => {
      const ok = await testCapability(button);
      message(ok ? "测试通过。" : "调用失败，请检查地址、协议和鉴权。", ok);
    });
  });

  byId("btn-test-all").addEventListener("click", async () => {
    const enabled = { openai: true, mineru: byId("mineru-enabled").checked };
    const buttons = [...document.querySelectorAll(".capability-test")]
      .filter((button) => enabled[button.dataset.service]);
    byId("btn-test-all").disabled = true;
    let passed = 0;
    for (const button of buttons) if (await testCapability(button)) passed += 1;
    byId("btn-test-all").disabled = false;
    message(`已完成 ${buttons.length} 项测试，${passed} 项通过，${buttons.length - passed} 项失败。`, passed === buttons.length);
  });

  byId("btn-models").addEventListener("click", async () => {
    message("正在从 OpenAI 兼容网关拉取模型列表…", true);
    try {
      const result = await post("/api/admin/models", collectConfig());
      activeConfig = result.config || activeConfig;
      applyConfig(activeConfig, result.models || []);
      message(`已获取 ${result.models.length} 个模型。`, true);
    } catch (error) {
      message("拉取失败：" + error.message, false);
    }
  });

  byId("btn-save").addEventListener("click", async () => {
    try {
      const config = await post("/api/admin/config", collectConfig());
      applyConfig(config);
      message("配置已保存并启用。", true);
    } catch (error) {
      message("保存失败：" + error.message, false);
    }
  });

  fetch("/api/admin/config").then((response) => response.json()).then(applyConfig)
    .catch((error) => message("载入模型配置失败：" + error.message, false));
})();
