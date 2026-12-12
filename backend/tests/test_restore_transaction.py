"""Full backups must be safe across versions, errors and interrupted restarts."""
import asyncio
import json
import os
import sqlite3
import zipfile
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile

from app import restore, state, system_ops
from app.config import settings
from app.db import BusinessDB
from app.knowledge import KnowledgeStore
from app.published_pages import PublishedPageStore
from app.routers import system
from app.schemas import RuntimeConfigData
from app.secret_store import SecretStore
from app.system_control import SystemControl


@pytest.fixture
def profile(tmp_path, monkeypatch):
    data = tmp_path / "data"
    config = tmp_path / restore.CONFIG
    config.parent.mkdir()
    config.write_text("EDUGATE_BACKEND_PORT=8800\nADMIN_USERNAME=admin\n", encoding="utf-8")
    for key, value in {
        "data_dir": data, "config_path": config, "sqlite_db_path": data / "edugate.sqlite3",
        "knowledge_db_path": data / "knowledge.sqlite3", "knowledge_dir": data / "knowledge_files",
        "published_pages_dir": data / "published_pages",
    }.items():
        monkeypatch.setattr(settings, key, str(value))
    db = BusinessDB(settings.sqlite_db_path, write_flush_interval_ms=300)
    db.init()
    db.seed_teacher(username="admin", password="test-only-credential")
    monkeypatch.setattr(state, "business_db", db)
    kb = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    kb.close()
    (data / "runtime_config.json").write_text(RuntimeConfigData().model_dump_json(), encoding="utf-8")
    store = SecretStore(str(data / "secrets.json"), mode="portable")
    store.set("system:platform_api_key", "")
    store.set("system:classroom_token", "test-only-entry")
    return data, config, db


def snapshot():
    path = system_ops.create_backup()
    try:
        return path.read_bytes()
    finally:
        system_ops.remove_backup_file(path)


def stage(content):
    return asyncio.run(system_ops.save_restore_archive(UploadFile(filename="test.zip", file=BytesIO(content))))


def legacy(content, replacements=None):
    converted = BytesIO()
    with zipfile.ZipFile(BytesIO(content)) as source, zipfile.ZipFile(converted, "w") as target:
        for name in source.namelist():
            value = b'{"version":3,"portable":true}' if name == "backup-info.json" else source.read(name)
            value = (replacements or {}).get(name, value)
            if value is not None:
                target.writestr(name, value)
        for name, value in (replacements or {}).items():
            if name not in source.namelist() and value is not None:
                target.writestr(name, value)
    return converted.getvalue()


@pytest.mark.parametrize("old", [True, False])
@pytest.mark.parametrize("populated", [True, False])
def test_restore_replaces_collections_even_when_empty(profile, old, populated):
    data, config, db = profile
    files, pages = data / "knowledge_files", data / "published_pages"
    original = config.read_bytes()
    if populated:
        (files / "lesson.txt").write_text("lesson")
        PublishedPageStore(pages, max_upload_bytes=1024).publish(
            filename="lesson.html", title="lesson", content=b"<html><body>lesson</body></html>")
    backup = snapshot()
    job = stage(legacy(backup) if old else backup)
    (files / "stale.txt").write_text("private")
    pages.mkdir(exist_ok=True)
    (pages / "index.json").write_text('{"active_page_id":"stale"}')
    config.write_text("DEFAULT_MODEL=previous\n")
    (data / "other").write_text("untouched")
    restore.activate(data, config, job.name)
    assert config.read_bytes() == original
    assert not (files / "stale.txt").exists()
    assert (files / "lesson.txt").exists() == populated
    assert (pages / "index.json").exists() == populated
    assert (job / "previous/knowledge_files/stale.txt").read_text() == "private"
    assert (data / "other").read_text() == "untouched"
    restore.confirm(data, job.name)
    assert not restore.rollback(data, config)
    with pytest.raises(FileNotFoundError):
        restore.activate(data, config, job.name)


