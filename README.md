# JCEC 翻译中心

院内私有化的工程文档英译中平台，包含：

- 企业文档库：LDAP 登录、内容哈希去重、分享授权、历史翻译版本、审计、回收站和持久化双语阅读。
- Excel 图纸表格翻译：保留带行号的结构化批量翻译，保证 A/B 列逐行对齐。

所有文档和模型请求只在院内流转。模型密钥保存在 `.env` 或运行时 `data/config.json`，禁止提交到版本库。

## 企业文档链路

```text
PDF快速预检 ─┬─ MinerU medium：版面与阅读顺序主线（并行）
             └─ Unlimited-OCR：整页/多页文字证据主线（并行）
                       ↓ 证据融合与英文中间稿锁定
疑难区域 ──→ MinerU high / PaddleOCR-VL 定点增强 / Qwen视觉裁决
锁定英文IR ─→ Qwen专业翻译 ─→ 确定性质量门禁 ─→ 完整结果包
```

MinerU 与 Unlimited-OCR 不是二选一：两条主线并发运行并相互校验。高置信一致内容直接锁定；PaddleOCR-VL 和 Qwen 只处理表格、图表、工程图或冲突区域。任何服务失败都会明确显示“调用失败 → 使用兜底解析”，不会静默切换。模型角色均可在 `/admin` 独立配置，不写死部署地址。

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
- `paddle_ocr_vl`：PaddleOCR-VL 官方完整产线接口（不是底层 `/v1`）
- `unlimited_ocr`：Unlimited-OCR 的 vLLM/SGLang 官方请求配方
- `translation_model`：英译中模型
- `vision_review_model`、`text_review_model`：可选复核模型

每个角色都有独立能力测试，不只检查 `/models`：MinerU 测健康与真实 PDF 解析，PaddleOCR-VL 测版面产线，Unlimited-OCR 测单页与多页，Qwen 分别测试翻译与视觉能力。

### 上线顺序

开发环境无需模型，也不使用已失效旧流程做影子基线。部署到院内服务器后：

1. 在 `/admin` 保存四类服务配置，逐项运行能力测试。
2. 工作流保持“关闭”，运行“四模型生产自动验收”。系统使用固定机器真值语料自动检查真实中文、位号保留、空白页、完整结果包、兜底记录和性能基线，不要求人工制作金标。
3. 验收通过后依次开放“仅管理员”→“灰度”→“全部启用”。未在灰度名单内的用户会看到新流程尚未开放，不会转入旧流程。
4. 只有确有服务故障时才开启受限恢复；单一识别来源页面会标记为低置信度，但真实中文、工程字符和结果包完整性门禁仍不可跳过。
5. 回退只能选择历史上通过自动验收的组件版本。回退会立即关闭流量、使解析/翻译/导出缓存失效，并要求重新自动验收。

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

本地测试不会调用院内模型。真实模型、LDAP、PostgreSQL/Redis 的能力测试和四模型自动验收必须在院内部署环境完成；如有现成内部样本，可在自动验收之后追加业务抽查，但它不是开放流量的人工前置步骤。
