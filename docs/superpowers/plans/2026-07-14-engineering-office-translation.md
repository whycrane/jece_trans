# Engineering Office Translation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将应用更名为“JCEC 翻译中心”，新增自动识别化工专业场景的工程 Excel 原位翻译，并让长期文档库可靠翻译包含文本框的 DOCX。

**Architecture:** 新增一个无 Web 依赖的工程翻译共享层，负责场景识别、工程标识保护、任务级术语规划和一致性校验；XLSX 与 DOCX 各自使用 OOXML 专用处理器，只改可翻译文本部件。工程 Excel 使用持久 `TaskRecord` 和临时文件生命周期，DOCX 继续使用长期文档库、版本与权限体系。

**Tech Stack:** Python 3.12、FastAPI、SQLAlchemy/Alembic、PostgreSQL、Redis/RQ、OpenAI 兼容内网模型、OOXML ZIP/XML、Jinja2、原生 JavaScript、LibreOffice Headless、pytest。

---

## File map

**Create**

- `core/engineering_context.py`：`DomainProfile`、`TaskTermPlan`、专业识别和术语规划。
- `core/engineering_protection.py`：工程位号、数字、单位、标准号的占位保护与校验。
- `core/term_memory.py`：锁定术语和自动术语记忆查询、计分与写入。
- `core/ooxml_excel.py`：XLSX 文本扫描、上下文索引、精确 OOXML 回填和结构快照。
- `core/engineering_excel_translator.py`：工程 Excel 总编排和质量报告。
- `core/ooxml_docx.py`：DOCX 正文、文本框、表格、页眉页脚的 OOXML 文本扫描与回填。
- `core/layout_docx_translator.py`：版式 DOCX 总编排和渲染检查。
- `engineering_excel_api.py`：页面、上传、任务、下载和删除接口。
- `web/templates/engineering_excel.html`：工程 Excel 页面。
- `web/static/engineering_excel.js`：上传、轮询、报告和下载交互。
- `migrations/versions/20260714_0002_engineering_translation.py`：术语记忆和 DOCX 产物字段。
- `scripts/translate_engineering_samples.py`：从当前内网模型配置生成三个样例译文。
- `scripts/qa_engineering_outputs.py`：样例结构、公式、标识和渲染 QA。
- `tests/test_engineering_context.py`
- `tests/test_engineering_protection.py`
- `tests/test_term_memory.py`
- `tests/test_ooxml_excel.py`
- `tests/test_engineering_excel.py`
- `tests/test_engineering_excel_api.py`
- `tests/test_ooxml_docx.py`
- `tests/test_ldap_admin.py`
- `tests/conftest.py`：共享内存数据库会话夹具。

**Modify**

- `config.py`：LDAP 初始管理员与临时结果配置。
- `.env.example`、`.env.dockpilot.example`、`scripts/prepare_dockpilot_env.py`：写入 `LDAP_ADMIN_USERS=wangheyao`。
- `auth.py`：用户名归一化、LDAP 初始管理员同步。
- `models.py`：`TermMemory` 和 `TranslationVersion.output_path`。
- `database.py`：测试模型加载保持一致。
- `core/llm_client.py`：通用结构化 JSON 调用。
- `core/model_profiles.py`：专业识别角色回退到翻译模型。
- `core/doc_translator.py`：旧 DOCX 路径复用新版式处理器。
- `document_api.py`：文档库接受 DOCX、DOCX 版本下载和 LDAP 管理员管理。
- `worker.py`：工程 Excel worker 和 DOCX 分支。
- `task_queue.py`：临时任务清理所需字段与状态。
- `app.py`：挂载新路由、删除旧后台密码认证依赖、统一产品名。
- `web/templates/base.html`、`web/templates/admin.html`、其他模板：新导航与产品名。
- `web/static/app.css`：场景标签、提示框和报告样式。
- `Dockerfile`：LibreOffice Calc/Writer Headless。
- `docker-compose.yml`、`dockpilot.yml`：产品展示名称。
- `README.md`、`docs/DOCKPILOT_DEPLOYMENT.md`：新模块和验收说明。

## Task 1: LDAP 初始管理员与后台认证收敛

**Files:**
- Modify: `config.py`
- Modify: `auth.py`
- Modify: `app.py`
- Modify: `document_api.py`
- Modify: `.env.example`
- Modify: `.env.dockpilot.example`
- Modify: `scripts/prepare_dockpilot_env.py`
- Create: `tests/test_ldap_admin.py`
- Create: `tests/conftest.py`

- [ ] **Step 1: 写 LDAP 管理员失败测试**

```python
# tests/conftest.py
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from models import Base


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
        session.rollback()
    engine.dispose()
```

```python
# tests/test_ldap_admin.py
from types import SimpleNamespace
import auth


def test_normalize_ldap_username_and_bootstrap_admin(monkeypatch, db_session):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(ldap_admin_users=("wangheyao",)))
    user = auth._upsert_user(db_session, " WangHeYao ", "王鹤尧")
    assert user.username == "wangheyao"
    assert user.is_admin is True


def test_non_bootstrap_user_is_not_admin(monkeypatch, db_session):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(ldap_admin_users=("wangheyao",)))
    user = auth._upsert_user(db_session, "employee", "普通员工")
    assert user.is_admin is False
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_ldap_admin.py -q`

