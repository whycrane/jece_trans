(() => {
  const file = document.getElementById("library-file"), upload = document.getElementById("library-upload");
  const drop = document.getElementById("library-drop"), msg = document.getElementById("library-message");
  const list = document.getElementById("document-list");
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  file.onchange = () => {
    upload.disabled = !file.files[0];
    drop.classList.toggle("has-file", !!file.files[0]);
    drop.querySelector(".drop-text").textContent = file.files[0]?.name || "选择或拖入PDF";
  };
  upload.onclick = async () => {
    upload.disabled = true; msg.className = "msg"; msg.textContent = "正在上传并计算文件指纹…";
    const data = new FormData(); data.append("file", file.files[0]);
    try {
      const r = await fetch("/api/documents", {method:"POST", body:data});
      const out = await r.json(); if (!r.ok) throw new Error(out.detail || r.status);
      msg.className = "msg ok"; msg.textContent = out.reused ? "发现相同文件，已加入您的文档库。" : "上传完成。";
      await load();
    } catch (e) { msg.className = "msg err"; msg.textContent = e.message; }
    upload.disabled = false;
  };
  async function createVersion(id, force=false) {
    const r = await fetch(`/api/documents/${id}/translations?force=${force}`, {method:"POST"});
    const out = await r.json(); if (!r.ok) throw new Error(out.detail || r.status);
    if (out.reused && out.version.status === "done") location.href = `/documents/${id}/read/${out.version.id}`;
    else if (out.task_id) poll(out.task_id, id);
    await load();
  }
  async function poll(taskId, docId) {
    msg.className = "msg"; msg.textContent = "翻译任务已开始…";
    for (;;) {
      await new Promise(r => setTimeout(r, 1500));
      const r = await fetch(`/api/tasks/${taskId}`), t = await r.json();
      msg.textContent = `${t.stage} ${t.total ? `${t.done}/${t.total}` : ""}`;
      if (t.status === "done") { msg.className="msg ok"; await load(); return; }
      if (["error","cancelled"].includes(t.status)) { msg.className="msg err"; msg.textContent=t.error || t.stage; return; }
    }
  }
  async function shareDocument(id) {
    const username=prompt("输入要分享的LDAP用户名："); if(!username) return;
    const data=new FormData(); data.append("username",username.trim());
    const r=await fetch(`/api/documents/${id}/shares`,{method:"POST",body:data}); const out=await r.json();
    if(!r.ok) throw new Error(out.detail||r.status); msg.className="msg ok"; msg.textContent=`已分享给 ${out.user.display_name||out.user.username}`;
  }
  async function deleteDocument(id) {
    if(!confirm("从您的文档库删除这份文档和入口？最后一个引用删除后将进入30天回收站。")) return;
    const r=await fetch(`/api/documents/${id}`,{method:"DELETE"}); const out=await r.json();
    if(!r.ok) throw new Error(out.detail||r.status); msg.className="msg ok"; msg.textContent="已移入回收站。"; await load();
  }
  async function load() {
    const r = await fetch("/api/documents"), data = await r.json();
    if (!r.ok) { list.innerHTML = `<div class="empty">${esc(data.detail || r.status)}</div>`; return; }
    if (!data.documents.length) { list.innerHTML = '<div class="empty">还没有文档，先上传一份PDF。</div>'; return; }
    list.innerHTML = data.documents.map(d => {
      const v=d.latest_version, done=v?.status === "done";
      const fallbackCount=Number(v?.stats?.fallback_count||0);
      const quality=v?.stats?.quality_level||"";
      const exports=v?.package_ready?`<div class="result-links"><a href="/api/documents/${d.id}/exports/${v.id}/layout-pdf">固定版PDF</a><a href="/api/documents/${d.id}/exports/${v.id}/reader-pdf">阅读版PDF</a><a href="/api/documents/${d.id}/exports/${v.id}/word">Word</a><a href="/api/documents/${d.id}/exports/${v.id}/images">图片</a><a href="/api/documents/${d.id}/exports/${v.id}/quality-html">质量报告</a><a href="/api/documents/${d.id}/exports/${v.id}/package">完整结果包</a></div>`:"";
      return `<article class="doc-card"><div class="doc-icon">PDF</div><div class="doc-main"><h3>${esc(d.filename)}</h3>
        <p>${esc(d.owner)} · ${new Date(d.created_at).toLocaleString()}</p>
        <span class="version-state ${esc(v?.status || "none")}">${esc(v?.status || "尚未翻译")}</span>
        ${quality?`<span class="quality-level">质量：${esc(quality)}</span>`:""}${v?.package_ready?`<span class="package-ready">完整结果包已核验</span>`:""}
        ${fallbackCount?`<span class="fallback-notice">${fallbackCount} 次模型调用失败，已使用兜底解析</span>`:""}${exports}</div>
        <div class="doc-actions">${done ? `<a class="btn compact" href="/documents/${d.id}/read/${v.id}">阅读</a>` : ""}
        <button class="btn ghost compact translate" data-id="${d.id}">${v ? "重新翻译" : "开始翻译"}</button>
        ${d.can_manage?`<button class="btn ghost compact share" data-id="${d.id}">分享</button><button class="btn ghost compact remove" data-id="${d.id}">删除</button>`:""}</div></article>`;
    }).join("");
    list.querySelectorAll(".translate").forEach(b => b.onclick = () => createVersion(b.dataset.id, b.textContent.includes("重新")));
    list.querySelectorAll(".share").forEach(b => b.onclick = () => shareDocument(b.dataset.id).catch(e=>{msg.className="msg err";msg.textContent=e.message;}));
    list.querySelectorAll(".remove").forEach(b => b.onclick = () => deleteDocument(b.dataset.id).catch(e=>{msg.className="msg err";msg.textContent=e.message;}));
  }
  document.getElementById("library-refresh").onclick = load; load();
})();