def test_failed_or_interrupted_swap_restores_every_previous_generation(profile, monkeypatch):
    data, config, _ = profile
    backup = snapshot()
    config.write_text("EDUGATE_BACKEND_PORT=9900\n")
    (data / "secrets.json").write_text("previous generation")
    (data / "knowledge_files/old.txt").write_text("previous")
    (data / "knowledge_index").mkdir()
    (data / "knowledge_index/marker").write_text("cached")
    before = restore.inventory(data)
    job = stage(backup)
    original = os.replace

    def busy(source, target):
        if Path(target) == data / "knowledge_files" and Path(source).parent.name == "staged":
            raise PermissionError("occupied")
        return original(source, target)

    with monkeypatch.context() as context:
        context.setattr(restore.os, "replace", busy)
        with pytest.raises(PermissionError):
            restore.activate(data, config, job.name)
    assert not (data / "restore-transaction.json").exists()
    for simulate_interruption in (False, True):
        if simulate_interruption:
            job = stage(backup)
            restore.activate(data, config, job.name)
            assert restore.rollback(data, config)
        assert "9900" in config.read_text()
        assert before == {k: v for k, v in restore.inventory(data).items() if not k.startswith("restores/")}
        assert not restore.rollback(data, config)


@pytest.mark.parametrize("name,value", [
    ("runtime_config.json", b"{"), ("runtime_config.json", b"{}"), ("secrets.json", None),
    ("secrets.json", b'{"format":"portable-plain-v1","secrets":{}}'), ("knowledge.sqlite3", b"bad"),
    ("edugate.sqlite3", b""), ("config/edugate.env", b"MODEL_MAX_CONCURRENCY=oops"),
])
def test_invalid_restores_never_reach_live_data(profile, name, value):
    data, config, _ = profile
    original = config.read_bytes()
    with pytest.raises(HTTPException) as err:
        stage(legacy(snapshot(), {name: value}))
    assert err.value.status_code == 400
    assert config.read_bytes() == original
    assert not list((data / "restores").iterdir())


def test_backup_refuses_concurrent_edits(profile, monkeypatch):
    data, _, _ = profile
    write = system_ops._write_backup

    def racing(folder):
        archive = write(folder)
        (data / "knowledge_files/late.txt").write_text("pending")
        return archive

    monkeypatch.setattr(system_ops, "_write_backup", racing)
    with pytest.raises(HTTPException, match="发生了变化"):
        snapshot()


def test_tampered_before_switch_is_rejected(profile):
    data, config, _ = profile
    job = stage(snapshot())
    (job / "staged/runtime_config.json").write_text("{}")
    with pytest.raises(ValueError, match="变化"):
        restore.activate(data, config, job.name)
    assert not (data / "restore-transaction.json").exists()


def test_failed_restart_does_not_arm_future_restores(profile, monkeypatch):
    data, _, _ = profile
    control = SystemControl()
    control.bind(lambda _: None)
    monkeypatch.setattr(system, "system_control", control)
    control.pending_action = "shutdown"
    upload = UploadFile(filename="backup.zip", file=BytesIO(snapshot()))
    with pytest.raises(HTTPException) as err:
        asyncio.run(system.admin_restore_backup(upload))
    assert err.value.status_code == 409
    assert not (data / "pending-restore.zip").exists()
    assert not list((data / "restores").iterdir())
    assert control.restore_id is None


def test_backup_includes_accepted_turn_and_refuses_failed_writer(profile, monkeypatch):
    _, config, db = profile
    db.start_writer()
    try:
        db.record_classroom_turn(classroom_instance_id="one", teacher_username="admin", student_session_id="one",
                                 kind="chat", input_content="last", output_content="reply", status_code=200, latency_ms=2)
        job = stage(snapshot())
        with closing(sqlite3.connect(job / "staged/edugate.sqlite3")) as conn:
            assert conn.execute("SELECT input_content FROM classroom_turns").fetchall() == [("last",)]
        with monkeypatch.context() as context:
            context.setattr(db, "flush_writes", lambda: False)
            with pytest.raises(HTTPException, match="尚未全部写入"):
                snapshot()
        monkeypatch.setattr(db, "writer_stats", lambda: {"failed": 0, "dropped": 1})
        with pytest.raises(HTTPException, match="尚未全部写入"):
            snapshot()
    finally:
        assert db.stop_writer()


@pytest.mark.parametrize("invalid", [
    {"backup-info.json": b'{"version":2}'},
    {"config/edugate.env": b" "},
    {"config/edugate.env": b"KNOWLEDGE_SEARCH_LIMIT=0"},
    {"config/edugate.env": b"ADMIN_USERNAME=missing"},
    {"secrets.json": b'{"format":"portable-plain-v1","secrets":{"system:platform_api_key":"disabled"}}'},
    {"published_pages/index.json": b"{}"},
    {"published_pages/index.json": b'{"pages":[{}]}'},
    {"published_pages/index.json": b'{"pages":[{"id":"page-0123456789abcdef"}]}'},
    {"published_pages/index.json": b'{"pages":[],"active_page_id":"missing"}'},
])
def test_legacy_backup_requires_valid_user_configuration_and_pages(profile, invalid):
    with pytest.raises(HTTPException) as exc:
        stage(legacy(snapshot(), invalid))
    assert exc.value.status_code == 400


