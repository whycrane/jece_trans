(() => {
  const body=document.body,doc=body.dataset.document,version=body.dataset.version;
  const flow=document.getElementById("reader-flow"),outline=document.getElementById("reader-outline"),sourcePdf=document.getElementById("source-pdf");
  const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const fmt=s=>window.JcecFormula?.html(s)??esc(s);
  let blocks=[],bookmarks=[],fallbackPages=new Set(),imageMode="translated";
  const isRisk=b=>(b.warnings?.length||["low","failed"].includes(b.confidence_level)||fallbackPages.has(Number(b.page)));
  const klass=b=>`ir-block ${esc(b.translation_status||"")}${isRisk(b)?" risk":""}`;
  const warnings=b=>b.warnings?.length?`<small class="ir-warning">需复核：${esc(b.warnings.join("；"))}</small>`:"";
  function textBlock(b,tag="p"){return `<${tag} id="${b.id}" data-page="${b.page}" class="${klass(b)}"><span class="zh">${fmt(b.translation||b.source_content)}</span><span class="en">${fmt(b.source_content)}</span>${warnings(b)}</${tag}>`;}
  function renderBlock(b){
    if(b.type==="title")return textBlock(b,"h2");
    if(["paragraph","equation"].includes(b.type))return textBlock(b);
    if(b.type==="list"){
      const z=b.structured_content.translated_items||b.structured_content.items||[],e=b.structured_content.items||[];
      return `<section id="${b.id}" data-page="${b.page}" class="${klass(b)}"><ul>${z.map((x,i)=>`<li><span class="zh">${fmt(x)}</span><span class="en">${fmt(e[i])}</span></li>`).join("")}</ul>${warnings(b)}</section>`;
    }
    if(b.type==="table"){
      const z=b.structured_content.translated_rows||b.structured_content.rows||[],e=b.structured_content.rows||[],cap=b.structured_content.translated_caption||b.structured_content.caption||[];
      return `<section id="${b.id}" data-page="${b.page}" class="${klass(b)} ir-table">${cap.map(x=>`<h3>${fmt(x)}</h3>`).join("")}<table>${z.map((r,ri)=>`<tr>${r.map((c,ci)=>`<td><span class="zh">${fmt(c)}</span><span class="en">${fmt(e[ri]?.[ci])}</span></td>`).join("")}</tr>`).join("")}</table>${warnings(b)}</section>`;
    }
    const original=b.structured_content.original_image_url||(b.asset_ref?`/api/documents/${doc}/assets/${version}/${b.asset_ref}`:"");
    const translated=b.structured_content.translated_image_url||original;
    const labels=b.structured_content.labels||[],z=b.structured_content.translated_labels||[],cap=b.structured_content.translated_caption||b.structured_content.caption||[];
    return `<figure id="${b.id}" data-page="${b.page}" class="${klass(b)}" data-original="${esc(original)}" data-translated="${esc(translated)}">${translated?`<img src="${esc(imageMode==="original"?original:translated)}">`:""}<figcaption class="image-labels">${cap.map(x=>`<strong>${fmt(x)}</strong>`).join("")}${z.map((x,i)=>`<div><span class="zh">${fmt(x)}</span><span class="en">${fmt(labels[i]?.text||"")}</span></div>`).join("")}</figcaption>${warnings(b)}</figure>`;
  }
  function applyMode(mode){body.dataset.mode=mode;document.querySelectorAll("[data-mode]").forEach(b=>b.classList.toggle("active",b.dataset.mode===mode));}
  function applyFilters(){
    const q=document.getElementById("reader-search").value.toLowerCase(),only=document.getElementById("reader-risk-only").checked;
    flow.querySelectorAll(".ir-block").forEach((el,i)=>{el.hidden=(!!q&&!JSON.stringify(blocks[i]).toLowerCase().includes(q))||(only&&!isRisk(blocks[i]));});
  }
  fetch(`/api/documents/${doc}/read/${version}`).then(r=>{if(!r.ok)throw new Error("阅读数据加载失败");return r.json();}).then(data=>{
    blocks=data.blocks||[];
    const fallbacks=Array.isArray(data.fallback_events)?data.fallback_events:[];
    fallbackPages=new Set(fallbacks.filter(x=>Number.isInteger(x.page)).map(x=>Number(x.page)));
    const alert=fallbacks.length?`<section class="reader-fallback-alert"><strong>本次解析使用了兜底能力</strong><span>${fallbacks.length} 次模型或服务调用失败，系统已继续解析，建议抽样复核。</span></section>`:"";
    flow.innerHTML=alert+blocks.map(renderBlock).join("");flow.dataset.imageMode=imageMode;
    outline.innerHTML=blocks.filter(b=>b.type==="title").map(b=>`<a href="#${b.id}">${esc(b.translation||b.source_content)}</a>`).join("");
    flow.querySelectorAll(".ir-block").forEach(el=>el.addEventListener("click",()=>{
      if(sourcePdf)sourcePdf.src=`/api/documents/${doc}/source#page=${Number(el.dataset.page||0)+1}`;
      flow.querySelectorAll(".ir-block.linked").forEach(x=>x.classList.remove("linked"));el.classList.add("linked");
    }));restore();
  }).catch(e=>flow.textContent=e.message);
  document.querySelectorAll("[data-mode]").forEach(b=>b.onclick=()=>applyMode(b.dataset.mode));
  document.getElementById("reader-search").oninput=applyFilters;
  document.getElementById("reader-risk-only").onchange=applyFilters;
  document.querySelectorAll("[data-image-mode]").forEach(button=>button.onclick=()=>{
    imageMode=button.dataset.imageMode;flow.dataset.imageMode=imageMode;
    document.querySelectorAll("[data-image-mode]").forEach(x=>x.classList.toggle("active",x===button));
    flow.querySelectorAll("figure.ir-block").forEach(figure=>{const image=figure.querySelector("img");if(image)image.src=imageMode==="original"?figure.dataset.original:figure.dataset.translated;});
  });
  document.getElementById("reader-bookmark").onclick=()=>{const el=flow.querySelector(".ir-block.linked")||[...flow.querySelectorAll(".ir-block")].find(x=>x.getBoundingClientRect().bottom>80);if(!el)return;const i=bookmarks.indexOf(el.id);if(i>=0)bookmarks.splice(i,1);else bookmarks.push(el.id);renderBookmarks();save();};
  function renderBookmarks(){outline.querySelectorAll(".bookmark-link").forEach(x=>x.remove());bookmarks.forEach(id=>{const b=blocks.find(x=>x.id===id);if(!b)return;const a=document.createElement("a");a.className="bookmark-link";a.href=`#${id}`;a.textContent=`★ ${(b.translation||b.source_content||id).slice(0,32)}`;outline.appendChild(a);});}
  let saveTimer;addEventListener("scroll",()=>{clearTimeout(saveTimer);saveTimer=setTimeout(save,500);});
  async function save(){const max=document.documentElement.scrollHeight-innerHeight,p=max?scrollY/max:0;await fetch(`/api/documents/${doc}/reading-state`,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({progress:p,version_id:version,bookmarks})});}
  async function restore(){const r=await fetch(`/api/documents/${doc}/reading-state`),s=await r.json();bookmarks=Array.isArray(s.bookmarks)?s.bookmarks:[];renderBookmarks();if(s.progress)scrollTo(0,(document.documentElement.scrollHeight-innerHeight)*s.progress);}
})();