Expected: FAIL，`Settings` 尚无 `ldap_admin_users`，用户名也未归一化。

- [ ] **Step 3: 实现配置和登录同步**

```python
# config.py
def _csv(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(sorted({part.strip().lower() for part in os.getenv(name, default).split(",") if part.strip()}))


# Add this field inside Settings:
ldap_admin_users: tuple[str, ...] = _csv("LDAP_ADMIN_USERS", "wangheyao")
```

```python
# auth.py
def normalize_username(username: str) -> str:
    return username.strip().lower()


def _upsert_user(db, username, display_name="", email="", admin=False):
    username = normalize_username(username)
    bootstrap_admin = username in settings.ldap_admin_users
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        user = User(
            username=username,
            display_name=display_name or username,
            email=email,
            is_admin=bool(admin or bootstrap_admin),
        )
        db.add(user)
    else:
        user.display_name = display_name or user.display_name
        user.email = email or user.email
        if admin or bootstrap_admin:
            user.is_admin = True
    user.last_login_at = datetime.now(timezone.utc)
    db.flush()
    return user
```

将所有管理员 API 改为 `Depends(current_admin)`，`/admin` 未登录时重定向 `/login`，删除页面上的旧管理员密码表单和 `/admin/login`、`/admin/logout` 独立会话流程。LDAP 登录成功后继续把 `user.is_admin` 写入会话仅用于界面显示，API 权限始终实时查询数据库。

`.env` 生成器必须写入：

```python
"LDAP_ADMIN_USERS": "wangheyao",
```

- [ ] **Step 4: 增加管理员授予/撤销规则测试并实现接口**

```python
def test_bootstrap_admin_cannot_be_revoked(client_as_wangheyao):
    response = client_as_wangheyao.delete("/api/admin/users/wangheyao/admin")
    assert response.status_code == 409


def test_admin_can_grant_another_ldap_user(client_as_wangheyao):
    response = client_as_wangheyao.post("/api/admin/users/employee/admin")
    assert response.status_code == 200
```

接口必须通过 `find_directory_user` 解析 LDAP 用户，写入 `AuditEvent(action="admin_grant"|"admin_revoke")`。配置中的初始管理员不可撤销。

- [ ] **Step 5: 运行权限回归并提交**

Run: `.venv/bin/pytest tests/test_ldap_admin.py tests/test_permissions.py -q`

Expected: PASS。

```bash
git add config.py auth.py app.py document_api.py .env.example .env.dockpilot.example scripts/prepare_dockpilot_env.py web/templates/admin.html tests/test_ldap_admin.py
git commit -m "feat: bootstrap LDAP administrators"
```

## Task 2: 结构化专业识别与术语规划客户端

**Files:**
- Create: `core/engineering_context.py`
- Modify: `core/llm_client.py`
- Modify: `core/model_profiles.py`
- Modify: `config.py`
- Create: `tests/test_engineering_context.py`

- [ ] **Step 1: 写类型解析和 ID 校验测试**

```python
from core.engineering_context import DomainProfile, TaskTermPlan


def test_domain_profile_rejects_unknown_shape():
    profile = DomainProfile.from_dict({
        "industry": "化工工程", "disciplines": ["仪表与自控"],
        "document_type": "仪表数据表", "subdomains": ["流量测量"],
        "confidence": 0.96, "evidence": ["VORTEX FLOW METER"],
    })
    assert profile.prompt_profile == "instrumentation"


def test_term_plan_keeps_one_primary_translation_per_source():
    plan = TaskTermPlan.from_dict({"terms": [
        {"source": "Fail Closed", "target": "故障关", "category": "control", "confidence": 0.98},
        {"source": "Fail Closed", "target": "故障关闭", "category": "control", "confidence": 0.60},
    ]})
    assert plan.lookup("Fail Closed").target == "故障关"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_engineering_context.py -q`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 实现明确的数据类型**

```python
@dataclass(frozen=True)
class DomainProfile:
    industry: str
    disciplines: tuple[str, ...]
    document_type: str
    subdomains: tuple[str, ...]
    confidence: float
    evidence: tuple[str, ...]
    prompt_profile: str


@dataclass(frozen=True)
class TaskTerm:
    source: str
    target: str
    category: str
    confidence: float
    protected: bool = False
    ambiguous: bool = False
```

`from_dict` 必须进行类型、空值和置信度范围校验。重复 source 按锁定状态、非歧义和置信度排序，只保留一个主译法并记录冲突。

- [ ] **Step 4: 给 LLMClient 增加通用结构化调用**

```python
async def structured_json(self, *, system: str, user: str, cfg: dict | None = None) -> dict:
    cfg = _translation_cfg(cfg or config_store.get())
    if (cfg or {}).get("use_mock"):
        raise RuntimeError("structured_json mock 必须由调用方提供确定性夹具")
    content = await self._call(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        cfg["model"], cfg, {"type": "json_object"} if cfg.get("json_mode") else None,
    )
    parsed = _extract_json(content)
    if not isinstance(parsed, dict):
        raise ValueError("模型未返回JSON对象")
    return parsed
```

