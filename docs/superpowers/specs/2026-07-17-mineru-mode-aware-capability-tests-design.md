# MinerU 按接入模式验证能力设计

## 背景

完整独立 MinerU 服务只提供文件解析接口 `/file_parse`，不提供 `/health`。当前管理员页面和生产开关固定要求 MinerU 的 `health + parse` 两项能力，因此完整服务即使能够正确解析 PDF，也会因为不存在的健康接口被误判为未通过。

## 目标

让 MinerU 的验证要求与所选接入模式一致：

- 完整 MinerU 服务（`service-default`）：只要求真实 PDF 解析能力 `parse`。
- VLM HTTP Client（`vlm-http-client`）与旧 Hybrid HTTP Client（`hybrid-http-client`）：继续要求 `health + parse`。

不把解析结果伪装成健康检查，也不把 `/health` 的 404/405 当作成功。

## 后端能力判定

`config_store` 保留现有“支持哪些测试”的固定集合，并增加一个按 profile 返回“当前必须通过哪些测试”的单一入口。除 MinerU 外，其他服务的必需集合不变；MinerU 根据 `profile.backend` 返回：

- `service-default` → `("parse",)`
- HTTP Client 后端 → `("health", "parse")`

服务状态汇总和管理员模式启用门禁调用这一入口；测试结果记录仍按固定支持集合接受 `health` 与 `parse`，保证旧接口兼容。这样完整服务只要当前配置指纹下的真实解析通过，就显示“已通过”并满足管理员模式的服务门禁；切换到 HTTP Client 后，配置指纹变化，必须重新完成两项测试。

## 管理员界面

接入方式为完整 MinerU 服务时：

- 隐藏“测试服务健康”按钮和“健康检查”结果。
- 保留“测试真实 PDF 解析”。
- 模式说明明确写出“该服务无 `/health`，以真实 PDF 解析验证可用性”。
- “测试全部服务”自动跳过隐藏的健康测试。

接入方式为任一 HTTP Client 时，两项按钮和结果恢复显示。切换下拉框只改变当前表单展示，保存后由配置指纹使旧测试结果失效。

## API 与兼容

现有 `mineru/health` 管理 API 继续保留，供 HTTP Client 模式及旧调用方使用。完整服务模式的页面不会调用它；若外部调用方手工调用，仍会按原逻辑访问 `/health` 并返回真实失败，不伪造成功。

`/api/admin/profile-test/mineru_api` 根据提交配置动态选择测试列表：完整服务只运行 `parse`，HTTP Client 运行 `health + parse`。旧配置值和已有测试结果结构无需迁移。

## 错误处理

真实 PDF 解析失败继续使用已有的 MinerU 安全诊断，包括失败阶段、异常类型、超时和接入模式。完整服务没有健康检查结果不会计为失败，也不会生成虚假的兜底或错误记录。

## 测试

- 完整服务只需当前指纹下的 `parse=connected` 即为服务已通过。
- 完整服务只有旧 `health=connected`、没有解析结果时仍不通过。
- HTTP Client 缺少任一 `health/parse` 都不通过。
- 页面在完整服务模式隐藏健康测试，在 HTTP Client 模式显示。
- “测试全部服务”跳过隐藏能力。
- profile-test 路由按模式运行正确的测试集合。
- 运行管理员配置、服务能力、生产门禁及完整 pytest 回归。
