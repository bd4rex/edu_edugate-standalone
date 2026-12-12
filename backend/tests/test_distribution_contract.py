from __future__ import annotations

from pathlib import Path
import hashlib


ROOT = Path(__file__).resolve().parents[2]


def test_browser_python_runtime_is_complete_and_byte_pinned():
    root = ROOT / "frontend/assets/vendor/pyodide"
    entries = (root / "SHA256SUMS").read_text().splitlines()
    assert len(entries) == 5
    for line in entries:
        digest, name = line.split()
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
    for license in ("LICENSE", "LICENSE-CPYTHON", "LICENSE-EMSCRIPTEN"):
        assert (root / license).is_file()


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_teacher_launcher_is_web_only_and_windowless() -> None:
    launcher = _read("desktop/edugate_standalone.py").lower()
    spec = _read("desktop/edugate_standalone.spec")
    batch = _read("desktop/run_standalone.bat").lower()

    assert "tkinter" not in launcher
    assert "console=is_macos" in spec
    assert "pythonw.exe" in batch
    assert 'start "" /b' in batch


def test_teacher_install_and_build_scripts_use_tsinghua_mirror() -> None:
    expected = "https://pypi.tuna.tsinghua.edu.cn/simple"

    assert expected in _read("desktop/install_backend_deps.bat")
    assert expected in _read("desktop/build_windows.bat")


def test_windows_build_version_check_is_valid_python_without_cmd_redirection_escaping() -> None:
    build = _read("desktop/build_windows.bat")

    assert "operator.ge(sys.version_info, (3, 10))" in build
    assert "sys.version_info ^>=" not in build


def test_macos_bundle_is_an_ad_hoc_signed_apple_silicon_app() -> None:
    launcher = _read("desktop/edugate_standalone.py")
    spec = _read("desktop/edugate_standalone.spec")
    build = _read("desktop/build_macos.sh")
    instructions = _read("desktop/MACOS-README.txt")

    assert (ROOT / "desktop/assets/edugate.icns").is_file()
    assert 'Path.home() / "Library" / "Application Support" / "EduGate"' in launcher
    assert "PYTHON_RUNNER_EXECUTABLE" not in launcher
    assert "EDUGATE_STUDENT_RUNNER_MODE" not in launcher
    assert not (ROOT / "backend/app/python_runner.py").exists()
    assert (ROOT / "frontend/assets/vendor/pyodide/pyodide.asm.wasm").is_file()
    assert 'name="EduGate.app"' in spec
    assert 'bundle_identifier="com.bd4rex.edugate.standalone"' in spec
    assert 'codesign --verify --deep --strict' in build
    assert "macos-arm64" in build
    assert "--norsrc --noextattr --noqtn --noacl" in build
    assert "--sequesterRsrc" not in build
    assert "未使用 Apple Developer ID 公证" in instructions


def test_windows_bundle_is_a_copyable_portable_classroom_folder() -> None:
    launcher = _read("desktop/edugate_standalone.py")
    build = _read("desktop/build_windows.bat")
    example = _read("backend/.env.example")
    page = _read("frontend/admin.html")

    assert "APP_DIR / \"data\"" in launcher
    assert "APP_DIR / \"config\" / \"edugate.env\"" in launcher
    initialization = launcher.split("def ensure_runtime_environment()", 1)[1].split("def install_bundled_knowledge_model", 1)[0]
    assert "migrate_legacy_data()" not in initialization
    assert "build_portable_runtime.py" not in build
    assert (ROOT / "frontend/assets/vendor/pyodide/pyodide.asm.wasm").is_file()
    assert "ADMIN_PASSWORD=edugate" in example
    assert "PORTABLE_AUTO_LOGIN=true" in example
    assert 'id="end-class"' in page
    assert "/auth/local-session" in page


def test_portable_teacher_console_omits_multi_teacher_management_and_uses_prominent_branding() -> None:
    page = _read("frontend/admin.html")
    student = _read("frontend/student.html")

    assert 'id="teacher-admin-section"' not in page
    assert "/admin/teachers" not in page
    assert "修改我的密码" not in page
    assert "width: 112px" in page
    assert "width: 72px" in student


