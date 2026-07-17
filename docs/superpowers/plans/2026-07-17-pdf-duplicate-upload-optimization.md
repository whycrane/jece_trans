# PDF Duplicate Upload Optimization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make repeated PDF uploads reuse the existing document and compatible translation safely, without renaming entries, hiding reusable results, or accidentally starting duplicate model jobs.

**Architecture:** Keep the existing SHA-256 content-addressed blob, per-hash file lock, `assets.sha256` uniqueness, and `(asset_id, user_id)` ownership uniqueness. Add an explicit registration outcome for the four user-visible cases, share one restore path between re-upload and recycle-bin restore, and make the API/UI choose actions from document and translation state instead of the ambiguous `reused` boolean.

**Tech Stack:** FastAPI, SQLAlchemy, PostgreSQL/SQLite, vanilla JavaScript, Node-based JavaScript tests, pytest.

---

## Scope and invariants

- The client must still upload the complete file. Do not add a client-hash-only preflight: proof of possession is an existing security property, and a hash lookup would create a document-existence oracle.
- Exactly one immutable blob remains stored for one SHA-256 digest.
- Each user has at most one `UserDocument` for an asset.
- Uploading a duplicate never starts a translation by itself.
- A normal “start/reuse translation” request never creates a second job when a compatible version is queued, running, or done.
- A forced rebuild remains possible, but only through an explicit, confirmed UI action.
- No schema migration is required for this optimization.

## File map

- Modify `document_store.py`: express registration outcomes and centralize restore behavior.
- Modify `document_api.py`: return an unambiguous upload result and a translation-action summary.
- Modify `web/static/library.js`: render duplicate-upload feedback and safe state-based actions.
- Modify `tests/test_permissions.py`: cover registration state transitions at the repository level.
- Modify `tests/test_docx_library.py`: cover PDF upload/re-upload, restore, reuse, and concurrency at the API level.
- Modify `tests/js/test_library_progress.js`: cover the pure front-end action policy.
- Modify `README.md`: document the user-visible duplicate behavior.

### Task 1: Lock down duplicate registration semantics

**Files:**
- Modify: `document_store.py`
- Test: `tests/test_permissions.py`

- [ ] **Step 1: Write failing repository tests for all four outcomes**

Add tests that assert:

```python
first = register_document(db, alice, "first.pdf", digest, size, path)
assert first.state == "created"

same_user = register_document(db, alice, "renamed-copy.pdf", digest, size, path)
assert same_user.state == "already_in_library"
assert same_user.document.id == first.document.id
assert same_user.document.filename == "first.pdf"

other_user = register_document(db, bob, "bob-copy.pdf", digest, size, path)
assert other_user.state == "linked_existing_asset"
assert other_user.document.id != first.document.id

soft_delete_document(db, alice, first.document)
restored = register_document(db, alice, "restored.pdf", digest, size, path)
assert restored.state == "restored"
assert restored.document.deleted_at is None
assert restored.document.filename == "restored.pdf"
```

Also assert that every path still leaves exactly one `Asset` row and one physical source blob.

- [ ] **Step 2: Run the focused tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_permissions.py
```

Expected: failures because `register_document` currently returns `(document, reused)` and overwrites the active document filename.

- [ ] **Step 3: Introduce a typed registration result**

Add a small result object in `document_store.py`:

```python
from typing import Literal

RegistrationState = Literal[
    "created", "linked_existing_asset", "already_in_library", "restored",
]

@dataclass(frozen=True)
class DocumentRegistration:
    document: UserDocument
    state: RegistrationState
    asset_reused: bool
```

Change `register_document` to determine the previous document state before mutation. Preserve the filename and `created_at` for `already_in_library`; accept the newly uploaded filename only for `created`, `linked_existing_asset`, and `restored`.

- [ ] **Step 4: Make restore behavior one operation**

Extract a helper used by both duplicate re-upload and `/restore`:

```python
def restore_document_records(db: Session, user: User, doc: UserDocument) -> None:
    doc.deleted_at = None
    asset = db.get(Asset, doc.asset_id)
    if not asset or not asset.storage_path or not Path(asset.storage_path).is_file():
        raise FileNotFoundError("asset blob is unavailable")
    asset.purge_after = None
    for version in db.scalars(select(TranslationVersion).where(
        TranslationVersion.asset_id == doc.asset_id,
        TranslationVersion.created_by_id == user.id,
    )).all():
        version.deleted_at = None