在 `engineering_context.py` 实现 `detect_domain(samples, llm, cfg)` 和 `plan_terms(unique_texts, profile, locked_terms, memory_terms, llm, cfg)`。提示词必须要求只返回声明的字段，不携带完整文件，只传文件名、表名、标题和代表性短语。

在 `config.LLM_DEFAULTS["model_profiles"]` 增加 `engineering_context_model`。`get_profile` 在该角色未配置时回退到 `translation_model`，管理员可将专业识别/术语规划与正文翻译指向不同的院内文本模型。

- [ ] **Step 5: 测试结构化响应缺字段、额外 ID 和降级场景**

Run: `.venv/bin/pytest tests/test_engineering_context.py -q`

Expected: PASS；低置信识别降级到 `chemical_general`。

- [ ] **Step 6: 提交**

```bash
git add core/engineering_context.py core/llm_client.py core/model_profiles.py config.py tests/test_engineering_context.py
git commit -m "feat: add engineering domain planning"
```

## Task 3: 工程标识保护与确定性校验

**Files:**
- Create: `core/engineering_protection.py`
- Create: `tests/test_engineering_protection.py`

- [ ] **Step 1: 写真实工程字符串测试**

```python
def test_protects_tags_units_standards_and_numbers():
    text = "FI-120 max flow is 14 t/h at 2.5 MPaG per ASME B16.5"
    protected = protect_engineering_text(text)
    assert "FI-120" not in protected.text
    restored = restore_engineering_text(protected.text, protected.tokens)
    assert restored == text


def test_does_not_protect_all_uppercase_description():
    protected = protect_engineering_text("VORTEX FLOW METER DATA SHEET")
    assert "VORTEX FLOW METER DATA SHEET" in protected.text


def test_rejects_missing_or_reordered_placeholders():
    protected = protect_engineering_text("P-416A/B at 15 kg/h")
    assert validate_placeholders(protected, "中文 {{P0002}}") is False
```

- [ ] **Step 2: 运行失败测试**

Run: `.venv/bin/pytest tests/test_engineering_protection.py -q`

- [ ] **Step 3: 实现有序占位符**

```python
@dataclass(frozen=True)
class ProtectedText:
    original: str
    text: str
    tokens: tuple[tuple[str, str], ...]


PLACEHOLDER = re.compile(r"\{\{P\d{4}\}\}")
```

匹配器按标准号、设备位号、复合单位、数字/日期、URL 的优先级从长到短执行，跳过重叠区间。恢复时要求占位符集合和顺序完全一致；失败必须返回可重试错误，不能静默丢失。

- [ ] **Step 4: 运行测试并提交**

Run: `.venv/bin/pytest tests/test_engineering_protection.py -q`

```bash
git add core/engineering_protection.py tests/test_engineering_protection.py
git commit -m "feat: protect engineering identifiers"
```

## Task 4: 自动术语记忆与数据库迁移

**Files:**
- Modify: `models.py`
- Create: `core/term_memory.py`
- Create: `migrations/versions/20260714_0002_engineering_translation.py`
- Create: `tests/test_term_memory.py`

- [ ] **Step 1: 写记忆排序、冲突和锁定规则测试**

```python
def test_locked_term_wins_over_frequent_memory(db_session):
    add_memory(db_session, "Fail Closed", "故障关闭", "instrumentation", uses=20)
    add_memory(db_session, "Fail Closed", "故障关", "instrumentation", uses=2, locked=True)
    assert lookup_terms(db_session, ["Fail Closed"], "instrumentation")[0].target == "故障关"


def test_conflicting_observation_increments_conflict_without_auto_lock(db_session):
    observe_terms(db_session, "instrumentation", {"Service": "用途"})
    observe_terms(db_session, "instrumentation", {"Service": "介质"})
    rows = list_memories(db_session, "Service")
    assert sum(row.conflict_count for row in rows) >= 1
    assert not any(row.locked for row in rows)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_term_memory.py -q`

- [ ] **Step 3: 添加模型和迁移**

```python
class TermMemory(Base):
    __tablename__ = "term_memories"
    __table_args__ = (UniqueConstraint("source", "target", "discipline", name="uq_term_memory"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    source: Mapped[str] = mapped_column(String(500), index=True)
    target: Mapped[str] = mapped_column(String(500))
    discipline: Mapped[str] = mapped_column(String(100), index=True)
    category: Mapped[str] = mapped_column(String(80), default="other")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    conflict_count: Mapped[int] = mapped_column(Integer, default=0)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
```

同一迁移为 `translation_versions` 增加非空默认空字符串的 `output_path`。升级和降级均需实现。

- [ ] **Step 4: 实现仅保存术语、不保存完整业务句子的 repository**

`observe_terms` 只接受 `{source: target}`、专业、类别、置信度和模型指纹。不得把上下文句子写入数据库。查询排序为 `locked DESC, confidence DESC, usage_count DESC, conflict_count ASC`。