def test_teacher_console_classroom_controls_and_ipad_touch_layout_are_distributed() -> None:
    page = _read("frontend/admin.html")

    assert '<div class="control-workspace">' in page
    assert page.index('id="class-controls"') < page.index('id="classroom-entry"')
    assert page.index('id="classroom-entry"') < page.index('class="dashboard-card classroom-ai-settings"')
    assert page.index('class="control-main-stack"') < page.index('class="side-panel strategy-panel"')
    assert 'id="class-controls"' not in page.split("</header>", 1)[0]
    assert 'id="start-class"' in page
    assert 'id="end-class"' in page
    assert 'id="classroom-qr"' in page
    assert 'assets/vendor/qrcode-generator.js' in page
    assert (ROOT / "frontend/assets/vendor/qrcode-generator.js").is_file()
    assert (ROOT / "frontend/assets/vendor/THIRD_PARTY_NOTICES.md").is_file()
    for icon in ("adjustments-horizontal", "clipboard-text", "archive", "settings", "brain", "book-2"):
        assert (ROOT / f"frontend/assets/icons/tabler/{icon}.svg").is_file()
    assert 'request("/admin/classroom/start"' in page
    assert 'request("/admin/classroom/end"' in page
    assert "state.systemStatus?.lan_base_url || state.baseUrl" in page
    assert 'el.endClass.addEventListener("click", () => requestSystemAction("shutdown"))' not in page
    assert "touch-action: manipulation" in page
    assert "@media (hover: none), (pointer: coarse)" in page
    assert "@media (max-width: 1100px)" in page


def test_current_deepseek_default_is_not_retired_alias() -> None:
    config = _read("backend/app/config.py")
    example = _read("backend/.env.example")

    assert '"deepseek-v4-flash"' in config
    assert "DEFAULT_MODEL=deepseek-v4-flash" in example
    assert "DEFAULT_MODEL=deepseek-chat" not in example


def test_default_join_budget_covers_reloads_for_64_students() -> None:
    example = _read("backend/.env.example")

    assert "STUDENT_JOIN_RATE_LIMIT_PER_5_MINUTES=256" in example


def test_student_page_persists_history_and_joins_silently() -> None:
    page = _read("frontend/student.html")

    assert "POST" in page and "/classroom/join" in page
    assert '"X-Student-Token"' in page
    assert "sessionStorage.getItem(HISTORY_STORAGE_KEY)" in page
    assert "localStorage.setItem(" in page
    assert "EduGateClient.classroomMessages(messages)" in page
    assert "sessionStorage.setItem(SESSION_STORAGE_KEY" in page
    assert "DEVICE_ID_STORAGE_KEY" in page
    assert "crypto.randomUUID" in page
    assert 'JSON.stringify({ device_id: deviceId })' in page
    assert 'id="computerNameModal"' not in page
    assert 'id="computerNameInput"' not in page
    assert 'id="demoApp" hidden' in page
    assert 'id="classroomGate"' in page
    assert "openDemoClassroom();" in page
    assert "电脑名或座位号" not in page
    assert "TEACHER_ID" not in page
    assert "teacher_id" not in page
    assert 'href="#ai-assistant"' in page
    assert 'id="ai-assistant"' in page


def test_system_view_remains_admin_only() -> None:
    page = _read("frontend/admin.html")

    assert 'data-tab="system" role="tab" aria-selected="false" aria-controls="system-view" data-admin-only' in page
    assert '<section id="system-view" hidden data-admin-only>' in page


def test_teaching_page_publishing_precedes_advanced_settings_and_controls_student_entry() -> None:
    page = _read("frontend/admin.html")
    wrapper = _read("frontend/published.html")
    demo = _read("frontend/student.html")

    assert page.index('id="teaching-page-panel"') < page.index('id="advanced-settings-panel"')
    assert 'id="published-page-file"' in page
    assert 'request("/admin/published-pages"' in page
    assert 'const pathname = activePage ? "/published.html" : "/student.html";' in page
    assert "EduGate.ask(question, onDelta)" in page
    assert 'sandbox="allow-scripts allow-forms allow-modals allow-downloads"' in wrapper
    assert "[hidden] { display: none !important; }" in wrapper
    assert "event.source !== pageFrame.contentWindow" in wrapper
    assert "Classroom is not active" in wrapper
    assert "Demo 测试页" in demo


