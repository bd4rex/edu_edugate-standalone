from __future__ import annotations

import json
import os
import shutil
import pytest
from pathlib import Path

from app.secret_store import SecretStore


def test_portable_secret_store_survives_copying_the_folder(tmp_path: Path) -> None:
    original = tmp_path / "original" / "data" / "secrets.json"
    copied = tmp_path / "copied" / "data" / "secrets.json"
    store = SecretStore(str(original), mode="portable")
    store.set("model:deepseek", "sk-portable-classroom")

    payload = json.loads(original.read_text(encoding="utf-8"))
    assert payload["format"] == "portable-plain-v1"
    assert payload["secrets"]["model:deepseek"] == "sk-portable-classroom"
    if os.name != "nt":
        assert original.stat().st_mode & 0o777 == 0o600

    copied.parent.mkdir(parents=True)
    shutil.copy2(original, copied)
    assert SecretStore(str(copied), mode="portable").get("model:deepseek") == "sk-portable-classroom"


def test_portable_secret_store_preserves_malformed_top_level_data(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(RuntimeError, match="密钥文件"):
        SecretStore(str(path), mode="portable")
    assert path.read_text() == "[]"


def test_portable_secret_store_has_and_delete_lifecycle(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    store = SecretStore(str(path), mode="portable")

    assert store.get(None) is None
    assert store.has("model:test") is False
    store.set("model:test", "temporary-secret")
    assert store.has("model:test") is True
    store.delete(None)
    store.delete("missing")
    store.delete("model:test")

    assert store.has("model:test") is False
    assert store.get("model:test") is None


def test_portable_secret_store_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    path.write_text("{invalid", encoding="utf-8")

    with pytest.raises(RuntimeError, match="密钥文件"):
        SecretStore(str(path), mode="portable")
    assert path.read_text() == "{invalid"


def test_classroom_creates_both_keys_in_one_commit(tmp_path, monkeypatch):
    path = tmp_path / "keys.json"
    store = SecretStore(str(path), mode="portable", classroom=True)
    saves = []
    write = store._save_locked

    def record(values):
        saves.append(values)
        write(values)

    monkeypatch.setattr(store, "_save_locked", record)
    store.ensure_platform_key()
    store.ensure_platform_key()
    assert len(saves) == 1
    restored = SecretStore(str(path), mode="portable", classroom=True)
    assert restored.get("system:platform_api_key") and restored.get("system:classroom_token")


def test_default_platform_key_is_short_persistent_and_respects_existing_values(tmp_path: Path) -> None:
    path = str(tmp_path / "secrets.json")
    store = SecretStore(path, mode="portable")
    store.ensure_platform_key()
    original = store.get("system:platform_api_key")
    assert original and original.startswith("eg_") and len(original) == 25
    reloaded = SecretStore(path, mode="portable")
    reloaded.ensure_platform_key("changed-environment-key")
    assert reloaded.get("system:platform_api_key") == original
    for existing in ("my-existing-long-key-must-not-be-shortened", ""):
        reloaded.set("system:platform_api_key", existing)
        reloaded = SecretStore(path, mode="portable")
        reloaded.ensure_platform_key("environment-key")
        assert reloaded.get("system:platform_api_key") == (existing or None)

    other = SecretStore(str(tmp_path / "other.json"), mode="portable")
    other.ensure_platform_key("environment-key")
    assert other.get("system:platform_api_key") == "environment-key"


@pytest.mark.parametrize("data", [None, {}, {"format": "unsupported", "secrets": {}},
                                  {"secrets": {}}, {"missing": None}, {"": "invalid"}])
def test_damaged_keyfile_never_gets_reinitialized(tmp_path, data):
    path = tmp_path / "existing.json"
    before = json.dumps(data).encode()
    path.write_bytes(before)
    with pytest.raises(RuntimeError):
        SecretStore(str(path), mode="portable", classroom=True)
    assert path.read_bytes() == before


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is provided by Windows")
def test_same_user_dpapi_migrates_to_portable_once(tmp_path):
    path = tmp_path / "legacy.json"
    legacy = SecretStore(str(path), classroom=True)
    legacy.ensure_platform_key()
    legacy.set("model:demo", "local-dummy")
    legacy.set("system:platform_api_key", "")
    original = path.read_bytes()
    assert b"local-dummy" not in original
    assert SecretStore(str(path)).get("model:demo") == "local-dummy"
    migrated = SecretStore(str(path), mode="portable", classroom=True)
    assert migrated.get("model:demo") == "local-dummy"
    assert not migrated.get("system:platform_api_key")
    assert migrated.get("system:classroom_token") == legacy.get("system:classroom_token")
    after = path.read_bytes()
    assert after != original
    with pytest.raises(RuntimeError, match="便携启动器"):
        SecretStore(str(path))
    assert path.read_bytes() == after
