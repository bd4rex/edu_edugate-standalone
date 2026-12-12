"""Portable restore transaction. Keep this module free of app/config imports at boot."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from app.portable import contained_directory, sha256_file, write_json

CONFIG = "config/edugate.env"
DATABASES = ("edugate.sqlite3", "knowledge.sqlite3")
REQUIRED = (CONFIG, "runtime_config.json", "secrets.json", *DATABASES)
COLLECTIONS = ("knowledge_files", "published_pages")
# Old SQLite sidecars and derived indexes must not be applied to restored data.
TARGETS = (*REQUIRED, *COLLECTIONS, "knowledge_index",
           *(name + suffix for name in DATABASES for suffix in ("-wal", "-shm", "-journal")))


def transaction_dir(data: Path, task: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", task):
        raise ValueError("无效的恢复任务")
    return contained_directory(data, data / "restores" / task)


def inventory(root: Path) -> dict[str, str]:
    files = {}
    for path in root.rglob("*"):
        if contained_directory(root, path).is_file():
            files[path.relative_to(root).as_posix()] = sha256_file(path)
    return files


def _targets(data: Path, config: Path) -> dict[str, Path]:
    return {name: config if name == CONFIG else contained_directory(data, data / name) for name in TARGETS}


def rollback(data: Path, config: Path) -> bool:
    """Replay only the undo log after an interrupted/failed swap, never the upload."""
    journal = data / "restore-transaction.json"
    if not journal.exists():
        return False
    record = json.loads(journal.read_text(encoding="utf-8"))
    job = transaction_dir(data, record["id"])
    for name, target in reversed(list(_targets(data, config).items())):
        previous = contained_directory(job, job / "previous" / name)
        if not previous.exists() and name in record["existing"]:
            continue  # Original was never moved, or was already restored.
        if target.exists():
            failed = job / "discarded" / name
            failed.parent.mkdir(parents=True, exist_ok=True)
            os.replace(target, failed)
        if previous.exists():
            os.replace(previous, target)
    journal.replace(job / "rolled-back.json")
    return True


def activate(data: Path, config: Path, task: str) -> None:
    job = transaction_dir(data, task)
    staged = contained_directory(job, job / "staged")
    checked = job / "validated.json"
    expected = json.loads(checked.read_text(encoding="utf-8"))
    if inventory(staged) != expected or any(not (staged / n).is_file() for n in REQUIRED):
        raise ValueError("恢复资料在验证后发生变化，已取消恢复。")
    if any(not (staged / name).is_dir() for name in COLLECTIONS):
        raise ValueError("缺少备份目录，已取消恢复。")
    targets = _targets(data, config)
    config.parent.mkdir(parents=True, exist_ok=True)
    (job / "previous" / "config").mkdir(parents=True)
    checked.replace(job / "claimed.json")
    write_json(data / "restore-transaction.json", {
        "id": task, "existing": [name for name, target in targets.items() if target.exists()],
    })
    try:
        for name, target in targets.items():
            if target.exists():
                os.replace(target, job / "previous" / name)
            if name in REQUIRED or name in COLLECTIONS:
                os.replace(staged / name, target)
    except BaseException:
        rollback(data, config)
        raise


def confirm(data: Path, task: str) -> None:
    journal = data / "restore-transaction.json"
    if json.loads(journal.read_text(encoding="utf-8"))["id"] != task:
        raise RuntimeError("恢复任务标识不匹配")
    journal.replace(transaction_dir(data, task) / "completed.json")
