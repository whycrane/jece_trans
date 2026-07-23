# DockPilot 本地环境文件打包设计

## 目标

JCEC 翻译中心的离线包继续由项目发布脚本生成，但不再要求执行
`scripts/prepare_dockpilot_env.py`。构建机使用一个被 Git 忽略的
`.env.dockpilot` 保存已经在测试环境验证过的运行配置；打包时将这些配置展开到
最终 `docker-compose.yml`。构建过程不连接 LDAP，也不验证 LDAP 服务是否可达。

本次只修改发布流程并准备本地配置，不执行离线包构建。

## 配置来源与边界

- 以用户提供的、已经正常运行的 Compose 为配置来源。
- 从其中的应用服务环境变量生成项目根目录 `.env.dockpilot`。
- `.env.dockpilot` 权限保持为 `0600`，继续由 `.gitignore` 和
  `.dockerignore` 排除，不提交到 Git，也不进入 Docker 构建上下文。
- 后续配置变更由运维人员直接编辑 `.env.dockpilot`，不再依赖交互式生成命令。
- 仓库中的 Compose 和发布脚本不写入具体密码或内部服务值。

## Compose 与打包流程

仓库根目录的 `docker-compose.yml` 继续让 PostgreSQL、Web 和 worker 使用
`env_file: [.env.dockpilot]`。Web 服务增加固定端口映射：

```yaml
ports:
  - "10001:8000"
```

发布脚本继续执行：

```text
docker compose --env-file .env.dockpilot config
```

该步骤仅解析 Compose，不启动任何服务。脚本随后：

1. 从解析结果移除 `build`；
2. 保留完整 `environment`、`ports`、健康检查、依赖和命名卷；
3. 将解析后的 Compose 与 `dockpilot.yml` 放入 staging；
4. 构建并校验 `linux/amd64` 镜像；
5. 由 DockPilot CLI 生成 `.dpcompose.tar.gz`。

最终离线包中的 Compose 与用户提供的可运行版本保持相同的四服务结构，并包含
`10001:8000` 端口映射。

## 发布脚本行为

- 删除“必须先运行 `prepare_dockpilot_env.py`”的用户提示。
- `.env.dockpilot` 不存在时，只提示运维人员创建或复制该本地文件，不要求执行
  某个生成命令。
- 保留本地配置格式与生产模式的静态校验。
- 静态校验不得连接 LDAP、PostgreSQL、Redis 或模型服务。
- Docker 构建、镜像架构检查和 DockPilot CLI 自检保持不变。

## 文档与测试

更新 `README.md` 和 `docs/DOCKPILOT_DEPLOYMENT.md`：

- 将 `.env.dockpilot` 描述为运维人员维护的本地部署配置；
- 删除必须执行交互式生成命令的说明；
- 明确构建机无需访问内网 LDAP；
- 保留 `0600` 权限和不提交该文件的要求；
- 说明最终 Compose 固定映射宿主机端口 `10001` 到容器端口 `8000`。

更新打包测试，验证：

- Compose 包含 `10001:8000`；
- `.env.dockpilot` 仍被 Git 和 Docker 构建上下文忽略；
- 发布脚本读取本地环境文件但不要求调用准备脚本；
- staging Compose 保留展开后的环境配置且移除 `build`；
- 版本、镜像标签和 `linux/amd64` 架构保持一致。

实施完成后运行打包测试、完整 pytest 和 Python 编译检查。本轮不调用正式打包脚本。
