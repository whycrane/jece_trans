(function () {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const consoleRoot = byId("model-service-console");
  if (!consoleRoot) return;

  let activeConfig = { model_profiles: {}, service_statuses: {} };
  const statusLabels = {
    connected: "已通过",
    partial: "部分通过",
    failed: "测试失败",
    unverified: "未验证",
  };
  const capabilityLabels = {
    "openai/translation": "翻译",
    "openai/vision": "视觉",
    "mineru/health": "健康检查",
    "mineru/parse": "PDF 解析",
    "paddleocr-vl/layout": "版面解析",
    "unlimited-ocr/single": "单页",
    "unlimited-ocr/multi": "多页",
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
    const profiles = JSON.parse(JSON.stringify(activeConfig.model_profiles || {}));
    profiles.translation_model = {
      ...profile("translation_model"), enabled: true, base_url: value("openai-url"),
      api_key: keepKey("openai-key"), model: value("translation-model"),
    };
    profiles.general_vision_model = {
      ...profile("general_vision_model"), enabled: !!value("general-vision-model"),
      base_url: value("openai-url"), api_key: keepKey("openai-key"),
      model: value("general-vision-model"),
    };
    const mineruBackend = value("mineru-backend") || "service-default";
    const mineruUsesHttpClient = ["hybrid-http-client", "vlm-http-client"].includes(mineruBackend);
    profiles.mineru_api = {
      ...profile("mineru_api"), enabled: byId("mineru-enabled").checked,
      base_url: value("mineru-url"), api_key: keepKey("mineru-key"), model: "",
      backend: mineruBackend,
      timeout: numberValue("mineru-timeout", 7200),
      concurrency: numberValue("mineru-concurrency", 1),
    };
    profiles.mineru_vlm = {
      ...profile("mineru_vlm"), enabled: mineruUsesHttpClient && !!value("mineru-server-url"),
      base_url: value("mineru-server-url"),
    };
    profiles.paddle_ocr_vl = {
      ...profile("paddle_ocr_vl"), enabled: byId("paddle-enabled").checked,
      service_kind: value("paddle-url").replace(/\/$/, "").endsWith("/v1") ? "needs_confirmation" : "full_pipeline",
      base_url: value("paddle-url"), api_key: keepKey("paddle-key"), model: "",
      timeout: numberValue("paddle-timeout", 600),
      concurrency: numberValue("paddle-concurrency", 1),
    };
    profiles.unlimited_ocr = {
      ...profile("unlimited_ocr"), enabled: byId("unlimited-enabled").checked,
      engine: value("unlimited-engine"), base_url: value("unlimited-url"),
      api_key: keepKey("unlimited-key"), model: value("unlimited-model"),
      timeout: numberValue("unlimited-timeout", 1200),
      concurrency: numberValue("unlimited-concurrency", 1),
    };
    const workflow={...(activeConfig.four_model_workflow||{}),
      canary_user_ids:value("workflow-canary-users").split(",").map(item=>item.trim()).filter(Boolean),
      canary_document_kinds:byId("workflow-canary-all-pdf").checked?["pdf"]:[],
      mineru_effort:value("workflow-mineru-effort")||"medium",
      unlimited_char_budget:numberValue("workflow-unlimited-budget",12000),
      unlimited_max_pages:numberValue("workflow-unlimited-pages",4),
      render_dpi:numberValue("workflow-render-dpi",300),
      paddle_enhancement:byId("workflow-paddle").checked,
      qwen_adjudication:byId("workflow-qwen-review").checked,
      restricted_recovery:byId("workflow-restricted-recovery").checked,
    };
    return {
      ...activeConfig,
      temperature: numberValue("temperature", 0.2),
      json_mode: byId("json-mode").checked,
      use_mock: byId("use-mock").checked,
      bbox_backend: value("bbox-backend"),
      model_profiles: profiles,
      four_model_workflow: workflow,
    };
  }

  function setSelect(id, selected, models) {
    const select = byId(id);
    const blank = id === "general-vision-model" ? "不启用" : "请选择";
    const values = [...new Set([selected, ...(models || [])].filter(Boolean))];
    select.innerHTML = "";
    const empty = document.createElement("option");
    empty.value = ""; empty.textContent = blank; select.appendChild(empty);
    values.forEach((model) => {
      const option = document.createElement("option");
      option.value = model; option.textContent = model; select.appendChild(option);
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
      ["translation_model", "翻译"], ["general_vision_model", "通用视觉"],
      ["mineru_api", "MinerU"], ["paddle_ocr_vl", "PaddleOCR-VL"],
      ["unlimited_ocr", "Unlimited-OCR"],
    ];
    byId("service-overview").innerHTML = overview.map(([role, label]) => {
      const state = (statuses[role] || {}).status || "unverified";
      return `<span class="overview-item" data-state="${state}">${label} · ${statusLabels[state] || "未验证"}</span>`;
    }).join("");
  }

  function applyConfig(config, models) {
    activeConfig = config || activeConfig;
    const translation = profile("translation_model");
    const vision = profile("general_vision_model");
    const mineru = profile("mineru_api");
    const mineruVlm = profile("mineru_vlm");
    const paddle = profile("paddle_ocr_vl");
    const unlimited = profile("unlimited_ocr");
    byId("openai-url").value = translation.base_url || "";
    setKeyPlaceholder("openai-key", !!translation.api_key);
    setSelect("translation-model", translation.model || "", models);
    setSelect("general-vision-model", vision.enabled ? vision.model || "" : "", models);
    byId("temperature").value = activeConfig.temperature ?? 0.2;
    byId("json-mode").checked = !!activeConfig.json_mode;
    byId("use-mock").checked = !!activeConfig.use_mock;
    const workflow=activeConfig.four_model_workflow||{};
    byId("workflow-canary-users").value=(workflow.canary_user_ids||[]).join(",");
    byId("workflow-canary-all-pdf").checked=(workflow.canary_document_kinds||[]).includes("pdf");
    byId("workflow-mineru-effort").value=workflow.mineru_effort||"medium";
    byId("workflow-unlimited-budget").value=workflow.unlimited_char_budget||12000;
    byId("workflow-unlimited-pages").value=workflow.unlimited_max_pages||4;
    byId("workflow-render-dpi").value=workflow.render_dpi||300;
    byId("workflow-paddle").checked=workflow.paddle_enhancement!==false;
    byId("workflow-qwen-review").checked=workflow.qwen_adjudication!==false;
    byId("workflow-restricted-recovery").checked=!!workflow.restricted_recovery;
    byId("mineru-enabled").checked = !!mineru.enabled;
    byId("mineru-url").value = mineru.base_url || "";
    setKeyPlaceholder("mineru-key", !!mineru.api_key);
    byId("mineru-timeout").value = mineru.timeout || 7200;
    byId("mineru-concurrency").value = mineru.concurrency || 1;
    byId("mineru-backend").value = mineru.backend || "service-default";
    byId("mineru-server-url").value = mineruVlm.base_url || "";
    updateMineruBackendFields();
    byId("paddle-enabled").checked = !!paddle.enabled;
    byId("paddle-url").value = paddle.base_url || "";
    setKeyPlaceholder("paddle-key", !!paddle.api_key);
    byId("paddle-timeout").value = paddle.timeout || 600;
    byId("paddle-concurrency").value = paddle.concurrency || 1;
    byId("unlimited-enabled").checked = !!unlimited.enabled;
    byId("unlimited-engine").value = unlimited.engine || "vllm";
    byId("unlimited-url").value = unlimited.base_url || "";
    setKeyPlaceholder("unlimited-key", !!unlimited.api_key);
    byId("unlimited-model").value = unlimited.model || "Unlimited-OCR";
    byId("unlimited-timeout").value = unlimited.timeout || 1200;
    byId("unlimited-concurrency").value = unlimited.concurrency || 1;
    byId("bbox-backend").value = activeConfig.bbox_backend || "none";
    const bbox = activeConfig.bbox_status_view || {};
    byId("bbox-status").textContent = `位置检测状态：${bbox.label || "未知"}${bbox.detail ? "（" + bbox.detail + "）" : ""}`;
    updatePaddleWarning();
    renderStatuses(activeConfig);
    renderAcceptance(activeConfig);
  }

  function renderAcceptance(config) {
    const acceptance=config.production_acceptance||{},workflow=config.four_model_workflow||{};
    const checks=acceptance.checks||{};
    const caseExecution=checks.case_execution||{};
    const advisoryCount=Number(caseExecution.advisory_count)||0;
    const labels={unverified:"未验证",running:"运行中",passed:"已通过",failed:"未通过",stale:"配置已变化，需重跑"};
    const status=acceptance.status||"unverified";
    byId("acceptance-status").textContent=status==="passed"&&advisoryCount>0?"已通过 · 有告警":labels[status]||status;
    byId("acceptance-status").dataset.state=status;
    byId("acceptance-tested-at").textContent=acceptance.tested_at?`最近验收：${new Date(acceptance.tested_at).toLocaleString()}`:"尚未运行";
    byId("workflow-mode").textContent=`当前模式：${{off:"关闭",admin:"仅管理员",canary:"灰度",on:"全部启用"}[workflow.mode]||"关闭"}`;
    const checksNode=byId("acceptance-checks");
    const checkLabels={source_character_accuracy:"原文识别准确率",reading_order_accuracy:"阅读顺序准确率",table_structure_accuracy:"表格结构准确率",protected_token_retention:"位号、数字与单位保留率",blank_result_pages:"空白结果页",case_execution:"案例执行",services:"必需服务能力",artifacts:"结果包完整性",silent_fallbacks:"兜底记录完整性",performance_regression:"性能回归"};
    const stageLabels={parse:"解析",translation:"翻译",export:"导出",quality:"质量校验",package:"打包"};
    const ruleLabels={translation_failed:"未得到有效中文译文",numbers_changed:"数字不一致",tags_changed:"位号不一致",protected_tokens_missing:"工程标记丢失",quality_gate_failed:"质量门禁未通过",pipeline_failed:"案例流程失败",infrastructure_error:"案例文件处理失败"};
    checksNode.replaceChildren();
    for(const [name,item] of Object.entries(checks)){
      const ok=typeof item?.ok==="boolean"?item.ok:Object.values(item||{}).every(value=>value?.ok!==false);
      const row=document.createElement("div");row.className="admin-row";
      const label=document.createElement("b");label.textContent=name==="case_execution"?`${checkLabels[name]}（核心阻断 ${Number(item?.blocking_count)||0} · 压力告警 ${Number(item?.advisory_count)||0}）`:checkLabels[name]||name;
      const state=document.createElement("span");state.className=ok?"accept-ok":"accept-fail";state.textContent=ok&&Number(item?.advisory_count)>0?"通过（有告警）":ok?"通过":"未通过";
      row.append(label,state);checksNode.append(row);
      if(name==="case_execution"&&Array.isArray(item?.items)){
        const tiered=Array.isArray(item?.blocking_items)||Array.isArray(item?.advisory_items);
        const blocking=tiered?(Array.isArray(item?.blocking_items)?item.blocking_items:[]):item.items;
        const advisory=tiered&&Array.isArray(item?.advisory_items)?item.advisory_items:[];
        const appendFailures=(title,failures)=>{
          if(!failures.length)return;
          const heading=document.createElement("small");heading.textContent=`${title}（${failures.length}）`;checksNode.append(heading);
          for(const failure of failures){
            const detail=document.createElement("small");
            const units=Array.isArray(failure?.unit_ids)&&failure.unit_ids.length?failure.unit_ids.join("、"):"无单元 ID";
            const rules=Array.isArray(failure?.rules)&&failure.rules.length?failure.rules.map(rule=>`${ruleLabels[rule]||"质量门禁未通过"}（${rule}）`).join("、"):"质量门禁未通过";
            const reason=failure?.reason?` · ${failure.reason}`:"";
            detail.textContent=`${failure?.case||"未知案例"} · ${stageLabels[failure?.stage]||failure?.stage||"未知阶段"} · ${units} · ${rules}${reason}`;
            checksNode.append(detail);
          }
        };
        appendFailures("核心阻断",blocking);
        appendFailures("压力告警",advisory);
      }
    }
    if(!Object.keys(checks).length)checksNode.textContent="尚无结果";
    const baseline=acceptance.baseline||{};
    byId("acceptance-baseline").innerHTML=Object.entries(baseline).filter(([,item])=>item&&typeof item==="object").map(([name,item])=>`<div class="admin-row"><b>${name}</b><small>中位数 ${Math.round(item.median||0)} ms · 上限 ${Math.round(item.upper_bound||0)} ms</small></div>`).join("")||"首次通过后自动建立";
    const fallbacks=Array.isArray(acceptance.fallbacks)?acceptance.fallbacks:[];
    byId("acceptance-fallbacks").innerHTML=fallbacks.map(item=>`<div class="admin-row"><b>${item.service||"服务"}</b><span>调用失败 → 使用 ${item.fallback||"已记录兜底"}</span></div>`).join("")||"暂无兜底";
    const history=Array.isArray(workflow.component_history)?workflow.component_history:[];
    byId("component-history").innerHTML=[...history].reverse().map(item=>`<div class="admin-row"><div><b>${item.version_id||"未命名版本"}</b>${item.version_id===workflow.active_component_version?' <span class="term-badge locked">当前</span>':''}</div><small>${item.tested_at?new Date(item.tested_at).toLocaleString():"时间未知"} · 流程 ${item.pipeline_version||"未知"} · 提示词 ${item.prompt_version||"未知"}</small><button type="button" class="btn ghost compact component-rollback" data-version="${item.version_id||''}" ${item.version_id===workflow.active_component_version?'disabled':''}>回退到此版本</button></div>`).join("")||"暂无已验收版本";
    document.querySelectorAll(".component-rollback").forEach(button=>button.addEventListener("click",async()=>{
      if(!confirm("回退后会立即关闭新流程，并要求重新自动验收。确认继续？"))return;
      try{const result=await post("/api/admin/component-rollback",{version_id:button.dataset.version});activeConfig.four_model_workflow=result.workflow;activeConfig.production_acceptance=result.production_acceptance;renderAcceptance(activeConfig);message("已选择回退版本。请先重新运行自动验收，再开放流量。",true);}catch(error){message(error.message,false);}
    }));
    document.querySelectorAll(".workflow-mode").forEach(button=>button.classList.toggle("active",button.dataset.workflowMode===workflow.mode));
  }

  function updatePaddleWarning() {
    byId("paddle-url-warning").hidden = !value("paddle-url").replace(/\/$/, "").endsWith("/v1");
  }

  function updateMineruBackendFields() {
    const backend = value("mineru-backend") || "service-default";
    const isHttpClient = ["hybrid-http-client", "vlm-http-client"].includes(backend);
    const isFullService = backend === "service-default";
    byId("mineru-server-url-field").hidden = !isHttpClient;
    byId("mineru-server-url").required = isHttpClient;
    byId("mineru-health-test").hidden = isFullService;
    byId("mineru-health-result").hidden = isFullService;
    byId("mineru-url-label").textContent = isHttpClient
      ? "MinerU API 服务根地址"
      : "完整 MinerU 服务根地址";
    byId("mineru-mode-note").textContent = isHttpClient
      ? "HTTP Client 模式会把 backend 和 server_url 一并发送给 MinerU API，由它调用外部 VLM 服务。"
      : "完整服务模式没有 /health；应用只调用 /file_parse，并通过真实 PDF 解析验证服务可用性。";
  }

  async function testCapability(button) {
    const service = button.dataset.service;
    const capability = button.dataset.capability;
    const key = `${service}/${capability}`;
    const resultNode = document.querySelector(`[data-capability-result="${key}"]`);
    const original = button.textContent;
    button.disabled = true; button.textContent = "测试中…";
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
      button.disabled = false; button.textContent = original;
    }
  }

  document.querySelectorAll(".capability-test").forEach((button) => {
    button.addEventListener("click", async () => {
      const ok = await testCapability(button);
      message(ok ? "测试通过。" : "调用失败，请检查该服务卡片中的地址、协议和鉴权。", ok);
    });
  });

  byId("btn-test-all").addEventListener("click", async () => {
    const enabled = {
      openai: true,
      mineru: byId("mineru-enabled").checked,
      "paddleocr-vl": byId("paddle-enabled").checked,
      "unlimited-ocr": byId("unlimited-enabled").checked,
    };
    const buttons = [...document.querySelectorAll(".capability-test")].filter((button) => {
      if (button.hidden) return false;
      if (button.dataset.service === "openai" && button.dataset.capability === "vision") {
        return !!value("general-vision-model");
      }
      return enabled[button.dataset.service];
    });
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
    } catch (error) { message("拉取失败：" + error.message, false); }
  });

  byId("btn-save").addEventListener("click", async () => {
    try {
      const config = await post("/api/admin/config", collectConfig());
      applyConfig(config);
      message("配置已保存并启用。发生调用失败时，任务会明确提示并记录所用兜底方式。", true);
    } catch (error) { message("保存失败：" + error.message, false); }
  });

  byId("btn-test-bbox").addEventListener("click", async () => {
    try {
      const result = await post("/api/admin/test-bbox", collectConfig());
      if (result.config) applyConfig(result.config);
      message(result.ok ? `位置检测通过，共识别 ${result.count} 个文本框。` : "位置检测失败：" + result.error, !!result.ok);
    } catch (error) { message("位置检测失败：" + error.message, false); }
  });

  byId("paddle-url").addEventListener("input", updatePaddleWarning);
  byId("mineru-backend").addEventListener("change", updateMineruBackendFields);
  byId("btn-production-acceptance").addEventListener("click", async () => {
    const button=byId("btn-production-acceptance"),progress=byId("acceptance-progress");
    button.disabled=true;progress.textContent="正在创建自动验收任务…";
    try {
      const started=await post("/api/admin/production-acceptance",{});
      for (;;) {
        await new Promise(resolve=>setTimeout(resolve,1500));
        const response=await fetch(`/api/tasks/${started.task_id}`),task=await response.json();
        const terminal=["done","error","cancelled"].includes(task.status);
        const detail=terminal&&task.error?` · ${task.error}`:"";
        progress.textContent=`${task.stage}${task.total?` ${task.done}/${task.total}`:""}${detail}`;
        if(terminal)break;
      }
      const config=await (await fetch("/api/admin/config")).json();applyConfig(config);
    } catch(error) { progress.textContent="自动验收运行失败："+error.message; }
    finally { button.disabled=false; }
  });
  document.querySelectorAll(".workflow-mode").forEach(button=>button.addEventListener("click",async()=>{
    try { const result=await post("/api/admin/workflow-activation",{mode:button.dataset.workflowMode});activeConfig.four_model_workflow=result.workflow;activeConfig.production_acceptance=result.production_acceptance;renderAcceptance(activeConfig);message("工作流模式已更新。",true); }
    catch(error){message(error.message,false);}
  }));
  fetch("/api/admin/config").then((response) => response.json()).then(applyConfig)
    .catch((error) => message("载入模型配置失败：" + error.message, false));
})();
