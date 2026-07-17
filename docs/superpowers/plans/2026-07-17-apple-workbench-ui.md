# Apple Workbench UI Optimization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans (recommended) to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 优化 JCEC 工译桌面端前端的视觉层级、材质和反馈动效，同时保持所有后端 API 与业务脚本行为不变。

**Architecture:** 以现有模板结构和 DOM id 为稳定边界，优先通过 CSS 变量、组件选择器和媒体查询改造视觉系统；不改业务脚本、请求 URL、请求方法、轮询和模板变量。

**Tech Stack:** Jinja2 templates, vanilla CSS, vanilla JavaScript, existing theme/localStorage mechanism, pytest.

---

### Task 1: 建立契约基线

**Files:** Inspect `web/templates/base.html`, `web/templates/*.html`, `web/static/*.js`; modify none.

- [ ] 保存调用快照：`rg -n 'fetch\\(|/api/|method:|id="|class="' web/templates web/static/*.js > /tmp/jcec-frontend-contract-before.txt`。
- [ ] 运行基线：`python3 -m compileall -q app.py auth.py config.py config_store.py core && pytest -q`；记录既有失败，不归因于本次改造。

### Task 2: 重塑全局工作台

**Files:** Modify `web/static/app.css`.

- [ ] 保持变量名不变，调整 `:root` 和 `[data-theme="dark"]` 的背景、surface、border、ink、shadow、radius、blur；浅色使用冷白雾面背景与半透明侧栏，深色使用蓝黑底和高对比文字。
- [ ] 调整 `.sidebar`, `.brand`, `.nav a`, `.side-busy`, `.side-foot` 的材质、间距和活动态；保留 `.active` 结构，补充 `:focus-visible` 与 `:active` 即时反馈。
- [ ] 调整 `.content`, `.content-head`, `.card`, `.wrap` 的桌面留白、宽度、边界和阴影。
- [ ] 统一 `.btn`, `.icon-btn`, 输入框、`.ghost`, `.danger` 的 hover/focus-visible/active/disabled 状态，只用颜色、opacity、transform、box-shadow 过渡。

### Task 3: 优化上传与进度组件

**Files:** Modify `web/static/app.css`; inspect `web/templates/excel.html`, `web/templates/library.html`, `web/templates/engineering_excel.html`, `web/templates/_progress.html`.

- [ ] 优化 `.drop`, `.drop.drag`, `.drop.has-file`, `.up-ic`, `.fname` 的主操作层级和按压反馈，保留现有 label/input 关系与状态 class。
- [ ] 优化 `.modes`, `.modes label`, `:has(input:checked)`, `details/summary` 的选中、focus 和高级设置关系，不改变控件值。
- [ ] 统一 `.progress`, `.document-taskbar`, `.document-task-meter`, `.document-task-stages`, `.engineering-task`, `.engineering-progress` 的排队、处理中、成功、失败和兜底视觉语义，保留现有 DOM 更新逻辑。

### Task 4: 优化文档库、管理员与阅读页面

**Files:** Modify `web/static/app.css`, `web/static/reader.css`, `web/static/viewer.css`, `web/static/offline_reader.css`; inspect `web/templates/admin.html`, `web/templates/library.html`, `web/templates/reader.html`, `web/templates/viewer.html`, `web/templates/library_reader.html`.

- [ ] 调整 `.document-taskbar`, `.doc-card`, `.doc-actions`, `.document-grid`, `.empty`, `.doc-progress`，使文件信息、状态和操作靠近其影响对象；保留动态 HTML 使用的 class。
- [ ] 调整 `.service-console`, `.service-card`, `.service-fields`, `.service-actions`, `.service-overview`, `.admin-row`, `.profile-card`，形成分组清晰、状态优先的配置工作台；不改 `admin_models.js` fetch 或数据映射。
- [ ] 在独立页面 CSS 中统一顶部工具栏、按钮、提示条、双栏面板、原文/译文标签的雾面材质和 focus 状态；不改阅读数据、导出链接或滚动联动逻辑。

### Task 5: 可访问性与 reduced-motion

**Files:** Modify the four CSS files from Task 4 plus `web/static/app.css`.

- [ ] 为按钮、链接、输入、summary、上传区补充清晰的 `:focus-visible` outline；在 `prefers-contrast: more` 中提高表面不透明度和边界对比度。
- [ ] 在 `prefers-reduced-motion: reduce` 中关闭位移、旋转、循环动画，仅保留 opacity/color/border 反馈。
- [ ] 在 `prefers-reduced-transparency: reduce` 中提高侧栏、工具栏和主要浮层不透明度并禁用 backdrop-filter。

### Task 6: 验证与提交

**Files:** Inspect all modified frontend files.

- [ ] 保存后置快照：`rg -n 'fetch\\(|/api/|method:|id="|class="' web/templates web/static/*.js > /tmp/jcec-frontend-contract-after.txt`；确认业务脚本 API 无差异，关键 id 未删除或重命名。
- [ ] 运行 `git diff --check && python3 -m compileall -q app.py auth.py config.py config_store.py core && pytest -q`。
- [ ] 启动 `uvicorn app:app --port 8000`，桌面检查 `/documents`、`/engineering-excel`、`/excel`、`/admin`、阅读页和查看页的上传、主题、按钮状态、进度、错误、管理员表单和键盘 focus。Docker 无环境则跳过并记录。
- [ ] 只暂存本次前端文件：`git add web/static web/templates && git commit -m "style: refine desktop translation workbench UI"`；保留工作区已有后端修改和未跟踪产物。
