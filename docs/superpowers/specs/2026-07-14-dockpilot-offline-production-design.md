# JCEC 翻译中心 DockPilot 离线生产部署设计

## 目标

将 JCEC 翻译中心打包为可上传到 DockPilot“Upload Compose”的 `linux/amd64` 离线 Compose 包。目标服务器不访问 Docker Hub、PyPI、GitHub 或其他公共网络；部署包必须携带应用、PostgreSQL、Redis 所需镜像。

## 打包路径

采用 DockPilot `type: compose`，包含四个服务：

- `pid-translate`：FastAPI Web 服务，容器端口 8000，是 DockPilot 入口服务。
- `worker`：RQ 文档解析和翻译 worker，与 Web 共用应用镜像和业务数据卷。
- `postgres`：PostgreSQL 16，保存用户、权限、文档入口、版本、任务、阅读状态和审计。
- `redis`：Redis 7，启用 AOF，作为 RQ 队列和 worker 协调服务。

所有服务使用明确的版本化镜像标签。离线包构建目标固定为 `linux/amd64`，不得使用开发机 Apple Silicon 默认的 `linux/arm64` 镜像。

## DockPilot 清单

新增 `dockpilot.yml`：

- `name: jcec-protrans`
- `group: JCEC 工具`
- `type: compose`
- `version: 1.0.0`
- `compose_file: docker-compose.yml`
- `entry_service: pid-translate`
- `entry_container_port: 8000`
- `healthcheck: /health`

访问入口登记登录页 `/login`、文档库 `/documents`、Excel `/excel` 和管理员页 `/admin`。清单只记录密码来源为部署环境文件，不写真实密码。

## Compose 安全与持久化

移除 `./data:/app/data` 项目目录绑定挂载，改为命名卷：

- `app-data:/app/data`
- `postgres-data:/var/lib/postgresql/data`
- `redis-data:/data`

不声明固定宿主机端口，由 DockPilot 从端口池分配入口端口。不使用 Docker socket、特权模式、host network、额外 capability 或绝对路径。

Web 和 worker 共享应用业务数据卷，保证原文件、MinerU ZIP、页面资源、DocumentIR、译文和导出物一致。PostgreSQL、Redis 各使用独立卷。

## 密钥策略

用户确认部署包可以携带部署专用 `.env.dockpilot`。该文件：

- 必须在 `.gitignore` 和 `.dockerignore` 中排除。
- 权限设为 `0600`。
- 包含 PostgreSQL、LDAP、管理员和会话密钥。
- 不包含截图中已暴露的旧 LDAP 密码；打包前必须填写轮换后的密码。
- 不在 `dockpilot.yml`、Dockerfile、应用源码或镜像层中写入真实密码。

模型 API 可在首次启动后由管理员页面配置并保存到 `app-data`；如果部署时已经确定，也可作为首次播种配置写入 `.env.dockpilot`。

## 启动前检查

增加生产配置检查工具，在打包和启动前验证：

- 不允许默认或占位的管理员密码、会话密钥和数据库密码。
- LDAP 地址必须是 `ldaps://`，或明确启用 StartTLS。
- 必须启用 LDAP 证书校验。
- LDAP Bind DN、轮换后的密码和搜索库不能为空。
- `LOCAL_AUTH=false`、`USE_INLINE_TASKS=false`。
- 必要的数据库、Redis连接参数存在。
- 不允许 `.env.dockpilot` 被 Git 跟踪。

检查失败时容器不得进入对外就绪状态，并给出中文错误信息。

## 健康、就绪与任务恢复

- `/health`：只表示 Web 进程可响应，供 DockPilot存活检查。
- `/ready`：检查 PostgreSQL查询、Redis `PING`、业务数据目录可写；任一失败返回 503。
- Web 启动时执行数据库升级，然后启动服务。
- RQ 任务状态保存在 PostgreSQL；worker异常退出后，队列对账会把孤儿任务标记为可安全重试，解析缓存继续复用。

## 数据库升级

使用 Alembic 管理生产数据库结构：

- 提供初始数据库迁移。
- Web 启动入口执行 `alembic upgrade head`，成功后才启动 Uvicorn。
- 数据库升级失败时容器退出，不启动半兼容版本。
- 初始部署支持空数据库；后续版本通过新增迁移升级，不依赖 `create_all` 修改已有表。

## 备份与恢复

提供容器内可执行脚本：

- PostgreSQL 使用 `pg_dump` 生成压缩备份。
- `app-data` 使用 tar 归档。
- 恢复流程要求先停止 Web/worker，再恢复数据库和业务数据，最后重新启动并检查 `/ready`。
- Redis队列不作为业务真值备份；恢复后未完成任务进入安全重试。

备份文件不放进应用镜像，导出到管理员指定的受控目录。

## amd64 离线构建

开发机为 arm64，因此必须：

1. 用 buildx 将应用镜像构建为 `linux/amd64` 并 `--load`。
2. 拉取或重标记单架构的 PostgreSQL 16 Alpine 和 Redis 7 Alpine amd64 镜像。
3. 分别运行 `uname -m`，四个服务镜像都必须返回 `x86_64`。
4. 对最终使用的精确标签执行 `docker image save` 验证。
5. 运行 `dockpilot compose-bundle --output dist/dockpilot`，生成 `.dpcompose.tar.gz`。

本机当前没有可调用的 DockPilot CLI。项目文件和 amd64 镜像可先准备完成；生成最终包前必须取得与目标 DockPilot版本匹配的 CLI，不能用普通 Compose ZIP冒充离线包。

## 验证

本地验证包括：

- YAML解析和 DockPilot manifest 字段检查。
- `docker compose config`。
- Python编译与全部 pytest。
- 配置预检的成功和失败用例。
- `/health` 与 `/ready` 冒烟测试。
- 应用、PostgreSQL、Redis镜像架构验证。
- 最终离线包包含 `dockpilot.yml`、无 `build:` 的部署Compose和 `images.tar`。

服务器验收包括：

- 上传 `.dpcompose.tar.gz` 后无需外网即可启动。
- DockPilot分配端口可打开 `/login`。
- LDAP登录、管理员后台、文档上传、任务worker、重启持久化正常。
- `/ready` 在数据库或Redis不可用时返回503，恢复后回到200。
- 完成一次备份和恢复演练。

## 交付边界

本轮交付完整离线部署包和操作说明，不修改院内LDAP、GPUStack、MinerU、PaddleOCR-VL或Unlimited-OCR服务。真实服务地址与轮换后的密钥由部署者填写；模型能力测试在服务器部署完成后从管理员页面执行。
