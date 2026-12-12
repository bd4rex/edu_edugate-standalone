from __future__ import annotations

import ipaddress
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from contextlib import closing
from io import StringIO
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, set_key
from fastapi import HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool

from app import restore
from app.config import settings
from app.network import advertised_ip, local_interfaces
from app.portable import contained_directory, replace_file, sha256_file, write_json


SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "LAN_ADVERTISE_IP": {"type": "str", "default": "", "restart": True},
    "EDUGATE_BACKEND_PORT": {"type": "int", "default": 8000, "min": 1024, "max": 65535, "restart": True},
    "SESSION_TTL_SECONDS": {"type": "int", "default": 28800, "min": 900, "max": 604800, "restart": True},
    "STUDENT_SESSION_TTL_SECONDS": {"type": "int", "default": 28800, "min": 900, "max": 604800, "restart": True},
    "STUDENT_JOIN_RATE_LIMIT_PER_5_MINUTES": {"type": "int", "default": 256, "min": 1, "max": 10000, "restart": True},
    "CLASSROOM_RATE_LIMIT_PER_MINUTE": {"type": "int", "default": 30, "min": 1, "max": 1000, "restart": True},
    "LOGIN_RATE_LIMIT_PER_5_MINUTES": {"type": "int", "default": 10, "min": 1, "max": 100, "restart": True},
    "ALLOW_LAN_ADMIN": {"type": "bool", "default": False, "restart": True},
    "ADMIN_ALLOWED_IPS": {"type": "str", "default": "", "restart": True},
    "MODEL_MAX_CONCURRENCY": {"type": "int", "default": 16, "min": 1, "max": 32, "restart": True},
    "REQUEST_TIMEOUT_SECONDS": {"type": "float", "default": 60, "min": 5, "max": 600, "restart": True},
    "STREAM_READ_TIMEOUT_SECONDS": {"type": "float", "default": 120, "min": 10, "max": 1800, "restart": True},
    "STREAM_HEARTBEAT_SECONDS": {"type": "float", "default": 15, "min": 2, "max": 120, "restart": True},
    "MAX_UPLOAD_BYTES": {"type": "int", "default": 26214400, "min": 1048576, "max": 1073741824, "restart": True},
    "MAX_PDF_PAGES": {"type": "int", "default": 500, "min": 1, "max": 5000, "restart": True},
    "LOG_MAX_RECORDS": {"type": "int", "default": 5000, "min": 100, "max": 100000, "restart": True},
    "LOG_MESSAGE_PREVIEW": {"type": "bool", "default": False, "restart": True},
    "DB_WRITE_QUEUE_SIZE": {"type": "int", "default": 4096, "min": 128, "max": 20000, "restart": True},
    "DB_WRITE_BATCH_SIZE": {"type": "int", "default": 100, "min": 1, "max": 500, "restart": True},
    "DB_WRITE_FLUSH_INTERVAL_MS": {"type": "int", "default": 20, "min": 1, "max": 1000, "restart": True},
    "DB_CLEANUP_INTERVAL_SECONDS": {"type": "int", "default": 300, "min": 10, "max": 3600, "restart": True},
    "PYTHON_RUNNER_ENABLED": {"type": "bool", "default": False, "restart": True},
    "PYTHON_RUNNER_TIMEOUT_SECONDS": {"type": "float", "default": 3, "min": 0.2, "max": 30, "restart": True},
    "PYTHON_RUNNER_MAX_CODE_CHARS": {"type": "int", "default": 6000, "min": 100, "max": 50000, "restart": True},
    "CLASSROOM_RECORDING_ENABLED": {"type": "bool", "default": True, "restart": True},
    "CLASSROOM_RECORD_RETENTION_DAYS": {"type": "int", "default": 30, "min": 1, "max": 365, "restart": True},
    "CLASSROOM_RECORD_MAX_RECORDS": {"type": "int", "default": 20000, "min": 100, "max": 200000, "restart": True},
    "CLASSROOM_RECORD_MAX_CONTENT_CHARS": {"type": "int", "default": 12000, "min": 500, "max": 50000, "restart": True},
    "CORS_ORIGINS": {"type": "str", "default": "", "restart": True},
}

