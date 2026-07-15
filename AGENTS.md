# JCEC_TranslatePID — 项目规则

## 这个项目是什么
**JCEC 工译（ProTrans）** —— 中石油吉林化工工程有限公司（JCEC）工艺室用的图纸/文档英译中工具。
含两个模块：**图纸表格翻译**（原 Excel 批量翻译）+ **文档翻译**。本地 Web 应用，业务人员通过浏览器上传英文 Excel / 文档，调用**院内私有化大模型（OpenAI 兼容接口）**翻译，下载中文结果。前端左侧常驻导航分两个独立页面，深色/浅色主题可切换（默认浅色），管理员入口收在侧边栏底部齿轮。

核心价值：解决通用翻译工具「整列翻译行列错位」的痛点 —— 用**带行号的结构化批量翻译**，从机制上保证 A 列英文与 B 列中文逐行严格对齐。

## 目录约定
```
config.py        # 启动期固定配置（.env），禁止硬编码密钥
config_store.py  # 运行时大模型配置，持久化 data/config.json，管理员界面改
app.py           # FastAPI 入口、翻译路由 + 管理员路由
jobs.py          # 内存级任务/进度跟踪
core/            # 业务核心，无 Web 依赖，可单测
  llm_client.py    # OpenAI 兼容客户端（运行时取配置 + mock 模式）
  excel_translator.py
  doc_translator.py  # pdf：reader(段落级整段翻译→重排阅读资源) / layout(块级→图像查看器+并排PDF) / pure(就地中文)；docx/txt 逐段
  glossary.py
web/templates/        # Jinja2：base.html（侧边栏外壳）+ excel/document/admin.html（继承 base）+ _progress.html；viewer.html（固定版面查看页）、reader.html（重排双语阅读页）
web/static/           # app.css（双主题+侧边栏）、app.js（上传/轮询/停止/跨页续跑）、sidebar.js（全站「进行中」提示）、viewer.css/js（固定版面）、reader.css/js（重排阅读）
samples/              # 测试样表/样档
Dockerfile / docker-compose.yml   # Linux + Docker 部署
data/                 # 运行时数据（单卷持久化），不进版本库：
  config.json           # 管理员配置的大模型参数
  terms.json            # 专家词库 {"英文":"中文"}，初始 {}
  uploads/              # 上传
  content/.locks/       # 文档内容哈希发布/数据库提交的跨进程互斥锁（不含业务正文）
  acceptance/           # 四模型生产自动验收语料、临时运行与安全摘要
  outputs/{job}/        # 产出：reader/ | viewer/ | 工程Excel的 translated.xlsx、quality-report.json、render-check/ | *.pdf
  outputs/documents/{asset}/{version}/ # 长期文档库 DOCX 版本：translated.docx、quality-report.json、render-summary.json
  trash/{operation}/    # 工程Excel删除/过期的同文件系统事务暂存；提交后清理，不对外提供下载
  trash/document-purge/{asset}/ # 文档物理删除的可恢复 tombstone 和 manifest
```

## 命名与风格
- 文件/函数/变量用英文 `snake_case`；面向用户的文案用中文。
- `core/` 下模块不依赖 FastAPI，纯函数 + async，方便测试与复用。
- **进度回调契约**：`excel_translator` 与 `doc_translator` 的 `ProgressCb` 统一为 `(stage:str, done:int, total:int)`，`app.py` 用 `lambda s,d,t: jobs.set_progress(job_id,s,d,t)`。改一处必须三处同步（曾因只改一边导致翻译卡死）。阶段含解析/翻译/生成对照视图(逐页)/生成PDF，前端按 `stage` 显示并算 `percent`。
- 新增运行时目录先在本文件登记约定，再使用。

## 安全纪律（红线）
- 密钥/token 只进 `.env` 或运行时 `data/config.json`，**绝不**进代码、commit、日志。`.env`、`data/` 必须在 `.gitignore`。
- 接口返回 api_key 一律掩码（`********`）；保存时掩码占位不覆盖已存值（见 `app.py` 的 `_masked`/`_resolve`）。
- 图纸/文档内容属内部资料，不走任何外部公共接口，只连管理员配置的院内 gpustack 端点。
- `data/` 含业务数据与配置，不进版本库。

## 配置（两层）
- **启动期固定**（`.env`，参考 `.env.example`，重启生效）：`ADMIN_PASSWORD`、`SESSION_SECRET`、批量/并发/超时。
- **运行时可变**（管理员 `/admin` 界面，存 `data/config.json`，即时生效）：以 `model_profiles` 为准，分别配置 `translation_model`、`general_vision_model`、`mineru_api`、`paddle_ocr_vl`、`unlimited_ocr` 及可选复核角色；旧 `base_url/model/vision_model/ocr_*` 字段仅作兼容别名。每个服务的能力测试结果按不泄露密钥的配置指纹保存，连接参数变化后自动回到“未验证”。新增运行时配置项只需加进 `config.LLM_DEFAULTS`，`config_store._ALLOWED` 自动纳入；`app.py` 的 `_resolve` 白名单要同步加。
- `.env` 的 `LLM_*` 仅作首次启动的播种默认值。

