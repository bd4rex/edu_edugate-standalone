from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from desktop import edugate_standalone as launcher


def test_healthcheck_requires_edugate_identity_header(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        def __init__(self, marker: str | None) -> None:
            self.headers = {"X-EduGate-App": marker} if marker else {}

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

    monkeypatch.setattr(launcher.urllib.request, "urlopen", lambda *args, **kwargs: FakeResponse(None))
    assert launcher.healthcheck("http://127.0.0.1:8000/health") is False

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse("EduGate"),
    )
    assert launcher.healthcheck("http://127.0.0.1:8000/health") is True


def test_legacy_data_is_imported_into_portable_folder_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "portable" / "data"
    config_path = tmp_path / "portable" / "config" / "edugate.env"
    legacy_dir = tmp_path / "legacy"
    data_dir.mkdir(parents=True)
    config_path.parent.mkdir(parents=True)
    (legacy_dir / "knowledge_files").mkdir(parents=True)
    (legacy_dir / "runtime_config.json").write_text('{"version": 1}', encoding="utf-8")
    (legacy_dir / "knowledge_files" / "lesson.txt").write_text("lesson", encoding="utf-8")
    (legacy_dir / ".env").write_text("DEFAULT_MODEL=legacy\n", encoding="utf-8")
    monkeypatch.setattr(launcher, "DATA_DIR", data_dir)
    monkeypatch.setattr(launcher, "CONFIG_PATH", config_path)
    monkeypatch.setattr(launcher, "LEGACY_DATA_DIR", legacy_dir)
    monkeypatch.delenv("EDUGATE_SKIP_LEGACY_IMPORT", raising=False)
    assert launcher.migrate_legacy_data() is False
    assert not (data_dir / "runtime_config.json").exists()
    monkeypatch.setenv("EDUGATE_IMPORT_LEGACY", "true")
    assert launcher.migrate_legacy_data() is True
    assert (data_dir / "runtime_config.json").read_text(encoding="utf-8") == '{"version": 1}'
    assert (data_dir / "knowledge_files" / "lesson.txt").read_text(encoding="utf-8") == "lesson"
    assert config_path.read_text(encoding="utf-8") == "DEFAULT_MODEL=legacy\n"
    assert launcher.migrate_legacy_data() is False


def test_first_available_port_skips_an_occupied_port() -> None:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        selected = launcher.first_available_port(port, attempts=20)
        assert port < selected < min(port + 20, 65536)


def test_macos_frozen_app_uses_application_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert launcher.default_app_dir() == (
        Path.home() / "Library" / "Application Support" / "EduGate"
    ).resolve()


def test_macos_frozen_app_does_not_create_a_student_runner_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/EduGate.app/Contents/MacOS/EduGate-Standalone")
    monkeypatch.setenv("PYTHON_RUNNER_EXECUTABLE", "")

    launcher.configure_app_environment()

    assert os.environ["PYTHON_RUNNER_EXECUTABLE"] == ""
    assert os.environ["EDUGATE_PORTABLE_MODE"] == "true"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS permission contract")
def test_macos_runtime_configuration_is_private(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    config_path = tmp_path / "config" / "edugate.env"
    monkeypatch.setattr(launcher, "DATA_DIR", data_dir)
    monkeypatch.setattr(launcher, "CONFIG_PATH", config_path)

    launcher.ensure_runtime_environment()

    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(config_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600


def test_launcher_does_not_expose_embedded_student_execution() -> None:
    assert not hasattr(launcher, "run_embedded_python")
    source = Path(launcher.__file__).read_text(encoding="utf-8")
    assert "EDUGATE_STUDENT_RUNNER_MODE" not in source
