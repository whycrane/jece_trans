# JCEC 翻译中心 DockPilot 完全离线部署

JCEC 翻译中心以四服务 Compose 离线包部署，目标平台固定为 `linux/amd64`。部署服务器处于纯内网环境，无需访问公网，也不会在运行时拉取镜像或安装软件。当前开发阶段尚未生成最终 `.dpcompose.tar.gz`；应在全部功能和容器验收完成后再执行最终打包。

## 1. 生成部署密钥

截图中暴露过的 LDAP 服务账号密码必须先在域控侧轮换。然后执行：

```bash
.venv/bin/python scripts/prepare_dockpilot_env.py --start-tls
```

脚本已内置已确认的非敏感域参数：`10.180.41.1:389`、服务账号 DN、吉林设计院组织结构搜索库、用户名属性 `cn` 和邮箱属性 `mail`。程序会安全询问轮换后的 LDAP 密码，生成 `.env.dockpilot`，并显示一次管理员密码。立即把管理员密码保存到企业密码管理工具。不要发送或提交 `.env.dockpilot`。

389 端口必须使用 StartTLS。生产证书必须由容器信任的企业CA签发；不能关闭 `LDAP_VALIDATE_CERT`。如果域控证书由企业私有 CA 签发，需先把企业 CA 安装进应用镜像的系统信任库再打包。

## 2. 构建 amd64 离线包

构建机需要能访问 Docker Hub 和 PyPI，并安装与目标平台匹配的 DockPilot CLI：

```bash
scripts/build_dockpilot_bundle.sh
```

脚本会交叉构建 `linux/amd64` 应用镜像，拉取 amd64 PostgreSQL/Redis，逐一验证 `uname -m` 为 `x86_64`，再生成：

```text
dist/dockpilot/jcec-protrans-1.1.0.dpcompose.tar.gz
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

当前生产流程只有两个激活角色：`mineru_api` 每次任务整篇解析 PDF，返回分页内容、表格、公式和原始图片；`translation_model` 只处理英译中纯文本，不读取图片，不负责 PDF 解析。管理员先测试翻译模型连接，再用固定英文样例和受保护的工程标记验证英译中；不测试视觉能力。

每次翻译请求都创建全新的解析与翻译版本，不检查或复用历史译文，不共享 PDF 解析缓存。图片保持原样，不翻译图片；Markdown、页面状态和页码与原 PDF 保持近似对齐。右侧译文滚动或点击后按页码单向同步到左侧 PDF。解析失败页保留原始页面并显示“本页未提取到有效内容，当前显示原始页面，未翻译”，其他页面继续处理，不伪造译文。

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
