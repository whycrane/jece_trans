# 翻译能力测试修复与 PaddleOCR-VL 部署核查

## 背景

管理员可以成功拉取 OpenAI 兼容网关的模型列表，却在“测试翻译能力”时收到 `industry 必须是非空字符串`。这不是网关连接或翻译能力的失败：测试流程要求模型先返回工程领域 JSON，再以严格生产校验读取该 JSON；部分模型会遗漏 `industry`，从而使能力测试永久失败。

现有 PaddleOCR-VL 集成面向完整 PaddleX 产线根地址调用 `POST /layout-parsing`，并明确拒绝底层生成式模型的 `/v1` 地址。该边界必须保留。

## 方案

### 翻译能力测试

1. 测试提示词将提供严格 JSON 轮廓，逐项明确 `industry`、`disciplines`、`document_type`、`subdomains`、`confidence`、`evidence`、`prompt_profile` 均为必填字段，并给出化工控制阀样例。
2. 保留 `DomainProfile.from_dict()` 的严格校验：测试应验证结构化输出能力，生产流程不接受不完整的领域识别结果。
3. 将领域识别校验异常包装成管理员可理解的错误，明确提示“模型未按要求返回完整领域 JSON”，同时保留原始字段错误，便于调整模型 JSON 模式或系统提示词。
4. 为“缺少 industry”与“完整合法 JSON”分别添加单元测试；已有稳定 ID 翻译与术语计划断言继续执行。

### PaddleOCR-VL 部署

1. 不在本应用 Docker Compose 中嵌入 PaddleOCR-VL：它是院内独立的 GPU 推理/版面产线，应用只保存私有地址并通过管理员能力测试验证。
2. 推荐部署者按官方 PaddleX 基础服务先行验证：`paddlex --install serving` 后以 `paddlex --serve --pipeline PaddleOCR-VL-1.6` 暴露完整产线地址；应用填写该服务根地址，例如 `http://paddle-ocr-vl:8080`，不填写底层生成式服务 `:8118/v1`。
3. 对生产并发需求，先根据能力测试与真实文档指标测量。Paddle 官方说明基础服务一次处理一个请求；因此应用侧默认并发维持 1。仅在压力测试确认瓶颈后，才评估 PaddleX 基于 Triton 的高稳定服务与其资源配置。
4. 当前应用无需改动 Paddle 请求协议：它已符合官方 `POST /layout-parsing`、Base64 文件、`fileType: 1` 的服务契约。

## 验证

- `pytest tests/test_service_capability_tests.py tests/test_admin_model_config.py -q`
- 以模拟客户端验证完整领域 JSON、缺少 `industry` 的可操作错误以及稳定 ID 翻译。
- `pytest tests/test_paddleocr_vl_client.py -q`
- 在院内 Paddle 服务部署后，从管理员页运行“测试版面解析”；通过后再以真实 PDF 进行端到端验收。

## 非目标

- 不放宽 `DomainProfile` 的生产校验。
- 不将 PaddleOCR-VL 底层 `/v1` 推理服务误作完整产线。
- 不在本次变更中调整 GPU、Triton 或 PaddleX 服务端资源；这些取决于院内部署环境与压测结果。
