# pdf_trans Phase 1: PDF Cutover and Comparison Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace every new PDF translation task with the pinned `pdf_trans` `/tasks` workflow, then derive the existing exports and a source-PDF/translated-content comparison reader without using the legacy PDF translation pipeline.

**Architecture:** Vendor the upstream core package at commit `0257013`, keep JCEC integration in narrow `core/` adapters, and treat `translated_content_list.json` as authoritative. The worker runs the upstream workflow in a private version build directory, projects the completed content list into compatibility `DocumentIR` only for existing exporters, and generates a sanitized `comparison_manifest.json` for the reader.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy, RQ, httpx, PyMuPDF, WeasyPrint, Node.js/KaTeX, vanilla JavaScript, pytest.

---

## Scope and dirty-worktree rules

This plan implements specification phases 1 and 2 only: upstream core import, PDF cutover, PDF delivery projection, and PDF comparison. DOCX, DOC, Markdown, and TXT remain on their existing paths until their own implementation plans.

The repository already contains unrelated unstaged edits. Every task must:

1. inspect `git diff -- <target>` before editing;
2. preserve pre-existing hunks unless this plan explicitly supersedes their runtime call site;
3. stage only files or hunks created by the task;
4. never use reset, checkout, clean, or broad deletion commands.

## File map

- `pdf_trans/`: pinned upstream core package; no JCEC database, auth, or paths.
- `pdf_trans/UPSTREAM.md`: provenance, imported commit, and local security deltas.
- `core/pdf_trans_runtime.py`: frozen runtime configuration, progress/cancel adapters, and invocation of the upstream workflow.
- `core/delivery_projection.py`: translated content list to derived `DocumentIR`.
- `core/comparison_manifest.py`: sanitized PDF comparison contract.
- `worker.py`: task orchestration and atomic publication only.
- `document_api.py`: manifest-backed reader payload with legacy fallback.
- `web/static/library_reader.js`: render new manifest and retain right-to-left page synchronization.
- `config.py`, `config_store.py`, `core/model_profiles.py`, `app.py`, `web/templates/admin.html`, `web/static/admin_models.js`: `/tasks` MinerU runtime configuration.
- `Dockerfile`: Node.js/KaTeX runtime support.
- `tests/pdf_trans_upstream/`: selected upstream behavior tests.
- `tests/test_pdf_trans_runtime.py`, `tests/test_delivery_projection.py`, `tests/test_comparison_manifest.py`: JCEC integration contracts.

### Task 1: Vendor the pinned upstream core and provenance

**Files:**
- Create: `pdf_trans/*.py`
- Create: `pdf_trans/katex_validator.js`
- Create: `pdf_trans/web/static/reader.js`
- Create: `pdf_trans/web/static/vendor/katex/*`
- Create: `pdf_trans/UPSTREAM.md`
- Create: `tests/pdf_trans_upstream/test_vendor_snapshot.py`
- Create: selected `tests/pdf_trans_upstream/test_*.py`

- [x] **Step 1: Write the failing snapshot test**

Create `tests/pdf_trans_upstream/test_vendor_snapshot.py`:

```python
from pathlib import Path

import pdf_trans


EXPECTED_COMMIT = "0257013a096d2a1157160f6bb038d9207784a874"


def test_vendored_pdf_trans_snapshot_has_provenance_and_validator():
    package = Path(pdf_trans.__file__).resolve().parent
    provenance = (package / "UPSTREAM.md").read_text(encoding="utf-8")
    assert pdf_trans.__version__ == "0.1.0"
    assert EXPECTED_COMMIT in provenance
    assert "https://gitee.com/wenju288/pdf_trans" in provenance
    assert (package / "katex_validator.js").is_file()
    assert (package / "web/static/vendor/katex/katex.min.js").is_file()
```

- [x] **Step 2: Run the snapshot test and verify the package is absent**

Run:

```bash
.venv/bin/python -m pytest -q tests/pdf_trans_upstream/test_vendor_snapshot.py
```

Expected: collection fails with `ModuleNotFoundError: No module named 'pdf_trans'`.

- [x] **Step 3: Import the upstream package mechanically**

From the inspected upstream clone, copy only root package files, not `pdf_trans.web`:

```bash
mkdir -p pdf_trans
rsync -a --exclude web/ /tmp/pdf-trans-audit.LI2qwp/repo/src/pdf_trans/ pdf_trans/
mkdir -p pdf_trans/web/static/vendor
cp /tmp/pdf-trans-audit.LI2qwp/repo/src/pdf_trans/web/static/reader.js pdf_trans/web/static/reader.js
rsync -a /tmp/pdf-trans-audit.LI2qwp/repo/src/pdf_trans/web/static/vendor/katex/ pdf_trans/web/static/vendor/katex/
```