MAX_RESTORE_BYTES = 1024 * 1024 * 1024
MAX_RESTORE_FILES = 10000


def local_ip() -> str:
    return advertised_ip(settings.lan_advertise_ip)


def system_status(*, supervised: bool, started_at: float, platform_key_set: bool) -> dict[str, Any]:
    data_dir = Path(settings.data_dir)
    disk = shutil.disk_usage(data_dir)
    port = int(os.getenv("EDUGATE_BACKEND_PORT", "8000"))
    ip = local_ip()
    return {
        "status": "running",
        "supervised": supervised,
        "pid": os.getpid(),
        "portable_mode": settings.portable_mode,
        "network_notice": os.getenv("EDUGATE_NETWORK_NOTICE", ""),
        "upgrade_supported": os.name == "nt" and os.getenv("EDUGATE_FROZEN") == "true" and supervised,
        "exit_confirmation": os.name == "nt" and supervised,
        "app_dir": settings.app_dir,
        "uptime_seconds": max(0, int(time.time() - started_at)),
        "data_dir": str(data_dir),
        "config_path": settings.config_path,
        "frontend_dir": settings.frontend_dir,
        "port": port,
        "local_ip": ip,
        "lan_interfaces": local_interfaces(),
        "admin_url": f"http://127.0.0.1:{port}/admin.html",
        "lan_base_url": f"http://{ip}:{port}",
        "openai_base_url": f"http://{ip}:{port}/v1",
        "openai_model": "edugate",
        "browser_sdk_url": f"http://{ip}:{port}/assets/edugate-client.js",
        "cors_origins": list(settings.cors_origins),
        "lan_admin_enabled": settings.allow_lan_admin,
        "lan_admin_allowed_ips": list(settings.admin_allowed_ips),
        "disk_free_bytes": disk.free,
        "platform_api_key_set": platform_key_set,
        "python_runner_enabled": settings.python_runner_enabled,
    }


def open_app_directory() -> dict[str, str]:
    return open_local_directory(
        Path(settings.app_dir),
        missing_detail="EduGate application directory does not exist",
    )