- [ ] **Step 5: 运行迁移和测试**

Run: `.venv/bin/alembic upgrade head && .venv/bin/alembic check && .venv/bin/pytest tests/test_term_memory.py -q`

Expected: `No new upgrade operations detected`，测试 PASS。

- [ ] **Step 6: 提交**

```bash
git add models.py core/term_memory.py migrations/versions/20260714_0002_engineering_translation.py tests/test_term_memory.py
git commit -m "feat: add automatic terminology memory"
```

## Task 5: XLSX OOXML 扫描与精确回填

**Files:**
- Create: `core/ooxml_excel.py`
- Create: `tests/test_ooxml_excel.py`

- [ ] **Step 1: 生成最小但结构完整的测试工作簿**

测试夹具应使用 `openpyxl` 仅创建输入：两个工作表、共享字符串、公式、合并单元格、隐藏表、图片占位和打印区域。测试对象必须使用 OOXML 处理器读取与回填，不能用 `openpyxl` 保存输出。

```python
def test_scan_finds_only_text_constants(engineering_book):
    scan = scan_workbook(engineering_book)
    assert {item.cell_ref for item in scan.items} >= {"A1", "B2"}
    assert all(not item.is_formula for item in scan.items)


def test_patch_preserves_non_text_parts_byte_for_byte(engineering_book, tmp_path):
    before = workbook_snapshot(engineering_book)
    out = tmp_path / "translated.xlsx"
    patch_workbook(engineering_book, out, {"Sheet1!A1": "涡街流量计数据表"})
    after = workbook_snapshot(out)
    assert before.formulas == after.formulas
    assert before.numeric_values == after.numeric_values
    assert before.merges == after.merges
    assert before.relationships == after.relationships
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_ooxml_excel.py -q`

- [ ] **Step 3: 实现扫描数据结构**

```python
@dataclass(frozen=True)
class ExcelTextItem:
    id: str
    sheet_name: str
    cell_ref: str
    text: str
    shared_string_id: int | None
    row_context: tuple[str, ...]
    column_context: tuple[str, ...]


@dataclass(frozen=True)
class WorkbookSnapshot:
    sheets: tuple[str, ...]
    formulas: dict[str, str]
    numeric_values: dict[str, str]
    merges: dict[str, tuple[str, ...]]
    relationships: dict[str, bytes]
```

使用 `zipfile` 和 `xml.etree.ElementTree` 读取 workbook relationships、shared strings、worksheet cells 和 merge ranges。共享字符串的每个引用位置都建立 item，以便收集上下文。

- [ ] **Step 4: 实现安全回填**

复制 ZIP 中所有部件，只改 `xl/sharedStrings.xml` 和含 `inlineStr` 的工作表 XML。一个 shared string 在不同上下文需要不同译法时，将对应 cell 改为独立 `inlineStr`；否则只修改一次 shared string。保留 `xml:space="preserve"` 和 rich text 的首个运行格式。

- [ ] **Step 5: 添加拒绝 `.xlsm`、加密文件和损坏 OOXML 测试**

Run: `.venv/bin/pytest tests/test_ooxml_excel.py -q`

Expected: PASS；损坏输入返回面向用户的中文错误。

- [ ] **Step 6: 提交**

```bash
git add core/ooxml_excel.py tests/test_ooxml_excel.py
git commit -m "feat: add lossless XLSX text patching"
```

## Task 6: 工程 Excel 翻译编排与质量报告

**Files:**
- Create: `core/engineering_excel_translator.py`
- Create: `tests/test_engineering_excel.py`

- [ ] **Step 1: 写端到端假模型测试**

```python
@pytest.mark.asyncio
async def test_translation_pipeline_reports_domain_terms_and_preserves_structure(engineering_book, tmp_path):
    result = await translate_engineering_excel(
        engineering_book, tmp_path / "中文.xlsx",
        services=FakeEngineeringServices(), progress=lambda *_: None, cancelled=lambda: False,
    )
    assert result.report["domain"]["document_type"] == "仪表数据表"
    assert result.report["translated_cells"] > 0
    assert result.report["formula_changes"] == 0
    assert result.output_path.is_file()
```

假服务固定返回专业标签、术语和 ID 对应译文；测试不得连接网络。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_engineering_excel.py -q`

- [ ] **Step 3: 实现七阶段编排**

```python
STAGES = (
    "解析工作簿", "识别专业场景", "规划术语", "翻译",
    "一致性复核", "生成文件", "版式检查",
)


@dataclass(frozen=True)
class EngineeringExcelResult:
    output_path: Path
    report_path: Path
    report: dict