def test_upstream_models_can_be_discovered_selected_and_batch_imported() -> None:
    page = _read("frontend/admin.html")

    assert 'id="model-provider-name"' in page
    assert 'id="model-api-key"' in page
    assert 'id="model-api-url"' in page
    assert 'id="model-api-path"' in page
    assert 'id="model-provider-selector"' in page
    assert 'id="add-model-provider"' in page
    assert 'id="delete-model-provider"' in page
    assert 'class="select-control"' in page
    assert "right: 18px;" in page
    assert "appearance: none;" in page
    assert 'id="reset-model-provider"' in page
    assert 'id="discover-models"' in page
    assert 'data-provider-add-model=' in page
    assert "/admin/providers/${encodeURIComponent(providerId)}" in page
    assert "添加供应商" in page
    assert "添加模型" in page
    assert "获取模型" in page
    assert 'role="dialog" aria-modal="true"' in page
    assert 'id="model-discovery-filter" type="search"' in page
    assert 'id="model-discovery-list"' in page
    assert 'id="import-discovered-models"' in page
    assert 'data-discovered-display-name=' in page
    assert 'data-catalog-name=' in page
    assert 'type="checkbox"' in page
    assert "/admin/models/discover" in page
    assert "/admin/models/batch-import" in page
    assert "display_names" in page
    assert "provider_id" in page
    assert "upstream_model_id" in page
    assert "组合标记" in page
    assert "guessProvider" not in page
    assert "replacement_model_id" in page
    assert 'id="model-id"' not in page
    assert 'id="model-source"' not in page
    assert 'id="model-description"' not in page
    assert 'id="save-model"' not in page
    assert 'id="test-model"' not in page


def test_system_view_prioritizes_classroom_operations() -> None:
    page = _read("frontend/admin.html")
    resources = page.split('<section id="settings-view" hidden>', 1)[1].split(
        '<section id="system-view" hidden data-admin-only>', 1
    )[0]
    system = page.split('<section id="system-view" hidden data-admin-only>', 1)[1]

    refresh = page.index('id="refresh-system"')
    open_directory = page.index('id="open-app-directory"')
    restart = page.index('id="restart-system"')
    shutdown = page.index('id="shutdown-system"')
    assert refresh < open_directory < restart < shutdown
    assert (
        '<div class="system-action-group">\n'
        '                <button class="button soft" id="refresh-system" type="button">刷新</button>\n'
        '                <button class="button ghost" id="open-app-directory" type="button">打开目录</button>'
        in page
    )
    assert (
        '<div class="system-action-group critical">\n'
        '                <button class="button ghost" id="restart-system" type="button">重启服务</button>\n'
        '                <button class="button danger" id="shutdown-system" type="button">保存并退出</button>'
        in page
    )
    assert 'request("/admin/system/open-app-dir"' in page
    assert 'id="open-app-directory" type="button">打开目录</button>' in page
    assert 'id="copy-lan-url"' in page
    assert '["数据目录", system.data_dir' not in page
    assert '["剩余磁盘",' not in page
    assert '["进程 ID",' not in page
    assert '["监督模式",' not in page
    assert '["服务状态",' not in page
    assert '["运行时间",' not in page
    assert 'id="system-uptime"' in page
    assert '已运行 ${formatDuration(system.uptime_seconds)}' in page
    assert 'id="model-api-panel"' not in resources
    assert 'id="model-api-panel"' in system
    assert system.index('id="dashboard-metrics"') < system.index('id="model-api-panel"')
    assert system.index('id="model-api-panel"') < system.index('id="system-log-panel"')
    assert 'id="model-api-panel" open' not in page
    assert "模型与供应商管理" not in page
    assert "固定 API Key" in page
    assert 'id="downstream-api-panel" open' not in page
    assert 'id="openai-base-url"' in page
    assert 'id="generate-platform-key"' in page
    assert 'id="copy-openai-example"' in page
    assert 'id="copy-browser-example"' in page
    assert "EduGateClient" in page
    assert "/admin/system/platform-key/generate" in page
    assert 'method: "DELETE"' in page
    assert 'state.savedPlatformKey = "";' in page
    system_log = page.index('id="system-log-panel"')
    model_api = page.index('id="model-api-panel"')
    advanced = page.index('id="advanced-settings-panel"')
    assert model_api < advanced < system_log
    assert '<details class="collapsible-panel system-log-panel" id="system-log-panel">' in page
    assert '<details class="collapsible-panel advanced-settings-panel" id="advanced-settings-panel">' in page
    assert '<details class="collapsible-panel" id="backup-panel">' in page
    backup = page.split('id="backup-panel"', 1)[1].split("</details>", 1)[0]
    assert backup.count('id="download-backup"') == 1
    assert backup.count('id="restore-backup"') == 1
    assert backup.index('id="restore-backup-file"') < backup.index('id="restore-backup"')


def test_browser_embed_sdk_is_distributed_and_uses_scoped_student_sessions() -> None:
    sdk_path = ROOT / "frontend/assets/edugate-client.js"
    assert sdk_path.is_file()
    sdk = sdk_path.read_text(encoding="utf-8")

    assert "class EduGateClient" in sdk
    assert "/classroom/join" in sdk
    assert "/chat/stream" in sdk
    assert '"X-Class-Token"' in sdk
    assert '"X-Student-Token"' in sdk
    assert "Authorization" not in sdk
    assert "async *streamText" in sdk
    assert "[DONE]" in sdk


