# MinerU 后端与 VLM 地址统一配置设计

## 目标

在管理员的 MinerU 服务卡片中统一维护解析后端和 `server_url`，避免部署环境变量与管理员运行时配置分散。管理员保存后立即生效，不需要重建镜像或重新打包部署产物。

## 配置模型

`model_profiles.mineru_api` 新增 `backend` 字段，允许值为：

- `service-default`：MinerU 服务采用自身默认后端；不传 `backend` 或 `server_url`。
- `hybrid-http-client`：请求携带 `backend` 和 VLM 服务地址。
- `vlm-http-client`：请求携带 `backend` 和 VLM 服务地址。

`model_profiles.mineru_vlm.base_url` 作为 MinerU 请求中的 `server_url`。该 profile 继续保留启动期环境变量 `MINERU_VLM_URL` 作为首次创建运行时配置的播种默认值。

运行时 `data/config.json` 是管理员操作后的权威来源；已保存配置不会被后续容器环境变量覆盖。`.env.dockpilot` 只由 Compose 在容器启动时注入，不会进入镜像。

## 管理员界面

在 MinerU 卡片的“高级设置”中加入：

- “解析后端”下拉框，默认 `service-default`。
- “模型服务地址（server_url）”输入框。

当后端为 `hybrid-http-client` 或 `vlm-http-client` 时显示并要求填写服务地址；选择 `service-default` 时隐藏该输入，不发送该字段。超时和并发设置保持原位置。

## 请求行为

`parse_document()` 始终使用 `mineru_api.base_url + /file_parse` 作为 MinerU REST 端点。

- 默认后端：不附带 `backend` 和 `server_url`。
- HTTP 客户端后端：附带选定的 `backend`，并把 `mineru_vlm.base_url` 作为 `server_url`。
- 若选择 HTTP 客户端后端但缺少 VLM 地址，管理端保存时拒绝并给出中文错误，避免任务运行后才失败。

健康检查继续只访问 MinerU 的 `/health`；“测试真实 PDF 解析”按当前已保存的后端配置发起，因此覆盖完整调用链路。

## 兼容与安全

- 对旧配置缺少 `backend` 时归一化为 `service-default`。
- 对旧配置缺少 `mineru_vlm` 时，仍从 `MINERU_VLM_URL` 播种。
- `mineru_vlm.base_url` 可由管理员接口返回和编辑；其 API Key 一如既往掩码处理，不写入浏览器响应。
- 不新增公开接口，不改变 PDF 进度回调契约。

## 验证

- 配置归一化、保存与掩码测试：三种后端和旧配置兼容。
- MinerU 请求测试：默认后端不传字段；两种 HTTP 客户端后端正确传递 `backend/server_url`。
- 管理页契约测试：存在下拉框、条件地址输入和前端保存/回填逻辑。
- 运行 MinerU 客户端、管理员配置和现有文档回归测试。
