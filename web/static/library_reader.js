(() => {
  const body=document.body, doc=body.dataset.document, version=body.dataset.version;
  const flow=document.getElementById("reader-flow"), outline=document.getElementById("reader-outline"), sourcePdf=document.getElementById("source-pdf");
  const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  let blocks=[], bookmarks=[];
  function textBlock(b, tag="p") { return `<${tag} id="${b.id}" data-page="${b.page}" class="ir-block ${b.translation_status}"><span class="zh">${esc(b.translation||b.source_content)}</span><span class="en">${esc(b.source_content)}</span>${warnings(b)}</${tag}>`; }
  function warnings(b){return b.warnings?.length?`<small class="ir-warning">需复核：${esc(b.warnings.join("；"))}</small>`:"";}
  function renderBlock(b){
    if(b.type==="title") return textBlock(b,"h2"); if(["paragraph","equation"].includes(b.type)) return textBlock(b);
    if(b.type==="list"){const z=b.structured_content.translated_items||b.structured_content.items||[],e=b.structured_content.items||[];return `<section id="${b.id}" data-page="${b.page}" class="ir-block"><ul>${z.map((x,i)=>`<li><span class="zh">${esc(x)}</span><span class="en">${esc(e[i])}</span></li>`).join("")}</ul>${warnings(b)}</section>`;}
    if(b.type==="table"){const z=b.structured_content.translated_rows||b.structured_content.rows||[],e=b.structured_content.rows||[],cap=b.structured_content.translated_caption||b.structured_content.caption||[];return `<section id="${b.id}" data-page="${b.page}" class="ir-block ir-table">${cap.map(x=>`<h3>${esc(x)}</h3>`).join("")}<table>${z.map((r,ri)=>`<tr>${r.map((c,ci)=>`<td><span class="zh">${esc(c)}</span><span class="en">${esc(e[ri]?.[ci])}</span></td>`).join("")}</tr>`).join("")}</table>${warnings(b)}</section>`;}
    const src=b.asset_ref?`/api/documents/${doc}/assets/${version}/${b.asset_ref}`:"";
    const labels=b.structured_content.labels||[], z=b.structured_content.translated_labels||[];
    const cap=b.structured_content.translated_caption||b.structured_content.caption||[];
    return `<figure id="${b.id}" data-page="${b.page}" class="ir-block">${src?`<img src="${src}">`:""}<figcaption>${cap.map(x=>`<strong>${esc(x)}</strong>`).join("")}${z.map((x,i)=>`<div><span class="zh">${esc(x)}</span><span class="en">${esc(labels[i]?.text||"")}</span></div>`).join("")}</figcaption>${warnings(b)}</figure>`;
  }
  function applyMode(mode){body.dataset.mode=mode;document.querySelectorAll("[data-mode]").forEach(b=>b.classList.toggle("active",b.dataset.mode===mode));}
  fetch(`/api/documents/${doc}/read/${version}`).then(r=>r.json()).then(data=>{
    blocks=data.blocks||[];
    const fallbacks=Array.isArray(data.fallback_events)?data.fallback_events:[];
    const alert=fallbacks.length?`<section class="reader-fallback-alert"><strong>本次解析使用了兜底能力</strong><span>${fallbacks.length} 次模型或服务调用失败，系统已继续解析，建议抽样复核。</span><ul>${fallbacks.map(e=>`<li>${esc(e.service)} ${esc(e.capability)} 调用失败 → 使用 ${esc(e.fallback)}</li>`).join("")}</ul></section>`:"";
    flow.innerHTML=alert+blocks.map(renderBlock).join("");
    outline.innerHTML=blocks.filter(b=>b.type==="title").map(b=>`<a href="#${b.id}">${esc(b.translation||b.source_content)}</a>`).join("");
    flow.querySelectorAll(".ir-block").forEach(el=>el.addEventListener("click",()=>{
      if(sourcePdf) sourcePdf.src=`/api/documents/${doc}/source#page=${Number(el.dataset.page||0)+1}`;
      flow.querySelectorAll(".ir-block.linked").forEach(x=>x.classList.remove("linked")); el.classList.add("linked");
    }));
    restore();
  }).catch(e=>flow.textContent=e.message);
  document.querySelectorAll("[data-mode]").forEach(b=>b.onclick=()=>applyMode(b.dataset.mode));
  document.getElementById("reader-search").oninput=e=>{const q=e.target.value.toLowerCase();document.querySelectorAll(".ir-block").forEach((el,i)=>el.hidden=!!q&&!JSON.stringify(blocks[i]).toLowerCase().includes(q));};
  document.getElementById("reader-bookmark").onclick=()=>{const el=flow.querySelector(".ir-block.linked")||[...flow.querySelectorAll(".ir-block")].find(x=>x.getBoundingClientRect().bottom>80);if(!el)return;const i=bookmarks.indexOf(el.id);if(i>=0)bookmarks.splice(i,1);else bookmarks.push(el.id);renderBookmarks();save();};
  function renderBookmarks(){outline.querySelectorAll(".bookmark-link").forEach(x=>x.remove());bookmarks.forEach(id=>{const b=blocks.find(x=>x.id===id);if(!b)return;const a=document.createElement("a");a.className="bookmark-link";a.href=`#${id}`;a.textContent=`★ ${(b.translation||b.source_content||id).slice(0,32)}`;outline.appendChild(a);});}
  let saveTimer; addEventListener("scroll",()=>{clearTimeout(saveTimer);saveTimer=setTimeout(save,500);});
  async function save(){const max=document.documentElement.scrollHeight-innerHeight,p=max?scrollY/max:0;await fetch(`/api/documents/${doc}/reading-state`,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({progress:p,version_id:version,bookmarks})});}
  async function restore(){const r=await fetch(`/api/documents/${doc}/reading-state`),s=await r.json();bookmarks=Array.isArray(s.bookmarks)?s.bookmarks:[];renderBookmarks();if(s.progress)scrollTo(0,(document.documentElement.scrollHeight-innerHeight)*s.progress);}
})();