### 模型服务协议
- 翻译模型与通用视觉模型：院内 OpenAI 兼容接口。
- MinerU：官方 REST 服务根地址，测试 `/health`，解析调用 `/file_parse`。
- PaddleOCR-VL：官方完整产线服务根地址，调用 `/layout-parsing`；禁止把底层 `/v1` 推理地址填入此项。
- Unlimited-OCR：按官方 vLLM / SGLang 请求配方调用，包含专用提示词、解码参数与流式响应解析。
- 解析服务失败必须记录结构化 `fallback_events`，在任务阶段、完成提示、阅读页和 `quality-report.json` 中说明“调用失败”及所用兜底；翻译模型不可用不得伪装成成功译文。

## 验证命令
```bash
# 装依赖
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
# 本地启动（mock 默认；或在 /admin 勾 mock）
uvicorn app:app --port 8000
# 核心断言：
#  1) 上传 samples/sample_input.xlsx → B 列逐行对齐，空行/重复词不错位
#  2) /admin 错误密码 401、正确登录、保存写入 data/config.json、api_key 掩码、保存不覆盖已存 key
#  3) Docker：docker compose up -d --build（仅在 Linux 服务器，本机若无 docker 跳过）
```
改完必跑上面的验证，不要只改不验。

## 范围
- 已实现：Excel 图纸表格翻译；文档翻译（docx/pdf/txt/md）；管理员配置模型；Docker 部署。
- **PDF 三种产出，前端可多选**（`/api/document` 的 `mode` 收成 list，`translate_document(modes=set)`；reader 走段落级、layout+pure 共用一次块级翻译，避免重复调模型）：
  - `reader`（**重排双语阅读**，默认，文字文档）：`_extract_pdf_paras` 产出有序 **items**（`type:text` 段落 / `type:table` 表格）。段落**同页续行 + 跨页续句合并成整段**（带多矩形 rects、可跨页）。
- **表格（定点 VLM）**：`_find_tables()` 只认**有框线表格**（`lines_strict`）定位区域——⚠️**绝不用 `strategy="text"`**：它会把正文整页误判成表（实测「整篇全是表格」灾难）。框到的表裁成 PNG，`_vlm_read_tables` 交 `llm.vision_table`（qwen-vl）读成**准确英文网格**（治切错/合并格）；**翻译仍走文本模型 + 术语库**（`_translate_items` 逐格）。未配 `vision_model` 则回退 find_tables 网格。无框线表格暂作正文按段翻（不硬认，避免误判）；要支持再走 VLM 区域/整页方案。
- **第一性原理**：PDF 无结构，几何启发式在表格/图里文字处必塌；凡"视觉结构性/不在文字层"的内容渲图交 VLM 读、纯文字走 PyMuPDF。⚠️ **不要引入 `pymupdf_layout`**（Artifex 商业授权 Polyform Noncommercial，公司商用需付费 + 拖 onnxruntime 等重依赖）。`_translate_items` 把 items 摊平（段落整段、表格逐格非空）一次翻译回填。`_build_reader` 出原文页图 + `reader.json`(items)。`/read/{job}` + `reader.js`：左原版式热区、右 **HTML 重排中文**（段落 `.rp`、表格 `<table class=rtable>`）、悬停联动 + Ctrl 跳转 + 显示原文 + 导出。
    - **图片英文 OCR**：抽取时对**任意页里够大的图像块**（`type==1` 且 >80×80）`get_pixmap(clip)` 渲 PNG 入 `ocr_targets`（整页扫描兜底）；`_ocr_into_items` 用 `llm.vision_extract`（qwen-vl，读 `cfg.vision_model`）读出英文作为文本 item 并入、按(页,y)重排。未配 `vision_model` 则跳过。只「读图取字进阅读器」、不做图上原位贴回（VL bbox 不稳）。
  - `layout`（**固定版面对照**，图纸）：`/view/{job}` 图像查看器 + 并排对照 PDF（`_render_sbs`）。
  - `pure`：`_zh_doc` 擦英文（`apply_redactions` 只擦文字、保 `LINE_ART`/`IMAGE`）就地写中文，gap-aware 防重影。
  - 三者中文均用内置 `china-s`；固定版面 `_fit_textbox` 按「向下到下一挡路块」限高 + 降字号；**`insert_textbox` 是整段装不下就不画**，故塞不下时**截断到框内 + 省略号**（`_estimate_clip` 估算 + 收紧重试），从机制上**零重叠、不丢块**；超长译文会截断，完整文字看 reader。
- 后续：图上英文原位贴回（需更稳的 OCR bbox）；术语库管理界面、校对译文自动沉淀词库、多账号。
