(() => {
  const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const structured=b=>(b.structured_content&&typeof b.structured_content==="object")?b.structured_content:{};
  const comparisonWarning=block=>{
    const warnings=Array.isArray(block?.warnings)?block.warnings:[];
    return warnings.length?String(warnings[0]).slice(0,512):"";
  };

  function sourcePageForUnit(unit){
    const pages=Array.isArray(unit?.source_pages)?unit.source_pages:[];
    const page=pages.find(value=>Number.isInteger(value)&&value>0);
    return page||1;
  }

  /* Pure, escaped fallback used by tests and by no-JS-safe rendering paths. */
  function renderManifestText(manifest){
    const units=Array.isArray(manifest?.units)?manifest.units:[];
    return units.map(unit=>{
      const status=String(unit?.translation_status||"unknown"),failed=["failed","pending","unknown"].includes(status);
      const translation=failed?"翻译失败，未提供译文":status==="success"?String(unit?.translated_content||""):String(unit?.source_content||"");
      const warning=status==="success"?comparisonWarning(unit):"";
      return `<section class="ir-block" data-source-pages="${sourcePageForUnit(unit)}"><p class="zh">${esc(translation)}</p><p class="en">${esc(unit?.source_content||"")}</p>${warning?`<small class="ir-warning">${esc(warning)}</small>`:""}</section>`;
    }).join("");
  }

  function comparisonAsReaderData(data){
    const units=Array.isArray(data?.units)?data.units:[];
    const pageCount=Number.isInteger(data?.page_count)&&data.page_count>=0?data.page_count:0;
    const failed=new Set(Array.isArray(data?.failed_pages)?data.failed_pages:[]);
    return {
      page_count:pageCount,
      pages:Array.from({length:pageCount},(_, index)=>({
        index, parse_status:failed.has(index+1)?"failed":"parsed", translation_disposition:"translated", warnings:[],
      })),
      blocks:units.map(unit=>({
        id:String(unit?.id||""), type:String(unit?.type||"paragraph"), page:sourcePageForUnit(unit)-1,
        source_pages:Array.isArray(unit?.source_pages)?unit.source_pages:[], order:Number(unit?.order)||0,
        bbox:Array.isArray(unit?.bbox)?unit.bbox:[], source_content:String(unit?.source_content||""),
        translation:unit?.translation_status==="success"?String(unit?.translated_content||""):["skipped","fallback"].includes(unit?.translation_status)?String(unit?.source_content||""):"",
        translation_status:String(unit?.translation_status||"unknown"), warnings:Array.isArray(unit?.warnings)?unit.warnings:[],
        asset_ref:String(unit?.asset_ref||""), structured_content:structured(unit),
      })),
      delivery_summary:{page_summary:{failed:[...failed],partial:[]},untranslated:0},
    };
  }

  function isComparisonManifest(data){
    return ["pdf","docx","doc"].includes(data?.source_kind)&&Array.isArray(data?.units);
  }

  function createPaneController(source,translation,buttons,isMobile=()=>false){
    function select(pane){
      for(const button of buttons||[]){
        const selected=button.dataset.readerPane===pane;
        button.setAttribute("aria-selected",String(selected));
        button.tabIndex=selected?0:-1;
      }
      if(!isMobile()){
        if(source){source.hidden=false;source.setAttribute?.("aria-hidden","false");}
        if(translation){translation.hidden=false;translation.setAttribute?.("aria-hidden","false");}
        return;
      }
      if(source)source.hidden=pane!=="source";
      if(translation)translation.hidden=pane!=="translation";
      if(source)source.setAttribute?.("aria-hidden",String(source.hidden));
      if(translation)translation.setAttribute?.("aria-hidden",String(translation.hidden));
    }
    return {select};
  }

  function renderComparisonDom(flow,manifest,blocks,doc,version){
    flow.replaceChildren();
    const byPage=new Map();
    for(const block of blocks){const page=Number(block.page)||0;if(!byPage.has(page))byPage.set(page,[]);byPage.get(page).push(block);}
    const assetPrefix=`/api/documents/${encodeURIComponent(doc)}/assets/${encodeURIComponent(version)}/`;
    const pair=(parent,translated,source,failed=false)=>{
      const zh=document.createElement("span"),en=document.createElement("span");zh.className="zh";en.className="en";
      zh.textContent=failed?"":String(translated||"");en.textContent=String(source||"");parent.append(zh,en);
      if(failed){const warning=document.createElement("small");warning.className="ir-warning";warning.textContent="翻译失败，未提供译文";parent.append(warning);}
    };
    for(let page=0;page<Number(manifest.page_count||0);page+=1){
      const section=document.createElement("section"),heading=document.createElement("h2");section.className="reader-page";section.dataset.page=String(page);heading.className="reader-page-heading";heading.textContent=`第 ${page+1} 页`;section.append(heading);
      if((manifest.failed_pages||[]).includes(page+1)){const warning=document.createElement("div");warning.className="reader-page-warning";warning.textContent="本页未提取到有效内容，当前显示原始页面，未翻译";section.append(warning);}
      for(const block of byPage.get(page)||[]){
        const item=document.createElement("section"),status=String(block.translation_status||"unknown"),failed=["failed","pending","unknown"].includes(status),fallback=status==="fallback",skipped=status==="skipped",data=structured(block);
        item.className="ir-block";item.id=String(block.id||"");item.dataset.blockId=String(block.id||"");item.dataset.page=String(page);item.dataset.sourcePages=(block.source_pages||[page+1]).join(",");
        if(block.type==="table"){
          const sourceRows=data.source_rows||[],translatedRows=failed?[]:((fallback||skipped)?sourceRows:(data.translated_rows||[]));
          const table=document.createElement("table");for(let row=0;row<Math.max(sourceRows.length,translatedRows.length);row+=1){const tr=document.createElement("tr"),cells=Math.max((sourceRows[row]||[]).length,(translatedRows[row]||[]).length);for(let cell=0;cell<cells;cell+=1){const td=document.createElement("td");pair(td,translatedRows[row]?.[cell],sourceRows[row]?.[cell],failed);tr.append(td);}table.append(tr);}item.append(table);
          if(failed&&!sourceRows.length)pair(item,"",block.source_content,true);
        }else if(["image","figure","chart"].includes(block.type)){
          if(typeof block.asset_ref==="string"&&block.asset_ref.startsWith(assetPrefix)&&!block.asset_ref.split("/").includes("..")){const image=document.createElement("img");image.src=block.asset_ref;image.alt=String(block.source_content||"原始图片");image.loading="lazy";item.append(image);}pair(item,block.translation,block.source_content,failed);
        }else {pair(item,block.translation,block.source_content,failed);}
        if(fallback){const warning=document.createElement("small");warning.className="ir-warning";warning.textContent=(block.warnings||[])[0]||"翻译未完成，已保留原文";item.append(warning);}
        const warningText=comparisonWarning(block);
        if(warningText&&status==="success"){const warning=document.createElement("small");warning.className="ir-warning";warning.textContent=warningText;item.append(warning);}
        const button=document.createElement("button");button.type="button";button.className="reader-source-link";button.textContent=manifest.source_kind==="pdf"?"查看原页":"查看原文";item.append(button);section.append(item);
      }
      flow.append(section);
    }
  }

  function renderSourceManifestDom(flow,manifest,blocks){
    flow.replaceChildren();
    const heading=document.createElement("h2");heading.className="reader-page-heading";heading.textContent="原文结构";flow.append(heading);
    for(const block of blocks){
      const item=document.createElement("section"),data=structured(block);item.className="ir-block";item.dataset.blockId=String(block.id||"");item.id=`source-${String(block.id||"")}`;
      if(block.type==="table"){
        const table=document.createElement("table");for(const row of data.source_rows||[]){const tr=document.createElement("tr");for(const value of row){const td=document.createElement("td");td.textContent=String(value||"");tr.append(td);}table.append(tr);}item.append(table);
      }else if(["image","figure","chart"].includes(block.type)&&block.asset_ref){
        const image=document.createElement("img");image.src=String(block.asset_ref);image.alt="原始图片";image.loading="lazy";item.append(image);
      }else {const text=document.createElement(block.type==="title"?"h3":"p");text.textContent=String(block.source_content||"");item.append(text);}
      flow.append(item);
    }
  }

  function bindManifestCrossPane(sourceFlow,translationFlow,selectPane=()=>{}){
    sourceFlow.querySelectorAll(".ir-block").forEach(item=>item.addEventListener("click",()=>{sourceFlow.querySelectorAll(".ir-block.linked").forEach(node=>node.classList.remove?.("linked"));item.classList.add("linked");}));
    translationFlow.querySelectorAll(".ir-block").forEach(item=>item.addEventListener("click",()=>{const id=String(item.dataset.blockId||"");for(const root of [sourceFlow,translationFlow])root.querySelectorAll(".ir-block.linked").forEach(node=>node.classList.remove?.("linked"));item.classList.add("linked");const peer=[...sourceFlow.querySelectorAll(".ir-block")].find(node=>String(node.dataset.blockId||"")===id);selectPane("source");peer?.classList.add("linked");peer?.scrollIntoView?.({block:"center",behavior:"smooth"});}));
  }

  function renderOutlineDom(outline,blocks){
    outline.replaceChildren();
    for(const block of blocks.filter(item=>item.type==="title")){
      const link=document.createElement("a");link.href=`#${String(block.id||"")}`;link.textContent=String(block.translation||block.source_content||"");outline.append(link);
    }
  }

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
    // Legacy IR keeps its reviewed formula formatter; manifests are rendered by
    // renderComparisonDom with textContent and never enter this HTML path.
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
      const manifest=`/api/documents/${encodeURIComponent(doc)}/assets/${encodeURIComponent(version)}/`;
      if(typeof b.asset_ref==="string"&&b.asset_ref.startsWith(manifest)&&!b.asset_ref.includes("\\")&&!b.asset_ref.split("/").includes(".."))return b.asset_ref;
      const asset=safeAssetRef(b.asset_ref);
      return asset?`/api/documents/${encodeURIComponent(doc)}/assets/${encodeURIComponent(version)}/${asset}`:"";
    }
    const blockAttrs=(b,extraClass="")=>`id="${esc(b.id)}" data-block-id="${esc(b.id)}" data-page="${Number(b.page)||0}" data-source-pages="${esc((Array.isArray(b.source_pages)&&b.source_pages.length?b.source_pages:[Number(b.page||0)+1]).join(","))}" class="${klass(b)}${extraClass?` ${extraClass}`:""}"`;
    const sourceLink=b=>`<button type="button" class="reader-source-link" aria-label="查看第 ${sourcePageForUnit(b)} 页原文">查看原页</button>`;
    const blockShell=(b,content,extraClass="")=>`<section ${blockAttrs(b,extraClass)}>${content}${warnings(b)}${sourceLink(b)}</section>`;
    function textBlock(b,tag="p"){
      const failed=b.translation_status==="failed";
      const translation=failed&&Array.isArray(b.source_pages)?"":(b.translation||b.source_content);
      const failure=failed?'<small class="ir-warning">翻译失败，未提供译文</small>':"";
      return blockShell(b,`<${tag}><span class="zh">${fmt(translation)}</span><span class="en">${fmt(b.source_content)}</span></${tag}>${failure}`);
    }
    function renderBlock(b){
      const data=structured(b);
      if(b.type==="title")return textBlock(b,"h2");
      if(["paragraph","equation"].includes(b.type))return textBlock(b);
      if(b.type==="list"){
        const z=data.translated_items||data.items||[],e=data.items||[];
        return blockShell(b,`<ul>${z.map((x,i)=>`<li><span class="zh">${fmt(x)}</span><span class="en">${fmt(e[i])}</span></li>`).join("")}</ul>`);
      }
      if(b.type==="table"){
        const manifestUnit=Array.isArray(b.source_pages),successful=b.translation_status==="success"||!manifestUnit;
        const sourceRows=data.source_rows||data.rows||[],z=successful?(data.translated_rows||data.rows||[]):[],e=sourceRows,cap=successful?(data.translated_caption||data.caption||[]):[];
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
      const failed=b.translation_status==="failed",failure=failed?'<small class="ir-warning">翻译失败，未提供译文</small>':"";
      return blockShell(b,`<figure>${original?`<img src="${esc(original)}" alt="${esc(b.source_content||b.type||"原页图片")}" loading="lazy" decoding="async">`:""}<figcaption class="image-labels">${failure}${paired(data.translated_caption,data.caption,"strong")}${paired(data.translated_footnote,data.footnote,"small")}</figcaption></figure>`);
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
      if(currentPdfPage===page){timerApi.clearTimeout(pdfTimer);pdfTimer=null;pendingPdfPage=null;return;}
      if(pendingPdfPage===page)return;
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
        if(!el.dataset.sourcePages){showPdfPage(Number(el.dataset.page||0),true);}
        else {const page=String(el.dataset.sourcePages).split(",").map(Number).find(value=>Number.isInteger(value)&&value>0);showPdfPage((page||Number(el.dataset.page||0)+1)-1,true);}
        flow.querySelectorAll(".ir-block.linked").forEach(x=>x.classList.remove?.("linked"));el.classList.add("linked");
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
    module.exports={banner,isRiskBlock,shouldHideBlock,createRenderer,createPdfSynchronizer,connectPageSync,bindBlockClicks,bindManifestCrossPane,sourcePageForUnit,renderManifestText,comparisonAsReaderData,isComparisonManifest,createPaneController,comparisonWarning};
    return;
  }

  const body=document.body,doc=body.dataset.document,version=body.dataset.version;
  const flow=document.getElementById("reader-flow"),outline=document.getElementById("reader-outline"),sourcePdf=document.getElementById("source-pdf"),sourceFlow=document.getElementById("reader-source-flow");
  let blocks=[],bookmarks=[],fallbackPages=new Set(),blockById=new Map();
  const isRisk=b=>isRiskBlock(b,fallbackPages);
  const applyMode=mode=>{body.dataset.mode=mode;document.querySelectorAll("[data-mode]").forEach(b=>b.classList.toggle("active",b.dataset.mode===mode));};
  function applyFilters(){
    const q=document.getElementById("reader-search").value.toLowerCase(),only=document.getElementById("reader-risk-only").checked;
    flow.querySelectorAll(".ir-block").forEach(el=>{el.hidden=shouldHideBlock(blockById.get(el.dataset.blockId),q,only,fallbackPages);});
  }
  const pdfSync=createPdfSynchronizer(sourcePdf,doc,window);
  const paneButtons=[...document.querySelectorAll("[data-reader-pane]")];
  const paneController=createPaneController(document.querySelector(".reader-source"),document.getElementById("reader-flow"),paneButtons,()=>window.matchMedia("(max-width: 1050px)").matches);
  function setReaderPane(pane){
    body.dataset.readerPane=pane;
    paneController.select(pane);
  }
  paneButtons.forEach(button=>{
    button.addEventListener("click",()=>setReaderPane(button.dataset.readerPane));
    button.addEventListener("keydown",event=>{if(["ArrowLeft","ArrowRight","Home","End"].includes(event.key)){event.preventDefault();const next=event.key==="ArrowLeft"||event.key==="Home"?paneButtons[0]:paneButtons[1];next.focus();setReaderPane(next.dataset.readerPane);}});
  });
  setReaderPane("translation");
  addEventListener("resize",()=>setReaderPane(body.dataset.readerPane||"translation"));
  fetch(`/api/documents/${doc}/read/${version}`).then(r=>{if(!r.ok)throw new Error("阅读数据加载失败");return r.json();}).then(data=>{
    const comparison=isComparisonManifest(data);const manifest=comparison?data:null;
    if(comparison)data=comparisonAsReaderData(data);
    blocks=Array.isArray(data.blocks)?data.blocks:[];blockById=new Map(blocks.map(block=>[String(block.id),block]));
    const summary=data.delivery_summary&&typeof data.delivery_summary==="object"?data.delivery_summary:{};
    const pages=summary.page_summary&&typeof summary.page_summary==="object"?summary.page_summary:{};
    fallbackPages=new Set([...(Array.isArray(pages.failed)?pages.failed:[]),...(Array.isArray(pages.partial)?pages.partial:[])].map(x=>Number(x)-1).filter(Number.isInteger));
    const renderer=createRenderer({doc,version,format:s=>window.JcecFormula?.html(s)??esc(s),isRisk});
    if(manifest)renderComparisonDom(flow,manifest,blocks,doc,version);
    else flow.innerHTML=banner(summary)+renderer.renderPages(data,blocks);
    renderOutlineDom(outline,blocks);
    if(manifest&&manifest.source_kind!=="pdf"){
      sourcePdf.hidden=true;sourceFlow.hidden=false;renderSourceManifestDom(sourceFlow,manifest,blocks);bindManifestCrossPane(sourceFlow,flow,setReaderPane);
    }else {sourcePdf.hidden=false;sourceFlow.hidden=true;bindBlockClicks(flow,pdfSync.showPdfPage);connectPageSync(flow,pdfSync.showPdfPage,window.IntersectionObserver);}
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
