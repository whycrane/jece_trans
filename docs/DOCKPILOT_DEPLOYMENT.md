# JCEC 翻译中心 DockPilot 完全离线部署

JCEC 翻译中心以四服务 Compose 离线包部署到 `linux/amd64`：Web、RQ worker、PostgreSQL 和 Redis。服务器运行时不访问公网、不拉取镜像、不安装依赖。发布版本和入口服务以仓库根目录的 [`dockpilot.yml`](../dockpilot.yml) 为准。

## 1. 维护本地生产环境文件

在受控构建机的项目根目录仅通过生成器创建 `.env.dockpilot`；不要手工编辑 `.env.dockpilot`。生成器生成随机生产密钥并设置 `0600`；参数及校验要求只查看现有生成器帮助，不在部署文档复述目标环境值：

```bash
scripts/prepare_dockpilot_env.py --help
```

生成器的 `--secrets-file` 必须指向受控目录中的非符号链接普通文件且权限为 `0600`；输出路径的父目录不得使用符号链接。不要把密码或 API key 放入命令行参数、shell 历史、日志或文档；生产会话固定使用 `SESSION_HTTPS_ONLY=true`。不得记录密钥、业务内容或模型原始响应。

构建机不连接 LDAP、PostgreSQL、Redis 或模型服务；发布脚本只校验配置格式和必填项。
`.env.dockpilot` 由 Git 和 Docker 构建上下文忽略。

生产环境要求：

- `LOCAL_AUTH=false`、`USE_INLINE_TASKS=false`、`PRODUCTION_MODE=true`；
- PostgreSQL 和 Redis 连接由 `.env.dockpilot` 提供；
- LDAP 使用 `ldap://` + StartTLS 或 `ldaps://`，并保持 `LDAP_VALIDATE_CERT=true`；
- 企业私有 CA 必须在构建应用镜像前安装到容器系统信任库，不能关闭证书校验。

## 2. 构建 amd64 离线包

构建机需要 Docker、Python 依赖，以及与目标服务器匹配的 DockPilot CLI：

```bash
DOCKPILOT_BIN=/path/to/dockpilot scripts/build_dockpilot_bundle.sh
```

脚本会：

1. 静态校验 `.env.dockpilot` 的生产配置；
2. 构建应用、PostgreSQL 和 Redis 的 `linux/amd64` 镜像，并校验镜像架构；
3. 生成展开环境配置、固定 `10001:8000` 映射且不含构建上下文的 Compose staging 内容；
4. 用 DockPilot CLI 在 `dist/dockpilot/` 生成与 `dockpilot.yml` 版本一致的 `.dpcompose.tar.gz`。

当前版本的产物为 `dist/dockpilot/jcec-protrans-1.2.3.dpcompose.tar.gz`。

缺少 DockPilot CLI 时，脚本会在镜像和 staging Compose 准备完成后退出并打印补做 bundle 的命令；不要把 staging 目录或中间镜像误当作可上传发布包。

## 3. 上传与就绪检查

在 DockPilot Web 管理页选择 **Upload Compose** 并上传 `.dpcompose.tar.gz`；不要使用“Upload offline package”。启动后通过 DockPilot 分配的宿主机地址检查：

```text
/health  → 200，Web 进程存活
/ready   → 200，PostgreSQL、Redis 和 app-data 卷均就绪
/login   → LDAP 域账号登录
/admin   → 管理员登录；配置并测试 MinerU 与翻译模型
```

当前生产文档流程只有两个激活角色：`mineru_api` 每次任务整篇解析 PDF，返回分页内容、表格、公式和原始图片；`translation_model` 只处理英译中纯文本，不读取图片，不负责 PDF 解析。新的 PDF 任务固定执行 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`；每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存。`translated_content_list.json` 是权威译文，`DocumentIR` 仅是既有导出的兼容投影。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。MinerU `base_url` 必须支持 `/tasks` 异步 API，`backend=hybrid-engine` 时 `server_url` 为空，只有 `hybrid-http-client` 需要独立 `server_url`。管理员 MinerU 能力测试提交固定小 PDF 到 `/tasks`，轮询并验证结果。镜像内置 Node.js 与本地 KaTeX 资源，公式校验不依赖运行时 npm 或公网；不要将 OCR、视觉或复核服务配置为现役路径。

PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`，由 `mineru_api` 每次整篇解析 PDF。`translated_content_list.json` 是权威译文；`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影，MinerU 不直接建立 `DocumentIR`。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；右侧译文按页码单向同步到左侧 PDF，左侧不反向驱动右侧。生产只有 `mineru_api` 与 `translation_model` 两个激活角色；`translation_model` 只处理英译中纯文本。

DOCX/DOC 使用本地安全 content-list adapter，DOCX/DOC 绝不调用 MinerU。DOC 先由受限的 LibreOffice 在私有目录转换为安全 DOCX，再进入同一路径；adapter 发布源 `content_list.json`、`docx_snapshot.json` 和 `assets/`，本地 `translation_model` 通过共享 `pdf_trans` 翻译内核生成权威 `translated_content_list.json`，writer 生成 `translated.docx`，`comparison_manifest.json` 驱动双栏对比。DOC 译文产物固定为 DOCX，结果包保留原始 DOC。图片只保留和展示，不发送给 `translation_model`。Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径；旧的 `DOCX/TXT/MD` 共线路径不再适用于 DOCX。

原始图片只展示、不翻译；分页 Markdown、页面状态和页码只要求与原 PDF 近似对齐。阅读器从右侧译文滚动或点击后按页码单向同步到左侧 PDF，左侧不反向控制右侧。某页解析失败时，右侧保留原始页面并显示“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理，不生成伪造译文。

## 4. 首次业务验收

在受控院内环境使用测试账号完成：

1. 两个 LDAP 用户登录；
2. 同一文档由两个用户上传，确认底层文件去重且各自入口、授权独立；每次翻译仍生成全新的解析与翻译版本；
3. 创建 PDF、DOCX/TXT/MD 和工程 Excel 任务，确认 worker 进度、取消、结果包和质量报告；
4. 将文档分享给第二个用户，再撤销访问；
5. 重启四项服务，确认文档、版本、任务和阅读进度仍存在；
6. 以批准的内部样本检查 MinerU 整篇解析、失败页原页提示、原始图片保留和分页同步，并记录耗时。

不得记录密钥、业务内容或模型原始响应；验收报告只保留脱敏的结构化结果。

## 5. 备份、恢复与回滚

在保存 Compose 文件和 `.env.dockpilot` 的受控运维机上：

```bash
scripts/backup.sh
scripts/restore.sh backups/<timestamp>
```

备份包含 PostgreSQL 和 `app-data`，不包含可重建的 Redis 队列。恢复会要求输入 `RESTORE` 并在覆盖前停止 Web 和 worker。备份含内部业务资料，必须按内部资料等级保管。

升级前保留上一版已验证的 `.dpcompose.tar.gz` 和数据库/`app-data` 备份。回滚时停止当前应用，恢复与目标版本匹配的数据库和 `app-data`，再部署上一离线包；不要只回滚镜像而保留可能不兼容的新数据库结构。
