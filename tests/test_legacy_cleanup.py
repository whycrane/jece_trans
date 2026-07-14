from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

import jobs
import legacy_cleanup
from legacy_cleanup import cleanup_legacy_jobs
from models import Asset, TaskRecord, User, UserDocument, utcnow


def _factory(db_session):
    return sessionmaker(bind=db_session.bind, expire_on_commit=False)


def _paths(tmp_path):
    data = tmp_path / "data"
    upload, output = data / "uploads", data / "outputs"
    upload.mkdir(parents=True)
    output.mkdir()
    return data, upload, output


def _legacy_excel(upload: Path, output: Path, job_id: str):
    source = upload / f"{job_id}.xlsx"
    result = output / f"{job_id}_plant_translated.xlsx"
    source.write_bytes(b"source")
    result.write_bytes(b"result")
    return source, result


def _clear_jobs():
    with jobs._lock:
        jobs._jobs.clear()
    with legacy_cleanup._cursor_lock:
        legacy_cleanup._cursor = 0


def test_same_process_cleanup_uses_terminal_completion_and_preserves_running(
    db_session, tmp_path, monkeypatch,
):
    _clear_jobs()
    _, upload, output = _paths(tmp_path)
    now = utcnow()
    old = now - timedelta(hours=48)
    monkeypatch.setattr(jobs, "_now", lambda: old)
    completed_id = jobs.create("excel", "plant.xlsx", "alice")
    completed_paths = _legacy_excel(upload, output, completed_id)
    jobs.finish(completed_id, {"result": completed_paths[1]}, {})
    running_id = jobs.create("excel", "running.xlsx", "alice")
    running_paths = _legacy_excel(upload, output, running_id)
    monkeypatch.setattr(jobs, "_now", lambda: now)

    assert cleanup_legacy_jobs(
        now=now, retention_hours=24, upload_dir=upload, output_dir=output,
        session_factory=_factory(db_session),
    ) == 1
    assert all(not path.exists() for path in completed_paths)
    assert all(path.exists() for path in running_paths)
    assert completed_id not in jobs.snapshot() and running_id in jobs.snapshot()
    _clear_jobs()


def test_restart_orphan_requires_strict_name_old_mtime_and_no_symlink(
    db_session, tmp_path,
):
    _clear_jobs()
    _, upload, output = _paths(tmp_path)
    now = utcnow()
    old_timestamp = (now - timedelta(hours=48)).timestamp()
    orphan_id = "1" * 32
    source = upload / f"{orphan_id}.pdf"
    result = output / orphan_id
    source.write_bytes(b"source")
    result.mkdir()
    (result / "translated.pdf").write_bytes(b"result")
    os.utime(source, (old_timestamp, old_timestamp))
    os.utime(result, (old_timestamp, old_timestamp))

    unknown = upload / "old-business-file.xlsx"
    nonhex = output / ("z" * 32)
    unknown.write_bytes(b"keep")
    nonhex.mkdir()
    os.utime(unknown, (old_timestamp, old_timestamp))
    os.utime(nonhex, (old_timestamp, old_timestamp))

    symlink_id = "2" * 32
    symlink_source = upload / f"{symlink_id}.xlsx"
    target = tmp_path / "outside.xlsx"
    target.write_bytes(b"outside")
    symlink_source.symlink_to(target)
    symlink_result = output / f"{symlink_id}_plant_translated.xlsx"
    symlink_result.write_bytes(b"result")
    os.utime(symlink_result, (old_timestamp, old_timestamp))

    assert cleanup_legacy_jobs(
        now=now, retention_hours=24, upload_dir=upload, output_dir=output,
        session_factory=_factory(db_session),
    ) == 1
    assert not source.exists() and not result.exists()
    assert unknown.exists() and nonhex.exists()
    assert symlink_source.is_symlink() and symlink_result.exists() and target.exists()


def test_persistent_ids_and_path_references_protect_legacy_shaped_groups(
    db_session, tmp_path, monkeypatch,
):
    import config as app_config

    _clear_jobs()
    data, upload, output = _paths(tmp_path)
    monkeypatch.setattr(app_config, "DATA_DIR", data)
    now = utcnow()
    old_timestamp = (now - timedelta(hours=48)).timestamp()
    user = User(username="legacy-owner")
    db_session.add(user)
    db_session.flush()

    task_id = "3" * 32
    task_paths = _legacy_excel(upload, output, task_id)
    db_session.add(TaskRecord(
        id=task_id, kind="engineering_excel", user_id=user.id, status="done",
    ))

    referenced_id = "4" * 32
    referenced_paths = _legacy_excel(upload, output, referenced_id)
    db_session.add(TaskRecord(
        id="a" * 32, kind="document_translation", user_id=user.id, status="done",
        result={"output_path": referenced_paths[1].relative_to(data).as_posix()},
    ))

    document_id = "5" * 32
    document_paths = _legacy_excel(upload, output, document_id)
    asset = Asset(
        sha256="b" * 64, size_bytes=1, suffix=".pdf",
        storage_path=str(tmp_path / "long-term.pdf"),
    )
    db_session.add(asset)
    db_session.flush()
    db_session.add(UserDocument(
        id=document_id, asset_id=asset.id, user_id=user.id, filename="long-term.pdf",
    ))

    asset_path_id = "6" * 32
    asset_paths = _legacy_excel(upload, output, asset_path_id)
    db_session.add(Asset(
        sha256="c" * 64, size_bytes=1, suffix=".xlsx", storage_path=str(asset_paths[0]),
    ))
    db_session.commit()
    for path in (*task_paths, *referenced_paths, *document_paths, *asset_paths):
        os.utime(path, (old_timestamp, old_timestamp))

    assert cleanup_legacy_jobs(
        now=now, retention_hours=24, upload_dir=upload, output_dir=output,
        session_factory=_factory(db_session),
    ) == 0
    assert all(path.exists() for path in (
        *task_paths, *referenced_paths, *document_paths, *asset_paths,
    ))


