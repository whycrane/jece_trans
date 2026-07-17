# 分级生产自动验收与流水线修复设计

## 背景

当前生产自动验收把所有普通用例和压力变体都作为硬门槛。任一用例在解析、翻译、导出、质量检查或打包阶段失败，`case_execution.ok` 就会变为 false，导致灰度和全部启用无法开放。

现有失败同时包含三类不同问题：

1. 纯位号、数值和单位没有翻译需求，却在原文直通后错误执行占位符恢复，产生 `protected_tokens_missing`。
2. MinerU、Unlimited-OCR 与本地文字层没有形成可锁定证据时，解析只返回笼统的 `pipeline_failed`，无法判断是服务故障、候选冲突还是单一来源被拒绝。
3. 翻译或导出失败的案例不会进入 `AcceptanceRun.documents`，造成已经成功的解析结果也不参与识别、顺序和表格指标，污染硬指标。

## 目标

- 修复真实生产流水线中的纯工程标记误判，而不是仅修改验收结果。
- 将可信 PDF 原生文字层作为独立解析证据，减少可读取英文因 OCR 块对齐失败而无法锁定的情况。
- 区分核心业务失败和极端输入告警，允许“核心全部通过、压力用例有告警”开放生产。
- 保留 100% 工程标记、核心 P&ID、表格、大图和完整结果包的硬门槛。
- 让每个解析失败显示安全、可执行的具体原因。
- 合并已经确认的完整 MinerU 无 `/health` 适配。

## 验收分级

### 核心硬门槛

下列基础用例在任一阶段失败都会阻断验收：

- `native_text`
- `multi_column`
- `table`
- `formula`
- `scan`
- `pid_labels`
- `flowchart`
- `large_drawing`

下列全局检查继续阻断验收：

- 必需模型服务能力
- 原文识别准确率与阅读顺序准确率
- 表格结构准确率
- 工程位号、数值、单位和标准号 100% 保留
- 无空白结果页
- 结果包与 manifest 完整
- 所有兜底均有结构化记录

### 压力告警

下列用例失败只产生管理员告警，不影响最终 `passed`：

- `low_contrast`
- `rotated`
- 所有 `variant_*`，包括旋转、模糊、低对比度、扫描噪声和不同 DPI

`case_execution` 保存 `blocking_count`、`advisory_count`、`blocking_items` 和 `advisory_items`。其 `ok` 只由核心阻断项决定，原始失败总数仍保留，避免隐藏问题。

## 纯工程标记修复

`translate_ir()` 对无需中文的单元使用已经保护后的占位符文本进入统一恢复流程，而不是把原始字符串交给 `restore()`。因此：

- `FV-101`、`12.5 MPa`、`GB 150-2011` 等原样输出。
- 不调用翻译模型。
- 占位符恢复的 missing 集合为空。
- 质量检查仍验证输出与原文完全一致。

该修复作用于真实生产 PDF，不是验收专用分支。

## 原生文字证据与重复 OCR 控制

对每个 PDF 始终生成只读的 PyMuPDF 本地文字/表格证据，作为 MinerU 与 Unlimited-OCR 之外的第三条候选来源：

- 只对具有有效文字层、无明显乱码的块参与文本共识。
- 通过页码、块类型、归一化文本相似度和几何重叠匹配现有 MinerU 块。
- 匹配到的本地文字可以形成第二条证据并锁定一致内容。
- 不因存在本地文字层而覆盖 MinerU 的视觉表格结构、图片分析或坐标。
- 未匹配的本地块不自动绕过发布门禁；仍进入现有裁决或受限恢复流程。

追加 Unlimited-OCR 独有块前，先与页面内 MinerU 和本地文字做归一化去重。已被其他块覆盖的整页 OCR 文本不再生成 `p*-unlimited-extra-*` 重复翻译单元。

不会全局开启“单一来源直接通过”，`restricted_recovery` 的生产含义保持不变。

## 指标隔离

`AcceptanceRun` 分开记录：

- `parsed_documents`：成功产出英文 IR 的案例。
- `documents`：完成翻译、导出、质量检查和打包的案例。

识别准确率、阅读顺序、表格结构和工程标记原文留存从 `parsed_documents` 计算；结果包、空白输出、性能和制品检查从 `documents` 计算。翻译失败不会把已成功解析的表格结构错误记为 0，但核心翻译失败仍由阻断案例执行检查拦截。

解析在锁定检查前写入仅供管理员排障的 `prelock_english_ir.json`。正式生产输出仍只使用完全锁定的 `locked_english_ir.json`。

## 失败诊断

验收案例失败增加安全的 `reason`：

- `TranslationIncomplete` 继续只显示单元 ID 和白名单规则，不包含正文。
- `RuntimeError`、`ValueError`、`PublicationBlocked` 和 `OSError` 显示异常类型及经过清洗、截断的原因。
- API Key、Authorization、Bearer token 和文档正文不得进入结果。
- 解析服务自身的 `ReadTimeout`、`ConnectError` 等继续使用统一 MinerU 安全诊断。

管理员页面分别展示“核心阻断”和“压力告警”，并显示 `reason`。后台日志记录案例名、阶段、异常类型和安全原因。

## MinerU 完整服务能力

- `service-default` 完整 MinerU 服务只要求真实 PDF `parse` 能力，不访问或要求 `/health`。
- `vlm-http-client` 与兼容的 `hybrid-http-client` 仍要求 `health + parse`。
- 完整服务模式隐藏健康按钮和结果，“测试全部服务”跳过隐藏项。
- 切换模式依靠配置指纹使旧测试结果失效。

## 状态与开放规则

- 核心检查全部通过时，验收状态为 `passed`，即使存在压力告警。
- 页面在 `passed` 且存在告警时显示“已通过 · 有告警”，但配置状态仍使用兼容的 `passed`。
- 管理员模式继续只要求必需服务能力测试通过。
- 灰度和全部启用要求当前配置指纹下的验收状态为 `passed`。
- 已完成的历史结果、DOCX 和工程 Excel 不受此门禁改变。

## 测试与验收

- 纯位号、纯数值单位和标准号不调用模型、不报占位符丢失。
- 原生文字候选只在可靠匹配时参与共识，视觉结构不被覆盖。
- 页面级 OCR 重复内容不会生成额外翻译单元。
- 核心案例失败时状态为 failed；仅压力案例失败时状态为 passed 且有告警。
- 解析指标使用 `parsed_documents`，制品指标使用完整 `documents`。
- `reason` 不泄露密钥或验收语料正文。
- 完整 MinerU 只需 parse；HTTP Client 仍需 health + parse。
- 运行相关单元测试、JavaScript 语法检查、差异检查与完整 pytest。
