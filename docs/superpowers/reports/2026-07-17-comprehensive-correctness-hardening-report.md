# 全面正确性与安全加固回归报告

## 本次修复

- 资产导出拒绝绝对路径、路径穿越、符号链接和受信目录外文件；MinerU ZIP 增加成员、单文件、总大小和压缩比限制。
- 遗留 XLSM 改为拒绝处理，Excel 翻译结果增加公式注入防护，LDAP 空密码直接拒绝。
- 四模型 workflow 参数真正传入 MinerU、Unlimited-OCR 和渲染；OCR 融合按 chunk 保留未匹配内容；IR 记录坐标空间；接通扫描页和视觉增强。
- 关闭受限恢复时，单来源内容保持未锁定；翻译门禁检查英文残留、长度异常和保护 token；验收顺序改为有序匹配。
- 解析缓存区分 endpoint 和密钥指纹；视觉模型使用 canonical profile；运行时配置按文件 mtime 重新加载并避免长任务覆盖新配置。
- 文档翻译要求所有者/管理员权限；增加任务列表恢复接口；阅读/图片资源校验完成状态和删除状态；PDF 失败构建目录统一清理。
- 四模型开启时阻断遗留 PDF API；RQ 对账记录异常；DockPilot 健康检查统一到 `/ready`；离线包加入忽略规则。
- 多来源完全冲突时不再任意选择第一个候选，保留未锁定状态并阻止发布；验收流程会执行 manifest 中的 blur/noise/DPI 变体。
- 应用生命周期已迁移到 FastAPI lifespan，清理任务可取消，缓存的 OpenAI 客户端在应用关闭时统一释放。

## 验证结果

- `python -m compileall -q .`：通过。
- `python -m pytest -q`：620 passed，11 warnings。
- `python -m pip check`：No broken requirements found。
- `git diff --check`：通过。

## 已知非阻断项

- FastAPI/Starlette 的 `on_event` 和 TestClient 仍有弃用警告，后续可迁移到 lifespan/httpx2。
- 本机为 macOS，未执行 Linux Docker 启动验证。
- 本次保留了仓库原有未提交改动和未跟踪离线包/计划文件，未执行清理或重置。