def test_resource_view_exposes_complete_folder_management() -> None:
    page = _read("frontend/admin.html")
    resources = page.split('<section id="settings-view" hidden>', 1)[1].split(
        '<section id="system-view" hidden data-admin-only>', 1
    )[0]

    assert "知识库管理" in resources
    assert 'id="source-editor-panel"' in resources
    assert 'id="source-editor-panel" open' not in resources
    assert 'data-source-open=' in page
    assert 'data-source-scan=' in page
    assert 'data-source-edit=' in page
    assert 'data-source-delete=' in page
    assert '/open-folder`' in page
    assert '/scan`' in page
    assert '<span class="badge">默认知识库</span><span class="badge">不可删除</span>' in page
    assert 'class="knowledge-source-frame"' in resources
    assert 'class="resource-icon-tile"' in page


def test_teacher_tabs_and_primary_status_copy_are_chinese_first() -> None:
    page = _read("frontend/admin.html")

    for label in ("控制", "记录", "资源", "系统"):
        assert f"<span>{label}</span></button>" in page
    assert "(Control)" not in page
    assert "(Records)" not in page
    assert "(Resources)" not in page
    assert "(System)" not in page
    assert "Current Teacher Policy" not in page
    assert 'setStatus("运行中", true)' in page
    assert "window.scrollTo({ top: 0 });" in page
    assert '.tabs { position: sticky; top: 0; z-index: 20; }' in page
    assert 'role="status" aria-live="polite"' in page


def test_teacher_console_uses_compact_brand_tokens_and_touch_safe_controls() -> None:
    page = _read("frontend/admin.html")

    assert "--brand: #2468ed" in page
    assert "--accent: #0aa9bd" in page
    assert "linear-gradient(135deg, #654ff0, #4f3de0)" not in page
    assert "开启后，学生可向 AI 提问并获得回答。" in page
    assert "点击开关会调用 <code>/config/model</code>" not in page
    assert "@media (max-width: 900px)" in page
    assert "@media (max-width: 760px)" in page
    assert ".system-grid, .setting-list { grid-template-columns: repeat(2, minmax(0, 1fr)); }" in page
    assert 'class="system-action-group critical"' in page
    assert 'h2 { margin-bottom: 0; font-size: 20px; font-weight: 900; line-height: 1.35;' in page
    assert 'font-size: 16px;\n      font-weight: 900;' in page
    assert '.tab { min-height: 58px; font-size: 14px; }' in page
    assert '.row-title { margin: 0; font-size: 16px; font-weight: 900; line-height: 1.45; }' in page
    assert '.tab.active:focus-visible { box-shadow: inset 0 -5px 0' in page
    assert '.checkbox-row input[type="checkbox"] { flex: 0 0 22px; width: 22px; height: 22px;' in page
    assert 'input[type="range"]::-webkit-slider-thumb { width: 24px; height: 24px;' in page
    assert '.upload-card { width: 100%; padding: 16px; }' in page
    assert 'id="refresh-source-admin" type="button"><span class="ui-icon icon-refresh"' in page
    assert '<span>刷新知识库</span></button>' in page
    assert 'class="dashboard-card classroom-overview-card"' in page
    assert 'class="dashboard-card classroom-entry"' in page
    assert 'class="dashboard-card classroom-ai-settings"' in page
    assert 'class="side-panel strategy-panel"' in page
    assert 'class="length-segments"' in page
    assert 'name="knowledge-mode"' in page
    assert '["请求数", dashboard.total_requests ?? 0]' in page
    assert '["Tokens", dashboard.total_tokens ?? 0]' in page
    assert '["总请求", dashboard.total_requests ?? 0]' not in page
    assert '["总 Tokens", dashboard.total_tokens ?? 0]' not in page
    assert 'class="brand-title-row"' not in page
    assert page.index('EduGate 教师端控制台</h1>') < page.index('教师控制 · 本地 AI 教学网关') < page.index('id="system-status"')
    assert '.system-metric-value { display: flex; min-height: 34px; align-items: center;' in page
    assert '.system-metric-value { min-height: 44px; }' in page
    assert page.count('<div class="system-metric-value">') == 1