def open_local_directory(path: Path, *, missing_detail: str = "Directory does not exist") -> dict[str, str]:
    directory = path.resolve()
    if not directory.is_dir():
        raise HTTPException(status_code=404, detail=missing_detail)
    try:
        if sys.platform == "darwin":
            subprocess.run(
                ["/usr/bin/open", str(directory)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            startfile = getattr(os, "startfile", None)
            if os.name != "nt" or not callable(startfile):
                raise HTTPException(
                    status_code=501,
                    detail="Opening a local directory is not supported on this platform",
                )
            startfile(str(directory))
    except (OSError, subprocess.CalledProcessError) as error:
        raise HTTPException(status_code=500, detail="Could not open the directory") from error
    return {"status": "opened", "path": str(directory)}


def read_advanced_settings() -> dict[str, Any]:
    env_path = Path(settings.config_path)
    values = dotenv_values(env_path)
    output = []
    for key, schema in SETTINGS_SCHEMA.items():
        raw = values.get(key, os.getenv(key))
        value = schema["default"] if raw in {None, ""} else _coerce_value(key, raw, schema)
        output.append({"key": key, "value": value, **schema})
    return {"settings": output, "env_path": str(env_path), "restart_required": True}


def update_advanced_settings(values: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(values) - set(SETTINGS_SCHEMA))
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unsupported settings: {', '.join(unknown)}")
    env_path = Path(settings.config_path)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    normalized = {key: _coerce_value(key, raw, SETTINGS_SCHEMA[key]) for key, raw in values.items()}
    with tempfile.NamedTemporaryFile(dir=env_path.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        if env_path.exists():
            shutil.copy2(env_path, temp)
        for key, value in normalized.items():
            serialized = str(value).lower() if isinstance(value, bool) else str(value)
            set_key(str(temp), key, serialized, quote_mode="never")
        with temp.open("rb+") as handle:
            os.fsync(handle.fileno())
        replace_file(temp, env_path)
    finally:
        temp.unlink(missing_ok=True)
    return {"status": "saved", "values": normalized, "restart_required": True}


def launcher_log_tail(limit: int = 200) -> list[str]:
    path = Path(settings.data_dir) / "launcher.log"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-min(max(limit, 1), 1000) :]


def create_backup() -> Path:
    from app import state

    writer = state.business_db
    flushed = writer.flush_writes()
    stats = writer.writer_stats()
    if not flushed or stats["failed"] or stats["dropped"]:
        raise HTTPException(503, "课堂记录尚未全部写入。请检查存储空间与运行日志，未生成备份。")
    folder = Path(tempfile.mkdtemp(prefix="edugate-backup-"))
    try:
        uri = Path(settings.knowledge_db_path).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as monitor:
            before = _backup_state(monitor)
            archive = _write_backup(folder)
            if before != _backup_state(monitor):
                raise HTTPException(409, "备份期间配置、课件或教材发生了变化。请等处理完成后重新备份。")
            return archive
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _backup_members() -> dict[str, Path]:
    data_dir = Path(settings.data_dir)
    files = {restore.CONFIG: Path(settings.config_path),
             "runtime_config.json": data_dir / "runtime_config.json", "secrets.json": data_dir / "secrets.json"}
    for name, directory in zip(restore.COLLECTIONS, (settings.knowledge_dir, settings.published_pages_dir)):
        root = Path(directory).resolve()
        for path in root.rglob("*"):
            if contained_directory(root, path).is_file():
                files[name + "/" + path.relative_to(root).as_posix()] = path
    if any(not path.is_file() for path in files.values()):
        raise HTTPException(409, "缺少配置、密钥或资料文件，无法生成完整备份。")
    return files


def _backup_state(monitor: sqlite3.Connection) -> tuple:
    revision = monitor.execute("PRAGMA data_version").fetchone()
    return revision, {name: (st.st_ino, st.st_size, st.st_mtime_ns)
                      for name, path in _backup_members().items() for st in (path.stat(),)}


def _write_backup(folder: Path) -> Path:
    archive_path = folder / f"EduGate-backup-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    files = _backup_members()
    for name, source_path in zip(restore.DATABASES, (settings.sqlite_db_path, settings.knowledge_db_path)):
        snapshot = folder / name
        with closing(sqlite3.connect(Path(source_path).as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
            if name == "knowledge.sqlite3":
                try:
                    _check_materials(target, Path(settings.knowledge_dir))
                except ValueError as error:
                    raise HTTPException(409, "部分教材缺失或已变更，请核对文件并扫描同步后重新备份。") from error
        files[name] = snapshot

    collections = {name: sum(key.startswith(name + "/") for key in files) for name in restore.COLLECTIONS}
    if len(files) >= MAX_RESTORE_FILES or sum(p.stat().st_size for p in files.values()) > MAX_RESTORE_BYTES:
        raise HTTPException(413, "备份超出恢复容量，请安全退出后复制整个便携目录。")
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        hashes = {}
        for name, path in files.items():
            hashes[name] = sha256_file(path)
            archive.write(path, name)
        archive.writestr("backup-info.json", json.dumps({
            "version": 4, "portable": settings.portable_mode, "created_at": time.time(),
            "collections": collections, "sha256": hashes,
        }, ensure_ascii=False))
        if sum(item.file_size for item in archive.infolist()) > MAX_RESTORE_BYTES:
            raise HTTPException(413, "备份过大，请安全退出后复制整个便携目录。")
    if archive_path.stat().st_size > MAX_RESTORE_BYTES:
        raise HTTPException(413, "备份过大，请安全退出后复制整个便携目录。")
    return archive_path


async def save_restore_archive(upload: UploadFile) -> Path:
    job = restore.transaction_dir(Path(settings.data_dir), uuid.uuid4().hex)
    job.mkdir(parents=True)
    archive = job / "upload.zip"
    try:
        size = 0
        with archive.open("xb") as handle:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_RESTORE_BYTES:
                    raise HTTPException(status_code=413, detail="备份超过 1 GB 上限")
                handle.write(chunk)
        await run_in_threadpool(_validate_backup, archive)
        archive.unlink()
        return job
    except BaseException:
        shutil.rmtree(job, ignore_errors=True)
        raise


def remove_backup_file(path: Path) -> None:
    shutil.rmtree(path.parent, ignore_errors=True)


def _validate_backup(path: Path) -> None:
    staged = path.parent / "staged"
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_RESTORE_FILES:
                raise HTTPException(400, "Backup contains too many files")
            if sum(m.file_size for m in members) > MAX_RESTORE_BYTES:
                raise HTTPException(400, "Expanded backup exceeds 1 GB")
            seen = set()
            for member in members:
                name = member.filename
                parts = name.split("/")
                if ("\\" in name or any(not part or part in {".", ".."} or ":" in part
                        or part.endswith((" ", ".")) for part in parts) or name.casefold() in seen):
                    raise HTTPException(400, f"Unsafe backup path: {name}")
                seen.add(name.casefold())
                if name not in (*restore.REQUIRED, ".env", "backup-info.json") and not (
                        parts[0] in restore.COLLECTIONS and len(parts) > 1):
                    raise HTTPException(400, f"Unsupported backup entry: {name}")
            info = json.loads(archive.read("backup-info.json"))
            if not isinstance(info, dict) or info.get("version") not in (3, 4):
                raise ValueError("unsupported format")
            for name in restore.COLLECTIONS:
                (staged / name).mkdir(parents=True)
            for member in members:
                if member.filename == "backup-info.json":
                    continue
                name = restore.CONFIG if member.filename == ".env" else member.filename
                target = contained_directory(staged, staged / name)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
        hashes = restore.inventory(staged)
        if not set(restore.REQUIRED).issubset(hashes):
            raise ValueError("incomplete backup")
        if info["version"] == 4:
            counts = {n: sum(k.startswith(n + "/") for k in hashes) for n in restore.COLLECTIONS}
            if counts != info.get("collections") or hashes != info.get("sha256"):
                raise ValueError("manifest mismatch")
        _validate_restored_files(staged)
        write_json(path.parent / "validated.json", hashes)
    except (zipfile.BadZipFile, ValueError, KeyError, TypeError, RuntimeError, OSError, sqlite3.Error) as error:
        raise HTTPException(400, "备份不完整、已损坏或格式不兼容。请使用原程序导出的完整备份。") from error


def _validate_restored_files(staged: Path) -> None:
    from app.schemas import RuntimeConfigData
    from app.secret_store import SecretStore
    from app.published_pages import PAGE_ID_PATTERN
    from dotenv.parser import parse_stream

    text = (staged / restore.CONFIG).read_text(encoding="utf-8")
    if not text.strip() or any(binding.error for binding in parse_stream(StringIO(text))):
        raise ValueError("invalid settings")
    values = dotenv_values(stream=StringIO(text), interpolate=False)
    for key in values.keys() & SETTINGS_SCHEMA.keys():
        _coerce_value(key, values[key], SETTINGS_SCHEMA[key])
    if int(values.get("KNOWLEDGE_SEARCH_LIMIT", "5")) < 1:
        raise ValueError("invalid retrieval limit")
    raw = json.loads((staged / "runtime_config.json").read_bytes())
    if not isinstance(raw, dict) or "default" not in raw.get("scenarios", {}):
        raise ValueError("missing classroom")
    raw.pop("teacher_policies", None)
    RuntimeConfigData.model_validate(raw)
    secrets, portable = SecretStore.validate_payload(json.loads((staged / "secrets.json").read_bytes()))
    if "system:platform_api_key" not in secrets or not secrets.get("system:classroom_token"):
        raise ValueError("missing system keys")
    if not portable:
        from app.secret_store import _unprotect
        for value in secrets.values():
            if value:
                _unprotect(value).decode("utf-8")

    for name, tables in zip(restore.DATABASES,
                            ({"edugate_teachers", "classroom_runs", "classroom_turns"}, {"files", "sources", "chunks"})):
        with closing(sqlite3.connect((staged / name).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",) or db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("damaged database")
            if not tables.issubset({r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}):
                raise ValueError("missing tables")
            if name == "edugate.sqlite3":
                if not db.execute("SELECT 1 FROM edugate_teachers WHERE username=? AND role='admin' AND is_active=1",
                                  (values.get("ADMIN_USERNAME", "admin"),)).fetchone():
                    raise ValueError("missing teacher")
            else:
                from app.knowledge import KnowledgeMetadata
                columns = {row[1] for row in db.execute("PRAGMA table_info(files)")}
                if "metadata_json" in columns:
                    for row in db.execute("SELECT metadata_json FROM files"):
                        KnowledgeMetadata.model_validate_json(row[0])
                _check_materials(db, staged / "knowledge_files")
    index = staged / "published_pages/index.json"
    if index.exists():
        pages = json.loads(index.read_bytes())
        if not isinstance(pages, dict) or not isinstance(pages.get("pages"), list):
            raise ValueError("invalid page index")
        ids = set()
        for page in pages["pages"]:
            if not isinstance(page, dict) or not PAGE_ID_PATTERN.fullmatch(page["id"]):
                raise ValueError("invalid page")
            ids.add(page["id"])
            if not (index.parent / page["id"] / "index.html").is_file():
                raise ValueError("missing page")
        if pages.get("active_page_id") not in ids | {None}:
            raise ValueError("missing active page")


def _check_materials(db: sqlite3.Connection, root: Path) -> None:
    from pathlib import PurePosixPath, PureWindowsPath
    for source, filename, path, digest, error in db.execute(
            "SELECT source_id,filename,path,content_hash,index_error FROM files"):
        relative = PurePosixPath(path.replace("\\", "/"))
        if relative.is_absolute() or PureWindowsPath(path).is_absolute():
            # Resolve a pre-portable absolute path only against this staged backup.
            relative = PurePosixPath(source, filename.replace("\\", "/"))
        if (len(relative.parts) < 2 or relative.parts[0] != source or ".." in relative.parts
                or any(":" in part for part in relative.parts)):
            raise ValueError("missing or misplaced knowledge file")
        original = contained_directory(root, root.joinpath(*relative.parts))
        if not original.is_file() or (digest and not error and sha256_file(original) != digest):
            raise ValueError("missing or changed knowledge file")


def _coerce_value(key: str, raw: Any, schema: dict[str, Any]) -> Any:
    kind = schema["type"]
    try:
        if kind == "bool":
            if isinstance(raw, bool):
                value = raw
            elif str(raw).lower() in {"1", "true", "yes", "on"}:
                value = True
            elif str(raw).lower() in {"0", "false", "no", "off"}:
                value = False
            else:
                raise ValueError
        elif kind == "int":
            value = int(raw)
        elif kind == "float":
            value = float(raw)
            if not math.isfinite(value):
                raise ValueError
        else:
            value = str(raw).strip()
            if any(c in value for c in "\r\n\0"):
                raise ValueError
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=f"Invalid value for {key}") from error
    if "min" in schema and value < schema["min"]:
        raise HTTPException(status_code=400, detail=f"{key} must be at least {schema['min']}")
    if "max" in schema and value > schema["max"]:
        raise HTTPException(status_code=400, detail=f"{key} must be at most {schema['max']}")
    if key == "ADMIN_ALLOWED_IPS":
        try:
            value = ",".join(
                str(ipaddress.ip_address(item.strip()))
                for item in value.split(",")
                if item.strip()
            )
        except ValueError as error:
            raise HTTPException(
                status_code=400,
                detail="ADMIN_ALLOWED_IPS must contain exact IPv4 or IPv6 addresses separated by commas",
            ) from error
    if key == "LAN_ADVERTISE_IP" and value:
        try:
            address = ipaddress.IPv4Address(value)
            if address.is_unspecified or address.is_multicast or address.is_reserved:
                raise ValueError
            value = str(address)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="LAN_ADVERTISE_IP must be a usable IPv4 address") from error
    return value