```

The API layer will continue translating `FileNotFoundError` into HTTP 410. Do not clear output paths or queue a new version during restore.

- [ ] **Step 5: Run the repository tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_permissions.py
```

Expected: all tests pass.

- [ ] **Step 6: Commit the repository behavior**

```bash
git add document_store.py tests/test_permissions.py
git commit -m "fix: distinguish duplicate document registrations"
```

### Task 2: Return a precise upload and reuse contract

**Files:**
- Modify: `document_api.py`
- Test: `tests/test_docx_library.py`

- [ ] **Step 1: Add failing API tests for response states**

Cover these responses with real PDF bytes:

```python
assert first.json()["upload_state"] == "created"
assert duplicate.json()["upload_state"] == "already_in_library"
assert duplicate.json()["document_id"] == first.json()["document_id"]
assert duplicate.json()["filename"] == "first.pdf"
assert duplicate.json()["reused"] is True  # temporary compatibility field
```

Add separate tests for `linked_existing_asset` and `restored`. For `restored`, create a completed translation version before deletion and assert it is returned as reusable after re-upload without a new `TaskRecord`.

- [ ] **Step 2: Run the focused tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_docx_library.py -k "duplicate or reupload or restore"
```

Expected: failures because the upload endpoint only returns the ambiguous `reused` boolean and re-upload does not restore deleted versions.

- [ ] **Step 3: Add a reusable-version query**

Use the current deterministic signature, not merely the newest version:

```python
def _compatible_version(db: Session, asset: Asset) -> TranslationVersion | None:
    signature, _, _ = _provisional_signature(asset)
    return db.scalar(select(TranslationVersion).where(
        TranslationVersion.asset_id == asset.id,
        TranslationVersion.signature == signature,
        TranslationVersion.deleted_at.is_(None),
        TranslationVersion.status.in_(("queued", "running", "done")),
    ))
```

This avoids presenting a forced, failed, or stale-config attempt as the reusable result.

- [ ] **Step 4: Expand the upload response without breaking old clients**

Return:

```python
return {
    "document_id": registration.document.id,
    "filename": registration.document.filename,
    "upload_state": registration.state,
    "reused": registration.asset_reused,
    "compatible_version": _version(compatible),
}
```

Do not return the entire asset-wide version history from upload; the library/detail endpoints already own that responsibility. Keep `reused` for one release, document it as deprecated, then remove it after the front end has migrated.

- [ ] **Step 5: Use the same restore helper in the explicit restore endpoint**

Replace the duplicate restore loop in `restore_document` with `restore_document_records`. Map a missing physical blob to the existing 410 response. Emit distinct audit actions for `upload`, `upload_linked`, `upload_duplicate`, and `upload_restored`, without including filename, digest, or document contents in metadata.

- [ ] **Step 6: Verify no duplicate upload creates a task**

Add assertions:

```python
assert db_session.scalar(select(func.count(TaskRecord.id))) == 0
assert db_session.scalar(select(func.count(Asset.id))) == 1
assert db_session.scalar(select(func.count(UserDocument.id))) == 1
```

- [ ] **Step 7: Run focused API tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_docx_library.py tests/test_permissions.py
```

Expected: all tests pass.

- [ ] **Step 8: Commit the API contract**

```bash
git add document_api.py document_store.py tests/test_docx_library.py tests/test_permissions.py
git commit -m "feat: expose precise duplicate upload outcomes"
```

### Task 3: Prevent duplicate translation jobs in the UI

**Files:**
- Modify: `web/static/library.js`
- Test: `tests/js/test_library_progress.js`

- [ ] **Step 1: Add a failing pure action-policy test**

Export and test a pure function with this matrix:

```javascript
assert.deepStrictEqual(actionFor(null), {
  kind: "start", label: "开始翻译", force: false, disabled: false,
});
assert.equal(actionFor({status: "queued"}).kind, "in_progress");
assert.equal(actionFor({status: "running"}).disabled, true);
assert.equal(actionFor({status: "done"}).kind, "read");
assert.equal(actionFor({status: "error"}).kind, "retry");
assert.equal(actionFor({status: "cancelled"}).force, false);
```