```

编排顺序必须与规格一致。文本按语义单元而非字符长度随机切批；请求键使用 `sheet!cell` 稳定 ID。每批校验输入输出 ID 集合相同，失败单元最多重试配置次数，仍失败保留英文并报告。

任务成功后调用 `observe_terms` 写入本次高置信、无冲突的 source/target 术语对；只写词组及专业标签，不写单元格全文或邻接上下文。

- [ ] **Step 4: 实现一致性与结构校验**

比较前后 `WorkbookSnapshot`，公式、数字、错误值、关系、合并区、工作表和打印设置有任何变化即拒绝输出。检查保护占位符、任务术语命中和非代码英文残留。报告写入 UTF-8 JSON，不写模型 API key 或完整原始响应。

- [ ] **Step 5: 实现 LibreOffice 冒烟接口的可测试降级**

```python
def render_smoke_check(path: Path, soffice: str = "soffice") -> dict:
    binary = shutil.which(soffice)
    if binary is None:
        return {"status": "warning", "reason": "服务器未安装LibreOffice"}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        profile = root / "profile"
        output = root / "output"
        profile.mkdir()
        output.mkdir()
        command = [
            binary, "--headless", f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to", "pdf", "--outdir", str(output), str(path),
        ]
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return {"status": "warning", "reason": "LibreOffice渲染超时"}
        pdf = output / f"{path.stem}.pdf"
        if completed.returncode != 0 or not pdf.is_file() or pdf.stat().st_size == 0:
            return {"status": "warning", "reason": "LibreOffice无法导出文件"}
        with fitz.open(pdf) as rendered:
            pages = rendered.page_count
        return {"status": "ok" if pages else "warning", "pages": pages}
```

测试用 monkeypatch 模拟成功、超时和缺失。缺失只产生 warning；结构校验失败必须阻止交付。

- [ ] **Step 6: 运行测试并提交**

Run: `.venv/bin/pytest tests/test_engineering_excel.py tests/test_ooxml_excel.py -q`

```bash
git add core/engineering_excel_translator.py tests/test_engineering_excel.py
git commit -m "feat: orchestrate engineering Excel translation"
```

## Task 7: 持久工程 Excel 任务、权限、审计与清理

**Files:**
- Create: `engineering_excel_api.py`
- Modify: `worker.py`
- Modify: `app.py`
- Modify: `task_queue.py`
- Create: `tests/test_engineering_excel_api.py`

- [ ] **Step 1: 写所有者隔离和生命周期测试**

```python
def test_other_user_cannot_read_or_download_task(alice_client, bob_client, uploaded_task):
    assert bob_client.get(f"/api/engineering-excel/tasks/{uploaded_task.id}").status_code == 404
    assert bob_client.get(f"/api/engineering-excel/tasks/{uploaded_task.id}/download").status_code == 404


def test_delete_removes_only_task_files(owner_client, uploaded_task):
    response = owner_client.delete(f"/api/engineering-excel/tasks/{uploaded_task.id}")
    assert response.status_code == 200
    assert not Path(uploaded_task.result["output_path"]).exists()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_engineering_excel_api.py -q`

- [ ] **Step 3: 实现上传与持久任务**

`POST /api/engineering-excel` 只接收 `.xlsx`，按上传上限流式保存到 `data/uploads/{task_id}.xlsx`，创建 `TaskRecord(kind="engineering_excel")` 和 `AuditEvent(action="engineering_excel_upload")`，提交 `worker.run_engineering_excel_task`。

worker 输出到：

```text
data/outputs/{task_id}/translated.xlsx
data/outputs/{task_id}/quality-report.json
data/outputs/{task_id}/render-check/
```

`TaskRecord.result` 保存文件路径、原文件名、到期时间、场景和报告摘要。

上传接口接受可选 `domain_override`，只允许预定义专业枚举。非空覆盖值写入 `AuditEvent(action="engineering_domain_override")`；默认空值始终走自动识别。

- [ ] **Step 4: 实现状态、下载、取消和删除**

所有查询使用：

```python
def require_owned_task(db, user, task_id):
    task = db.get(TaskRecord, task_id)
    if not task or (task.user_id != user.id and not user.is_admin):
        raise HTTPException(404, "任务不存在")
    return task
```

下载前对保存路径 `resolve()` 并确认位于任务输出目录。下载和删除写审计。删除只清理该任务上传与输出，不触碰长期文档库资产。

- [ ] **Step 5: 实现到期清理**

启动清理和管理员清理只选择 `kind="engineering_excel"` 且 `created_at < now - CLEAN_RETENTION_HOURS` 的终态任务；运行中任务不删除。清理成功后把 result 中路径清空并记录 `engineering_excel_expire`。

- [ ] **Step 6: 运行 API 测试并提交**

Run: `.venv/bin/pytest tests/test_engineering_excel_api.py tests/test_permissions.py -q`

```bash
git add engineering_excel_api.py worker.py app.py task_queue.py tests/test_engineering_excel_api.py
git commit -m "feat: add persistent engineering Excel jobs"
```

## Task 8: 工程 Excel 页面与产品导航

**Files:**
- Create: `web/templates/engineering_excel.html`
- Create: `web/static/engineering_excel.js`
- Modify: `web/templates/base.html`
- Modify: `web/static/app.css`
- Test: `tests/test_engineering_excel_api.py`

- [ ] **Step 1: 写页面文案和认证测试**

```python
def test_engineering_excel_page_requires_login(client):
    assert client.get("/engineering-excel", follow_redirects=False).status_code in {401, 307}


def test_page_contains_retention_notice(authenticated_client):
    html = authenticated_client.get("/engineering-excel").text
    assert "仅阶段性保存" in html
    assert "自动识别专业场景" in html
