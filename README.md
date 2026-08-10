# JCEC 翻译中心

院内私有化的工程文档英译中平台，包含：

- 企业文档库：LDAP 登录、内容哈希去重、分享授权、历史翻译版本、审计、回收站和持久化双语阅读。
- Excel 图纸表格翻译：保留带行号的结构化批量翻译，保证 A/B 列逐行对齐。

所有文档和模型请求只在院内流转。模型密钥保存在 `.env` 或运行时 `data/config.json`，禁止提交到版本库。

## 当前翻译链路

```text
PDF ──→ pinned pdf_trans `/tasks` ──→ `status_url` ──→ `result_url` ──→ `translated_content_list.json`
DOCX/DOC ──→ 本地安全 content-list adapter ──→ `translation_model` ──→ 中文 DOCX / 对比清单 / ZIP
Markdown/TXT ──→ Phase 1 本地 DocumentIR 路径 ──→ `translation_model`
```

现役 PDF 固定执行 pinned `pdf_trans` `/tasks -> status_url -> result_url`；`translated_content_list.json` 是权威译文，`DocumentIR` 仅为翻译完成后的导出兼容投影。

PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`，由 `mineru_api` 每次整篇解析 PDF。`translated_content_list.json` 是权威译文；`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影，MinerU 不直接建立 `DocumentIR`。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；右侧译文按页码单向同步到左侧 PDF，左侧不反向驱动右侧。生产只有 `mineru_api` 与 `translation_model` 两个激活角色；`translation_model` 只处理英译中纯文本。

DOCX/DOC 使用本地安全 content-list adapter，DOCX/DOC 绝不调用 MinerU。DOC 先由受限的 LibreOffice 在私有目录转换为安全 DOCX，再进入同一路径；adapter 发布源 `content_list.json`、`docx_snapshot.json` 和 `assets/`，本地 `translation_model` 通过共享 `pdf_trans` 翻译内核生成权威 `translated_content_list.json`，writer 生成 `translated.docx`，`comparison_manifest.json` 驱动双栏对比。DOC 译文产物固定为 DOCX，结果包保留原始 DOC。图片只保留和展示，不发送给 `translation_model`。Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径；旧的 `DOCX/TXT/MD` 共线路径不再适用于 DOCX。

生产流程只有 `mineru_api` 与 `translation_model` 两个激活角色：`mineru_api` 每次整篇解析 PDF；`translation_model` 只处理英译中纯文本，不读取图片、不负责 PDF 解析。新 PDF 任务每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存；`translated_content_list.json` 是权威译文，`DocumentIR` 仅为导出兼容投影。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；Markdown、页面状态和页码近似对齐，右侧译文单向同步到左侧 PDF。失败页显示“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理。MinerU `base_url` 必须支持 `/tasks`；`hybrid-engine` 不需要 `server_url`，只有 `hybrid-http-client` 使用独立 `server_url`；管理员固定小 PDF 验证 `/tasks`；镜像内置 Node.js 与本地 KaTeX，不依赖运行时 npm 或公网。

## 部署

生产环境需要 Linux、Docker Compose、可访问的 LDAP，以及可访问的 MinerU 和翻译模型院内服务：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
docker compose up -d --build
```

生产必须只使用 `scripts/prepare_dockpilot_env.py` 创建权限为 `0600` 的 `.env.dockpilot`；不要手工编辑 `.env.dockpilot`，也不要提交该文件。

### DockPilot 纯内网离线部署

JCEC 翻译中心采用四服务 Compose 离线包（Web、RQ worker、PostgreSQL、Redis），目标平台固定为 `linux/amd64`。部署服务器无需访问公网，也不会在运行时安装依赖。构建机项目根目录只可由生成器创建 `.env.dockpilot`，并由 Git 和 Docker 构建上下文忽略。参数及校验要求只查看现有生成器帮助，不在部署文档复述目标环境值：

```bash
scripts/prepare_dockpilot_env.py --help
DOCKPILOT_BIN=/path/to/dockpilot scripts/build_dockpilot_bundle.sh
```

生成器的 `--secrets-file` 必须指向权限严格为 `0600` 的受控普通文件；不要把密钥写入命令行、Shell 历史或文档。生成结果固定设置 `SESSION_HTTPS_ONLY=true`。输出路径的父目录必须预先存在且受控，输出路径的父目录不得使用符号链接。不得记录密钥、业务内容或模型原始响应。

构建机无需连接 LDAP；打包只执行配置格式检查、镜像构建和架构检查，不启动项目服务。生成的 Compose 会展开这份环境配置，并固定映射宿主机 `10001` 到 Web 容器的 `8000`。当前发布版本为 `1.2.3`；最终产物上传到 DockPilot 的“Upload Compose”。完整说明见 [docs/DOCKPILOT_DEPLOYMENT.md](docs/DOCKPILOT_DEPLOYMENT.md)。

Compose 会启动 Web、RQ worker、PostgreSQL 和 Redis。业务文件、数据库和队列分别使用 `app-data`、`postgres-data` 和 `redis-data` 命名卷，不依赖项目目录的 bind mount。反向代理启用 HTTPS 后将 `SESSION_HTTPS_ONLY=true`。

本地开发默认可用 SQLite、内联任务和本地管理员登录：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --port 8000
```

入口：

- `/documents`：文档库、翻译和阅读
- `/excel`：Excel 图纸表格翻译
- `/admin`：模型角色、内容和系统管理

## 管理员能力测试

管理员分别配置 MinerU 和翻译模型。翻译模型测试先检查连接，再发送固定英文样例，并验证真实中文和受保护的工程标记；不测试视觉能力。MinerU 测试检查健康状态和真实 PDF 整篇解析。

## 数据与权限

- 服务端流式计算 SHA-256；用户必须实际上传相同文件才能自动获得自己的文档入口。
- 用户可直接分享给 LDAP 用户；未授权用户无法读取原文件、阅读数据或导出物。
- 同一底层文件可去重；每个翻译请求仍生成全新的解析与翻译版本，每个用户保留独立入口和阅读进度。
- 最后引用删除后进入 30 天回收站，管理员操作和查看/分享/下载/删除均写审计日志。

## 验证

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

本地测试不会调用院内模型。真实 MinerU、翻译模型、LDAP、PostgreSQL/Redis 的能力测试和端到端验收必须在院内部署环境完成；如有现成内部样本，可在自动验收之后追加业务抽查，但它不是开放流量的人工前置步骤。