Add a separate explicit `rebuild` action for a completed version. It is the only action allowed to set `force: true`.

- [ ] **Step 2: Run the JavaScript test and verify it fails**

Run:

```bash
node --test tests/js/test_library_progress.js
```

Expected: failure because the current card uses `version exists => force=true`.

- [ ] **Step 3: Implement state-based card actions**

Add:

```javascript
function actionFor(version) {
  if (!version) return {kind:"start", label:"开始翻译", force:false, disabled:false};
  if (["queued", "running"].includes(version.status)) {
    return {kind:"in_progress", label:"翻译进行中", force:false, disabled:true};
  }
  if (version.status === "done") {
    return {kind:"read", label:"阅读译文", force:false, disabled:false};
  }
  return {kind:"retry", label:"重试翻译", force:false, disabled:false};
}
```

For a done version, render “阅读译文” as the primary action and “重新生成” as a secondary action. Before calling `createVersion(id, true)`, require confirmation that a new version will consume model resources. Never infer `force` from button text.

- [ ] **Step 4: Make duplicate-upload feedback actionable**

Map `upload_state` to exact messages:

- `created`: “上传完成。”
- `linked_existing_asset`: “发现相同文件，已复用院内已有资源并加入您的文档库。”
- `already_in_library`: “该文件已在您的文档库中，未重复添加。”
- `restored`: “该文件已从回收站恢复。”

If `compatible_version.status === "done"`, show a safe link to the existing reader. If it is queued/running, say that the existing task is continuing. Do not auto-redirect after upload.

- [ ] **Step 5: Run JavaScript tests**

Run:

```bash
node --test tests/js/test_library_progress.js
```

Expected: all tests pass.

- [ ] **Step 6: Commit the UI safeguards**

```bash
git add web/static/library.js tests/js/test_library_progress.js
git commit -m "fix: prevent accidental duplicate PDF translations"
```

### Task 4: Verify concurrency and regression safety

**Files:**
- Modify: `tests/test_docx_library.py`
- Modify: `README.md`

- [ ] **Step 1: Add a concurrent duplicate-upload test**

Use the existing file-backed SQLite/WAL test pattern with two clients uploading identical PDF bytes. Assert both requests return 200, one result is `created`, the other is `already_in_library`, and the database contains one asset, one user document, zero translation tasks, and one source blob. Keep the existing PostgreSQL advisory lock and filesystem lock behavior unchanged.

- [ ] **Step 2: Run the concurrent test repeatedly**

Run:

```bash
for i in 1 2 3 4 5; do
  .venv/bin/python -m pytest -q tests/test_docx_library.py -k concurrent_duplicate_upload || exit 1
done
```

Expected: five clean passes with no uniqueness error or orphan blob.

- [ ] **Step 3: Document the behavior**

Update `README.md` to state that a full upload proves possession, the blob and compatible translation are reused, an existing personal entry is not renamed or duplicated, and rebuilding a completed translation is always explicit.

- [ ] **Step 4: Run the project-required verification**

Run:

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

Expected: compilation succeeds and the full suite passes. Do not run Docker locally unless on the Linux deployment server, per `AGENTS.md`.

- [ ] **Step 5: Perform the manual PDF acceptance check**

In a mock-configured local app:

1. Upload `samples/test.pdf` once; confirm one card appears.
2. Upload the same bytes under another filename; confirm no second card appears and the first filename is unchanged.
3. Start translation, upload the same PDF while queued/running, and confirm no second task starts.
4. Complete translation, upload again, and confirm the existing reader is offered.
5. Delete the document, upload it again, and confirm the entry and completed version are restored.

- [ ] **Step 6: Commit verification and documentation**

```bash
git add tests/test_docx_library.py README.md
git commit -m "test: cover repeated PDF upload lifecycle"
```

## Deferred optimizations

- Do not add browser-side SHA-256 lookup or “instant duplicate detection”; it weakens proof-of-possession and still needs a secure challenge protocol.
- Do not split uploads into resumable chunks solely for deduplication; add that only if real large-file failure metrics justify it.
- Do not remove the current content lock, PostgreSQL advisory lock, or unique constraints; they solve different crash/concurrency boundaries.
- Do not automatically open or start translation after upload. The server should return state; the user chooses the next action.