```

- [ ] **Step 2: 实现模板**

模板包含 `.xlsx` 拖放区、固定保存提示、专业识别标签、七阶段进度、质量摘要、低置信提示、下载和主动删除。不得出现术语表必填框或专业必选框；“识别有误”放入折叠高级项。

- [ ] **Step 3: 实现独立前端状态机**

`engineering_excel.js` 只访问新接口，不复用旧 `/api/excel`。使用 `localStorage` 保存当前用户的进行中 task ID；服务返回 404 时清除。完成后显示：场景、已翻译数、公式跳过数、保护项数、低置信数和过期时间。

- [ ] **Step 4: 调整导航和响应式样式**

顺序固定为“文档库与翻译 → 工程 Excel 翻译 → 图纸表格翻译 → 管理后台”。800px 以下报告卡改为单列，长文件名必须换行。

- [ ] **Step 5: 运行测试并提交**

Run: `.venv/bin/pytest tests/test_engineering_excel_api.py -q`

```bash
git add web/templates/engineering_excel.html web/static/engineering_excel.js web/templates/base.html web/static/app.css tests/test_engineering_excel_api.py
git commit -m "feat: add engineering Excel workspace"
```

## Task 9: DOCX 全可见文本 OOXML 处理器

**Files:**
- Create: `core/ooxml_docx.py`
- Create: `core/layout_docx_translator.py`
- Create: `tests/test_ooxml_docx.py`

- [ ] **Step 1: 创建含文本框、页眉、页脚、表格和混合运行的 DOCX 夹具**

夹具用最小 OOXML 补丁加入 `w:txbxContent`，并断言扫描范围：

```python
def test_scan_includes_textboxes_headers_footers_and_tables(layout_docx):
    scan = scan_docx(layout_docx)
    assert {item.part for item in scan.items} >= {
        "word/document.xml", "word/header1.xml", "word/footer1.xml"
    }
    assert any(item.in_textbox for item in scan.items)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_ooxml_docx.py -q`

- [ ] **Step 3: 实现段落级扫描和回填**

```python
@dataclass(frozen=True)
class DocxTextItem:
    id: str
    part: str
    paragraph_index: int
    text: str
    in_textbox: bool
    run_count: int
```

只扫描 `word/document.xml`、`header*.xml`、`footer*.xml`、`footnotes.xml` 和 `endnotes.xml`。按 `w:p` 聚合 `w:t`；跳过空段落、域代码和纯工程代码。回填时保留段落、运行属性、文本框锚点和关系，译文写入首个有效 `w:t`，其余文本运行清空；受保护代码通过占位符恢复。

- [ ] **Step 4: 实现版式 DOCX 编排和结构快照**

翻译前后比较部件列表、文本框数量、图片关系、section/page break 数和非文本 XML 节点数量。结构变化时拒绝输出。调用 LibreOffice Writer 渲染，记录页数和警告。

- [ ] **Step 5: 验证缩写保留和文本框完整**

```python
@pytest.mark.asyncio
async def test_abbreviation_codes_survive_translation(layout_docx, tmp_path):
    result = await translate_layout_docx(layout_docx, tmp_path / "中文.docx", services=FakeServices())
    text = extract_visible_text(result.output_path)
    assert "D/P" in text and "DCS" in text
    assert "差压" in text
    assert result.report["textboxes_before"] == result.report["textboxes_after"]
```

- [ ] **Step 6: 运行测试并提交**

Run: `.venv/bin/pytest tests/test_ooxml_docx.py -q`

```bash
git add core/ooxml_docx.py core/layout_docx_translator.py tests/test_ooxml_docx.py
git commit -m "feat: translate DOCX textboxes losslessly"
```

## Task 10: DOCX 接入长期文档库和版本下载

**Files:**
- Modify: `document_api.py`
- Modify: `worker.py`
- Modify: `core/doc_translator.py`
- Modify: `models.py`
- Test: `tests/test_enterprise_pipeline.py`
- Test: `tests/test_ooxml_docx.py`

- [ ] **Step 1: 写 DOCX 上传、翻译和下载权限测试**

```python
def test_docx_can_enter_library_and_download_translation(owner_client, docx_file):
    document_id = owner_client.post("/api/documents", files={"file": docx_file}).json()["document_id"]
    response = owner_client.post(f"/api/documents/{document_id}/translations")
    assert response.status_code == 200


def test_non_reader_cannot_download_docx_version(bob_client, private_docx_version):
    response = bob_client.get(
        f"/api/documents/{private_docx_version.document_id}/translations/{private_docx_version.id}/download"
    )
    assert response.status_code == 404
