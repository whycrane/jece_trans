# `pdf_trans` 统一文档翻译与全格式对比设计

## 1. 背景与目标

JCEC 翻译中心当前分别维护 PDF、DOCX、TXT 和 Markdown 的解析与翻译路径。PDF 先转换为 `DocumentIR`，再由本项目自己的 PDF 翻译器处理；DOCX、TXT 和 Markdown 也通过另一套 `DocumentIR` 翻译逻辑。多套实现已经产生重复的批处理、上下文、公式保护、表格处理、失败回退和质量判断代码。

本次改造以用户指定的 [`wenju288/pdf_trans`](https://gitee.com/wenju288/pdf_trans) 提交 `0257013a096d2a1157160f6bb038d9207784a874` 为权威翻译方案，完整采用其 PDF 工作流和 content-list 翻译内核，并在翻译全部完成后增加 JCEC 的源文件对比、现有业务管理和结果交付能力。

目标是：

1. PDF 完整执行 `pdf_trans` 的异步 MinerU、公式审计、清洗、跨页合并、结构化翻译和 Markdown 渲染流程。
2. DOCX、DOC、Markdown 和 TXT 通过格式适配器生成同一种 content list，再复用相同的公式、表格和翻译内核。
3. PDF、DOCX、DOC、Markdown 和 TXT 全部支持源文与译文对比。
4. 保留 JCEC 的 LDAP、文档库、权限、版本、任务进度、审计、阅读状态、回收站、结果包和兼容 API。
5. `translated_content_list.json` 是新任务的权威译文数据；`DocumentIR` 只能作为翻译完成后的兼容导出投影，不能参与新流程的解析或翻译。

## 2. 已确认的产品决定

- `pdf_trans` 整条 PDF 工作流是主流程，不复用当前 `/file_parse -> DocumentIR -> pdf_text_translation` 链路。
- MinerU 使用 `pdf_trans` 的 `/tasks -> status_url -> result_url` 异步协议。
- 翻译完成后才生成对比数据；对比层不得修改权威译文。
- 对比覆盖 PDF、DOCX、DOC、Markdown 和 TXT。
- DOC 上传后先转换成 DOCX；译文只输出 DOCX，不重新生成旧二进制 DOC。
- DOCX、DOC、Markdown 和 TXT 不调用 MinerU，而是通过本地安全解析器进入 content-list 工作流。
- 图片保持原样，图片中的文字不翻译；仅翻译可安全提取的标题、图注和脚注。
- 普通用户不选择模型或解析模式。生产运行时仍只有 `mineru_api` 和 `translation_model` 两个激活角色。
- 新翻译版本不得复用历史版本的解析或译文。同一个版本、同一个任务在源文件哈希和配置指纹一致时可以断点续跑。

## 3. 范围与非目标

### 3.1 范围

- 内置固定版本的 `pdf_trans` 核心包和所需 KaTeX 资源。
- 替换 PDF 解析、规范化和翻译编排。
- 为 DOCX、DOC、Markdown 和 TXT 增加 content-list 输入与输出适配器。
- 为全部支持格式生成统一的 `comparison_manifest.json`。
- 更新 worker、管理员配置、文档 API、阅读器、导出、质量报告、部署依赖和测试。
- 继续读取改造前已完成版本的旧 `translated_ir_path`，但不使用旧代码创建新版本。

### 3.2 非目标

- 不引入 `pdf_trans.web` 的数据库、任务队列或独立 Web 面板。
- 不新增 OCR、视觉翻译、视觉复核或图片翻译模型角色。
- 不让左侧源文操作反向驱动右侧译文。
- 不追求 PDF 与译文逐行、逐字或绝对坐标一致；页码和内容块保持可解释的近似映射。
- 不输出旧 `.doc` 文件。
- 不改造工程 Excel 翻译模块。
- 不迁移或重译历史完成版本。

## 4. 总体架构

```mermaid
flowchart LR
    A["文档库与版本任务"] --> B{"源文件类型"}
    B -->|PDF| C["pdf_trans MinerU /tasks 工作流"]
    B -->|DOCX| D["安全 OOXML content-list 适配器"]
    B -->|DOC| E["LibreOffice 隔离转换为 DOCX"]
    E --> D
    B -->|MD / TXT| F["Markdown / 文本 AST 适配器"]
    C --> G["原始 content list"]
    D --> G
    F --> G
    G --> H["公式审计与清洗"]
    H --> I["跨页规范化与结构化翻译"]
    I --> J["translated_content_list.json"]
    J --> K["格式回写与 rendered.md"]
    J --> L["comparison_manifest.json"]
    J --> M["兼容导出 DocumentIR 投影"]
    K --> N["译文文件与结果包"]
    L --> O["全格式双栏阅读器"]
    M --> N
```

### 4.1 上游代码边界

项目根目录新增可直接导入的 `pdf_trans/` 包，内置上游提交 `0257013` 中与下列能力有关的代码和资源：

- MinerU `/tasks` 客户端、ZIP 定位和工作流；
- content list 清洗、跨页候选和规范化；
- 正文、附属文本和 HTML 表格单元格翻译；
- 公式扫描、保护、审计、确定性修复和 KaTeX 校验；
- Markdown 渲染、错误类型、日志与诊断数据。

不内置上游 `pdf_trans.web` 的 FastAPI 页面、数据库、迁移和单进程任务队列。JCEC 适配代码放在 `core/`，不把 LDAP、数据库模型、运行时配置或 JCEC 路径规则写入内置上游包。

新增 `pdf_trans/UPSTREAM.md`，记录上游 URL、固定 commit、导入文件、JCEC 安全补丁和同步方法。不得声称上游仓库具备其未声明的项目级许可证；必须保留内置 KaTeX 的 MIT 许可证和来源说明。用户已明确指定该仓库作为本次院内实现来源。

### 4.2 JCEC 适配边界

新增以下职责清晰且文件名固定的模块，职责不得合并回一个巨型 worker：

- `core/content_list_pipeline.py`：调用 `pdf_trans` 公共函数，统一执行 content-list 后半段工作流。
- `core/pdf_trans_runtime.py`：把运行时 MinerU、翻译模型、进度和取消配置转换为上游客户端参数。
- `core/docx_content_list.py`：DOCX/DOC 安全解析、content-list 映射和稳定结构 ID 回写。
- `core/markdown_content_list.py`：Markdown/TXT AST 映射、语法保护和源文件重建。
- `core/comparison_manifest.py`：从源映射和权威译文生成只读对比清单。
- `core/delivery_projection.py`：在需要现有导出器时生成派生 `DocumentIR`；不得被翻译流程调用。

`worker.py` 只负责任务领取、阶段编排、原子发布和数据库终态，不实现公式、表格、Markdown 或格式回写算法。

## 5. 权威数据与公共契约

### 5.1 权威产物

新任务的数据权威顺序为：

1. 上传后内容哈希 blob：不可变源文件。
2. `*_content_list.json`：源格式适配后的原始结构数据。
3. `normalized_content_list.json`：进入模型前的权威翻译输入。
4. `translated_content_list.json`：权威译文和单元状态。
5. 格式回写文件、`rendered.md`、`comparison_manifest.json` 和 `translated_ir.json`：全部是可重建的派生产物。

任何派生产物都不能反向覆盖 `translated_content_list.json`。

### 5.2 稳定源映射

每个适配器同时生成 `source_map.json`。每条记录至少包含：

- 稳定 `source_id`；
- 源格式、结构类型和原始顺序；
- PDF 的 `page_idx`、`bbox`，或 Office/Markdown 的结构锚点；
- content-list 原始索引；
- 可翻译字段路径；
- 原文哈希；
- 图片、表格、公式和不可翻译片段的引用。

跨页合并不得丢失后续段落 ID。`source_map.json` 使用 `cross_page_candidates.json` 记录合并链，一个译文单元可以映射多个 `source_id` 和多个 `source_page_indices`。

### 5.3 `comparison_manifest.json`

对比清单不包含绝对路径、服务地址、密钥或原始模型响应。顶层包含：

- `schema_version`；
- `engine` 和上游 commit；
- `source_kind`、源文件显示名和页数；
- 文档级翻译统计与失败页；
- 按源顺序排列的对比单元。

每个对比单元包含稳定 ID、类型、源锚点、页码数组、原文、译文、翻译状态、警告、安全资源引用以及子项。表格子项保留行列坐标；标题、图注和脚注保留各自字段身份。

公共 API 必须对字段做白名单投影，不能直接返回磁盘 JSON。

## 6. 各格式输入与回写

### 6.1 PDF

PDF 直接调用内置 `pdf_trans` 的完整 `process_pdf` 语义：

1. 校验 PDF；
2. `POST /tasks` 提交整篇文件；
3. 轮询服务返回的 `status_url`；
4. 从 `result_url` 下载 ZIP；
5. 安全解压并要求恰好一个 `*_content_list.json`；
6. 公式审计、清洗、跨页检测、规范化、翻译和 `rendered.md` 渲染。

请求参数与上游保持一致：`parse_method=auto`、`effort=medium`、公式和表格开启、`image_analysis=false`、返回 content list 和图片 ZIP。图片不送入翻译模型。

本地 PyMuPDF 只用于读取源 PDF 页数、生成失败页预览和对比导航，不再校正或替换 MinerU 文本，也不参与 PDF 翻译输入。

如果 MinerU 的 content list 缺少源 PDF 中的某一页，对比层为该页生成原页预览，并显示固定提示“本页未提取到有效内容，当前显示原始页面，未翻译”；其他页面继续交付。

### 6.2 DOCX

DOCX 使用现有安全 OOXML 扫描原则，但输出 content list，而不是先构造翻译用 `DocumentIR`：

- 标题和段落映射为 `type=text`，标题级别写入 `text_level`；
- Word 表格映射为带稳定行列 ID 的 `type=table`，`table_body` 使用受控 HTML；
- 图片映射为 `type=image`，图片二进制保持原样，图注和脚注进入附属文本字段；
- 页眉、页脚、文本框、批注可见文本和超链接显示文字保留各自结构锚点；
- 字段代码、隐藏文字、删除修订、外部关系、宏和不可信 XML 按现有安全规则拒绝或跳过；
- OMML 公式节点作为不可翻译结构保留，不能被普通文本回写覆盖。

翻译后以稳定 `source_id` 原子回写原 DOCX 副本，保留关系、样式、图片和未翻译节点。缺失 ID、重复 ID、源哈希变化或回写结构不一致都会拒绝发布。

### 6.3 DOC

DOC 是导入兼容格式：

1. 在任务私有临时目录中调用 LibreOffice Writer headless 转换为 DOCX；
2. 设置隔离的 LibreOffice 用户配置目录、运行超时和输出白名单；
3. 校验转换结果确为安全 OOXML DOCX；
4. 进入 DOCX 适配和统一翻译流程。

原始 DOC 永远保留并可下载。译文、可编辑下载和结果包中的主译文均为 DOCX。转换失败时任务失败，不生成伪 DOCX 或退化纯文本译文。

### 6.4 Markdown

Markdown 使用支持源码行映射的 AST 解析器，不按空行粗略切割：

- 标题、段落、列表项、引用和表格单元格生成稳定翻译单元；
- fenced code、行内代码、链接目标、URL、HTML 标签、YAML Front Matter 和转义序列保持原样；
- 链接显示文字、图片替代文字和可见标题可以翻译；
- 行内和块级公式交给 `pdf_trans` 公式保护与校验；
- GFM 表格按单元格翻译，必须保持列数、对齐行和分隔符；
- 未识别扩展语法按原字节保留，不猜测重写。

重建 `translated.md` 时只替换有成功译文的 AST 源区间，失败单元保留原文。输出必须重新解析成功，并通过代码块、链接、公式和表格结构一致性检查。

### 6.5 TXT

TXT 是 Markdown 适配器的简化模式：要求 UTF-8，保留 BOM、换行风格和末尾换行状态，按段落生成稳定 ID。它不启用 Markdown 结构识别，但仍使用相同的公式、工程标记和翻译保护。译文输出为 UTF-8 TXT。

## 7. 运行时配置与服务角色

不增加模型角色。管理员配置继续使用：

- `mineru_api`：
  - `base_url` 是支持 `/tasks` 的异步 MinerU API 根地址；
  - `backend` 只允许 `hybrid-engine` 或 `hybrid-http-client`；
  - `server_url` 是 `hybrid-http-client` 使用的远端 MinerU 推理地址；
  - `api_key` 是可选的院内 API Bearer 鉴权；
  - `timeout` 控制完整提交、轮询和下载窗口；
  - `concurrency` 控制文档级 MinerU 并发。
- `translation_model`：继续提供 OpenAI 兼容 `base_url`、`api_key`、`model`、超时和并发；可选 `enable_thinking` 未配置时不发送该字段。

运行时配置从 `data/config.json` 冻结到任务快照，客户端通过构造参数接收，不能要求把管理员密钥复制到环境变量。API 返回密钥仍必须掩码，保存空值或掩码仍保留原密钥。

管理员 MinerU 能力测试改为提交固定小 PDF 到 `/tasks`、轮询并验证 ZIP 中唯一 content list。翻译模型测试继续使用固定英文样例、真实中文判断和受保护工程标记，不测试视觉能力。

## 8. 任务、进度、取消与断点

### 8.1 进度

上游日志阶段映射到 JCEC 现有 `(stage, done, total)` 契约。用户可见阶段至少包括：

1. 准备源文件；
2. 提交 MinerU 或解析本地文档；
3. 等待 MinerU；
4. 下载并校验解析结果；
5. 公式审计；
6. 内容清洗与规范化；
7. 翻译正文、表格和附属文本；
8. 回写源格式；
9. 生成对比数据和导出；
10. 核验并打包。

轮询期间定期更新阶段时间，但不能伪造未知的 MinerU 页级完成度。

### 8.2 取消

任务在提交前、每次轮询、下载前后、每个处理阶段、翻译批次之间、回写前和原子发布前检查取消标记。取消后：

- 停止本地轮询和新模型请求；
- 停止本地轮询后不假定远端 MinerU 任务已经停止；参考协议没有取消端点，本次不猜测或调用未声明接口；
- 删除未发布的 `.building-*` 目录；
- 不覆盖旧完成版本；
- 任务终态为取消而不是失败。

### 8.3 断点

同一 `version_id + task_id` 可以复用经过完整校验的本任务产物。复用前必须同时匹配源文件哈希、上游 commit、格式适配器版本、MinerU 非密钥配置指纹、翻译模型非密钥配置指纹和翻译提示版本。

用户创建的新翻译版本始终使用全新目录：PDF 必须重新提交 MinerU，所有格式必须重新生成规范化输入并重新翻译。不同版本之间不得共享 `normalized_content_list.json` 或 `translated_content_list.json`。

## 9. 失败语义

### 9.1 阻断整任务的失败

- MinerU 提交、轮询、下载或 ZIP 校验失败；
- content list 缺失、重复或顶层结构无效；
- Node/KaTeX 公式审计基础设施不可用；
- 源格式解析器无法建立可靠稳定映射；
- DOC 转换失败；
- DOCX/Markdown 回写无法通过结构一致性检查；
- 所有需要翻译的单元都没有得到有效中文译文；
- 结果包或 manifest 校验失败。

阻断失败不得发布新版本，也不得把源文冒充译文。

### 9.2 允许部分交付的失败

- 单个普通公式语法无效或可疑：保留原公式并记录审计状态；
- 单个段落、图注或表格单元格模型调用失败：保留该单元原文并标记失败；
- 单个 PDF 页没有解析内容：显示原页固定提示；
- 个别图片资源缺失：保留安全警告，不生成虚假图片。

只要至少存在一个真实有效译文，任务可以完成并标记“部分内容需复核”。统计必须分别给出总单元、成功、失败、跳过、原文回退、公式问题、表格单元格失败和缺失页数量。

## 10. 全格式对比阅读器

### 10.1 公共布局

桌面端使用目录、源文、译文三列结构；窄屏使用“原文 / 译文”切换。默认显示译文，始终提供原文件下载。搜索、书签、只看失败项和稳定锚点恢复对全部格式一致。

右侧译文是导航来源：右侧滚动、点击单元或点击“查看原文”时定位左侧；左侧滚动和点击不改变右侧。

### 10.2 PDF

左侧使用原 PDF iframe，右侧按 `page_idx` 和 `source_page_indices` 分组显示译文。跨页合并单元显示一次，同时提供全部关联页码；默认同步到第一个源页，用户可点击其他页码。缺失页在右侧保留页容器和固定提示。

### 10.3 DOCX 与 DOC

浏览器无法可靠原生显示 Word，因此左侧使用安全 OOXML 结构渲染，不伪装成绝对版式预览。段落、表格、图片、页眉页脚和文本框按 `source_id` 排列；右侧显示对应译文。点击译文单元定位同 ID 原文。原始 DOC 或 DOCX 仍可直接下载。

### 10.4 Markdown 与 TXT

Markdown 左右两侧都使用安全 HTML 渲染，并按 AST 稳定 ID 同步。TXT 保留空行和换行，以段落块对照。代码块、公式、链接和表格必须使用本地资源渲染，禁止从文档 HTML 加载任意脚本或不可信外部资源。

## 11. 导出与存储

每个新版本使用私有 `.building-*` 目录，全部验证完成后原子重命名到最终版本目录。版本目录包含：

```text
source_map.json
content_list.json 或 MinerU 原始 *_content_list.json
formula_audit.json
cleaned_content_list.json
cross_page_candidates.json
normalized_content_list.json
translated_content_list.json
rendered.md
comparison_manifest.json
translated_ir.json              # 仅兼容导出投影
translated.docx / translated.md / translated.txt
固定版与阅读版 PDF（PDF、DOCX、DOC）；阅读版 PDF（Markdown、TXT）
bilingual-web/
quality-report.*
package/
```

`TranslationVersion.translated_ir_path` 继续指向派生 `translated_ir.json`，以维持旧导出和存储引用逻辑；`stats` 记录 `engine=pdf_trans`、上游 commit、`comparison_manifest` 和权威译文相对路径。所有路径必须位于版本目录内。无需为本次改造增加数据库路径列。

结果包保留源文件、用户可读译文、对比网页、质量报告、上游诊断 JSON 和 manifest。原始模型响应和包含业务正文的调试日志不通过普通下载接口单独暴露；如果纳入仅授权结果包，必须经过路径和密钥清理。

## 12. 安全设计

- HTTP 客户端使用 `trust_env=false`，不意外继承代理或外部凭据。
- MinerU 返回的 `status_url` 和 `result_url` 必须与配置根地址同源，或命中显式院内允许列表；拒绝协议降级、用户信息和跨域重定向。
- ZIP 保留当前成员数、单文件大小、总解压大小、压缩比、路径穿越和符号链接限制。
- DOC 转换只在任务私有目录运行，使用独立 LibreOffice profile、超时、资源限制和输出文件白名单。
- OOXML 拒绝宏、DTD/实体、非法关系、路径穿越和不可信外部引用。
- Markdown/HTML 使用白名单清洗；禁止脚本、事件属性、危险 URL 和任意文件路径。
- 所有模型错误、任务日志和 API 错误必须掩码 API Key、Bearer token、服务凭据和绝对业务路径。
- content-list 中的额外 JCEC 元数据不发送给翻译模型；模型只接收所需文本、稳定工作 ID、必要上下文和保护占位符。
- 公式、代码、工程位号、数值、单位、链接目标和 HTML 结构使用确定性校验；失败时回退原文，不猜测修复。

## 13. 兼容与迁移

- 已完成旧版本继续通过现有 `translated_ir_path` 读取，不重写磁盘文件。
- 阅读 API 优先读取新版本 `comparison_manifest`；字段不存在时回退旧 `DocumentIR` 公共投影。
- 新任务不再调用 `core.document_pipeline.build_document_ir`、`core.pdf_text_translation.translate_pdf_ir` 或翻译用 `core.local_document_ir`。
- 为仍被测试或旧接口导入的常量保留短期兼容别名，别名不得重新激活旧 PDF 流程。
- `/documents`、`/engineering-excel`、旧 `/document`、`/excel` 和既有下载 URL 保持兼容；不在本次改造中删除入口。
- 工程 Excel 管线、质量规则和输出格式保持不变。

## 14. 部署与运维

- Docker 镜像增加 Node.js，用于上游批量 KaTeX 校验；继续包含 LibreOffice Writer 和 Noto CJK 字体。
- Python 依赖增加 Markdown AST/源码映射所需库；不安装 `pdf_trans.web` 的独立运行依赖，除非 JCEC 已直接使用同一依赖。
- 管理员和部署文档明确 MinerU 根地址必须提供 `/tasks` 异步协议，并区分 MinerU API `base_url` 与远端推理 `server_url`。
- `dockpilot.yml` 仍是版本号权威来源；版本、Compose、构建脚本、部署文档和打包测试必须同步。
- 不在本地设计或单元测试阶段启动、修改生产服务，也不把 `.env`、`data/`、业务输出或离线包提交到 Git。

## 15. 测试与验收

### 15.1 上游等价性

- 将相关上游测试迁入 JCEC，覆盖清洗、跨页、公式扫描/保护/校验/审计、表格单元格保护、翻译恢复、渲染、任务客户端和安全归档。
- 固定上游 commit 和行为快照，JCEC 适配不得改变成功输入的 `translated_content_list.json` 语义。

### 15.2 格式适配

- PDF：模拟 `/tasks` 提交、pending/processing/completed/failed、同源 URL 校验、ZIP、缺失页和跨页映射。
- DOCX：段落、标题、表格、图片、页眉页脚、文本框、超链接、OMML、宏、非法关系和原子回写。
- DOC：成功转换、超时、错误输出、伪 DOCX、隔离 profile 和译文只输出 DOCX。
- Markdown：标题、嵌套列表、引用、代码、链接、图片、公式、HTML、Front Matter、GFM 表格和未知扩展原样保留。
- TXT：UTF-8、BOM、CRLF/LF、空行和末尾换行。

### 15.3 对比与兼容

- 稳定 ID、跨页多映射、表格行列、失败状态和资源白名单。
- PDF 页码单向同步，Office/Markdown/TXT 稳定块单向同步。
- 窄屏切换、搜索、书签、只看失败项和阅读状态恢复。
- 旧版本 reader 回退、新版本 manifest 优先和全部既有下载 URL。

### 15.4 失败与安全

- 全量翻译失败不得发布；部分失败明确回退原文。
- 取消、配置快照变化、同任务断点和新版本不复用。
- ZIP 炸弹、路径穿越、符号链接、SSRF、危险 HTML、XML 实体、宏、秘密掩码和磁盘原子发布。

### 15.5 最终命令

实现完成后至少执行：

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

还需执行前端 JavaScript 测试以及新增的上游等价性、格式适配和打包测试。只有在准备好 Docker、院内凭据和 `linux/amd64` 目标时才构建离线包。

## 16. 实施分期

本设计是一个统一产品合同，但实施按可独立验证的阶段推进：

1. 内置上游核心、运行时配置适配和 PDF 完整工作流；
2. PDF 对比清单、阅读器和现有导出兼容；
3. DOCX/DOC content-list 适配、回写和对比；
4. Markdown/TXT AST 适配、重建和对比；
5. 旧代码停用、兼容回退、部署文档、全量测试和版本一致性收口。

每个阶段都必须保持工程 Excel 可用，并在进入下一阶段前通过相关回归测试。只有第五阶段完成后，才视为本次“完全替换”交付完成。
