# 管理员模型与解析服务配置重构设计

## 背景

当前管理员页把通用 OpenAI 兼容模型、MinerU 文档解析、PaddleOCR-VL 产线、Unlimited-OCR 和若干复核角色统一渲染为“地址 + Key + 模型名”。这种抽象不符合各服务的真实协议，也使管理员误以为需要在多个视觉能力之间选一个。

实际目标是一条协同工作的混合处理链：MinerU 负责文档结构解析，PaddleOCR-VL 负责复杂区域增强，Unlimited-OCR 负责扫描页和长文档 OCR，Qwen3.6 等 OpenAI 兼容视觉模型负责通用读图与兜底，文本模型负责翻译和术语约束。

本设计按官方协议重构配置表单和连接测试：

- MinerU 使用 `GET /health` 和 `POST /file_parse`。参考 [MinerU 官方 API 用法](https://github.com/opendatalab/MinerU/blob/master/docs/en/usage/quick_usage.md)。
- PaddleOCR-VL 使用完整产线服务的 `POST /layout-parsing`，不把底层 VLM 推理服务当成完整产线。参考 [PaddleOCR-VL 官方服务化文档](https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/pipeline_usage/PaddleOCR-VL.md)。
- Unlimited-OCR 根据部署引擎使用官方 vLLM 或 SGLang 请求配方。参考 [Unlimited-OCR 官方仓库](https://github.com/baidu/Unlimited-OCR)和 [vLLM 官方配方](https://recipes.vllm.ai/baidu/Unlimited-OCR)。

## 目标

1. 管理员能直接理解每个服务在处理链中的职责，不再被迫在互补能力之间二选一。
2. 每个已配置模型或服务都有独立的真实能力测试。
3. 测试请求严格使用该服务的官方协议和必要参数。
4. 某个可选服务失败时允许自动降级，但必须立即提示使用者并留下可追溯记录。
5. 旧的 `data/config.json` 自动迁移，密钥掩码和“掩码不覆盖旧值”规则保持不变。
6. 不把内部文档、图片或测试内容发送到任何公共外部服务。

## 非目标

- 不在管理员页部署或管理 MinerU、PaddleOCR-VL、Unlimited-OCR 服务本身。
- 不把 PaddleOCR-VL 的底层 `/v1` 推理端点包装成完整产线；管理员必须提供官方产线服务地址，或先部署该服务。
- 不改变翻译任务的文档访问控制、版本管理和审计模型。
- 不引入 `pymupdf_layout` 或其他商业授权、重型布局依赖。

## 已选方案

采用“按服务协议分卡”的页面结构。未采用统一表格，因为服务字段和测试协议差异过大；未采用多步向导，因为管理员日常调整单个地址时操作成本较高。

页面顶部显示混合流程状态总览，下面按职责展示四组配置：

1. OpenAI 兼容模型
2. MinerU 文档解析服务
3. PaddleOCR-VL 完整产线服务
4. Unlimited-OCR 专用服务

## 页面结构

### 混合流程状态总览

顶部以状态徽章展示：文本翻译、通用视觉、MinerU、PaddleOCR-VL、Unlimited-OCR。每项状态为：

- 未配置
- 未测试
- 测试中
- 可用
- 部分通过
- 失败

状态详情显示最近测试时间、耗时、已通过能力和精简错误。修改某张卡的连接字段后，只清除该卡的测试状态。

页面提供“测试全部已启用服务”，同时保留每张卡的独立测试按钮。

### OpenAI 兼容模型卡

共享字段：

- 网关地址，要求 OpenAI 兼容且通常以 `/v1` 结尾
- API Key
- 拉取模型列表

角色字段：

- 文本翻译模型：必填，负责 Excel、文档文字、术语和结构化 JSON。
- 通用视觉模型：可选，负责图片文字、表格读取、视觉复核以及 OCR 失败兜底；Qwen3.6 属于此类。
- 专业识别模型：默认复用文本翻译模型，可在高级设置中覆盖。
- 文本复核模型：默认复用文本翻译模型，可在高级设置中覆盖。

每个实际模型角色都有独立测试按钮。复用角色不重复显示地址和 Key，只显示“复用哪个模型”；高级覆盖时才展开完整连接字段。

### MinerU 文档解析服务卡

字段：

- 启用
- MinerU API 地址，例如 `http://mineru:8000`，不得自动追加 `/v1`
- 访问令牌，可选
- 超时和并发，放在高级设置
- 解析后端，默认“由 MinerU 服务决定”

高级设置提供“远程 VLM 推理服务 URL”，仅在 MinerU 使用 `hybrid-http-client` 时填写。原 `mineru_vlm` 的模型名不作为普通聊天模型展示；只有实际被 MinerU 官方调用方式使用的字段才保留。

测试按钮：

- “健康检查”：调用 `/health`，验证协议版本和任务能力字段。
- “真实解析”：上传内置小型 PDF 到 `/file_parse`，要求返回可用段落和表格结构。

### PaddleOCR-VL 完整产线服务卡

字段：

- 启用
- 完整产线服务地址，例如 `http://paddleocr-vl:8080`，不得自动追加 `/v1`
- 访问令牌，可选
- 超时和并发，放在高级设置

不显示模型名。页面明确说明底层 VLM 推理服务和完整 PaddleOCR-VL 产线服务不是同一个服务。

测试按钮调用 `POST /layout-parsing`，请求体包含内置样例图片的 Base64 内容和 `fileType: 1`。只有响应包含非空 `result.layoutParsingResults`，且至少有可用 Markdown 或结构化块时才通过。

如果管理员填写以 `/v1` 结尾的地址，界面不擅自改写，而是提示“该地址看起来像底层推理服务，请填写 PaddleOCR-VL 完整产线地址”。

### Unlimited-OCR 专用服务卡

字段：

- 启用
- 部署引擎：`vLLM` 或 `SGLang`
- 服务地址
- API Key，可选
- 服务模型名，默认 `Unlimited-OCR`，允许使用服务端实际暴露名称
- 超时和并发，放在高级设置

vLLM 请求遵循官方配方：

- 单图提示以字面量 `<image>` 开头
- `skip_special_tokens: false`
- `vllm_xargs.ngram_size: 35`
- 单页 `window_size: 128`
- 多页 `window_size: 1024`
- 清理输出中的 grounding 引用和坐标标记，保留可读 Markdown

SGLang 请求遵循官方配方：

- 单页使用 `gundam`，多页使用 `base`
- 传入官方 no-repeat-ngram custom logit processor
- `custom_params.ngram_size: 35`
- 单页 `window_size: 128`，多页 `window_size: 1024`
- 使用流式 SSE 并正确拼接增量内容

测试分为“单页”与“双页”，要求两项都通过才显示“可用”；只通过一项时显示“部分通过”。错误信息应针对所选引擎指出缺失的启动参数或请求能力。

## 真实能力测试

测试使用当前表单值，无需先保存。点击“保存配置”前，测试不会切换生产任务所使用的活动配置。

为了让测试状态能跨页面刷新，同时不激活未保存配置，后端按连接配置指纹保存测试元数据：

- 指纹为规范化连接字段和密钥摘要的 SHA-256，不保存明文密钥。
- 测试结果与指纹绑定。
- 读取已保存配置时，只有指纹匹配的测试结果才显示为有效；否则显示“未测试”。
- 测试元数据只含状态、能力、时间、耗时和精简错误。

各测试的通过条件：

- 文本翻译：译文非空、JSON 结构正确、结构化批量翻译的 ID 不变且不遗漏。
- 通用视觉：内置图片能读出指定英文，内置表格能返回有效网格。
- MinerU：健康检查通过，真实 PDF 返回段落和表格结构。
- PaddleOCR-VL：完整产线返回非空版面解析结果。
- Unlimited-OCR：单页和双页都按所选引擎的官方协议返回非空可读内容。

测试接口不在日志或响应中返回明文 Key。管理员可以保存未测试或测试失败的配置，但顶部显示醒目警告。

## 运行时混合流程

1. 文档先进入 MinerU 结构解析。
2. MinerU 失败时改用 PyMuPDF 基础解析。
3. 对表格、图表和复杂视觉区域，使用 PaddleOCR-VL 增强 MinerU 结果。
4. PaddleOCR-VL 失败时保留 MinerU 或 PyMuPDF 已有结果，不丢弃内容。
5. 对扫描页和图片页，优先使用 Unlimited-OCR。
6. Unlimited-OCR 失败时使用 Qwen3.6 等通用视觉模型兜底。
7. 提取出的英文统一交给文本模型翻译并应用术语约束。
8. 通用视觉复核按需执行；复核失败不丢弃译文。

文本翻译模型是必需服务。它失败时任务停止并返回明确错误。其他服务是可降级能力。

## 降级提示与可追溯记录

自动降级不得静默发生。每次降级都生成结构化事件，至少包含：

- 失败服务
- 使用的兜底方案
- 影响页码或内容块
- 时间
- 面向用户的精简错误
- 是否建议人工复核

事件不包含 API Key、文档正文或图片内容。

提示渠道：

1. 实时进度区立即显示，例如“MinerU 调用失败，已改用 PyMuPDF 基础解析；复杂表格和公式可能不完整”。
2. 完成页显示醒目警告条，列出受影响页面和建议复核范围。
3. `quality-report.json` 增加 `fallback_events`，保留结构化记录。

进度提示继续使用项目既有 `ProgressCb(stage, done, total)` 契约，通过 `stage` 传递降级说明，不改变回调签名。

## 配置模型与迁移

继续使用 `config_store.py` 管理运行时配置，并扩展 `model_profiles` 的服务专用字段。新增测试结果存储区，按配置指纹关联。

旧配置映射：

- `base_url`、`api_key`、`model` → 文本翻译模型
- `vision_model` → 通用视觉模型
- `mineru_api` → MinerU 解析服务
- `mineru_vlm` → MinerU 高级远程 VLM 设置
- `paddle_ocr_vl` → PaddleOCR-VL 服务；以 `/v1` 结尾的旧地址标记为“需确认服务类型”和“未测试”
- `unlimited_ocr` 及旧 `ocr_*` → Unlimited-OCR；未指定引擎时默认 `vLLM`，并标记“未测试”

迁移读取旧值但不立即删除。首次通过新表单保存后写回规范结构。所有 API Key 继续使用 `********` 掩码；空值或掩码占位不覆盖已存密钥。

原“全局 OCR 后端”二选一下拉框不再作为主要配置入口。运行时根据已启用服务的固定职责协同工作，而不是让管理员手工选择一个唯一 OCR 后端。

## 后端边界

协议适配器保持在 `core/`，不依赖 FastAPI：

- MinerU 客户端：健康检查、文件解析和结果规范化。
- PaddleOCR-VL 客户端：完整产线请求和结构化结果规范化。
- Unlimited-OCR 客户端：vLLM/SGLang 请求构造、流式解析和 grounding 标记清理。
- OpenAI 兼容客户端：文本、结构化 JSON、通用视觉和表格测试。

管理员路由只负责权限、表单解析、密钥掩码、调用适配器和返回测试结果。前端不拼装服务协议负载。

统一测试入口采用服务角色与能力的组合：

- `POST /api/admin/service-test/openai/translation`
- `POST /api/admin/service-test/openai/vision`
- `POST /api/admin/service-test/mineru/health`
- `POST /api/admin/service-test/mineru/parse`
- `POST /api/admin/service-test/paddleocr-vl/layout`
- `POST /api/admin/service-test/unlimited-ocr/single`
- `POST /api/admin/service-test/unlimited-ocr/multi`

旧测试接口在过渡期保留兼容转发，避免已有自动化立即失效。

## 错误处理

- 地址格式错误：保存前在对应卡内提示，不使用全页通用错误覆盖上下文。
- 协议不匹配：指出期望端点和收到的响应形态。
- HTTP 错误：显示状态码和截断后的安全错误摘要。
- 超时：显示服务名、测试能力和超时秒数。
- 空结果：说明请求已连通但真实能力未通过。
- 部分能力通过：保留已通过项目，并将卡片标记为“部分通过”。
- 密钥、完整响应正文和内部文档内容不得写入日志或长期测试元数据。

## 验证方案

### 协议级测试

- MinerU `/health` 与 `/file_parse` 请求字段、鉴权、ZIP/JSON 响应和错误响应。
- PaddleOCR-VL `/layout-parsing` 的 Base64 请求、结果结构和 `/v1` 地址误配提示。
- Unlimited-OCR vLLM 的 `<image>` 提示、`vllm_xargs`、单页/多页窗口参数和 grounding 清理。
- Unlimited-OCR SGLang 的 `image_mode`、custom logit processor、SSE 增量拼接和异常流。
- OpenAI 文本、结构化 JSON、视觉文字和表格能力测试。

### 配置与安全测试

- 旧配置迁移覆盖所有角色。
- API Key 掩码返回。
- 保存掩码或空值不覆盖已存 Key。
- 修改某张卡只清除该服务的测试状态。
- 未保存测试不会切换活动配置。
- 测试结果只在配置指纹匹配时有效。

### 降级路径测试

- MinerU 失败 → PyMuPDF，并生成进度提示和 `fallback_events`。
- PaddleOCR-VL 失败 → 保留已有解析结果，并生成提示。
- Unlimited-OCR 失败 → 通用视觉模型，并标记影响页码。
- 通用视觉复核失败 → 保留译文并生成复核警告。
- 文本翻译失败 → 停止任务，不错误宣称已降级成功。

### 页面与回归测试

- 每张卡字段、启用状态、独立按钮和“测试全部”行为。
- 状态、耗时、测试时间、部分通过和错误摘要展示。
- 旧管理员接口兼容测试。
- 运行完整 `pytest`。
- 使用 `samples/` 中 Excel、DOCX 和 PDF 完成现有核心断言。
- Docker 验证仅在可用的 Linux Docker 环境执行。

## 验收标准

1. 管理员不再看到 MinerU、PaddleOCR-VL 与 Unlimited-OCR 被当作同一种聊天模型配置。
2. 每个实际使用的模型或服务都有独立真实能力测试。
3. PaddleOCR-VL 测试不再向底层模型发送自定义通用聊天提示词。
4. Unlimited-OCR 的单页和多页测试使用所选引擎的官方必要参数。
5. 任一可选能力失败并触发兜底时，用户能在实时进度和完成结果中看到明确提示。
6. 质量报告能追踪每次降级及其影响范围。
7. 旧配置可以安全迁移，密钥不会泄漏或被掩码占位覆盖。
8. 现有 Excel 对齐翻译、文档版本、权限和审计功能无回归。