```

- [ ] **Step 2: 允许 PDF 和 DOCX 进入文档库**

上传白名单改为 `{'.pdf', '.docx'}`。资产 suffix 决定 worker 分支：PDF 使用现有 MinerU/DocumentIR；DOCX 使用 `translate_layout_docx`，保存 `TranslationVersion.output_path` 和统计，不创建伪 DocumentIR。

- [ ] **Step 3: 添加统一版本下载接口**

`GET /api/documents/{document_id}/translations/{version_id}/download` 先执行 `require_document`，再验证 version 属于 asset、状态 done、路径在版本目录内。DOCX 返回原文件名加 `_中文.docx`；PDF 继续使用现有 PDF 下载接口。

- [ ] **Step 4: 旧 `/api/document` 的 DOCX 路径复用新版处理器**

`core/doc_translator._do_docx` 改为适配 `translate_layout_docx`，删除仅遍历 `python-docx` 普通段落的实现，避免两个 DOCX 结果不一致。

- [ ] **Step 5: 运行文档库回归并提交**

Run: `.venv/bin/pytest tests/test_enterprise_pipeline.py tests/test_ooxml_docx.py tests/test_permissions.py -q`

```bash
git add document_api.py worker.py core/doc_translator.py models.py tests/test_enterprise_pipeline.py tests/test_ooxml_docx.py
git commit -m "feat: add layout DOCX library translations"
```

## Task 11: 管理后台术语记忆与真实能力测试

**Files:**
- Modify: `document_api.py`
- Modify: `app.py`
- Modify: `web/templates/admin.html`
- Modify: `web/static/app.css`
- Test: `tests/test_term_memory.py`
- Test: `tests/test_model_profiles.py`

- [ ] **Step 1: 写锁定、删除、搜索和管理员权限测试**

```python
def test_only_admin_can_lock_term(employee_client, admin_client, memory_row):
    assert employee_client.post(f"/api/admin/terms/{memory_row.id}/lock").status_code == 403
    assert admin_client.post(f"/api/admin/terms/{memory_row.id}/lock").status_code == 200
```

- [ ] **Step 2: 实现后台接口**

提供分页搜索、创建锁定术语、更新、锁定/解锁、删除和两列 XLSX 导入/导出。所有修改写 `term_create`、`term_update`、`term_lock`、`term_delete` 审计。API 返回计数和冲突状态，不返回业务上下文句子。

- [ ] **Step 3: 添加“自动术语记忆”管理卡片**

默认显示高冲突和锁定项；管理员可搜索但不要求逐条确认。页面文案明确：“自动记忆是模型一致性参考，不代表专家审核。”

模型角色卡片同时增加：

```javascript
engineering_context_model: "专业识别与术语规划模型（空则复用翻译模型）"
```

同一后台页面增加“LDAP 管理员”卡片：搜索 LDAP 用户、授予管理员、撤销非初始管理员，并显示最近授权审计。`wangheyao` 标记为“启动配置管理员”，撤销按钮禁用。

- [ ] **Step 4: 扩展模型角色真实测试**

翻译模型能力测试增加专业识别 JSON、术语计划 JSON 和两个稳定 ID 的翻译。缺字段、ID 改写或返回非 JSON 时测试失败。

- [ ] **Step 5: 运行测试并提交**

Run: `.venv/bin/pytest tests/test_term_memory.py tests/test_model_profiles.py -q`

```bash
git add document_api.py app.py web/templates/admin.html web/static/app.css tests/test_term_memory.py tests/test_model_profiles.py
git commit -m "feat: manage automatic terminology memory"
```

## Task 12: 全站更名和生产运行依赖

**Files:**
- Modify: `web/templates/admin.html`
- Modify: `web/templates/base.html`
- Modify: `web/templates/document.html`
- Modify: `web/templates/excel.html`
- Modify: `web/templates/library.html`
- Modify: `web/templates/login.html`
- Modify: `web/templates/reader.html`
- Modify: `web/templates/viewer.html`
- Modify: `Dockerfile`
- Modify: `dockpilot.yml`
- Modify: `README.md`
- Modify: `docs/DOCKPILOT_DEPLOYMENT.md`
- Modify: `tests/test_dockpilot_packaging.py`

- [ ] **Step 1: 写旧名称残留和 Docker 依赖测试**

```python
def test_user_facing_templates_use_translation_center():
    for path in Path("web/templates").glob("*.html"):
        assert "JCEC 工译" not in path.read_text()


def test_dockerfile_installs_office_renderers():
    text = Path("Dockerfile").read_text()
    assert "libreoffice-calc" in text
    assert "libreoffice-writer" in text
