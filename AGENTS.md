# JCEC_TranslatePID — 项目规则

## 这个项目是什么
**JCEC 工译（ProTrans）** —— 中石油吉林化工工程有限公司（JCEC）工艺室用的图纸/文档英译中工具。
含两个模块：**图纸表格翻译**（原 Excel 批量翻译）+ **文档翻译**。本地 Web 应用，业务人员通过浏览器上传英文 Excel / 文档，调用**院内私有化大模型（OpenAI 兼容接口）**翻译，下载中文结果。前端左侧常驻导航分两个独立页面，深色/浅色主题可切换（默认浅色），管理员入口收在侧边栏底部齿轮。

核心价值：解决通用翻译工具「整列翻译行列错位」的痛点 —— 用**带行号的结构化批量翻译**，从机制上保证 A 列英文与 B 列中文逐行严格对齐。

## 现役 PDF 翻译合同

- 生产运行时只有 `mineru_api` 与 `translation_model` 两个激活角色；前者整篇解析 PDF，后者仅处理英译中纯文本，不读取图片、不负责 PDF 解析。
- 新 PDF 任务固定执行 pinned `pdf_trans` `/tasks -> status_url -> result_url`；每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存。
- `translated_content_list.json` 是权威译文，`DocumentIR` 仅为导出兼容投影。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。
- 原始图片只展示、不翻译；Markdown、页面状态和页码保持近似对齐。失败页显示“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理；右侧译文单向同步到左侧 PDF。
- PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`，由 `mineru_api` 每次整篇解析 PDF。`translated_content_list.json` 是权威译文；`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影，MinerU 不直接建立 `DocumentIR`。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；右侧译文按页码单向同步到左侧 PDF，左侧不反向驱动右侧。生产只有 `mineru_api` 与 `translation_model` 两个激活角色；`translation_model` 只处理英译中纯文本。
- DOCX/DOC 使用本地安全 content-list adapter，DOCX/DOC 绝不调用 MinerU。DOC 先由受限的 LibreOffice 在私有目录转换为安全 DOCX，再进入同一路径；adapter 发布源 `content_list.json`、`docx_snapshot.json` 和 `assets/`，本地 `translation_model` 通过共享 `pdf_trans` 翻译内核生成权威 `translated_content_list.json`，writer 生成 `translated.docx`，`comparison_manifest.json` 驱动双栏对比。DOC 译文产物固定为 DOCX，结果包保留原始 DOC。图片只保留和展示，不发送给 `translation_model`。Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径；旧的 `DOCX/TXT/MD` 共线路径不再适用于 DOCX。
- MinerU `base_url` 必须支持 `/tasks`，`hybrid-engine` 不需要 `server_url`，仅 `hybrid-http-client` 使用独立 `server_url`；管理员提交固定小 PDF 到 `/tasks` 验证服务。翻译模型用固定英文样例和受保护的工程标记验证英译中，不测试视觉能力。镜像内置 Node.js 与本地 KaTeX 资源，不依赖运行时 npm 或公网。

## 目录约定
```
config.py        # 启动期固定配置（.env），禁止硬编码密钥
config_store.py  # 运行时大模型配置，持久化 data/config.json，管理员界面改
app.py           # FastAPI 入口、翻译路由 + 管理员路由
jobs.py          # 内存级任务/进度跟踪
core/            # 业务核心，无 Web 依赖，可单测
  llm_client.py    # OpenAI 兼容客户端（运行时取配置 + mock 模式）
  excel_translator.py
  pdf_trans_runtime.py  # PDF 现役入口；document_pipeline.py 仅历史/非现役兼容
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
  acceptance/           # 生产验收的临时运行与安全摘要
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
- 不得记录密钥、业务内容或模型原始响应；测试、日志和报告只保留脱敏的结构化结果。

## 配置（两层）
- **启动期固定**（`.env`，参考 `.env.example`，重启生效）：`ADMIN_PASSWORD`、`SESSION_SECRET`、批量/并发/超时。
- **运行时可变**（管理员 `/admin` 界面，存 `data/config.json`，即时生效）：仅配置 `mineru_api` 与 `translation_model`；旧 OCR、视觉、复核和四模型字段只作兼容数据，不能恢复为现役流程。每个服务的能力测试结果按不泄露密钥的配置指纹保存，连接参数变化后自动回到“未验证”。
- `.env` 的 `LLM_*` 仅作首次启动的播种默认值。

### 模型服务协议
- MinerU：官方 REST 服务根地址，测试健康状态并提交真实 PDF 整篇解析。
- 翻译模型：院内文本生成接口，只接收待翻译文本。
- 管理员能力测试依次验证翻译模型连接和固定英文样例英译中，并检查受保护的工程标记；不测试图片输入。
- 解析或翻译失败不得伪装成成功译文；必须保留安全的结构化错误与固定页面提示。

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
- 已实现：工程 Excel 翻译；文档库中的 DOCX/PDF/TXT/MD 翻译；管理员模型配置；Docker 部署。
- PDF 整篇解析先形成 canonical content list，翻译后 `translated_content_list.json` 是权威译文。`DocumentIR` 仅为下游导出的兼容投影，MinerU 不直接建立 `DocumentIR`；原图、表格、公式和失败页均按上述现役合同处理。
- 阅读页按页分组展示译文，保留近似页码对应并提供右到左的单向 PDF 定位。