def test_verified_manifest_covers_file_contents_even_when_file_count_matches(profile):
    data, _, _ = profile
    backup = snapshot()
    with zipfile.ZipFile(BytesIO(backup)) as z:
        info = z.read("backup-info.json")
    with pytest.raises(HTTPException):
        stage(legacy(backup, {"backup-info.json": info, "config/edugate.env": b"ADMIN_USERNAME=admin\n"}))
    job = stage(backup)
    (job / "staged/published_pages").rmdir()
    with pytest.raises(ValueError, match="目录"):
        restore.activate(data, data.parent / restore.CONFIG, job.name)
    with pytest.raises(ValueError):
        restore.transaction_dir(data, "not-a-task")


def test_material_metadata_survives_restore_and_missing_original_is_rejected(profile):
    from app.knowledge import KnowledgeMetadata
    data, config, _ = profile
    store = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    original = store.source_directory("general") / "lesson.md"
    original.write_text("teacher notes", encoding="utf-8")
    assert store.scan_source("general").added == 1
    material = store.list_files()[0]
    store.update_file_metadata(material.id, KnowledgeMetadata(audience="teacher", grade="高一"))
    store.close()
    content = snapshot()
    name = "knowledge_files/general/lesson.md"
    for replacement in [None, b"another lesson"]:
        with pytest.raises(HTTPException):
            stage(legacy(content, {name: replacement}))
    original.write_text("changed", encoding="utf-8")
    with pytest.raises(HTTPException, match="请核对文件"):
        snapshot()
    job = stage(content)
    restore.activate(data, config, job.name)
    with pytest.raises(RuntimeError, match="标识"):
        restore.confirm(data, "0" * 32)
    restore.confirm(data, job.name)
    assert original.read_text(encoding="utf-8") == "teacher notes"
    store = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    assert store.get_file(material.id).metadata == KnowledgeMetadata(audience="teacher", grade="高一")
    assert store.scan_source("general").unchanged == 1
    assert not store.search("general", "notes")
    store.close()


def test_restore_and_export_size_file_count_limits(profile, monkeypatch):
    data, config, _ = profile
    content = snapshot()
    for key, threshold in [("MAX_RESTORE_FILES", 1), ("MAX_RESTORE_BYTES", len(content) - 1),
                           ("MAX_RESTORE_BYTES", len(content) + 1)]:
        with monkeypatch.context() as m:
            m.setattr(system_ops, key, threshold)
            with pytest.raises(HTTPException):
                stage(content)
            with pytest.raises(HTTPException):
                snapshot()
    assert not list((data / "restores").iterdir())
    config.unlink()
    with pytest.raises(HTTPException, match="缺少配置"):
        snapshot()


def test_restart_prepare_failure_cleans_only_its_own_upload(profile, monkeypatch):
    data, _, _ = profile
    control = SystemControl()

    def fail(action):
        raise OSError("disk unavailable")

    control.bind(lambda _: None, fail)
    monkeypatch.setattr(system, "system_control", control)
    previous = stage(snapshot())
    upload = UploadFile(filename="test.zip", file=BytesIO(snapshot()))
    with pytest.raises(HTTPException) as error:
        asyncio.run(system.admin_restore_backup(upload))
    assert error.value.status_code == 503
    assert control.pending_action is control.restore_id is None
    assert list((data / "restores").iterdir()) == [previous]


