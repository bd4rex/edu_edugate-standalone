from __future__ import annotations

import base64
import ctypes
import json
import os
import secrets
import threading
from ctypes import wintypes
from pathlib import Path

from app.portable import replace_file


class SecretStore:
    PORTABLE_FORMAT = "portable-plain-v1"

    def __init__(self, path: str, *, mode: str = "dpapi", classroom: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self._classroom = classroom
        self._lock = threading.RLock()
        self._data, migrated = self._load()
        if migrated:
            self._save_locked(self._data)

    def set(self, key: str, value: str) -> None:
        with self._lock:
            encoded = value if self.mode == "portable" else _protect(value.encode("utf-8"))
            self._save_locked({**self._data, key: encoded})

    def ensure_platform_key(self, default: str | None = None) -> None:
        """Initialize once; an existing key or explicit disabled entry is retained."""
        with self._lock:
            values = dict(self._data)
            if not self.has("system:platform_api_key"):
                key = default or f"eg_{secrets.token_urlsafe(16)}"
                values["system:platform_api_key"] = key if self.mode == "portable" else _protect(key.encode())
            if self._classroom and not values.get("system:classroom_token"):
                token = secrets.token_urlsafe(24)
                values["system:classroom_token"] = token if self.mode == "portable" else _protect(token.encode())
            if values != self._data:
                self._save_locked(values)

    def get(self, key: str | None, *, default: str | None = None) -> str | None:
        if not key:
            return None
        with self._lock:
            encoded = self._data.get(key)
        # An explicit empty entry is a persistent disabled override, not absence.
        if encoded is None:
            return default
        if not encoded:
            return None
        if self.mode == "portable":
            return encoded
        return _unprotect(encoded).decode("utf-8") or None

    def has(self, key: str | None) -> bool:
        with self._lock:
            return bool(key and key in self._data)

    def delete(self, key: str | None) -> None:
        if not key:
            return
        with self._lock:
            if key in self._data:
                self._save_locked({k: v for k, v in self._data.items() if k != key})

    def _load(self) -> tuple[dict[str, str], bool]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, False
        except (OSError, ValueError) as error:
            raise RuntimeError("无法读取密钥文件。已保留原文件，请检查 U 盘或从备份恢复。") from error
        secrets_data, portable = self.validate_payload(data)
        if self._classroom and portable and (
            "system:platform_api_key" not in secrets_data or not secrets_data.get("system:classroom_token")
        ):
            raise RuntimeError("缺少平台密钥状态或课堂令牌。请保留原文件并从备份恢复。")
        if portable:
            if self.mode != "portable":
                raise RuntimeError("请通过便携启动器打开这份密钥文件。")
            return secrets_data, False
        legacy = secrets_data
        if self.mode != "portable":
            return legacy, False
        migrated = {
            key: _unprotect(value).decode("utf-8")
            for key, value in legacy.items()
        }
        return migrated, True

    @classmethod
    def validate_payload(cls, data: object) -> tuple[dict[str, str], bool]:
        message = "密钥文件格式不完整。原文件已保留，请从备份恢复。"
        if not isinstance(data, dict) or not data:
            raise RuntimeError(message)
        portable = "format" in data or "secrets" in data
        if portable and data.get("format") != cls.PORTABLE_FORMAT:
            raise RuntimeError(message)
        values = data.get("secrets") if portable else data
        if not isinstance(values, dict) or not all(k and isinstance(v, str) for k, v in values.items()):
            raise RuntimeError(message)
        return values, portable

    def _save_locked(self, values: dict[str, str] | None = None) -> None:
        values = self._data if values is None else values
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        data: dict[str, object]
        if self.mode == "portable":
            data = {"format": self.PORTABLE_FORMAT, "secrets": values}
        else:
            data = values
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        try:
            with temp.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                os.chmod(temp, 0o600)
            replace_file(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)
        self._data = values


if os.name == "nt":
    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


    def _protect(raw: bytes) -> str:
        buffer = ctypes.create_string_buffer(raw)
        input_blob = _DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
        output_blob = _DataBlob()
        if not ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(input_blob), None, None, None, None, 0, ctypes.byref(output_blob)
        ):
            raise ctypes.WinError()
        try:
            encrypted = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(output_blob.pbData)
        return base64.b64encode(encrypted).decode("ascii")


    def _unprotect(encoded: str) -> bytes:
        encrypted = base64.b64decode(encoded.encode("ascii"))
        buffer = ctypes.create_string_buffer(encrypted)
        input_blob = _DataBlob(len(encrypted), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
        output_blob = _DataBlob()
        if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(input_blob), None, None, None, None, 0, ctypes.byref(output_blob)
        ):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(output_blob.pbData)
else:
    def _protect(raw: bytes) -> str:
        raise RuntimeError("EduGate secret storage requires Windows DPAPI")


    def _unprotect(encoded: str) -> bytes:
        raise RuntimeError("EduGate secret storage requires Windows DPAPI")
