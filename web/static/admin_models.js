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
    "openai/connectivity": "模型连接",
    "openai/translation": "英译中",
    "mineru/health": "健康检查",
    "mineru/parse": "PDF 解析",
  };
  const capabilitiesByService = {
    openai: ["connectivity", "translation"],
    mineru: ["health", "parse"],
  };
  const roleByService = {
    openai: "translation_model",
    mineru: "mineru_api",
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
  function optionalBoolean(id) {
    const selected = byId(id).value;
    return selected === "" ? null : selected === "true";
  }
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
          enable_thinking: optionalBoolean("enable-thinking"),
        },
        mineru_api: {
          ...profile("mineru_api"),
          enabled: byId("mineru-enabled").checked,
          base_url: value("mineru-url"),
          api_key: keepKey("mineru-key"),
          model: "",
          backend: value("mineru-backend") || "hybrid-engine",
          server_url: value("mineru-server-url"),
          timeout: numberValue("mineru-timeout", 1800),
          concurrency: numberValue("mineru-concurrency", 1),
        },
      },
    };
  }

  function capabilityFingerprint(service, config) {
    const profiles = config.model_profiles || {};
    if (service === "openai") {
      const item = profiles.translation_model || {};
      return JSON.stringify({
        base_url: item.base_url || "",
        api_key: item.api_key || "",
        model: item.model || "",
        timeout: Number(item.timeout) || 0,
        concurrency: Number(item.concurrency) || 1,
        enable_thinking: item.enable_thinking,
        temperature: Number(config.temperature ?? 0.2),
        json_mode: !!config.json_mode,
        use_mock: !!config.use_mock,
      });
    }
    const item = profiles.mineru_api || {};
    return JSON.stringify({
      enabled: !!item.enabled,
      base_url: item.base_url || "",
      api_key: item.api_key || "",
      model: item.model || "",
      backend: item.backend || "hybrid-engine",
      server_url: item.server_url || "",
      timeout: Number(item.timeout) || 0,
      concurrency: Number(item.concurrency) || 1,
    });
  }

  function invalidateService(service) {
    const role = roleByService[service];
    activeConfig.service_statuses = {
      ...(activeConfig.service_statuses || {}),
      [role]: {status: "unverified"},
    };
    (capabilitiesByService[service] || []).forEach((capability) => {
      const key = `${service}/${capability}`;
      const resultNode = document.querySelector(`[data-capability-result="${key}"]`);
      if (!resultNode) return;
      resultNode.textContent = `${capabilityLabels[key]}：未验证`;
      resultNode.dataset.state = "unverified";
    });
    renderStatuses(activeConfig);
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
      ["translation_model", "翻译模型"],
      ["mineru_api", "MinerU"],
    ];
    byId("service-overview").innerHTML = overview.map(([role, label]) => {
      const state = (statuses[role] || {}).status || "unverified";
      return `<span class="overview-item" data-state="${state}">${label} · ${statusLabels[state] || "未验证"}</span>`;
    }).join("");
  }

  function updateMineruBackendFields() {
    const remote = value("mineru-backend") === "hybrid-http-client";
    const serverUrl = byId("mineru-server-url");
    serverUrl.required = remote;
    serverUrl.disabled = !remote;
    serverUrl.placeholder = remote ? "http://gpu-inference:8000（必填）" : "hybrid-engine 不需要此地址";
  }

  function applyConfig(config, models) {
    activeConfig = config || activeConfig;
    const translation = profile("translation_model");
    const mineru = profile("mineru_api");
    byId("openai-url").value = translation.base_url || "";
    setKeyPlaceholder("openai-key", !!translation.api_key);
    setSelect("translation-model", translation.model || "", models);
    byId("enable-thinking").value = translation.enable_thinking === true ? "true" : translation.enable_thinking === false ? "false" : "";
    byId("temperature").value = activeConfig.temperature ?? 0.2;
    byId("json-mode").checked = !!activeConfig.json_mode;
    byId("use-mock").checked = !!activeConfig.use_mock;
    byId("mineru-enabled").checked = !!mineru.enabled;
    byId("mineru-url").value = mineru.base_url || "";
    setKeyPlaceholder("mineru-key", !!mineru.api_key);
    byId("mineru-backend").value = mineru.backend || "hybrid-engine";
    byId("mineru-server-url").value = mineru.server_url || "";
    byId("mineru-timeout").value = mineru.timeout || 1800;
    byId("mineru-concurrency").value = mineru.concurrency || 1;
    updateMineruBackendFields();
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
    const requestConfig = collectConfig();
    const requestFingerprint = capabilityFingerprint(service, requestConfig);
    try {
      const result = await post(
        `/api/admin/service-test/${service}/${capability}`,
        requestConfig,
      );
      if (capabilityFingerprint(service, collectConfig()) !== requestFingerprint) {
        invalidateService(service);
        return false;
      }
      if (result.config) activeConfig = result.config;
      const detail = result.ok ? result.summary : result.error;
      resultNode.textContent = `${capabilityLabels[key]}：${result.ok ? "通过" : "失败"}${detail ? " · " + detail : ""}`;
      resultNode.dataset.state = result.ok ? "connected" : "failed";
      renderStatuses(activeConfig);
      return result.ok;
    } catch (error) {
      if (capabilityFingerprint(service, collectConfig()) !== requestFingerprint) {
        invalidateService(service);
        return false;
      }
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

  const invalidateOnEdit = (ids, service) => {
    ids.forEach((id) => {
      const input = byId(id);
      ["input", "change"].forEach((event) => {
        input.addEventListener(event, () => invalidateService(service));
      });
    });
  };
  invalidateOnEdit(
    ["openai-url", "openai-key", "translation-model", "enable-thinking", "temperature", "json-mode", "use-mock"],
    "openai",
  );
  invalidateOnEdit(
    ["mineru-enabled", "mineru-url", "mineru-key", "mineru-backend", "mineru-server-url", "mineru-timeout", "mineru-concurrency"],
    "mineru",
  );
  byId("mineru-backend").addEventListener("change", updateMineruBackendFields);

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
    message("正在从模型网关拉取模型列表…", true);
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