def test_snapshot_and_safe_exit_cannot_hide_real_writer_error(profile, monkeypatch):
    data, _, db = profile
    from app.system_control import SystemControl

    def full(*args):
        raise sqlite3.OperationalError("disk full")

    kb = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    control = SystemControl()
    monkeypatch.setattr(state, "system_control", control)
    monkeypatch.setattr(state, "knowledge_store", kb)
    monkeypatch.setattr(db, "_insert_classroom_turn", full)
    monkeypatch.setattr(settings, "portable_mode", False)
    monkeypatch.setattr(settings, "admin_username", "admin")

    async def exercise():
        async with state.lifespan(None):
            db.start_writer()
            db.record_classroom_turn(classroom_instance_id="x", teacher_username="admin", student_session_id="1",
                                     kind="chat", input_content="a", output_content="b", status_code=200, latency_ms=1)
            with pytest.raises(HTTPException):
                snapshot()
            assert db.writer_stats()["failed"] == 1 and "disk full" in db.writer_stats()["last_error"]

    with pytest.raises(RuntimeError, match="不能确认"):
        asyncio.run(exercise())
    assert not control.shutdown_complete and control.shutdown_error
    assert not db.writer_stats()["enabled"]
    assert db.stop_writer()


def test_legacy_class_sessions_survive_database_backup(profile):
    data, config, db = profile
    with pytest.raises(ValueError, match="teacher"):
        db.upsert_teaching_session(session_id="invalid", teacher_username="unknown", title="lesson")
    db.upsert_teaching_session(session_id="class1", teacher_username="admin", title="lesson", access_code="code1")
    assert not db.get_teaching_session() and not db.get_teaching_session(session_id="missing")
    db.set_teaching_session_active("class1", False)
    job = stage(snapshot())
    db.set_teaching_session_active("class1", True)
    restore.activate(data, config, job.name)
    restore.confirm(data, job.name)
    assert db.get_teaching_session(access_code="code1")["is_active"] == 0
    assert db.get_teaching_session(session_id="class1")["title"] == "lesson"
    assert db.list_teaching_sessions()[0]["teacher_username"] == "admin"
    assert db.set_teaching_session_active("missing", True) is None
    assert db.authenticate_teacher("admin", "test-only-credential")
    assert not db.authenticate_teacher("admin", "outdated")


def test_portable_lifespan_commits_exact_task_and_checks_exit(profile, monkeypatch):
    data, config, db = profile
    job = stage(snapshot())
    restore.activate(data, config, job.name)
    control = SystemControl()
    kb = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    monkeypatch.setenv("EDUGATE_RESTORE_ID", job.name)
    monkeypatch.setattr(settings, "portable_mode", True)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_password", "test-only-credential")
    monkeypatch.setattr(state, "system_control", control)
    monkeypatch.setattr(state, "knowledge_store", kb)
    monkeypatch.setattr(state, "classroom_access", state.ClassroomAccess())

    async def run():
        async with state.lifespan(None):
            assert not state.classroom_access.active()
            assert db.writer_stats()["enabled"]
            assert (job / "completed.json").exists()
            assert not (data / "restore-transaction.json").exists()
        assert control.shutdown_complete

    asyncio.run(run())
    assert not restore.rollback(data, config)
    assert not db.writer_stats()["enabled"]


def test_error_during_shutdown_preparation_cannot_show_saved(profile, monkeypatch):
    _, _, db = profile
    control = SystemControl()
    kb = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    monkeypatch.setattr(state, "system_control", control)
    monkeypatch.setattr(state, "knowledge_store", kb)
    monkeypatch.setattr(settings, "portable_mode", False)
    stop = db.stop_writer

    def report_timeout():
        assert stop()
        return False

    monkeypatch.setattr(db, "stop_writer", report_timeout)

    async def run():
        async with state.lifespan(None):
            pass

    with pytest.raises(RuntimeError, match="写入磁盘"):
        asyncio.run(run())
    assert not control.shutdown_complete and control.shutdown_error


def test_legacy_restore_only_uses_current_staged_paths(profile):
    data, config, _ = profile
    kb = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    path = kb.source_directory("general") / "lesson.md"
    path.write_text("test words")
    kb.scan_source("general")
    kb.close()
    with closing(sqlite3.connect(settings.knowledge_db_path)) as conn, conn:
        conn.execute("UPDATE files SET path='E:/previous/knowledge_files/general/lesson.md'")
    job = stage(legacy(snapshot()))
    restore.activate(data, config, job.name)
    kb = KnowledgeStore(settings.knowledge_db_path, settings.knowledge_dir, semantic_enabled=False)
    assert kb.scan_source("general").unchanged == 1
    kb.close()
    restore.confirm(data, job.name)
    with closing(sqlite3.connect(settings.knowledge_db_path)) as conn, conn:
        conn.execute("UPDATE files SET path='other/lesson.md'")
    with pytest.raises(HTTPException, match="请核对文件"):
        snapshot()
