# JCEC 翻译中心

院内私有化的工程文档英译中平台，包含：

- 企业文档库：LDAP 登录、内容哈希去重、分享授权、历史翻译版本、审计、回收站和持久化双语阅读。
- Excel 图纸表格翻译：保留带行号的结构化批量翻译，保证 A/B 列逐行对齐。

所有文档和模型请求只在院内流转。模型密钥保存在 `.env` 或运行时 `data/config.json`，禁止提交到版本库。

## 企业文档链路

```text
PDF原生文字/版面 → MinerU Hybrid High → DocumentIR
                                      ├─ PaddleOCR-VL：表格、图表、图片和工程图区域增强
                                      └─ Unlimited-OCR：扫描页/失败页兜底
DocumentIR → 翻译模型 → 确定性质量检查 → 可选文本/VL复核
           → 双语网页阅读器 + WeasyPrint重排中文PDF
```

可编辑文字直接采用 MinerU Hybrid 结果，不重新 OCR。PaddleOCR-VL 仅识别裁好的视觉区域；Unlimited-OCR 仅处理扫描或解析失败页。模型角色均可在 `/admin` 独立配置，不写死 Qwen 或其他模型名称。

## 部署

生产环境需要 Linux、Docker Compose、可访问的 LDAP、MinerU/GPUStack/OCR 院内端点：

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

最终产物将是 `dist/dockpilot/jcec-protrans-1.1.0.dpcompose.tar.gz`，上传到 DockPilot 的“Upload Compose”。当前仓库尚未生成该最终包；完整说明见 [docs/DOCKPILOT_DEPLOYMENT.md](docs/DOCKPILOT_DEPLOYMENT.md)。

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

## 模型角色

管理后台分别维护 `base_url/api_key/model/timeout/concurrency/enabled`：

- `mineru_api`：MinerU REST 解析服务（地址不带 `/v1`）
- `mineru_vlm`：MinerU Hybrid 使用的 GPUStack 模型
- `paddle_ocr_vl`：PaddleOCR-VL-1.6 OpenAI 兼容接口
- `unlimited_ocr`：Unlimited-OCR OpenAI 兼容接口
- `translation_model`：英译中模型
- `vision_review_model`、`text_review_model`：可选复核模型

“测试此角色”执行真实能力探测，不仅检查 `/models`。

## 数据与权限

- 服务端流式计算 SHA-256；用户必须实际上传相同文件才能自动获得自己的文档入口。
- 用户可直接分享给 LDAP 用户；未授权用户无法读取原文件、阅读数据或导出物。
- 同一底层文件和翻译版本可复用；每个用户保留独立入口和阅读进度。
- 最后引用删除后进入 30 天回收站，管理员操作和查看/分享/下载/删除均写审计日志。

## 验证

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

上线前还应使用内部黄金样本执行端到端验收，包括 200+ 页正文、复杂表格、数据图、扫描页和 P&ID 工程图。真实模型、LDAP、PostgreSQL/Redis 的能力测试必须在院内环境完成。