Create `pdf_trans/UPSTREAM.md` with this exact contract:

```markdown
# Upstream provenance

- Source: https://gitee.com/wenju288/pdf_trans
- Commit: `0257013a096d2a1157160f6bb038d9207784a874`
- Imported: 2026-08-08
- Scope: root `src/pdf_trans` core modules, `katex_validator.js`, the formula-reader configuration source, and local KaTeX assets; the upstream Web application, database, routes, templates, and task queue are intentionally excluded.

JCEC integration lives outside this package. Local changes inside this package are limited to cancellation/progress hooks, runtime configuration injection, same-origin URL validation, secret-safe errors, HTTP proxy isolation, and bounded ZIP extraction. KaTeX assets retain their upstream MIT license. The source repository does not expose a project-level license in the inspected snapshot; do not add an invented license claim.
```

- [x] **Step 4: Copy selected upstream tests without rewriting their assertions**

Copy these files into `tests/pdf_trans_upstream/`:

```bash
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_archive.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_cleaner.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_client.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_cross_page.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_formula_audit.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_formula_protection.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_formula_rules.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_formula_scanner.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_formula_validation.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_normalizer.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_renderer.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_table_cell_protection.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_table_translation.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_translation.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_translation_client.py tests/pdf_trans_upstream/
cp /tmp/pdf-trans-audit.LI2qwp/repo/tests/test_workflow.py tests/pdf_trans_upstream/
```

Adapt only the two path expressions in the copied `test_formula_validation.py` so they resolve the vendored package instead of the upstream checkout:

```python
import pdf_trans

package = Path(pdf_trans.__file__).resolve().parent
reader = (package / "web/static/reader.js").read_text(encoding="utf-8")
source = (
    package / "web/static/vendor/katex/SOURCE.txt"
).read_text(encoding="utf-8")
```

- [x] **Step 5: Run the imported core suite**

Run:

```bash
.venv/bin/python -m pytest -q tests/pdf_trans_upstream
```

Expected: all imported upstream tests pass before JCEC-specific changes.

- [x] **Step 6: Commit only the new upstream snapshot**

```bash
git add pdf_trans tests/pdf_trans_upstream
git commit -m "feat: vendor pdf-trans core snapshot"
```

### Task 2: Harden the upstream transport and add cooperative hooks

**Files:**
- Modify: `pdf_trans/archive.py`
- Modify: `pdf_trans/client.py`
- Modify: `pdf_trans/translation_client.py`
- Modify: `pdf_trans/workflow.py`
- Modify: `pdf_trans/translation.py`
- Create: `tests/test_pdf_trans_transport.py`

- [x] **Step 1: Write failing bounded-archive and URL tests**

Create `tests/test_pdf_trans_transport.py`:

```python
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import httpx
import pytest

from pdf_trans.archive import ArchiveLimits, extract_zip
from pdf_trans.client import MinerUClient, MinerUClientError


def _zip(name: str, payload: bytes, *, external_attr: int = 0) -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        info = ZipInfo(name)
        info.create_system = 3
        info.external_attr = external_attr
        archive.writestr(info, payload)
    return stream.getvalue()


def test_extract_zip_rejects_member_over_limit(tmp_path: Path):
    limits = ArchiveLimits(max_members=5, max_member_bytes=3, max_total_bytes=10, max_ratio=10)
    with pytest.raises(Exception, match="单文件|大小"):
        extract_zip(_zip("result_content_list.json", b"1234"), tmp_path, limits=limits)


def test_extract_zip_rejects_unix_symlink(tmp_path: Path):
    symlink_mode = (0o120777 << 16)
    with pytest.raises(Exception, match="符号链接"):
        extract_zip(_zip("link", b"target", external_attr=symlink_mode), tmp_path)


def test_mineru_rejects_cross_origin_status_url(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, json={
            "task_id": "task-1",
            "status_url": "http://attacker.invalid/status",
            "result_url": "http://mineru.internal/results/task-1",
        })

    client = MinerUClient(
        svr_url="http://mineru.internal",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF")
    with pytest.raises(MinerUClientError, match="同源"):
        client.submit(source)
```