def test_teacher_console_replaces_native_visible_file_inputs_and_compacts_source_actions() -> None:
    page = _read("frontend/admin.html")

    assert 'class="file-input-hidden" id="knowledge-file"' in page
    assert 'id="knowledge-file-name">未选择文件</span>' in page
    assert 'class="file-input-hidden" id="restore-backup-file"' in page
    assert 'id="restore-backup-file-name">未选择文件</span>' in page
    assert 'id="knowledge-file-trigger" type="button">选择文件</button>' in page
    assert 'id="restore-backup-file-trigger" type="button">选择备份</button>' in page
    assert 'aria-hidden="true" tabindex="-1"' in page
    assert "updateFilePicker(el.knowledgeFile, el.knowledgeFileName)" in page
    assert "updateFilePicker(el.restoreBackupFile, el.restoreBackupFileName)" in page
    assert '<details class="action-menu">' in page
    assert '<summary><span class="ui-icon icon-dots"' in page
    assert '<span>更多操作</span></summary>' in page


def test_brand_assets_are_used_by_docs_web_and_windows_bundle() -> None:
    brand_dir = ROOT / "frontend" / "assets" / "brand"
    expected_assets = {
        "edugate-icon-mono.svg",
        "edugate-icon.svg",
        "edugate-logo-horizontal.svg",
        "edugate-icon-1024.png",
        "edugate-logo-horizontal.png",
    }

    assert expected_assets <= {path.name for path in brand_dir.iterdir()}
    assert (ROOT / "desktop" / "assets" / "edugate.ico").stat().st_size > 0
    for page_name in ("admin.html", "student.html"):
        page = _read(f"frontend/{page_name}")
        assert 'rel="icon" href="assets/brand/edugate-icon.svg"' in page
        assert 'src="assets/brand/edugate-icon.svg"' in page
    spec = _read("desktop/edugate_standalone.spec")
    assert '"edugate.icns" if is_macos else "edugate.ico"' in spec
    assert "icon=str(icon_path)" in spec


def test_current_project_docs_are_indexed_without_dated_report_copies() -> None:
    chinese = _read("README.md")
    english = _read("README.en.md")
    index = _read("docs/README.md")
    security = _read("docs/架构与安全边界.md")
    development = _read("docs/开发与测试.md")

    assert "frontend/assets/brand/edugate-logo-horizontal.svg" in chinese
    assert "frontend/assets/brand/edugate-logo-horizontal.svg" in english
    assert 'href="README.en.md"' in chinese
    assert 'href="README.md"' in english
    for name in ("使用手册.md", "安装与故障排查.md", "架构与安全边界.md", "开发与测试.md"):
        assert name in index
        assert (ROOT / "docs" / name).is_file()
    assert "ALLOW_LAN_ADMIN=false" in security
    assert "ADMIN_ALLOWED_IPS" in security
    assert "持久" in security
    assert "Python 3.10" in development
    assert not any("2026-" in path.name for path in (ROOT / "docs").iterdir())


def test_python_pool_and_classroom_record_controls_are_distributed() -> None:
    page = _read("frontend/admin.html")
    example = _read("backend/.env.example")

    assert 'data-tab="records"' in page
    assert 'id="records-view"' in page
    assert "/admin/classroom-records" in page
    assert "PYTHON_RUNNER_MAX_CONCURRENCY" not in page
    assert "模型执行状态（线程｜队列）" in page
    assert "Python 执行位置" in page
    assert '["模型执行线程", `${modelRunning} / ${modelCapacity}`]' in page
    assert '["模型等待队列", `${modelWaiting}`]' in page
    assert "学生浏览器" in page
    assert 'class="system-metric-value runtime-metric-value"' in page
    assert 'const adminAccessIps = system.lan_admin_enabled && allowedAdminIpCount' in page
    assert ': "127.0.0.1"' in page
    assert '["教师端访问范围", adminAccessIps, "admin-ip"]' in page
    assert '教师端访问范围 ·' not in page
    assert 'id="copy-admin-ip"' in page
    assert 'copyText(adminAccessIps, "教师端允许访问 IP")' in page
    assert "model_pool" in page
    assert "CLASSROOM_RECORDING_ENABLED" in page
    assert "PYTHON_RUNNER_MAX_CONCURRENCY" not in example
    assert "MODEL_MAX_CONCURRENCY=16" in example
    assert "CLASSROOM_RECORDING_ENABLED=true" in example
    assert "DB_WRITE_QUEUE_SIZE=4096" in example
    assert "DB_WRITE_BATCH_SIZE=100" in example
    assert "DB_WRITE_FLUSH_INTERVAL_MS=20" in example
    assert "DB_CLEANUP_INTERVAL_SECONDS=300" in example
    assert "turn.computer_name" in page
    assert "turn.client_ip" in page
    assert "匿名学生" not in page
