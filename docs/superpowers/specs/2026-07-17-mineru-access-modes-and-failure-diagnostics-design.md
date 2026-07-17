# MinerU 双接入模式与失败诊断设计

## 目标

管理员页面同时支持两种 MinerU 拓扑，并让生产解析失败始终留下可定位、无密钥且非空的原因：

1. 完整 MinerU 服务：应用直接调用服务根地址下的 `/health` 与 `/file_parse`，由 MinerU 服务内部管理 VLM，不发送 `backend` 或 `server_url`。
2. VLM HTTP Client：应用调用 MinerU API 的 `/file_parse`，同时发送 `backend=vlm-http-client` 与外部 OpenAI 兼容 VLM 地址 `server_url`。

## 配置与兼容

继续复用现有配置，避免迁移和双份真相：

- `model_profiles.mineru_api.backend=service-default` 表示完整 MinerU 服务。
- `model_profiles.mineru_api.backend=vlm-http-client` 表示外部 VLM HTTP Client。
- `model_profiles.mineru_vlm.base_url` 仅在 HTTP Client 模式下作为 `server_url`。
- 旧的 `hybrid-http-client` 配置继续在运行时和页面中以“兼容模式”保留，页面不会静默改写已有部署。

管理员切换模式或修改当前模式实际使用的地址后，服务能力测试与生产自动验收按既有配置指纹机制失效。完整服务模式下，未使用的 `mineru_vlm.base_url` 不参与请求。

## 管理员界面

MinerU 卡片将“解析后端”改成更明确的“接入方式”下拉框：

- 完整 MinerU 服务（内置/自管 VLM）
- VLM HTTP Client（外部模型服务）
- Hybrid HTTP Client（旧配置兼容）

完整服务模式只显示 MinerU 服务根地址、令牌、超时与并发。HTTP Client 模式额外显示并要求填写 VLM 模型服务地址。说明文字明确区分 MinerU API 地址和外部模型地址。

## 请求行为

`core.mineru_client.parse_document()` 始终把 PDF 上传到 `mineru_api.base_url + /file_parse`：

- 完整服务模式不发送后端参数，防止意外继续转发到 gpustack。
- HTTP Client 模式发送所选 `backend` 和 `mineru_vlm.base_url`。
- HTTP Client 缺少 `server_url` 时，保存配置和实际调用两处都拒绝执行。

健康测试始终访问 `/health`；真实 PDF 测试使用当前选中的完整调用链。

## 失败诊断

MinerU 客户端把失败划分为配置、连接、上传/发送、等待响应、HTTP 响应、ZIP 校验和结果归一化阶段。对 `httpx` 异常转换成安全的 `MinerUError`：

- 保留异常类型，例如 `ReadTimeout`、`ConnectTimeout`、`ConnectError`。
- 对空异常消息提供中文解释，避免 `调用失败：` 后为空。
- 超时错误记录配置的超时秒数与当前接入模式。
- 不记录 API Key、请求头或文档内容。

生产兜底事件、高精度重试事件和能力测试都使用同一安全错误文本，因此后台日志、`fallback_events`、质量报告和管理员测试结果能够一致说明失败原因。

## 验证

- 完整服务请求体不包含 `backend/server_url`。
- VLM/Hybrid HTTP Client 请求体包含正确参数。
- `ReadTimeout` 等空字符串异常仍产生非空、含类型、模式和超时的错误。
- 管理员页面下拉框、条件字段、保存验证和旧配置回填均正确。
- 服务能力测试和生产来源兜底记录能够显示具体失败原因。
- 运行相关测试、JavaScript 语法检查、差异检查及完整 pytest 回归。