- [x] **Step 2: Run the transport tests and verify missing contracts**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_trans_transport.py
```

Expected: collection fails because `ArchiveLimits` and the new `limits` parameter do not exist.

- [x] **Step 3: Add bounded extraction**

Add this public contract to `pdf_trans/archive.py` and enforce it before writing any member:

```python
@dataclass(frozen=True)
class ArchiveLimits:
    max_members: int = 20_000
    max_member_bytes: int = 100 * 1024 * 1024
    max_total_bytes: int = 512 * 1024 * 1024
    max_ratio: float = 1_000.0


def _is_symlink(info: ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000
```

Change `extract_zip` to accept `limits: ArchiveLimits = ArchiveLimits()`, reject member count, symlinks, oversized members, oversized totals, and abnormal compression ratios before creating output files. Keep all original path and reserved-name checks.

- [x] **Step 4: Restrict MinerU result URLs and transport behavior**

Add to `pdf_trans/client.py`:

```python
def _same_origin(base_url: str, candidate: str) -> bool:
    base = httpx.URL(base_url)
    value = httpx.URL(candidate)
    return (
        value.scheme == base.scheme
        and value.host == base.host
        and value.port == base.port
        and value.userinfo == b""
    )
```

Validate both returned URLs before creating `TaskSubmission`. Default clients must use `trust_env=False` and `follow_redirects=False`. Add optional constructor arguments `headers: dict[str, str] | None`, `task_timeout_seconds: float`, `cancelled: Callable[[], bool]`, and `status_callback: Callable[[str], None]`; send headers on every request, check cancellation before each request and sleep, and invoke the callback with every accepted status.

- [x] **Step 5: Add workflow progress and cancellation hooks without changing defaults**

Define in `pdf_trans/workflow.py`:

```python
ProgressCallback = Callable[[str, int, int], None]
CancelCallback = Callable[[], bool]


def _check_cancelled(cancelled: CancelCallback | None) -> None:
    if cancelled is not None and cancelled():
        raise asyncio.CancelledError


def _progress(callback: ProgressCallback | None, stage: str, done: int, total: int) -> None:
    if callback is not None:
        callback(stage, done, total)
```

Extend `process_pdf`, `_process_pdf_stages`, `_run_translation`, and `translate_content_list_file` with optional `progress=None` and `cancelled=None`. Check cancellation between every stage, during MinerU polling, before scheduling translation work, while collecting futures, before rendering, and before returning. Existing callers that omit hooks must retain upstream behavior.

- [x] **Step 6: Disable environment proxy inheritance in the translation client**

Construct the default `httpx.Client` in `pdf_trans/translation_client.py` with `trust_env=False` and `follow_redirects=False`. Preserve explicit injected clients in tests.

- [x] **Step 7: Run upstream and security tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/pdf_trans_upstream tests/test_pdf_trans_transport.py
```

Expected: all tests pass; old upstream tests demonstrate backward-compatible default signatures.

- [x] **Step 8: Commit the bounded transport changes**

```bash
git add pdf_trans/archive.py pdf_trans/client.py pdf_trans/translation_client.py pdf_trans/workflow.py pdf_trans/translation.py tests/test_pdf_trans_transport.py
git commit -m "fix: harden pdf-trans runtime transport"
```

### Task 3: Build the JCEC runtime adapter and configuration contract

**Files:**
- Create: `core/pdf_trans_runtime.py`
- Create: `tests/test_pdf_trans_runtime.py`
- Modify: `config.py`
- Modify: `config_store.py`
- Modify: `core/model_profiles.py`
- Modify: `app.py`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Modify: `core/service_capability_tests.py`
- Modify: `tests/test_admin_model_config.py`
- Modify: `tests/test_model_profiles.py`

- [x] **Step 1: Write failing runtime-construction tests**

Create `tests/test_pdf_trans_runtime.py`:

```python
from core.pdf_trans_runtime import PdfTransRuntimeConfig, runtime_from_config


def _cfg():
    return {
        "model_profiles": {
            "mineru_api": {
                "enabled": True,
                "base_url": "http://mineru.internal:7100",
                "api_key": "mineru-secret",
                "backend": "hybrid-http-client",
                "server_url": "http://gpu.internal:8000",
                "timeout": 1800,
                "concurrency": 1,
            },
            "translation_model": {
                "enabled": True,
                "base_url": "http://llm.internal/v1",
                "api_key": "llm-secret",
                "model": "qwen",
                "timeout": 120,
                "concurrency": 4,
                "enable_thinking": False,
            },
        }
    }


def test_runtime_uses_separate_mineru_server_url_and_translation_endpoint():
    runtime = runtime_from_config(_cfg())
    assert isinstance(runtime, PdfTransRuntimeConfig)
    assert runtime.mineru_base_url == "http://mineru.internal:7100"
    assert runtime.mineru_server_url == "http://gpu.internal:8000"
    assert runtime.translation_base_url == "http://llm.internal/v1"
    assert runtime.translation_concurrency == 4


def test_runtime_requires_tasks_backend_configuration():
    cfg = _cfg()
    cfg["model_profiles"]["mineru_api"]["server_url"] = ""
    try:
        runtime_from_config(cfg)
    except ValueError as error:
        assert "server_url" in str(error)
    else:
        raise AssertionError("hybrid-http-client 必须要求独立 server_url")
```

- [x] **Step 2: Run tests and verify the adapter is absent**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_trans_runtime.py
```

Expected: import fails for `core.pdf_trans_runtime`.

- [x] **Step 3: Implement immutable runtime mapping**

Create `core/pdf_trans_runtime.py` with this public interface:

```python
PDF_TRANS_UPSTREAM_COMMIT = "0257013a096d2a1157160f6bb038d9207784a874"
PDF_TRANS_PIPELINE_VERSION = f"pdf-trans:{PDF_TRANS_UPSTREAM_COMMIT[:12]}:pdf-adapter-v1"


@dataclass(frozen=True)
class PdfTransRuntimeConfig:
    mineru_base_url: str
    mineru_api_key: str
    mineru_backend: str
    mineru_server_url: str | None
    mineru_timeout: float
    mineru_concurrency: int
    translation_base_url: str
    translation_api_key: str
    translation_model: str
    translation_timeout: float
    translation_concurrency: int
    translation_enable_thinking: bool | None


def runtime_from_config(cfg: dict) -> PdfTransRuntimeConfig:
    """Validate and freeze the two active runtime roles without mutating cfg."""


def build_mineru_client(runtime: PdfTransRuntimeConfig, *, cancelled, status_callback):
    """Return pdf_trans.client.MinerUClient configured for /tasks and Bearer auth."""


def build_translator(runtime: PdfTransRuntimeConfig):
    """Return pdf_trans.translation_client.OpenAICompatibleTranslator."""


def run_pdf_translation(source: Path, work_dir: Path, cfg: dict, *, progress, cancelled):
    """Run pdf_trans.workflow.process_pdf and return its WorkflowResult."""
```

Use `role_limit` in the async worker wrapper, not inside synchronous upstream code. The adapter must never read secrets from environment variables.

- [x] **Step 4: Add explicit MinerU async configuration fields**

Change the default `mineru_api` profile to include:

```python
{
    "enabled": _bool("MINERU_ENABLED", False),
    "base_url": os.getenv("MINERU_API_URL", ""),
    "api_key": os.getenv("MINERU_API_KEY", ""),
    "model": "",
    "backend": os.getenv("MINERU_BACKEND", "hybrid-engine"),
    "server_url": os.getenv("MINERU_SERVER_URL", ""),
    "timeout": 1800,
    "concurrency": 1,
}
```

Allow `server_url` and `enable_thinking` in `config_store` normalization and public masked profiles. Validate backend enum and require `server_url` only for `hybrid-http-client`.

- [x] **Step 5: Update admin form and API tests**

Add MinerU backend and remote inference URL fields to `web/templates/admin.html` and wire IDs `mineru-backend` and `mineru-server-url` in `web/static/admin_models.js`. Update admin tests to assert:

```python
assert body["model_profiles"]["mineru_api"]["api_key"] == "********"
assert body["model_profiles"]["mineru_api"]["server_url"] == "http://gpu.internal:8000"
```

The MinerU capability test must target `/tasks`; no `/file_parse` request is permitted for new PDF capability tests.

- [x] **Step 6: Run focused configuration tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_trans_runtime.py tests/test_admin_model_config.py tests/test_model_profiles.py tests/test_service_capability_tests.py
```

Expected: all pass.

- [x] **Step 7: Commit only new adapter/configuration hunks**

Stage the new files directly. For already dirty files use interactive hunk staging and verify the cached diff before committing:

```bash
git add core/pdf_trans_runtime.py tests/test_pdf_trans_runtime.py
git add -p config.py config_store.py core/model_profiles.py app.py web/templates/admin.html web/static/admin_models.js tests/test_admin_model_config.py tests/test_model_profiles.py tests/test_service_capability_tests.py
git diff --cached --check
git commit -m "feat: configure pdf-trans runtime"
```

### Task 4: Project authoritative translated content into delivery data

**Files:**
- Create: `core/delivery_projection.py`
- Create: `core/comparison_manifest.py`
- Create: `tests/test_delivery_projection.py`
- Create: `tests/test_comparison_manifest.py`

- [x] **Step 1: Write failing projection tests**

Create `tests/test_delivery_projection.py` with fixtures containing text, a cross-page text item, HTML table, image caption, equation, and one failed item. Assert:

```python
ir = project_pdf_delivery(
    source_pdf=source_pdf,
    source_hash="a" * 64,
    translated_items=items,
    source_map=source_map,
    asset_root=work_dir,
)
assert ir.parser_name == "pdf-trans"
assert ir.blocks[0].translation == "泵入口"
assert ir.blocks[0].structured_content["source_page_indices"] == [0, 1]
assert table.structured_content["translated_rows"] == [["名称", "值"]]
assert failed.translation == ""
assert "翻译失败" in failed.warnings
```

The same test must call `build_pdf_source_map` with raw, normalized, and cross-page candidate fixtures and assert that a merged unit retains both original stable IDs.

Create `tests/test_comparison_manifest.py` and assert that `build_pdf_comparison_manifest`:

```python
manifest = build_pdf_comparison_manifest(ir, upstream_commit=EXPECTED_COMMIT)
assert manifest["schema_version"] == 1
assert manifest["engine"] == "pdf_trans"
assert manifest["source_kind"] == "pdf"
assert manifest["units"][0]["source_pages"] == [1, 2]
assert "asset_root" not in str(manifest)
assert "/private/" not in str(manifest)
```

- [x] **Step 2: Run projection tests and verify modules are absent**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_delivery_projection.py tests/test_comparison_manifest.py
```

Expected: imports fail.

- [x] **Step 3: Implement delivery projection**

Create `core/delivery_projection.py` with public function:

```python
def build_pdf_source_map(
    *,
    source_pdf: Path,
    source_content_list: Path,
    normalized_content_list: Path,
    candidates_path: Path,
) -> dict:
    """Create stable source IDs and preserve every cross-page merge edge."""


def project_pdf_delivery(
    *,
    source_pdf: Path,
    source_hash: str,
    translated_items: list[dict],
    source_map: dict,
    asset_root: Path,
) -> DocumentIR:
    """Build a derived export/read model after translation has completed."""
```

Rules are deterministic:

- `text` with `text_level` becomes `title`, otherwise `paragraph`;
- `table_body` is parsed into source and translated rows without model calls;
- image/chart paths are accepted only as trusted relative files beneath `asset_root`;
- equations remain exact formula strings;
- `translation_status=success` is the only state that publishes translated text;
- failures retain source in source fields, keep translation empty, and add a Chinese warning;
- source pages come from `source_page_indices`, falling back to `page_idx`;
- missing PDF pages receive the fixed original-page fallback block.

- [x] **Step 4: Implement comparison manifest projection**

Create `core/comparison_manifest.py` with:

```python
COMPARISON_SCHEMA_VERSION = 1


def build_pdf_comparison_manifest(
    ir: DocumentIR,
    *,
    upstream_commit: str,
) -> dict:
    """Return a JSON-serializable, path-free PDF comparison manifest."""


def write_comparison_manifest(path: Path, manifest: dict) -> Path:
    """Atomically write one comparison manifest below an existing version root."""
```

Whitelist all output keys. Store asset references only as normalized relative paths. The writer uses a sibling temporary file and `os.replace`.

- [x] **Step 5: Run projection and existing exporter tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_delivery_projection.py tests/test_comparison_manifest.py tests/test_doc_pdf_modes.py tests/test_document_package.py tests/test_pdf_markdown.py
```

Expected: all selected tests pass.

- [x] **Step 6: Commit the pure projection boundary**

```bash
git add core/delivery_projection.py core/comparison_manifest.py tests/test_delivery_projection.py tests/test_comparison_manifest.py
git commit -m "feat: project pdf-trans delivery data"
```

### Task 5: Cut the PDF worker over to pdf_trans

**Files:**
- Modify: `worker.py`
- Modify: `core/versioned_translation.py`
- Modify: `document_api.py`
- Create: `tests/test_pdf_trans_worker.py`
- Modify: `tests/test_docx_library.py`
- Modify: `tests/test_document_pipeline.py`

- [x] **Step 1: Write a failing end-to-end worker contract**

Create `tests/test_pdf_trans_worker.py`. Build a database PDF translation task, monkeypatch `worker.run_pdf_translation` to write a realistic `translated_content_list.json` and `rendered.md`, and make legacy functions fail if called:

```python
async def forbidden(*_args, **_kwargs):
    raise AssertionError("new PDF tasks must not use the legacy pipeline")

monkeypatch.setattr(worker, "build_document_ir", forbidden)
monkeypatch.setattr(worker, "translate_pdf_ir", forbidden)
monkeypatch.setattr(worker, "run_pdf_translation", fake_pdf_trans)

asyncio.run(worker.run_document_task_async(task_id))

version = db.get(TranslationVersion, version_id)
assert version.status == "done"
assert version.stats["engine"] == "pdf_trans"
assert version.stats["upstream_commit"] == EXPECTED_COMMIT
assert Path(version.translated_ir_path).is_file()
assert (Path(version.translated_ir_path).parent / "translated_content_list.json").is_file()
assert (Path(version.translated_ir_path).parent / "comparison_manifest.json").is_file()
```

- [x] **Step 2: Run the worker test and verify it fails on the old path**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_trans_worker.py
```

Expected: failure because worker still calls `build_document_ir`.

- [x] **Step 3: Add a PDF-only orchestration branch**

In `worker.run_document_task_async`, replace only the `suffix == ".pdf"` parse/translate branch with this sequence:

```python
async with role_limit("mineru_api", cfg), role_limit("translation_model", cfg):
    runtime_result = await asyncio.to_thread(
        run_pdf_translation,
        src,
        out_dir,
        cfg,
        progress=progress,
        cancelled=cancel,
    )
translated_items = json.loads(
    runtime_result.translated_path.read_text(encoding="utf-8")
)
source_map = build_pdf_source_map(
    source_pdf=src,
    source_content_list=runtime_result.source_path,
    normalized_content_list=runtime_result.normalized_path,
    candidates_path=runtime_result.candidates_path,
)
(out_dir / "source_map.json").write_text(
    json.dumps(source_map, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
translated = project_pdf_delivery(
    source_pdf=src,
    source_hash=source_hash,
    translated_items=translated_items,
    source_map=source_map,
    asset_root=runtime_result.source_path.parent,
)
translated.save(out_dir / "translated_ir.json")
write_comparison_manifest(
    out_dir / "comparison_manifest.json",
    build_pdf_comparison_manifest(
        translated,
        upstream_commit=PDF_TRANS_UPSTREAM_COMMIT,
    ),
)
```

Keep the non-PDF branch unchanged. Save derived `locked_english_ir.json` and `translated_ir.json` only after the authoritative content list exists. Generate exports from the derived IR exactly as today.

- [x] **Step 4: Record canonical artifact metadata**

Add to PDF version stats:

```python
stats.update({
    "engine": "pdf_trans",
    "upstream_commit": PDF_TRANS_UPSTREAM_COMMIT,
    "canonical_translation": "translated_content_list.json",
    "comparison_manifest": "comparison_manifest.json",
    "translation_stats": asdict(runtime_result.translation_stats),
})
```

All paths in public stats are relative names. Preserve existing quality, page summary, package and storage-reference fields.

- [x] **Step 5: Make version signatures identify the new engine**

Add a PDF engine/prompt version constant based on the upstream commit. New PDF task signatures must change when the upstream commit, translator prompt, MinerU backend, server URL, or adapter version changes. Exclude API keys from fingerprints.

- [x] **Step 6: Run worker, task, export, and non-PDF regressions**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_trans_worker.py tests/test_docx_library.py tests/test_document_progress.py tests/test_document_package.py tests/test_versioned_translation.py
```

Expected: new PDF tests and existing DOCX/TXT/MD tests pass; no new PDF task calls a legacy parse/translation function.

- [x] **Step 7: Stage only worker-cutover hunks and commit**

```bash
git add tests/test_pdf_trans_worker.py
git add -p worker.py core/versioned_translation.py document_api.py tests/test_docx_library.py tests/test_document_pipeline.py
git diff --cached --check
git commit -m "feat: cut pdf tasks over to pdf-trans"
```

### Task 6: Serve and render the PDF comparison manifest

**Files:**
- Modify: `document_api.py`
- Modify: `web/templates/library_reader.html`
- Modify: `web/static/library_reader.js`
- Modify: `web/static/app.css`
- Create: `tests/test_pdf_comparison_reader.py`
- Create: `tests/js/test_library_reader.js`

- [x] **Step 1: Write failing API and JavaScript contracts**

Create `tests/test_pdf_comparison_reader.py` to store a completed version with `stats["comparison_manifest"]`, then assert:

```python
payload = client.get(f"/api/documents/{document_id}/read/{version_id}").json()
assert payload["schema_version"] == 1
assert payload["source_kind"] == "pdf"
assert payload["units"][0]["source_pages"] == [1]
assert "source_content" in payload["units"][0]
assert "translated_content" in payload["units"][0]
assert "api_key" not in str(payload)
```

Extend the Node-based reader test to verify that right-side block activation calls `showPdfPage(sourcePage - 1)` and that source iframe events do not call a reverse-scroll function.

Create `tests/js/test_library_reader.js` with this contract around the CommonJS exports from `library_reader.js`:

```javascript
const test = require("node:test");
const assert = require("node:assert/strict");
const {
  sourcePageForUnit,
  createPdfSynchronizer,
} = require("../../web/static/library_reader.js");

test("comparison unit uses the first one-based source page", () => {
  assert.equal(sourcePageForUnit({source_pages: [3, 4]}), 3);
  assert.equal(sourcePageForUnit({source_pages: []}), 1);
});

test("right-side navigation writes a PDF fragment", () => {
  const timers = {setTimeout: fn => (fn(), 1), clearTimeout: () => {}};
  const iframe = {src: "/api/documents/doc/source#page=1"};
  const sync = createPdfSynchronizer(iframe, "doc", timers);
  sync.showPdfPage(2, true);
  assert.match(iframe.src, /#page=3$/);
});
```

- [x] **Step 2: Run reader tests and verify the old IR payload fails**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_comparison_reader.py
node --test tests/js/*.js
```

Expected: API assertion fails because the old `blocks/pages` payload is returned.

- [x] **Step 3: Add manifest-first API loading with legacy fallback**

In the existing read endpoint:

```python
stats = version.stats if isinstance(version.stats, dict) else {}
manifest_name = str(stats.get("comparison_manifest") or "")
if manifest_name:
    manifest_path = trusted_version_artifact(
        Path(version.translated_ir_path).parent,
        manifest_name,
    )
    return public_comparison_manifest(manifest_path)
return _public_reader_payload(DocumentIR.load(Path(version.translated_ir_path)))
```

`trusted_version_artifact` must reject absolute paths, `..`, symlinks and files outside the version directory. `public_comparison_manifest` must rebuild a field whitelist rather than returning raw JSON.

- [x] **Step 4: Render manifest units in the existing reader shell**

Keep the source iframe on the left. Add a manifest renderer in `library_reader.js` that creates page sections from `source_pages`, renders source and translated spans, table cells, equations, images and warnings, and attaches `data-source-pages`. The visible right-side page or clicked unit drives `createPdfSynchronizer.showPdfPage`; no handler on the iframe drives the right pane.

- [x] **Step 5: Add responsive source/translation tabs**

At widths below 1050px, do not permanently hide the source pane. Add two buttons with `data-reader-pane="source"` and `data-reader-pane="translation"`; default to translation and switch visibility without reloading either pane. Desktop remains outline/source/translation.

- [x] **Step 6: Run reader API, JS, permissions, and security tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_comparison_reader.py tests/test_permissions.py tests/test_legacy_document_security.py tests/test_docx_library.py
node --test tests/js/*.js
```

Expected: all pass.

- [x] **Step 7: Commit only reader-related hunks**

```bash
git add tests/test_pdf_comparison_reader.py
git add -p document_api.py web/templates/library_reader.html web/static/library_reader.js web/static/app.css tests/js
git diff --cached --check
git commit -m "feat: add pdf source comparison reader"
```

### Task 7: Add runtime dependencies, active documentation, and capability tests

**Files:**
- Modify: `Dockerfile`
- Modify: `.env.example`
- Modify: `README.md`
- Modify: `docs/DOCKPILOT_DEPLOYMENT.md`
- Modify: `AGENTS.md`
- Modify: `CLAUDE.md`
- Modify: `tests/test_dockpilot_packaging.py`
- Modify: `tests/test_document_mode_ui.py`
- Modify: `tests/test_service_capability_tests.py`

- [x] **Step 1: Write failing deployment-contract tests**

Extend packaging/UI tests with exact assertions:

```python
def test_active_pdf_trans_deployment_contract():
    active_pdf_contract_text = "\n".join(
        Path(path).read_text(encoding="utf-8")
        for path in ("README.md", "AGENTS.md", "CLAUDE.md")
    )
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "nodejs" in dockerfile
    assert "/tasks" in Path("README.md").read_text(encoding="utf-8")
    assert "MINERU_SERVER_URL" in Path(".env.example").read_text(encoding="utf-8")
    assert "/file_parse" not in active_pdf_contract_text
```

- [x] **Step 2: Run the deployment tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_dockpilot_packaging.py tests/test_document_mode_ui.py tests/test_service_capability_tests.py
```

Expected: failures for missing Node.js and `/tasks` documentation.

- [x] **Step 3: Add Node.js and active configuration documentation**

Add `nodejs` to the existing apt install line. Document these non-secret settings:

```dotenv
MINERU_API_URL=http://mineru.internal:7100
MINERU_BACKEND=hybrid-engine
MINERU_SERVER_URL=
```

Update active docs and rule files to state that new PDF tasks use the pinned `pdf_trans` `/tasks` workflow, no historical parse cache, images remain untranslated, and comparison is post-translation. Remove active claims that `/file_parse` or the legacy PDF translator is current; historical specs remain untouched.

- [x] **Step 4: Verify version-source consistency without building Docker**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_dockpilot_packaging.py tests/test_document_mode_ui.py tests/test_service_capability_tests.py
```

Expected: pass. Do not build an offline image during this task.

- [x] **Step 5: Stage only the documentation/dependency hunks and commit**

```bash
git add -p Dockerfile .env.example README.md docs/DOCKPILOT_DEPLOYMENT.md AGENTS.md CLAUDE.md tests/test_dockpilot_packaging.py tests/test_document_mode_ui.py tests/test_service_capability_tests.py
git diff --cached --check
git commit -m "docs: activate pdf-trans pdf workflow"
```

### Task 8: Phase-1 release gate and legacy-path proof

**Files:**
- Modify: `tests/test_enterprise_pipeline.py`
- Modify: `tests/test_production_acceptance.py`
- Modify: `tests/test_document_quality.py`
- Modify: `docs/superpowers/plans/2026-08-08-pdf-trans-phase-1-pdf-cutover.md`

- [x] **Step 1: Add a static legacy-path test**

Add an AST-based source assertion to `tests/test_enterprise_pipeline.py`; the runtime proof remains the monkeypatched task test from Task 5:

```python
tree = ast.parse(worker_path.read_text(encoding="utf-8"))
function = next(
    node for node in tree.body
    if isinstance(node, ast.AsyncFunctionDef)
    and node.name == "run_document_task_async"
)
pdf_branch = _guarded_branch(function, "pdf_document", "run_pdf_translation")
function_nodes = list(ast.walk(function))
non_pdf_nodes = set(ast.walk(ast.Module(body=pdf_branch.orelse, type_ignores=[])))
legacy_calls = [
    node for node in function_nodes
    if isinstance(node, ast.Call)
    and _called_function_name(node) in {"build_document_ir", "translate_pdf_ir"}
]
assert legacy_calls
assert all(
    _called_function_name(node) == "build_document_ir"
    and node in non_pdf_nodes
    for node in legacy_calls
)
assert not any(
    isinstance(node, ast.Constant)
    and isinstance(node.value, str)
    and "/file_parse" in node.value
    for node in function_nodes
)
```

The structural helper must walk AST nodes rather than slice source strings. It must also prove that DOCX/TXT/MD retain `build_local_document_ir` plus the non-PDF `translate_ir` branch.

Do not delete the old modules in phase 1 because old completed versions and non-PDF tests may still import compatibility constants.

- [x] **Step 2: Run the phase-focused suite**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/pdf_trans_upstream \
  tests/test_pdf_trans_transport.py \
  tests/test_pdf_trans_runtime.py \
  tests/test_delivery_projection.py \
  tests/test_comparison_manifest.py \
  tests/test_pdf_trans_worker.py \
  tests/test_pdf_comparison_reader.py \
  tests/test_enterprise_pipeline.py \
  tests/test_production_acceptance.py \
  tests/test_document_quality.py
node --test tests/js/*.js
```

Expected: all pass.

- [x] **Step 3: Run mandatory repository validation**

Run:

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

Expected: both commands exit 0. Do not suppress or waive failures.

- [x] **Step 4: Inspect secret and artifact leakage**

Run:

```bash
git diff --check
git status --short
rg -n "(api_key|Authorization|Bearer)\s*[:=]\s*[^*\s]" pdf_trans core web tests README.md docs/DOCKPILOT_DEPLOYMENT.md
```

Expected: only variable names, masked fixtures, and deliberate test values; no real credentials, `data/`, task output, ZIP, or offline bundle is staged.

- [x] **Step 5: Mark completed checkboxes and commit the release-gate tests**

Update this plan's completed checkboxes only after the commands have actually passed, then stage the focused test/document hunks:

```bash
git add -p tests/test_enterprise_pipeline.py tests/test_production_acceptance.py tests/test_document_quality.py docs/superpowers/plans/2026-08-08-pdf-trans-phase-1-pdf-cutover.md
git diff --cached --check
git commit -m "test: gate pdf-trans pdf cutover"
```
