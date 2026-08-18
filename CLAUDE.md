# JCEC 翻译中心 — 项目规则

## 定位与当前架构

院内部署的工程文档英译中 Web 应用。用户经 LDAP（开发环境可本地登录）访问文档库和工程 Excel；所有业务文件及模型请求仅在院内流转。

- 文档库：内容哈希去重、版本化翻译、授权分享、审计、阅读进度、回收站和结果包导出。
- PDF：新的 PDF 任务固定使用 pinned `pdf_trans` `/tasks -> status_url -> result_url` 工作流；每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存。`translated_content_list.json` 是权威译文，`DocumentIR` 仅为导出兼容投影。MinerU 返回结构、表格、公式、图片和分页内容；本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；Markdown、页面状态和页码保持近似对齐，解析失败页保留原页预览并显示固定提示“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理。
- PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`，由 `mineru_api` 每次整篇解析 PDF。`translated_content_list.json` 是权威译文；`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影，MinerU 不直接建立 `DocumentIR`。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；右侧译文按页码单向同步到左侧 PDF，左侧不反向驱动右侧。生产只有 `mineru_api` 与 `translation_model` 两个激活角色；`translation_model` 只处理英译中纯文本。
- DOCX/DOC 使用本地安全 content-list adapter，DOCX/DOC 绝不调用 MinerU。DOC 先由受限的 LibreOffice 在私有目录转换为安全 DOCX，再进入同一路径；adapter 发布源 `content_list.json`、`docx_snapshot.json` 和 `assets/`，本地 `translation_model` 通过共享 `pdf_trans` 翻译内核生成权威 `translated_content_list.json`，writer 生成 `translated.docx`，`comparison_manifest.json` 驱动双栏对比。DOC 译文产物固定为 DOCX，结果包保留原始 DOC。图片只保留和展示，不发送给 `translation_model`。Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径；旧的 `DOCX/TXT/MD` 共线路径不再适用于 DOCX。
- 工程 Excel：稳定单元格 ID 批量翻译，保留公式/结构并做确定性质量检查，避免源/译文错位。
- 生产运行时只有两个激活角色：`mineru_api` 每次任务整篇解析 PDF，返回分页内容、表格、公式和原始图片；`translation_model` 只处理英译中纯文本，不读取图片，不负责 PDF 解析。旧 OCR、视觉、复核和四模型字段仅为兼容数据，不能恢复为现役流程。
- 双栏阅读器以右侧译文页面为导航来源：滚动或点击右侧内容时，按页码单向同步到左侧 PDF；左侧操作不反向驱动右侧。

## 目录与边界

- `app.py`：FastAPI、健康检查、遗留轻量接口和管理员接口；`document_api.py`、`engineering_excel_api.py`：持久化业务 API。
- `worker.py`、`task_queue.py`：RQ/内联任务；`database.py`、`models.py`、`migrations/`：持久化。
- `core/`：业务逻辑，不依赖 FastAPI；PDF 现役入口为 `core/pdf_trans_runtime.py`，`core/document_pipeline.py` 仅保留历史/非现役兼容，工程 Excel 入口为 `core/engineering_excel_translator.py`。
- `web/`：Jinja 模板和静态资源。主入口为 `/documents` 与 `/engineering-excel`；`/excel`、`/document` 及 `/api/document` 等为兼容入口，改动前须考虑其既有用户。
- `data/`：唯一持久化卷，含配置、数据库、内容哈希 blob、解析缓存、任务输出、验收和回收站；不得提交。路径常量以 `config.py` 为准。
- `docs/superpowers/{plans,specs,reports}/` 是带日期的历史设计和实施记录，不是当前产品合同；现役使用和运维说明只写 `README.md`、`docs/DOCKPILOT_DEPLOYMENT.md`。

## 配置与安全

- 密钥只能写 `.env` 或运行时 `data/config.json`，绝不写代码、测试输出、日志或提交；`.env`、`.env.dockpilot`、`data/`、业务输出和离线包必须保持忽略。
- 向 API 返回的 `api_key` 必须掩码；掩码/空值保存时必须保留已存密钥。
- 启动期配置由 `.env` 读取；管理员修改的运行时模型配置存 `data/config.json` 并即时生效。新增激活模型角色时同步 `config.LLM_DEFAULTS`、`config_store`、`core/model_profiles.py`、`app.py` 和管理员 UI。
- 管理员 MinerU 能力测试提交固定小 PDF 到 `/tasks`、轮询并验证结果；MinerU `base_url` 必须支持 `/tasks` 异步 API，`backend=hybrid-engine` 时 `server_url` 为空，只有 `hybrid-http-client` 需要独立 `server_url`。翻译模型测试先验证连接，再用固定英文样例和受保护的工程标记验证英译中；不测试视觉能力。Node.js 与本地 KaTeX 资源是镜像内置离线依赖。
- 生产必须使用 `scripts/prepare_dockpilot_env.py` 生成权限为 `0600` 的 `.env.dockpilot`；不要在文档、日志或报告复述 LDAP 地址、DN、密码或业务内容。不得记录密钥、业务内容或模型原始响应。
- 解析/翻译失败不得伪造成功译文；保留安全、结构化的错误和兜底说明。

## 代码约定与验证

- Python 标识符使用 `snake_case`；用户文案使用中文。`core/` 保持可单测的纯业务边界。
- 进度更新使用任务记录的 `(stage, done, total)` 契约；改动 worker、API 和前端轮询时一起验证取消和终态。
- 改动后至少执行：`.venv/bin/python -m compileall -q .` 与 `.venv/bin/python -m pytest -q`。Docker 离线包仅在已准备 Docker、内网凭据和 `linux/amd64` 目标时构建；不得为本地检查启动或修改生产服务。
- 当前版本号权威来源是 `dockpilot.yml`；`docker-compose.yml`、构建脚本、部署文档和打包测试必须保持一致。
