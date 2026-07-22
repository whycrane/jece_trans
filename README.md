# JCEC 翻译中心

院内私有化的工程文档英译中平台，包含：

- 企业文档库：LDAP 登录、内容哈希去重、分享授权、历史翻译版本、审计、回收站和持久化双语阅读。
- Excel 图纸表格翻译：保留带行号的结构化批量翻译，保证 A/B 列逐行对齐。

所有文档和模型请求只在院内流转。模型密钥保存在 `.env` 或运行时 `data/config.json`，禁止提交到版本库。

## 当前翻译链路

```text
PDF ──→ MinerU 整篇解析 ──→ 分页 Markdown / DocumentIR ──→ 翻译模型（纯文本英译中）
                  ├─表格、公式和段落按页保序──────────────→ Word / PDF / 双语网页 / ZIP
                  └─原始图片保持不变────────────────────→ 双语网页 / 结果包
DOCX/TXT/MD ──→ 本地结构读取 ──→ 翻译模型（纯文本英译中）──→ 同一结果包
Excel ────────→ 稳定单元格 ID 批量翻译 ───────────→ 中文 Excel
```

生产流程只有两个激活角色：

1. `mineru_api`：每次任务整篇解析 PDF，返回分页内容、表格、公式和原始图片。
2. `translation_model`：只处理英译中纯文本，不读取图片，不负责 PDF 解析。

每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存。图片保持原样，不翻译图片。Markdown、页面状态和页码只要求与原 PDF 近似对齐；右侧译文滚动或点击时按页码单向同步到左侧 PDF。

某页未提取到有效内容时，右侧展示原始页面并标注“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理，系统不会伪造译文。

## 部署

生产环境需要 Linux、Docker Compose、可访问的 LDAP，以及可访问的 MinerU 和翻译模型院内服务：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/prepare_dockpilot_env.py --start-tls
docker compose up -d --build
```

准备脚本会安全询问已轮换的 LDAP 服务账号密码，只把本地部署凭据写入权限为 `0600` 的 `.env.dockpilot`，并生成管理员、会话和数据库随机密钥。立即保存脚本显示的管理员密码；不要提交 `.env.dockpilot`。

### DockPilot 纯内网离线部署

JCEC 翻译中心采用四服务 Compose 离线包（Web、RQ worker、PostgreSQL、Redis），目标平台固定为 `linux/amd64`。部署服务器无需访问公网，也不会在运行时安装依赖。先轮换 LDAP 服务账号密码，再生成部署环境；待开发验收完成后再执行最终打包：

```bash
.venv/bin/python scripts/prepare_dockpilot_env.py --start-tls

DOCKPILOT_BIN=/path/to/dockpilot scripts/build_dockpilot_bundle.sh
```

最终产物将是 `dist/dockpilot/jcec-protrans-1.2.1.dpcompose.tar.gz`，上传到 DockPilot 的“Upload Compose”。当前仓库尚未生成该最终包；完整说明见 [docs/DOCKPILOT_DEPLOYMENT.md](docs/DOCKPILOT_DEPLOYMENT.md)。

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
