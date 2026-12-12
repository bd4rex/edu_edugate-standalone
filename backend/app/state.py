from __future__ import annotations

import asyncio
import codecs
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Iterable, Literal

import httpx
from dotenv import set_key
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.portable import instance_id as portable_instance_id
from app import restore
from app.db import BusinessDB, latest_user_preview, now_ms
from app.knowledge import KnowledgeFile, KnowledgeScanResult, KnowledgeSource, KnowledgeStore
from app.litellm_client import LiteLLMClient
from app.observability import LangfuseClient
from app.published_pages import PublishedPageStore
from app.secret_store import SecretStore
from app.security import ClassroomAccess, SessionStore, SlidingWindowRateLimiter, StudentIdentity, StudentSessionStore
from app.system_control import system_control
from app.system_ops import (
    create_backup,
    launcher_log_tail,
    open_app_directory,
    open_local_directory,
    read_advanced_settings,
    remove_backup_file,
    save_restore_archive,
    system_status,
    update_advanced_settings,
)
from starlette.background import BackgroundTask
from app.runtime_config import RuntimeConfig
from app.schemas import (
    ChatRequest,
    ModelBatchImportRequest,
    ModelCatalogItem,
    ModelCatalogPublicItem,
    ModelProviderConnectionRequest,
    ScenarioUpdateRequest,
    TeachingScenario,
)


logger = logging.getLogger(__name__)
client = LiteLLMClient()
knowledge_store = KnowledgeStore(
    settings.knowledge_db_path,
    settings.knowledge_dir,
    max_upload_bytes=settings.max_upload_bytes,
    max_pdf_pages=settings.max_pdf_pages,
    model_dir=settings.knowledge_model_dir,
    index_dir=settings.knowledge_index_dir,
    semantic_enabled=settings.knowledge_semantic_enabled,
)
published_pages = PublishedPageStore(
    settings.published_pages_dir,
    max_upload_bytes=settings.max_upload_bytes,
)
business_db = BusinessDB(
    settings.sqlite_db_path,
    log_max_records=settings.log_max_records,
    classroom_record_retention_days=settings.classroom_record_retention_days,
    classroom_record_max_records=settings.classroom_record_max_records,
    classroom_record_max_content_chars=settings.classroom_record_max_content_chars,
    write_queue_size=settings.db_write_queue_size,
    write_batch_size=settings.db_write_batch_size,
    write_flush_interval_ms=settings.db_write_flush_interval_ms,
    cleanup_interval_seconds=settings.db_cleanup_interval_seconds,
)
secret_store = SecretStore(settings.secret_store_path, mode=settings.secret_store_mode,
                           classroom=settings.deployment_mode == "standalone")
instance_id = portable_instance_id(Path(settings.data_dir))
if settings.deployment_mode == "standalone":
    secret_store.ensure_platform_key(settings.platform_api_key)
runtime_config = RuntimeConfig(settings.runtime_config_path, secret_store=secret_store)
langfuse = LangfuseClient()
sessions = SessionStore(settings.session_ttl_seconds)
_persisted_classroom_token = secret_store.get("system:classroom_token")
classroom_access = ClassroomAccess(_persisted_classroom_token)
if not _persisted_classroom_token:
    secret_store.set("system:classroom_token", classroom_access.token())
student_sessions = StudentSessionStore(settings.student_session_ttl_seconds)
rate_limiter = SlidingWindowRateLimiter()


class ModelConcurrencyLimiter:
    def __init__(self, capacity: int) -> None:
        self.capacity = max(1, capacity)
        self._semaphore = asyncio.Semaphore(self.capacity)
        self._running = 0
        self._waiting = 0

    async def __aenter__(self) -> "ModelConcurrencyLimiter":
        self._waiting += 1
        try:
            await self._semaphore.acquire()
        finally:
            self._waiting -= 1
        self._running += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self._running -= 1
        self._semaphore.release()

    def stats(self) -> dict[str, int]:
        return {
            "running": self._running,
            "waiting": self._waiting,
            "capacity": self.capacity,
        }


model_semaphore = ModelConcurrencyLimiter(settings.model_max_concurrency)

@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    business_db.init()
    business_db.seed_teacher(
        username=settings.admin_username,
        password=settings.admin_password,
        display_name="教师管理员",
        role="admin",
    )
    business_db.start_writer()
    await asyncio.to_thread(knowledge_store.warm_index)
    knowledge_status = await asyncio.to_thread(knowledge_store.status)
    if knowledge_status["outdated_file_count"] or (knowledge_status["model_ready"] and knowledge_status["embedded_count"] < knowledge_status["chunk_count"]):
        knowledge_store.start_job("reindex")
    if settings.portable_mode:
        classroom_access.end()
        if task := os.getenv("EDUGATE_RESTORE_ID"):
            restore.confirm(Path(settings.data_dir), task)
    try:
        yield
    finally:
        try:
            await asyncio.to_thread(knowledge_store.close)
            if not await asyncio.to_thread(business_db.stop_writer):
                raise RuntimeError("课堂记录未能全部写入磁盘")
            write_stats = business_db.writer_stats()
            if write_stats.get("failed", 0) or write_stats.get("dropped", 0):
                raise RuntimeError("部分课堂记录曾写入失败，请检查日志；不能确认全部数据已保存。")
            await asyncio.to_thread(business_db.checkpoint)
            await asyncio.to_thread(knowledge_store.checkpoint)
            await client.close()
        except Exception as error:
            system_control.finish_shutdown(str(error))
            raise
        else:
            system_control.finish_shutdown()