def test_explicit_active_id_protects_restart_orphan(db_session, tmp_path):
    _clear_jobs()
    _, upload, output = _paths(tmp_path)
    now = utcnow()
    job_id = "7" * 32
    paths = _legacy_excel(upload, output, job_id)
    old_timestamp = (now - timedelta(hours=48)).timestamp()
    for path in paths:
        os.utime(path, (old_timestamp, old_timestamp))
    assert cleanup_legacy_jobs(
        now=now, retention_hours=24, active_ids={job_id}, upload_dir=upload,
        output_dir=output, session_factory=_factory(db_session),
    ) == 0
    assert all(path.exists() for path in paths)


def test_candidate_limit_and_filtered_queries_do_not_load_full_history(
    db_session, tmp_path,
):
    _clear_jobs()
    _, upload, output = _paths(tmp_path)
    now = utcnow()
    old_timestamp = (now - timedelta(hours=48)).timestamp()
    user = User(username="large-history")
    db_session.add(user)
    db_session.flush()
    db_session.add_all([
        TaskRecord(
            id=f"{index:032x}", kind="document_translation", user_id=user.id, status="done",
        )
        for index in range(1000, 1500)
    ])
    db_session.commit()
    candidate_ids = [f"{index:032x}" for index in range(800, 805)]
    for job_id in candidate_ids:
        for path in _legacy_excel(upload, output, job_id):
            os.utime(path, (old_timestamp, old_timestamp))

    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        if any(table in statement.lower() for table in (
            "task_records", "user_documents", "storage_references",
        )):
            statements.append(statement.lower())

    event.listen(db_session.bind, "before_cursor_execute", capture)
    try:
        removed = cleanup_legacy_jobs(
            now=now, retention_hours=24, upload_dir=upload, output_dir=output,
            session_factory=_factory(db_session), max_candidates=2,
        )
    finally:
        event.remove(db_session.bind, "before_cursor_execute", capture)
    assert removed == 2
    assert len([job_id for job_id in candidate_ids if not (upload / f"{job_id}.xlsx").exists()]) == 2
    assert statements and all("where" in statement for statement in statements)
    assert all("cast(" not in statement and "like '%" not in statement for statement in statements)


def test_stale_strict_temporary_upload_is_cleaned_without_rglob(db_session, tmp_path, monkeypatch):
    _clear_jobs()
    _, upload, output = _paths(tmp_path)
    now = utcnow()
    job_id = "9" * 32
    temporary = upload / f".{job_id}.upload.xlsx"
    temporary.write_bytes(b"partial")
    old_timestamp = (now - timedelta(hours=48)).timestamp()
    os.utime(temporary, (old_timestamp, old_timestamp))
    monkeypatch.setattr(Path, "rglob", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("legacy cleanup must not recursively scan output trees")
    ))
    assert cleanup_legacy_jobs(
        now=now, retention_hours=24, upload_dir=upload, output_dir=output,
        session_factory=_factory(db_session),
    ) == 1
    assert not temporary.exists()


def test_candidate_cursor_advances_past_persistently_protected_group(db_session, tmp_path):
    _clear_jobs()
    _, upload, output = _paths(tmp_path)
    now = utcnow()
    old_timestamp = (now - timedelta(hours=48)).timestamp()
    user = User(username="cursor-owner")
    db_session.add(user)
    db_session.flush()
    protected_id, removable_id = "0" * 32, "1" * 32
    db_session.add(TaskRecord(
        id=protected_id, kind="document_translation", user_id=user.id, status="done",
    ))
    db_session.commit()
    for job_id in (protected_id, removable_id):
        for path in _legacy_excel(upload, output, job_id):
            os.utime(path, (old_timestamp, old_timestamp))
    kwargs = dict(
        now=now, retention_hours=24, upload_dir=upload, output_dir=output,
        session_factory=_factory(db_session), max_candidates=1,
    )
    assert cleanup_legacy_jobs(**kwargs) == 0
    assert cleanup_legacy_jobs(**kwargs) == 1
    assert (upload / f"{protected_id}.xlsx").exists()
    assert not (upload / f"{removable_id}.xlsx").exists()
