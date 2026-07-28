(() => {
  const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const structured=b=>(b.structured_content&&typeof b.structured_content==="object")?b.structured_content:{};

  function banner(summary={}){
    const pages=summary.page_summary&&typeof summary.page_summary==="object"?summary.page_summary:{};
    const incomplete=[...(Array.isArray(pages.failed)?pages.failed:[]),...(Array.isArray(pages.partial)?pages.partial:[])];
    let message="";
    if(summary.no_effective_translation)message="本次未生成有效译文，右侧显示原始页面";
    else if(incomplete.length)message="部分页面未完整解析，已显示原页或保留原文";
    else if(Number(summary.untranslated)>0)message="部分内容翻译失败，已保留原文";
    return message?`<section class="reader-fallback-alert"><strong>${message}</strong></section>`:"";
  }

  function isRiskBlock(block,fallbackPages=new Set()){
    return Boolean(block?.warnings?.length||["low","failed"].includes(block?.confidence_level)||fallbackPages.has(Number(block?.page)));
  }

  function shouldHideBlock(block,query,onlyRisk,fallbackPages=new Set()){
    if(!block)return true;
    return Boolean((query&&!JSON.stringify(block).toLowerCase().includes(query))||(onlyRisk&&!isRiskBlock(block,fallbackPages)));
  }

  function createRenderer({doc="",version="",format=esc,isRisk=()=>false}={}){
    const fmt=value=>format(value);
    const klass=b=>`ir-block ${esc(b.translation_status||"")}${isRisk(b)?" risk":""}${structured(b).unparsed_page?" unparsed-page":""}`;
    const warnings=b=>!structured(b).unparsed_page&&b.warnings?.length?`<small class="ir-warning">需复核：${esc(b.warnings.join("；"))}</small>`:"";
    function safeAssetRef(value){
      const raw=String(value||"").trim().replaceAll("\\","/");
      const parts=raw.split("/");
      if(!raw||raw.startsWith("/")||!['assets','images'].includes(parts[0])||parts.some(x=>!x||x==="."||x===".."))return "";
      return parts.map(encodeURIComponent).join("/");
    }
    function safeOriginalImageUrl(value){
      const raw=String(value||"").trim();
      const prefix=`/api/documents/${encodeURIComponent(doc)}/package-assets/${encodeURIComponent(version)}/`;
      if(!raw.startsWith(prefix)||raw.includes("\\")||raw.split("/").includes(".."))return "";
      return raw;
    }
    function originalImage(b){
      const data=structured(b),packaged=safeOriginalImageUrl(data.original_image_url);
      if(packaged)return packaged;
      const asset=safeAssetRef(b.asset_ref);
      return asset?`/api/documents/${encodeURIComponent(doc)}/assets/${encodeURIComponent(version)}/${asset}`:"";
    }
    const blockAttrs=(b,extraClass="")=>`id="${esc(b.id)}" data-block-id="${esc(b.id)}" data-page="${Number(b.page)||0}" class="${klass(b)}${extraClass?` ${extraClass}`:""}"`;
    const sourceLink=b=>`<button type="button" class="reader-source-link" aria-label="查看第 ${Number(b.page||0)+1} 页原文">查看原页</button>`;
    const blockShell=(b,content,extraClass="")=>`<section ${blockAttrs(b,extraClass)}>${content}${warnings(b)}${sourceLink(b)}</section>`;
    function textBlock(b,tag="p"){return blockShell(b,`<${tag}><span class="zh">${fmt(b.translation||b.source_content)}</span><span class="en">${fmt(b.source_content)}</span></${tag}>`);}
    function renderBlock(b){
      const data=structured(b);
      if(b.type==="title")return textBlock(b,"h2");
      if(["paragraph","equation"].includes(b.type))return textBlock(b);
      if(b.type==="list"){
        const z=data.translated_items||data.items||[],e=data.items||[];
        return blockShell(b,`<ul>${z.map((x,i)=>`<li><span class="zh">${fmt(x)}</span><span class="en">${fmt(e[i])}</span></li>`).join("")}</ul>`);
      }
      if(b.type==="table"){
        const z=data.translated_rows||data.rows||[],e=data.rows||[],cap=data.translated_caption||data.caption||[];
        const original=originalImage(b);
        const preview=original?`<figure><img src="${esc(original)}" alt="${esc(b.source_content||"原始表格图片")}" loading="lazy" decoding="async"></figure>`:"";
        return blockShell(b,`${preview}${cap.map(x=>`<h3>${fmt(x)}</h3>`).join("")}<table>${z.map((r,ri)=>`<tr>${r.map((c,ci)=>`<td><span class="zh">${fmt(c)}</span><span class="en">${fmt(e[ri]?.[ci])}</span></td>`).join("")}</tr>`).join("")}</table>`,"ir-table");
      }
      const original=originalImage(b);
      const paired=(translated,source,tag)=>{
        const translatedItems=Array.isArray(translated)?translated:[],sourceItems=Array.isArray(source)?source:[];
        return sourceItems.map((sourceValue,index)=>{
          const translatedValue=translatedItems[index],hasTranslation=String(translatedValue??"").trim().length>0;
          return hasTranslation
            ?`<${tag}><span class="zh">${fmt(translatedValue)}</span><span class="en">${fmt(sourceValue)}</span></${tag}>`
            :`<${tag}><span class="reader-source-fallback">${fmt(sourceValue)}</span></${tag}>`;
        }).join("");
      };
      return blockShell(b,`<figure>${original?`<img src="${esc(original)}" alt="${esc(b.source_content||b.type||"原页图片")}" loading="lazy" decoding="async">`:""}<figcaption class="image-labels">${paired(data.translated_caption,data.caption,"strong")}${paired(data.translated_footnote,data.footnote,"small")}</figcaption></figure>`);
    }
    function pageWarning(page,pageBlocks){
      if(page.translation_disposition==="image_only_skipped")return "本页仅包含图片内容，按当前文本翻译模式未翻译";
      if(page.parse_status==="failed"||page.translation_disposition==="parse_failed"||pageBlocks.some(b=>structured(b).unparsed_page))return "本页未提取到有效内容，当前显示原始页面，未翻译";
      if(page.parse_status==="partial")return "本页未完整解析，部分内容已保留原文";
      return Array.isArray(page.warnings)&&page.warnings.length?String(page.warnings[0]):"";
    }
    function renderPages(data,blocks=Array.isArray(data.blocks)?data.blocks:[]){
      const byPage=new Map();
      blocks.forEach(block=>{const page=Number(block.page);if(!Number.isInteger(page)||page<0)return;if(!byPage.has(page))byPage.set(page,[]);byPage.get(page).push(block);});
      byPage.forEach(items=>items.sort((a,b)=>(Number(a.order)||0)-(Number(b.order)||0)||String(a.id||"").localeCompare(String(b.id||""))));
      const pages=(Array.isArray(data.pages)?data.pages:[]).map(page=>({...page,index:Number(page.index)})).filter(page=>Number.isInteger(page.index)&&page.index>=0).sort((a,b)=>a.index-b.index);
      return pages.map(page=>{
        const pageBlocks=byPage.get(page.index)||[],warning=pageWarning(page,pageBlocks);
        const headingId=`reader-page-heading-${page.index}`;
        return `<section class="reader-page" data-page="${page.index}" aria-labelledby="${headingId}"><h2 id="${headingId}" class="reader-page-heading">第 ${page.index+1} 页</h2>${warning?`<div class="reader-page-warning">${esc(warning)}</div>`:""}${pageBlocks.map(b=>renderBlock(b)).join("")}</section>`;
      }).join("");
    }
    return {renderBlock,renderPages,safeAssetRef};
  }

  function createPdfSynchronizer(sourcePdf,doc,timerApi=globalThis){
    const match=String(sourcePdf?.src||"").match(/(?:#|[&#])page=(\d+)/i);
    let currentPdfPage=match&&Number(match[1])>0?Number(match[1])-1:null,pendingPdfPage=null,pdfTimer=null;
    function showPdfPage(page,immediate=false){
      page=Number(page);if(!sourcePdf||!Number.isInteger(page)||page<0)return;
      const load=()=>{pdfTimer=null;pendingPdfPage=null;if(currentPdfPage===page)return;sourcePdf.src=`/api/documents/${doc}/source#page=${page+1}`;currentPdfPage=page;};
      if(immediate){timerApi.clearTimeout(pdfTimer);pdfTimer=null;pendingPdfPage=null;load();return;}
      if(currentPdfPage===page||pendingPdfPage===page)return;
      timerApi.clearTimeout(pdfTimer);pendingPdfPage=page;
      pdfTimer=timerApi.setTimeout(load,200);
    }
    return {showPdfPage};
  }

  function connectPageSync(flow,showPdfPage,IntersectionObserverClass){
    const ratios=new Map(),sections=[...flow.querySelectorAll(".reader-page")];
    if(!sections.length)return null;
    let observer=null;
    if(IntersectionObserverClass){
      observer=new IntersectionObserverClass(entries=>{
        entries.forEach(entry=>ratios.set(entry.target,entry.isIntersecting?entry.intersectionRatio:0));
        const visible=[...ratios.entries()].filter(([,ratio])=>ratio>0).sort((a,b)=>b[1]-a[1]||Number(a[0].dataset.page)-Number(b[0].dataset.page));
        if(visible.length)showPdfPage(Number(visible[0][0].dataset.page));
      },{threshold:[0.25,0.5,0.75]});
      sections.forEach(section=>{ratios.set(section,0);observer.observe(section);});
    }
    showPdfPage(Number(sections[0].dataset.page),true);
    return observer;
  }

  function bindBlockClicks(flow,showPdfPage){
    flow.querySelectorAll(".ir-block").forEach(el=>{
      const activate=()=>{
        showPdfPage(Number(el.dataset.page||0),true);
        flow.querySelectorAll(".ir-block.linked").forEach(x=>x.classList.remove("linked"));el.classList.add("linked");
      };
      el.addEventListener("click",event=>{
        if(event.target?.closest?.(".reader-source-link"))return;
        activate();
      });
      const button=el.querySelector(".reader-source-link");
      if(button)button.addEventListener("click",event=>{event.stopPropagation();activate();});
    });
  }

  if(typeof module!=="undefined"&&module.exports){
    module.exports={banner,isRiskBlock,shouldHideBlock,createRenderer,createPdfSynchronizer,connectPageSync,bindBlockClicks};
    return;
  }

  const body=document.body,doc=body.dataset.document,version=body.dataset.version;
  const flow=document.getElementById("reader-flow"),outline=document.getElementById("reader-outline"),sourcePdf=document.getElementById("source-pdf");
  let blocks=[],bookmarks=[],fallbackPages=new Set(),blockById=new Map();
  const isRisk=b=>isRiskBlock(b,fallbackPages);
  const applyMode=mode=>{body.dataset.mode=mode;document.querySelectorAll("[data-mode]").forEach(b=>b.classList.toggle("active",b.dataset.mode===mode));};
  function applyFilters(){
    const q=document.getElementById("reader-search").value.toLowerCase(),only=document.getElementById("reader-risk-only").checked;
    flow.querySelectorAll(".ir-block").forEach(el=>{el.hidden=shouldHideBlock(blockById.get(el.dataset.blockId),q,only,fallbackPages);});
  }
  const pdfSync=createPdfSynchronizer(sourcePdf,doc,window);
  fetch(`/api/documents/${doc}/read/${version}`).then(r=>{if(!r.ok)throw new Error("阅读数据加载失败");return r.json();}).then(data=>{
    blocks=Array.isArray(data.blocks)?data.blocks:[];blockById=new Map(blocks.map(block=>[String(block.id),block]));
    const summary=data.delivery_summary&&typeof data.delivery_summary==="object"?data.delivery_summary:{};
    const pages=summary.page_summary&&typeof summary.page_summary==="object"?summary.page_summary:{};
    fallbackPages=new Set([...(Array.isArray(pages.failed)?pages.failed:[]),...(Array.isArray(pages.partial)?pages.partial:[])].map(x=>Number(x)-1).filter(Number.isInteger));
    const renderer=createRenderer({doc,version,format:s=>window.JcecFormula?.html(s)??esc(s),isRisk});
    flow.innerHTML=banner(summary)+renderer.renderPages(data,blocks);
    outline.innerHTML=blocks.filter(b=>b.type==="title").map(b=>`<a href="#${esc(b.id)}">${esc(b.translation||b.source_content)}</a>`).join("");
    bindBlockClicks(flow,pdfSync.showPdfPage);
    connectPageSync(flow,pdfSync.showPdfPage,window.IntersectionObserver);
    restore();
  }).catch(e=>flow.textContent=e.message);
  document.querySelectorAll("[data-mode]").forEach(b=>b.onclick=()=>applyMode(b.dataset.mode));
  document.getElementById("reader-search").oninput=applyFilters;
  document.getElementById("reader-risk-only").onchange=applyFilters;
  document.getElementById("reader-bookmark").onclick=()=>{const el=flow.querySelector(".ir-block.linked")||[...flow.querySelectorAll(".ir-block")].find(x=>x.getBoundingClientRect().bottom>80);if(!el)return;const i=bookmarks.indexOf(el.id);if(i>=0)bookmarks.splice(i,1);else bookmarks.push(el.id);renderBookmarks();save();};
  function renderBookmarks(){outline.querySelectorAll(".bookmark-link").forEach(x=>x.remove());bookmarks.forEach(id=>{const b=blocks.find(x=>x.id===id);if(!b)return;const a=document.createElement("a");a.className="bookmark-link";a.href=`#${id}`;a.textContent=`★ ${(b.translation||b.source_content||id).slice(0,32)}`;outline.appendChild(a);});}
  let saveTimer;addEventListener("scroll",()=>{clearTimeout(saveTimer);saveTimer=setTimeout(save,500);});
  async function save(){const max=document.documentElement.scrollHeight-innerHeight,p=max?scrollY/max:0;await fetch(`/api/documents/${doc}/reading-state`,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({progress:p,version_id:version,bookmarks})});}
  async function restore(){const r=await fetch(`/api/documents/${doc}/reading-state`),s=await r.json();bookmarks=Array.isArray(s.bookmarks)?s.bookmarks:[];renderBookmarks();if(s.progress)scrollTo(0,(document.documentElement.scrollHeight-innerHeight)*s.progress);}
})();
