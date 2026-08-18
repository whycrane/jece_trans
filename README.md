# JCEC 翻译中心

院内部署的工程文档英译中平台，业务文件和模型请求均只在院内流转。

- **企业文档库**：LDAP 登录（本地开发可用本地登录）、内容哈希去重、版本化翻译、授权分享、审计、阅读进度、回收站和结果包导出。
- **工程 Excel**：用稳定单元格 ID 批量翻译，保留工作簿结构和公式，并生成确定性质量报告，避免源/译文错位。

密钥只可保存在 `.env` 或运行时 `data/config.json`，不得提交到版本库。

## 当前翻译链路

```text
PDF ──→ 固定版 pdf_trans `/tasks` ──→ `status_url` ──→ `result_url` ──→ `translated_content_list.json`
                  ├─派生 DocumentIR 兼容投影──────────────────────────→ 既有导出 / 双语阅读 / ZIP
                  └─原始图片只展示、不翻译────────────────────────────→ 双语网页 / 结果包
DOCX/DOC ──→ 本地安全 content-list adapter ──→ `translation_model` ──→ 中文 DOCX / 对比清单 / ZIP
Markdown/TXT ──→ Phase 1 本地 DocumentIR 路径 ──→ `translation_model` ──→ 同一结果包
Excel ────────→ 稳定单元格 ID 批量翻译 ───────────→ 中文 Excel
```

生产流程只有两个激活服务：

1. `mineru_api`：每次任务整篇解析 PDF，返回分页内容、表格、公式和原始图片。
2. `translation_model`：只处理英译中纯文本，不读取图片，不负责 PDF 解析。

新的 PDF 任务固定执行 `pdf_trans` 的 `/tasks -> status_url -> result_url` 工作流；每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存。`translated_content_list.json` 是权威译文，`DocumentIR` 仅为既有导出和兼容阅读器生成的派生投影。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。图片只展示、不翻译；Markdown、页面状态和页码保持近似对齐，右侧译文滚动或点击按页码单向同步到左侧 PDF，左侧操作不反向驱动译文。

PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`，由 `mineru_api` 每次整篇解析 PDF。`translated_content_list.json` 是权威译文；`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影，MinerU 不直接建立 `DocumentIR`。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；右侧译文按页码单向同步到左侧 PDF，左侧不反向驱动右侧。生产只有 `mineru_api` 与 `translation_model` 两个激活角色；`translation_model` 只处理英译中纯文本。

DOCX/DOC 使用本地安全 content-list adapter，DOCX/DOC 绝不调用 MinerU。DOC 先由受限的 LibreOffice 在私有目录转换为安全 DOCX，再进入同一路径；adapter 发布源 `content_list.json`、`docx_snapshot.json` 和 `assets/`，本地 `translation_model` 通过共享 `pdf_trans` 翻译内核生成权威 `translated_content_list.json`，writer 生成 `translated.docx`，`comparison_manifest.json` 驱动双栏对比。DOC 译文产物固定为 DOCX，结果包保留原始 DOC。图片只保留和展示，不发送给 `translation_model`。Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径；旧的 `DOCX/TXT/MD` 共线路径不再适用于 DOCX。

某页未提取到有效内容时，该页不进入翻译：右侧展示原始页面并标注“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理。系统不会为失败页伪造译文。

## 本地开发

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --port 8000
```

开发环境默认使用 SQLite、内联任务和本地管理员登录。入口：

- `/documents`：文档库、翻译和阅读
- `/engineering-excel`：持久化工程 Excel 任务
- `/excel`：兼容的轻量 Excel 页面
- `/admin`：模型配置、内容和系统管理

管理员在 `/admin` 为 MinerU 和翻译模型配置 `base_url`、`api_key`、模型名、超时和并发。MinerU `base_url` 必须支持 `/tasks` 异步 API；`backend` 使用 `hybrid-engine`，只有 `hybrid-http-client` 需要单独 `server_url`。管理员 MinerU 能力测试提交固定小 PDF 到 `/tasks`、轮询并验证结果；翻译模型测试先检查连接，再发送固定英文样例，并验证真实中文和受保护的工程标记，不测试视觉能力。镜像内置 Node.js 和本地 KaTeX 资源，公式校验不依赖运行时 npm 或公网。API 返回的密钥始终掩码；保存空值或掩码不会覆盖已存密钥。

## DockPilot 纯内网离线部署

生产目标为 `linux/amd64` 的四服务 Compose 包：Web、RQ worker、PostgreSQL 和 Redis。业务文件、数据库和队列使用 `app-data`、`postgres-data`、`redis-data` 命名卷；运行时不会安装依赖或访问公网。

在受控构建机仅通过生成器创建 `.env.dockpilot`；不要手工编辑 `.env.dockpilot`。生成器写入随机生产密钥并设置 `0600`，文件由 Git 和 Docker 构建上下文忽略。参数及校验要求只查看现有生成器帮助，不在部署文档复述目标环境值：

```bash
scripts/prepare_dockpilot_env.py --help
```

生成器的 `--secrets-file` 必须指向受控目录中的非符号链接普通文件且权限为 `0600`；输出路径的父目录不得使用符号链接。不要把密码或 API key 放入命令行参数、shell 历史、日志或文档；生产会话固定使用 `SESSION_HTTPS_ONLY=true`。不得记录密钥、业务内容或模型原始响应。

构建机无需连接 LDAP；打包只执行配置格式检查、镜像构建和架构检查，不启动项目服务。
生成的 Compose 会展开这份环境配置，并固定映射宿主机 `10001` 到 Web 容器的 `8000`。

在受控的 Linux 验收主机上，可先使用生成的环境文件完成 Compose 预检：

```bash
docker compose up -d --build
```

准备好 Docker 和与目标环境匹配的 DockPilot CLI 后打包：

```bash
DOCKPILOT_BIN=/path/to/dockpilot scripts/build_dockpilot_bundle.sh
```

当前发布版本由 [`dockpilot.yml`](dockpilot.yml) 定义（现为 `1.2.3`）；脚本生成对应的 `.dpcompose.tar.gz`。上传到 DockPilot 的 **Upload Compose**，不要上传到“Upload offline package”。完整运维步骤见 [docs/DOCKPILOT_DEPLOYMENT.md](docs/DOCKPILOT_DEPLOYMENT.md)。

部署完成后检查：

```text
/health  → Web 进程存活
/ready   → PostgreSQL、Redis 和数据卷均就绪
/login   → LDAP 域账号登录
/admin   → 管理员登录及两项服务能力测试
```

## 验证

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

本地测试不调用院内模型、LDAP、PostgreSQL 或 Redis。真实模型和 LDAP 的能力测试，以及端到端部署验收，必须在受控的院内部署环境完成。