```

- [ ] **Step 2: 替换用户可见名称**

浏览器标题、侧边栏、登录页、README 和 DockPilot 展示名统一为“JCEC 翻译中心”。保留镜像名、数据库名和 URL，避免无意义迁移。

- [ ] **Step 3: 添加 LibreOffice Headless**

Docker apt 包加入：

```dockerfile
libreoffice-calc libreoffice-writer libreoffice-core fonts-noto-cjk
```

继续使用 HTTPS Debian 源、重试和清理 apt cache。容器用户必须能创建临时 LibreOffice profile。

- [ ] **Step 4: 运行名称与打包测试并提交**

Run: `.venv/bin/pytest tests/test_dockpilot_packaging.py -q && rg "JCEC 工译" web/templates README.md dockpilot.yml`

Expected: pytest PASS；`rg` 无输出。

```bash
git add web/templates Dockerfile dockpilot.yml README.md docs/DOCKPILOT_DEPLOYMENT.md tests/test_dockpilot_packaging.py
git commit -m "feat: rename app to JCEC Translation Center"
```

## Task 13: 翻译三个样例并执行黄金样本 QA

**Files:**
- Create: `scripts/translate_engineering_samples.py`
- Create: `scripts/qa_engineering_outputs.py`
- Modify: `.gitignore`

- [ ] **Step 1: 实现只连接当前内网配置的样例脚本**

```python
SAMPLES = {
    "vortex": Path("/Users/whycrane/Library/Containers/com.tencent.WxWorkMacEntCustomized/Data/Library/Application Support/com.tencent.wecom/Profiles/CFF54AF918145202589595D18A10C488/Cache/chat/file/202607/ETIC-B-1400-10 FT (Vortex)_clean.xlsx"),
    "instrument": Path("/Users/whycrane/Library/Containers/com.tencent.WxWorkMacEntCustomized/Data/Library/Application Support/com.tencent.wecom/Profiles/CFF54AF918145202589595D18A10C488/Cache/chat/file/202607/ETIC-B-1400-3  Instrument Data Sheet_clean_r4_20260607_L(2).xlsx"),
    "abbreviations": Path("/Users/whycrane/Library/Containers/com.tencent.WxWorkMacEntCustomized/Data/Library/Application Support/com.tencent.wecom/Profiles/CFF54AF918145202589595D18A10C488/Cache/chat/file/202607/ETIC-B-1400-1  Inst Data Sheet_Gene explanation and abbreviations_clean_L.docx"),
}
```

脚本拒绝 `use_mock=true`，拒绝 base URL 指向非内网/回环地址，输出到 `outputs/engineering-office-translation-20260714/`。不复制或提交源文件、API key、原始模型响应。

- [ ] **Step 2: 实现黄金 QA 脚本**

对两份 XLSX 比较公式、数字、错误值、关系、合并区、工作表、图片和打印设置；扫描位号/单位保持；使用 LibreOffice 渲染每张表。对 DOCX 比较部件、42 个文本框、图片关系和页数，并渲染全部页面。

- [ ] **Step 3: 运行真实翻译**

Run: `.venv/bin/python scripts/translate_engineering_samples.py`

Expected: 生成两份 `_中文.xlsx`、一份 `_中文.docx` 和三份质量报告；若模型配置不可用，明确停止并要求管理员修正内网模型配置，不得交付 mock 译文。

- [ ] **Step 4: 运行自动和视觉 QA**

Run: `.venv/bin/python scripts/qa_engineering_outputs.py outputs/engineering-office-translation-20260714`

Expected: 结构与保护项 PASS；生成 QA PNG。逐页打开所有 PNG，确认无明显截断、错位、空白页或图片丢失。修复后必须重新翻译受影响文件并重跑 QA。

- [ ] **Step 5: 提交脚本，不提交业务文件和翻译产物**

```bash
git add scripts/translate_engineering_samples.py scripts/qa_engineering_outputs.py .gitignore
git commit -m "test: add engineering translation golden QA"
```

## Task 14: 全量回归、迁移和 amd64 容器验收

**Files:**
- Modify only files required by failures found in this task

- [ ] **Step 1: 运行全量测试和静态检查**

Run:

```bash
.venv/bin/pytest -q
.venv/bin/python -m compileall -q app.py auth.py core engineering_excel_api.py worker.py scripts
git diff --check
sh -n docker-entrypoint.sh scripts/*.sh
```

Expected: 全部 PASS；只允许已有第三方弃用 warning。

- [ ] **Step 2: 验证空数据库和迁移漂移**

Run:

```bash
DATABASE_URL=sqlite:////tmp/protrans-engineering-migration.db .venv/bin/alembic upgrade head
.venv/bin/alembic check
```

Expected: upgrade 成功；`No new upgrade operations detected`。

- [ ] **Step 3: 构建并验证 amd64 应用镜像**

Run:

```bash
docker buildx build --provenance=false --platform linux/amd64 -t local/jcec-protrans:1.1.0-amd64 --load .
docker run --rm --platform linux/amd64 --entrypoint sh local/jcec-protrans:1.1.0-amd64 -c 'uname -m && soffice --version'
```

Expected: `x86_64`，并输出 LibreOffice 版本。

- [ ] **Step 4: 启动四服务 Compose 冒烟**

使用临时、未暴露的测试 LDAP 值启动 PostgreSQL、Redis、Web 和 worker。验证 `/ready`、Alembic current、Redis PING、worker 日志、工程 Excel 页面登录保护和 LibreOffice 渲染。测试后删除临时容器、卷和凭据文件。

- [ ] **Step 5: 最终核对**

Run: `git status --short && git diff --check`

Expected: 没有未提交的本功能修改；如回归阶段发现问题，返回对应 Task 的精确文件列表修复、重跑该 Task 测试并使用该 Task 的提交命令提交，不使用 `git add -A`。

不要在本任务恢复 DockPilot 最终打包；用户已明确要求先完成新增功能。最终包仍等待 LDAP TLS 服务可用及轮换后的服务账号密码。
