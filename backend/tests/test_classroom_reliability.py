from __future__ import annotations

import asyncio
import json
import threading
import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from app import chat_service, state, system_ops
from app.knowledge import KnowledgeMetadata, KnowledgeScope
from app.knowledge_policy import KnowledgePolicy, BlockedTopic
from app.routers import chat
from app.runtime_config import RuntimeConfig
from app.schemas import ScenarioUpdateRequest, ModelCatalogItem
from app.secret_store import SecretStore
from test_knowledge_hybrid import api_client, store, add_text


def test_same_link_new_class_and_old_tab_are_separate(api_client):
    client, teacher, _ = api_client
    fixed = client.get("/admin/classroom", headers=teacher).json()["class_token"]

    def join():
        return client.post("/classroom/join", headers={"X-Class-Token": fixed}, json={"device_id": "desk"}).json()

    a = join()
    headers = {"X-Student-Token": a["student_token"]}
    for _ in range(2):
        assert client.get("/classroom/session", headers=headers).json()["classroom_id"] == a["classroom_id"]
    client.post("/admin/classroom/end", headers=teacher).raise_for_status()
    assert client.get("/classroom/session", headers=headers).status_code == 401
    client.post("/admin/classroom/start", headers=teacher).raise_for_status()
    b = join()
    assert b["instance_id"] == a["instance_id"]
    assert a["classroom_id"] != b["classroom_id"] and a["student_session_id"] != b["student_session_id"]
    assert client.get("/classroom/session", headers=headers).status_code == 401


@pytest.mark.parametrize("audience", ["student", "teacher"])
def test_rename_preserves_identity_scope_and_metadata(store, audience):
    item = add_text(store, "reference.md", "# 网络\n色阶标定练习")
    metadata = KnowledgeMetadata(grade="高二", term="下", edition="2026", audience=audience)
    store.update_file_metadata(item.id, metadata)
    folder = store.source_directory("general")
    (folder / "新章节").mkdir()
    (folder / "reference.md").rename(folder / "新章节/改名.md")
    scan = store.scan_source("general")
    assert scan.updated == 1 and not scan.removed and not scan.added
    saved = store.get_file(item.id)
    assert saved.metadata == metadata and saved.filename == "新章节/改名.md"
    hits = store.search("general", "色阶标定", scope=KnowledgeScope(file_ids=[item.id]))
    assert bool(hits) == (audience == "student")


@pytest.mark.parametrize("action", ["copy", "edited_move", "ambiguous", "cross_source"])
def test_uncertain_files_need_explicit_release(store, action):
    text = "示例色阶标定练习"
    item = add_text(store, "private.md", text)
    store.update_file_metadata(item.id, KnowledgeMetadata(audience="teacher"))
    folder = store.source_directory("general")
    source = "general"
    if action == "cross_source":
        source = "other"
        store.upsert_source(source, "另一个知识库")
        (folder / "private.md").rename(store.source_directory(source) / "new.md")
        store.scan_source("general")
    else:
        if action != "copy":
            (folder / "private.md").unlink()
        (folder / "new.md").write_text(text + ("更新" if action == "edited_move" else ""), encoding="utf-8")
        if action == "ambiguous":
            (folder / "other.md").write_text(text, encoding="utf-8")
    scan = store.scan_source(source)
    assert scan.review_required and not store.search(source, "色阶标定")
    new = next(f for f in store.list_files(source) if f.filename == "new.md")
    assert new.metadata.audience == "teacher"
    store.update_file_metadata(new.id, KnowledgeMetadata(audience="student"))
    assert [hit.file_id for hit in store.search(source, "色阶标定")] == [new.id]


