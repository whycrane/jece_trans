# JCEC 翻译中心 DockPilot 完全离线部署

JCEC 翻译中心以四服务 Compose 离线包部署，目标平台固定为 `linux/amd64`。部署服务器处于纯内网环境，无需访问公网，也不会在运行时拉取镜像或安装软件。当前开发阶段尚未生成最终 `.dpcompose.tar.gz`；应在全部功能和容器验收完成后再执行最终打包。

## 1. 维护本地生产环境文件

在受控构建机只使用 `scripts/prepare_dockpilot_env.py` 创建 `.env.dockpilot`；生成器生成随机生产密钥并设置 `0600`。不要手工编辑 `.env.dockpilot`，也不要提交或在文档中记录这些值。参数及校验要求只查看现有生成器帮助，不在部署文档复述目标环境值：

```bash
scripts/prepare_dockpilot_env.py --help
```

生成器的 `--secrets-file` 只能指向权限为 `0600` 的受控普通文件；不得将密钥写入 argv、Shell 历史或部署文档。生成器固定写入 `SESSION_HTTPS_ONLY=true`。输出路径的父目录必须预先存在且受控，输出路径的父目录不得使用符号链接。不得记录密钥、业务内容或模型原始响应。

构建机不连接 LDAP、PostgreSQL、Redis 或模型服务；发布脚本只校验配置格式和必填项。`.env.dockpilot` 由 Git 和 Docker 构建上下文忽略。

389 端口必须使用 StartTLS。生产证书必须由容器信任的企业CA签发；不能关闭 `LDAP_VALIDATE_CERT`。如果域控证书由企业私有 CA 签发，需先把企业 CA 安装进应用镜像的系统信任库再打包。

## 2. 构建 amd64 离线包

构建机需要 Docker、Python 依赖，以及与目标服务器匹配的 DockPilot CLI：

```bash
scripts/build_dockpilot_bundle.sh
```

脚本会静态校验 `.env.dockpilot`，交叉构建 `linux/amd64` 应用镜像，拉取 amd64 PostgreSQL/Redis，逐一验证 `uname -m` 为 `x86_64`，再生成包含展开环境配置和固定 `10001:8000` 映射的 Compose 离线包：

```text
dist/dockpilot/jcec-protrans-1.2.3.dpcompose.tar.gz
```

如果提示缺少 DockPilot CLI，amd64 镜像和 `dist/dockpilot-stage` 已准备完成；取得 CLI 后执行脚本提示的命令。

## 3. 上传到服务器

在 DockPilot Web 管理页选择“Upload Compose”，上传最终 `.dpcompose.tar.gz`。这是 Compose 离线包，不要上传到“Upload offline package”。服务器无需连接公网，也不会现场构建或拉取镜像。

启动后使用 DockPilot 分配的宿主机端口访问根地址。先检查：

```text
/health  → 200，表示Web进程存活
/ready   → 200，表示PostgreSQL、Redis和业务数据卷均正常
/login   → LDAP域账号登录
/admin   → 使用生成的ADMIN_PASSWORD
```

当前生产流程只有 `mineru_api` 与 `translation_model` 两个激活角色：`mineru_api` 每次整篇解析 PDF；`translation_model` 只处理英译中纯文本，不读取图片、不负责 PDF 解析。新 PDF 任务固定执行 pinned `pdf_trans` `/tasks -> status_url -> result_url`；每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，也不共享 PDF 解析缓存。`translated_content_list.json` 是权威译文，`DocumentIR` 仅为导出兼容投影。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。MinerU `base_url` 必须支持 `/tasks`；`hybrid-engine` 不需要 `server_url`，只有 `hybrid-http-client` 使用独立 `server_url`。管理员固定小 PDF 验证 `/tasks`；镜像内置 Node.js 与本地 KaTeX，不依赖运行时 npm 或公网。

PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`，由 `mineru_api` 每次整篇解析 PDF。`translated_content_list.json` 是权威译文；`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影，MinerU 不直接建立 `DocumentIR`。本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航，不校正或替换 MinerU 文本，也不参与翻译输入。原始图片只展示、不翻译；右侧译文按页码单向同步到左侧 PDF，左侧不反向驱动右侧。生产只有 `mineru_api` 与 `translation_model` 两个激活角色；`translation_model` 只处理英译中纯文本。

DOCX/DOC 使用本地安全 content-list adapter，DOCX/DOC 绝不调用 MinerU。DOC 先由受限的 LibreOffice 在私有目录转换为安全 DOCX，再进入同一路径；adapter 发布源 `content_list.json`、`docx_snapshot.json` 和 `assets/`，本地 `translation_model` 通过共享 `pdf_trans` 翻译内核生成权威 `translated_content_list.json`，writer 生成 `translated.docx`，`comparison_manifest.json` 驱动双栏对比。DOC 译文产物固定为 DOCX，结果包保留原始 DOC。图片只保留和展示，不发送给 `translation_model`。Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径；旧的 `DOCX/TXT/MD` 共线路径不再适用于 DOCX。

原始图片只展示、不翻译；Markdown、页面状态和页码与原 PDF 保持近似对齐。右侧译文单向同步到左侧 PDF。解析失败页保留原始页面并显示“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理，不伪造译文。

## 4. 首次验收

1. 用两个 LDAP 测试账号登录。
2. 上传同一 PDF，确认底层文件去重；重复发起翻译时仍创建新的解析与翻译版本。
3. 创建翻译任务，确认 worker 有进度并能生成阅读器。
4. 分享给另一个LDAP用户，再撤销访问。
5. 重启Web、worker、PostgreSQL和Redis，确认文档、任务、阅读进度仍存在。
6. 执行一份 200 页真实文档，检查 MinerU 整篇解析、失败页原页提示、原始图片保留和分页同步，并记录各阶段耗时。

## 5. 备份与恢复

在保存 Compose 文件和 `.env.dockpilot` 的受控运维机上执行：

```bash
scripts/backup.sh
scripts/restore.sh backups/20260714-120000
```

备份包含 PostgreSQL 和 `app-data`，不备份可重建的Redis队列。恢复会要求输入 `RESTORE`，并在覆盖数据前停止 Web 和 worker。备份目录同样包含内部业务资料，必须按内部文档密级保管。

## 6. 回滚

保留上一版本 `.dpcompose.tar.gz` 和升级前备份。回滚时停止当前应用，恢复升级前数据库和 `app-data`，再部署上一版本离线包。不得只回滚镜像而保留不兼容的新数据库结构。