def test_credential_read_error_and_write_failure_are_non_destructive(tmp_path, monkeypatch):
    path = tmp_path / "secrets.json"
    store = SecretStore(str(path), mode="portable")
    store.set("model:item", "sample-key")
    store.set("system:platform_api_key", "")
    before = path.read_bytes()
    with monkeypatch.context() as m:
        def unavailable(*args, **kwargs):
            raise PermissionError("temporarily offline")
        m.setattr(Path, "read_text", unavailable)
        with pytest.raises(RuntimeError, match="原文件"):
            SecretStore(str(path), mode="portable")
        m.setattr(os, "replace", unavailable)
        with pytest.raises(PermissionError):
            store.set("model:item", "new")
        assert store.get("model:item") == "sample-key"
    reopened = SecretStore(str(path), mode="portable")
    reopened.ensure_platform_key("fallback")
    assert path.read_bytes() == before
    assert not reopened.get("system:platform_api_key", default="fallback")
    with pytest.raises(RuntimeError, match="课堂令牌"):
        SecretStore(str(path), mode="portable", classroom=True)
    assert path.read_bytes() == before


def test_policy_and_scenario_failed_save_leave_live_snapshot_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "runtime_config.json"
    config = RuntimeConfig(str(path), secret_store=SecretStore(str(tmp_path / "keys.json"), mode="portable"))
    config.update_knowledge_policy(KnowledgePolicy(topics=[BlockedTopic(label="游戏")]))
    before = path.read_bytes()
    def busy(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(config, "save", busy)
    with pytest.raises(OSError):
        config.update_knowledge_policy(KnowledgePolicy(enabled=False))
    with pytest.raises(OSError):
        config.update_scenario("default", ScenarioUpdateRequest(ai_enabled=False))
    assert config.data.knowledge_policy.active and config.get_scenario("default").ai_enabled
    assert path.read_bytes() == before


def test_settings_reject_entire_batch_and_preserve_unrelated_fields(tmp_path, monkeypatch):
    env = tmp_path / "edugate.env"
    env.write_text("EDUGATE_BACKEND_PORT=8000\nADMIN_USERNAME=teacher\n", encoding="utf-8")
    monkeypatch.setattr(system_ops.settings, "config_path", str(env))
    before = env.read_bytes()
    with pytest.raises(HTTPException):
        system_ops.update_advanced_settings({"EDUGATE_BACKEND_PORT": 8123, "MODEL_MAX_CONCURRENCY": 33})
    assert env.read_bytes() == before
    system_ops.update_advanced_settings({"EDUGATE_BACKEND_PORT": 8123})
    assert "8123" in env.read_text() and "ADMIN_USERNAME=teacher" in env.read_text()


def test_missing_scope_items_do_not_block_strategy_or_broaden_scope(api_client, store):
    client, teacher, _ = api_client
    first = add_text(store, "A.txt", "alpha original")
    add_text(store, "B.txt", "bravo second")
    uri = "/config/scenarios/default"
    selection = {"knowledge_source_id": "general", "knowledge_scope": {"file_ids": [first.id]}}
    client.put(uri, headers=teacher, json=selection).raise_for_status()
    store.update_file_metadata(first.id, KnowledgeMetadata(audience="teacher"))
    saved = client.put(uri, headers=teacher, json={"system_prompt": "请引导思考"})
    saved.raise_for_status()
    assert saved.json()["knowledge_scope"]["file_ids"] == [first.id]
    assert not store.search("general", "bravo", scope=KnowledgeScope(**saved.json()["knowledge_scope"]))
    assert client.put(uri, headers=teacher, json=selection).status_code == 400


@pytest.mark.parametrize("route", ["/chat", "/chat/stream", "/admin/classroom/trial", "/v1/chat/completions"])
@pytest.mark.parametrize("change", ["teacher", "scope", "replace", "rule"])
def test_revocation_during_generation_removes_answer_and_references(api_client, store, monkeypatch, route, change):
    client, teacher, student = api_client
    first = add_text(store, "chapter.txt", "不可发出的参考段落 IPv6 地址")
    client.put("/config/scenarios/default", headers=teacher,
               json={"knowledge_source_id":"general", "knowledge_strict":False}).raise_for_status()
    monkeypatch.setattr("app.dependencies.effective_platform_key", lambda:"fixture-only")
    def mutate():
        if change == "teacher":
            store.update_file_metadata(first.id, KnowledgeMetadata(audience="teacher"))
        elif change == "rule":
            state.runtime_config.update_knowledge_policy(KnowledgePolicy(topics=[BlockedTopic(label="测试规则")]))
        elif change == "replace":
            add_text(store, "chapter.txt", "后来的版本")
        else:
            state.runtime_config.update_scenario("default", ScenarioUpdateRequest(knowledge_scope=KnowledgeScope(grade="高一")))

    async def completion(payload):
        mutate()
        return {"choices":[{"message":{"content":"不可发出的回答"}}]}

    async def stream(payload):
        yield 'data: {"choices":[{"delta":{"content":"不可发出的回答"}}]}\n\n'.encode()
        mutate()
        yield b"data: [DONE]\n\n"

    monkeypatch.setattr(chat, "_chat_completion", completion)
    monkeypatch.setattr(chat, "_stream_with_errors", stream)
    headers = {"Authorization":"Bearer fixture-only"} if route.startswith("/v1") else teacher if "trial" in route else student
    response = client.post(route, headers=headers, json={"messages":[{"role":"user","content":"IPv6"}]})
    assert "不可发出" not in response.text
    if route.endswith("stream"):
        assert "event: error" in response.text and "409" in response.text and "[DONE]" not in response.text
    else:
        assert response.status_code == 409


def test_trial_differentiates_question_and_retrieved_file(api_client, store, monkeypatch):
    client, teacher, _ = api_client
    add_text(store, "课堂游戏道具清单.md", "IPv6 有 128 位。")
    client.put("/config/scenarios/default", headers=teacher, json={"knowledge_source_id":"general"}).raise_for_status()
    client.put("/knowledge/policy", headers=teacher, json={"topics":[{"label":"游戏"}]}).raise_for_status()
    async def classify(payload):
        assert json.loads(payload["messages"][-1]["content"])["kind"] == "question"
        return {"choices":[{"message":{"content":'{"blocked":false,"topic":""}'}}]}
    monkeypatch.setattr(chat_service, "_chat_completion", classify)
    data = client.post("/admin/classroom/trial", headers=teacher,
                       json={"messages":[{"role":"user","content":"请解释 IPv6。"}]}).json()["edugate_trial"]
    assert data["question_policy"] == "allowed" and not data["question_topic"]
    assert data["filtered_sources"] == 1 and data["filtered_topic"] == "游戏"
    assert not data["generation_requested"] and data["answer_policy"] == "not_checked"


def test_records_over_2000_are_pageable_and_filtered_first(api_client):
    client, teacher, _ = api_client
    db = state.business_db
    run = db.record_classroom_turn(classroom_instance_id=state.classroom_access.classroom_id(),
        teacher_username=state.settings.admin_username, student_session_id="a", kind="chat",
        input_content="first", output_content="test", status_code=200, latency_ms=1)
    assert db.flush_writes()
    with db._connect() as con:
        con.executemany("""INSERT INTO classroom_turns
            (classroom_run_id,student_session_id,kind,input_content,status_code)
            VALUES (?,?,?,?,200)""", [(run, "a", "chat", str(i)) for i in range(2,2001)] + [(run,"b","python","last")])
    url = "/admin/classroom-records/" + run
    first = client.get(url, headers=teacher, params={"limit":2000}).json()
    assert first["total"] == 2001 and len(first["turns"]) == 2000 and len(first["devices"]) == 2
    second = client.get(url, headers=teacher, params={"after_id":first["next_after_id"]}).json()
    assert len(second["turns"]) == 1 and second["turns"][0]["input_content"] == "last" and not second["next_after_id"]
    filtered = client.get(url, headers=teacher, params={"kind":"python","student_session_id":"b","limit":1}).json()
    assert filtered["total"] == 1 and filtered["turns"] == second["turns"]
    db.delete_classroom_record(run,teacher_username=state.settings.admin_username)


def test_strict_greeting_does_not_swallow_question(api_client, store, monkeypatch):
    client, teacher, _ = api_client
    add_text(store, "network.md", "IPv6地址长度是128位。")
    client.put("/config/scenarios/default",headers=teacher,json={"knowledge_source_id":"general","knowledge_strict":True}).raise_for_status()
    async def completion(payload):
        return {"choices":[{"message":{"content":'{"supported":true,"evidence":[{"id":"K1","quote":"IPv6地址长度是128位"}]}'}}]}
    async def answer(payload):
        return {"choices":[{"message":{"content":"128位"}}]}
    monkeypatch.setattr(chat_service,"_chat_completion",completion)
    monkeypatch.setattr(chat,"_chat_completion",answer)
    def ask(text):
        return client.post("/admin/classroom/trial", headers=teacher,json={"messages":[{"role":"user","content":text}]}).json()["edugate_trial"]
    assert ask("你好，IPv6有几位？")["answer"] == "128位"
    assert ask("你好！")["final_decision"] == "local_reply"


def test_removed_default_does_not_reappear_with_packaged_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(state.settings, "upstream_base_url", "https://model.example/v1")
    path = tmp_path / "runtime_config.json"
    secret = SecretStore(str(tmp_path / "secrets.json"), mode="portable")
    config = RuntimeConfig(str(path), secret_store=secret)
    item = state.settings.default_model
    assert item in config.data.model_catalog
    config.upsert_model(ModelCatalogItem(id="replacement",name="Replacement",base_url="https://replacement.example"))
    config.delete_model(item, replacement_model_id="replacement")
    reloaded = RuntimeConfig(str(path), secret_store=secret)
    assert reloaded.get_scenario("default").model == "replacement"
    assert item not in reloaded.data.model_catalog


@pytest.mark.parametrize("key,value", [
    ("MODEL_MAX_CONCURRENCY", 0), ("SESSION_TTL_SECONDS", "abc"), ("REQUEST_TIMEOUT_SECONDS", "nan"),
    ("STREAM_READ_TIMEOUT_SECONDS", float("inf")), ("ALLOW_LAN_ADMIN", "maybe"),
    ("CORS_ORIGINS", "https://class.test\nFIRST=value"), ("ADMIN_ALLOWED_IPS", "invalid"),
    ("LAN_ADVERTISE_IP", "224.0.0.1"), ("NOT_SUPPORTED", "value"),
])
def test_advanced_settings_validation_does_not_create_partial_files(tmp_path, monkeypatch, key, value):
    config = tmp_path / "config"
    monkeypatch.setattr(system_ops.settings, "config_path", str(config))
    with pytest.raises(HTTPException) as error:
        system_ops.update_advanced_settings({"EDUGATE_BACKEND_PORT": 9000, key: value})
    assert error.value.status_code == 400 and not config.exists()


def test_advanced_settings_preserve_clear_and_atomic_replace(tmp_path, monkeypatch):
    config = tmp_path / "config"
    monkeypatch.setattr(system_ops.settings, "config_path", str(config))
    monkeypatch.setenv("LAN_ADVERTISE_IP", "192.168.0.200")
    system_ops.update_advanced_settings({"LAN_ADVERTISE_IP": "192.168.0.100", "ADMIN_ALLOWED_IPS": "127.0.0.1, ::1",
                                         "ALLOW_LAN_ADMIN": "off", "REQUEST_TIMEOUT_SECONDS": 90.5})
    system_ops.update_advanced_settings({"LAN_ADVERTISE_IP": "", "PYTHON_RUNNER_ENABLED": "on"})
    values = {row["key"]: row["value"] for row in system_ops.read_advanced_settings()["settings"]}
    assert values["LAN_ADVERTISE_IP"] == "" and values["ADMIN_ALLOWED_IPS"] == "127.0.0.1,::1"
    assert not values["ALLOW_LAN_ADMIN"] and values["PYTHON_RUNNER_ENABLED"]
    before = config.read_bytes()

    def fail(*args):
        raise PermissionError()

    monkeypatch.setattr(system_ops.os, "replace", fail)
    with pytest.raises(PermissionError):
        system_ops.update_advanced_settings({"EDUGATE_BACKEND_PORT": 9001})
    assert config.read_bytes() == before and list(tmp_path.iterdir()) == [config]


def test_background_scan_waits_for_jobs_and_reports_unavailable_materials(store, monkeypatch):
    folder = store.source_directory("general")
    item = add_text(store, "lesson.txt", "known facts")
    store.update_file_metadata(item.id, KnowledgeMetadata(audience="teacher"))
    started, proceed = threading.Event(), threading.Event()

    def offline_prepare():
        started.set()
        assert proceed.wait(10)

    monkeypatch.setattr(store.embeddings, "prepare", offline_prepare)
    with pytest.raises(HTTPException):
        store.start_job("unknown")
    store.start_job("prepare")
    try:
        assert started.wait(10)
        assert store.status()["job"]["status"] == "running"
        with pytest.raises(HTTPException, match="正在进行"):
            store.start_job("scan", "general")
    finally:
        proceed.set()
        store.close()
    assert store.status()["job"]["status"] == "completed"
    assert store.get_file(item.id).metadata.audience == "teacher"
    (folder / "lesson.txt").write_bytes(b"")
    (folder / "notes.bin").write_bytes(b"skip")
    store.start_job("reindex", "general")
    store.close()
    status = store.status()
    assert status["job"]["status"] == "failed" and status["file_error_count"] == 1
    assert not store.search("general", "facts")
    assert store.scan_source("general").skipped == 1

    def disconnected(path, *, onerror, **options):
        onerror(PermissionError("disconnected"))

    with monkeypatch.context() as m:
        m.setattr(os, "walk", disconnected)
        store.start_job("scan")
        store.close()
    assert store.status()["job"]["status"] == "failed"
    assert store.get_file(item.id).metadata.audience == "teacher"
    (folder / "lesson.txt").write_text("new facts", encoding="utf-8")
    assert store.scan_source("general").updated == 1
    assert not store.search("general", "facts")
    assert store.status()["file_error_count"] == 0


def test_ambiguous_identity_does_not_inherit_student_access(store):
    student = add_text(store, "student.txt", "old class exercise")
    private = add_text(store, "answer.txt", "old class exercise")
    store.update_file_metadata(private.id, KnowledgeMetadata(audience="teacher"))
    folder = store.source_directory("general")
    (folder / "answer.txt").rename(folder / "new.txt")
    assert store.scan_source("general").review_required == 1
    assert [h.file_id for h in store.search("general", "exercise")] == [student.id]
    assert next(f for f in store.list_files() if f.filename == "new.txt").metadata.audience == "teacher"


def test_citation_revalidation_rejects_wrong_versions_and_filters(store):
    item = add_text(store, "lesson.md", "# Chapter\nunique fact")
    scope = KnowledgeScope(file_ids=[item.id], chapter="Chapter")
    result = store.search_details("general", "unique", scope=scope)
    hit = result.hits[0]
    store.validate_scope("general", scope)
    store.update_file_metadata(item.id, KnowledgeMetadata(grade="Grade A"))
    store.verify_hits(result, "general", scope)
    for wrong in [KnowledgeScope(grade="Grade B"), KnowledgeScope(chapter="Second")]:
        with pytest.raises(HTTPException):
            store.citation(hit.chunk_id, "general", wrong)
    with pytest.raises(HTTPException, match="教材版本"):
        store.citation(hit.chunk_id, "general", scope, content_hash="old")
    with pytest.raises(HTTPException):
        store.validate_scope(None, scope)
    with pytest.raises(HTTPException):
        store.validate_scope("general", KnowledgeScope(file_ids=["missing"]))
    with pytest.raises(HTTPException):
        store.search_details("general", "unique", mode="vector")
    with pytest.raises(HTTPException):
        store.search_details("general", "unique", mode="invalid")
    assert not store.search("general", "  ")
    with pytest.raises(HTTPException):
        store.delete_source("general")
    with pytest.raises(HTTPException):
        store.delete_file("missing")
    assert store.get_file(item.id).content_hash == hit.content_hash


@pytest.mark.parametrize("ending", ["abrupt", "provider-error", "done"])
def test_only_completed_guarded_streams_release_citations(api_client, store, monkeypatch, ending):
    client, teacher, student = api_client
    add_text(store, "chapter.txt", "IPv6 课程资料")
    client.put("/config/scenarios/default", headers=teacher,
               json={"knowledge_source_id": "general", "knowledge_strict": False}).raise_for_status()

    async def stream(payload):
        yield b": edugate-keep-alive\n\n"
        yield b'data: {"choices":[{"delta":{"content":"draft"}}]}\n\n'
        if ending == "done":
            yield b"data: [DO"
            yield b"NE]\r\n\r\n"
            raise AssertionError("the completion marker should close the upstream")
        if ending == "provider-error":
            yield b'event: error\ndata: {"status_code":502}\n\n'

    monkeypatch.setattr(chat, "_stream_with_errors", stream)
    response = client.post("/chat/stream", headers=student, json={"messages":[{"role":"user","content":"IPv6"}]})
    if ending == "done":
        assert "event: knowledge" in response.text and "draft" in response.text and "[DONE]" in response.text
    else:
        assert "event: error" in response.text and "502" in response.text
        assert "event: knowledge" not in response.text and "draft" not in response.text


def test_failed_upload_leaves_only_original_and_preserves_audience(store):
    from fastapi import UploadFile
    from io import BytesIO

    item = add_text(store, "lesson.txt", "answer sheet")
    store.update_file_metadata(item.id, KnowledgeMetadata(audience="teacher"))
    for name, data in [("lesson.txt", b""), ("invalid.bin", b"unsupported")]:
        with pytest.raises(HTTPException):
            asyncio.run(store.add_file("general", UploadFile(file=BytesIO(data), filename=name)))
    assert [p.name for p in store.source_directory("general").iterdir()] == ["lesson.txt"]
    assert store.get_file(item.id).metadata.audience == "teacher"


@pytest.mark.parametrize("blocked_attempts", [1, 20])
def test_transient_and_persistent_windows_file_locks(tmp_path, monkeypatch, blocked_attempts):
    path = tmp_path / "runtime_config.json"
    config = RuntimeConfig(str(path), secret_store=SecretStore(str(tmp_path / "keys.json"), mode="portable"))
    config.update_knowledge_policy(KnowledgePolicy(topics=[BlockedTopic(label="示例话题")]))
    original = path.read_bytes()
    replace = os.replace
    calls = []

    def sharing_violation(src, dst):
        calls.append(dst)
        if len(calls) <= blocked_attempts:
            error = PermissionError("file in use")
            error.winerror = 5
            raise error
        replace(src, dst)

    monkeypatch.setattr(os, "replace", sharing_violation)
    if blocked_attempts == 1:
        config.update_knowledge_policy(KnowledgePolicy(enabled=False))
        assert len(calls) == 2 and path.read_bytes() != original
        assert not config.data.knowledge_policy.active
    else:
        with pytest.raises(PermissionError):
            config.update_knowledge_policy(KnowledgePolicy(enabled=False))
        assert 1 < len(calls) < blocked_attempts
        assert config.data.knowledge_policy.active and path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))
