"""TDD verification for one-click macOS deployment/startup scripts and local edition documentation."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import subprocess

import pytest

from wechat_agent.storage.db import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_deploy_module():
    script_path = REPO_ROOT / "scripts/deploy-local.py"
    assert script_path.is_file(), f"Missing {script_path}"
    spec = importlib.util.spec_from_file_location("deploy_local", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deploy_script_writes_and_preserves_loopback_source_config(tmp_path):
    mod = load_deploy_module()
    cfg_path = tmp_path / ".local/config/source.json"

    # 1) Fresh write with explicit wxid and loopback base_url
    result = mod.ensure_source_config(
        cfg_path,
        account_id="wxid_eu_seller_01",
        base_url="http://127.0.0.1:9100",
        overwrite_account=False,
    )
    assert cfg_path.is_file()
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["expected_account_id"] == "wxid_eu_seller_01"
    assert saved["base_url"] == "http://127.0.0.1:9100"
    assert result["expected_account_id"] == "wxid_eu_seller_01"

    # 2) Existing config is preserved when account_id is omitted
    saved["token_env"] = "WX_CLI_TOKEN"
    cfg_path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
    preserved = mod.ensure_source_config(cfg_path, account_id=None, base_url=None, overwrite_account=False)
    assert preserved["expected_account_id"] == "wxid_eu_seller_01"
    assert preserved["token_env"] == "WX_CLI_TOKEN"

    # 3) Non-loopback URL is strictly rejected
    with pytest.raises(ValueError):
        mod.ensure_source_config(
            tmp_path / "bad.json",
            account_id="wxid_eu_seller_01",
            base_url="http://192.168.1.99:9100",
            overwrite_account=True,
        )


def test_deploy_script_verifies_existing_wx_cli_binary_and_initializes_latest_schema(tmp_path):
    mod = load_deploy_module()

    # Verify idempotent wx-cli installation check via manifest + binary sha256
    manifest = {
        "version": "0.7.4+wechat-agent.2",
        "base_commit": "7bed9e7",
        "patch_sha256": "patch123",
    }
    managed_dir = tmp_path / ".local/tools/wx-cli/0.7.4+wechat-agent.2"
    bin_path = managed_dir / "bin/wx-cli"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_bytes(b"#!/bin/sh\necho 'wx-cli 0.7.4+wechat-agent.2'\n")
    bin_path.chmod(0o755)
    bin_sha = hashlib.sha256(bin_path.read_bytes()).hexdigest()
    (managed_dir / "installed.json").write_text(
        json.dumps(
            {
                "base_commit": "7bed9e7",
                "patch_sha256": "patch123",
                "binary_sha256": bin_sha,
            }
        ),
        encoding="utf-8",
    )
    assert mod.is_wx_cli_already_installed(managed_dir, manifest) is True

    # Tampered binary hash triggers rebuild requirement
    bin_path.write_bytes(b"modified")
    assert mod.is_wx_cli_already_installed(managed_dir, manifest) is False

    # Verify node version parser enforces >= 24.14.1
    assert mod.parse_and_check_node_version("v24.14.1") == (True, "24.14.1")
    assert mod.parse_and_check_node_version("v24.15.0") == (True, "24.15.0")
    assert mod.parse_and_check_node_version("v22.11.0")[0] is False

    # Verify database migration initializes archive.sqlite3 at latest SCHEMA_VERSION (39)
    data_dir = tmp_path / "app_support"
    db_path, ver = mod.initialize_local_database(data_dir)
    assert db_path == data_dir / "archive.sqlite3"
    assert ver == SCHEMA_VERSION == 42
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()
        assert row == (42,)


def test_shell_scripts_syntax_and_documentation_completeness():
    shell_scripts = [
        REPO_ROOT / "scripts/deploy-local.sh",
        REPO_ROOT / "scripts/start-local.sh",
        REPO_ROOT / "scripts/install-wx-cli.sh",
    ]
    for script in shell_scripts:
        assert script.is_file(), f"Expected script missing: {script}"
        subprocess.run(["bash", "-n", str(script)], check=True)

    required_docs = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "docs/README.md",
        REPO_ROOT / "docs/FEATURES.md",
        REPO_ROOT / "docs/USER_GUIDE.md",
        REPO_ROOT / "docs/MAC_SETUP.md",
        REPO_ROOT / "docs/PRODUCT_DESIGN.md",
        REPO_ROOT / "docs/INTERACTION_DESIGN.md",
        REPO_ROOT / "docs/STATUS.md",
    ]
    for doc in required_docs:
        assert doc.is_file(), f"Expected documentation missing: {doc}"
        text = doc.read_text(encoding="utf-8")
        assert len(text.strip()) > 300, f"Documentation unexpectedly short: {doc}"

    # Verify all relative Markdown links in README.md and docs/*.md resolve to real files
    link_re = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]+)?\)")
    for doc in required_docs:
        text = doc.read_text(encoding="utf-8")
        for target in link_re.findall(text):
            target = target.strip()
            if not target or target.startswith(("http://", "https://", "mailto:")):
                continue
            resolved = (doc.parent / target).resolve()
            assert resolved.exists(), f"Broken relative link '{target}' in {doc} -> {resolved}"


def test_v1_release_versions_and_schema38_docs_alignment(tmp_path):
    import tomllib
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "1.0.1"

    pkg_json = json.loads((REPO_ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    assert pkg_json["version"] == "1.0.1"

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    assert app.version == "1.0.1"

    schema_docs = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs/README.md",
        REPO_ROOT / "docs/FEATURES.md",
        REPO_ROOT / "docs/USER_GUIDE.md",
        REPO_ROOT / "docs/MAC_SETUP.md",
        REPO_ROOT / "docs/PRODUCT_DESIGN.md",
        REPO_ROOT / "docs/INTERACTION_DESIGN.md",
        REPO_ROOT / "docs/STATUS.md",
    ]
    deprecated_stage_aliases = ("聊需求", "已报价", "待下单")
    for doc in schema_docs:
        text = doc.read_text(encoding="utf-8")
        assert "Schema 37" not in text, f"Stale Schema 37 reference in {doc}"
        assert '"schema_version": 37' not in text and '"schema_version":37' not in text, f"Stale health schema 37 in {doc}"
        assert "EU Desk" not in text, f"Stale EU Desk brand name in {doc}"
        assert "公司卡片库" not in text, f"Stale 公司卡片库 card-wall copy in {doc}"
        assert "半托头程CRM" in text, f"Missing 半托头程CRM brand name in {doc}"
        for alias in deprecated_stage_aliases:
            assert alias not in text, f"Deprecated stage label {alias!r} still in {doc}"

    for must_mention_38 in [
        REPO_ROOT / "README.md",
        REPO_ROOT / "docs/FEATURES.md",
        REPO_ROOT / "docs/MAC_SETUP.md",
        REPO_ROOT / "docs/STATUS.md",
    ]:
        assert f"Schema {SCHEMA_VERSION}" in must_mention_38.read_text(encoding="utf-8")

    # Node engine in package.json must align with deploy-local.py (>=24.14.1 without <25 cap breaking Homebrew node)
    assert pkg_json["engines"]["node"] == ">=24.14.1"

    # USER_GUIDE.md must focus on operator SOP and delegate installation details to MAC_SETUP.md without copy-paste duplication
    ug_text = (REPO_ROOT / "docs/USER_GUIDE.md").read_text(encoding="utf-8")
    assert "MAC_SETUP.md" in ug_text
    assert "brew install python@3.12" not in ug_text
    assert "跟进待办" in ug_text and "公司档案" in ug_text

    # start-local.sh must auto-rebuild frontend/dist when frontend/src is newer than dist/index.html
    start_sh = (REPO_ROOT / "scripts/start-local.sh").read_text(encoding="utf-8")
    assert "-newer" in start_sh

    for v101_doc in [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs/README.md",
        REPO_ROOT / "docs/FEATURES.md",
        REPO_ROOT / "docs/USER_GUIDE.md",
        REPO_ROOT / "docs/MAC_SETUP.md",
        REPO_ROOT / "docs/PRODUCT_DESIGN.md",
        REPO_ROOT / "docs/INTERACTION_DESIGN.md",
        REPO_ROOT / "docs/STATUS.md",
    ]:
        dtext = v101_doc.read_text(encoding="utf-8")
        assert "v1.0.1" in dtext, f"Missing v1.0.1 in {v101_doc}"
        assert "v1.0.0" not in dtext, f"Stale v1.0.0 in {v101_doc}"


def test_detect_logged_in_wechat_account_reads_running_health_and_ephemeral_wx_cli(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    mod = load_deploy_module()

    # Case A: wx-cli is already running on configured base_url
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/v1/health":
                body = json.dumps(
                    {
                        "ready": True,
                        "worker_id": "w1",
                        "cli_version": "0.7.4+wechat-agent.2",
                        "current_account": {"wxid": "wxid_live_01", "name": "欧区头程小助手"},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), HealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        detected = mod.detect_logged_in_wechat_account(
            tmp_path / "missing-wx-cli",
            base_url=f"http://127.0.0.1:{port}",
            timeout_seconds=2.0,
        )
        assert detected == {
            "wxid": "wxid_live_01",
            "name": "欧区头程小助手",
            "cli_version": "0.7.4+wechat-agent.2",
        }
    finally:
        server.shutdown()
        server.server_close()

    # Case B: base_url is not running yet -> spawn local wx-cli binary on an ephemeral port, read wxid, and clean up child process
    pid_file = tmp_path / "spawned.pid"
    fake_wx = tmp_path / "fake-wx-cli"
    fake_wx.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, signal, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        b = json.dumps({'ready': True, 'cli_version': '0.7.4+wechat-agent.2', 'current_account': {'wxid': 'wxid_spawned_02', 'name': '张三'}}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)\n"
        "    def log_message(self, *a): pass\n"
        "srv = HTTPServer(('127.0.0.1', port), H)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "srv.serve_forever()\n",
        encoding="utf-8",
    )
    fake_wx.chmod(0o755)

    spawned = mod.detect_logged_in_wechat_account(
        fake_wx,
        base_url="http://127.0.0.1:9",
        timeout_seconds=3.0,
    )
    assert spawned == {
        "wxid": "wxid_spawned_02",
        "name": "张三",
        "cli_version": "0.7.4+wechat-agent.2",
    }
    assert pid_file.is_file()
    spawned_pid = int(pid_file.read_text().strip())
    import os, time

    for _ in range(15):
        try:
            os.kill(spawned_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            break
    with pytest.raises(ProcessLookupError):
        os.kill(spawned_pid, 0)

    # Case C: WeChat not logged in (wx-cli exits non-zero immediately) -> returns None fast
    exiting_wx = tmp_path / "exit-wx-cli"
    exiting_wx.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    exiting_wx.chmod(0o755)
    t0 = time.monotonic()
    assert mod.detect_logged_in_wechat_account(exiting_wx, base_url="http://127.0.0.1:9", timeout_seconds=4.0) is None
    assert time.monotonic() - t0 < 2.0


def test_resolve_account_for_deploy_auto_binds_on_enter_and_handles_unbound_existing_config(tmp_path):
    mod = load_deploy_module()
    cfg_path = tmp_path / ".local/config/source.json"

    # 1) Interactive Enter ("") binds the auto-detected logged-in WeChat account
    acct_id, acct_name = mod.resolve_account_for_deploy(
        cfg_path=cfg_path,
        account_arg=None,
        overwrite_account=False,
        auto_account=False,
        is_tty=True,
        detector=lambda: {"wxid": "wxid_auto_88", "name": "李四", "cli_version": "0.7.4+wechat-agent.2"},
        input_fn=lambda _prompt: "",
    )
    assert (acct_id, acct_name) == ("wxid_auto_88", "李四")

    # 2) Interactive "-" explicitly skips binding even when detected
    skip_id, skip_name = mod.resolve_account_for_deploy(
        cfg_path=cfg_path,
        account_arg=None,
        overwrite_account=False,
        auto_account=False,
        is_tty=True,
        detector=lambda: {"wxid": "wxid_auto_88", "name": "李四", "cli_version": "0.7.4+wechat-agent.2"},
        input_fn=lambda _prompt: "-",
    )
    assert (skip_id, skip_name) == (None, None)

    # 3) Existing source.json that only has base_url (no expected_account_id yet) STILL triggers detection!
    mod.ensure_source_config(cfg_path, account_id=None, base_url="http://127.0.0.1:9100")
    rebound_id, rebound_name = mod.resolve_account_for_deploy(
        cfg_path=cfg_path,
        account_arg=None,
        overwrite_account=False,
        auto_account=True,
        is_tty=False,
        detector=lambda: {"wxid": "wxid_rebound_99", "name": "王五", "cli_version": "0.7.4+wechat-agent.2"},
        input_fn=lambda _prompt: "",
    )
    assert (rebound_id, rebound_name) == ("wxid_rebound_99", "王五")

    # 4) Once expected_account_id IS saved, subsequent runs without --overwrite-account preserve it without re-prompting
    mod.ensure_source_config(cfg_path, account_id="wxid_rebound_99", base_url="http://127.0.0.1:9100")
    kept_id, _ = mod.resolve_account_for_deploy(
        cfg_path=cfg_path,
        account_arg=None,
        overwrite_account=False,
        auto_account=False,
        is_tty=True,
        detector=lambda: pytest.fail("should not probe wx-cli when account already bound"),
        input_fn=lambda _prompt: pytest.fail("should not prompt when account already bound"),
    )
    assert kept_id == "wxid_rebound_99"


def test_initialize_local_database_seeds_bound_account_without_clobbering_existing_data(tmp_path):
    mod = load_deploy_module()
    data_dir = tmp_path / "fresh_data"

    # Fresh DB with bound account seeds accounts row immediately
    db_path, ver = mod.initialize_local_database(
        data_dir,
        account_id="wxid_colleague_01",
        display_name="新同事工作号",
    )
    from wechat_agent.storage.db import SCHEMA_VERSION
    assert ver == SCHEMA_VERSION
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT account_id, display_name FROM accounts WHERE account_id='wxid_colleague_01'"
        ).fetchone()
        assert row == ("wxid_colleague_01", "新同事工作号")

    # Re-running on existing DB preserves existing display_name and never deletes data
    db_path2, _ = mod.initialize_local_database(
        data_dir,
        account_id="wxid_colleague_01",
        display_name="其它名字不覆盖已有昵称",
    )
    with sqlite3.connect(db_path2) as conn:
        row2 = conn.execute(
            "SELECT account_id, display_name FROM accounts WHERE account_id='wxid_colleague_01'"
        ).fetchone()
        assert row2 == ("wxid_colleague_01", "新同事工作号")


def test_deploy_and_start_scripts_eliminate_silent_pip_hang_and_auto_bind_wxid():
    deploy_sh = (REPO_ROOT / "scripts/deploy-local.sh").read_text(encoding="utf-8")
    # Must NOT pass --quiet to pip install -r requirements-dev.lock (causes frozen terminal look)
    for line in deploy_sh.splitlines():
        if "requirements-dev.lock" in line and "pip install" in line:
            assert "--quiet" not in line and " -q " not in line
    assert "--require-hashes" in deploy_sh
    assert "--pypi-mirror" in deploy_sh
    assert ".eu-desk-deps.sha256" in deploy_sh

    start_sh = (REPO_ROOT / "scripts/start-local.sh").read_text(encoding="utf-8")
    # start-local.sh must auto-bind detected current_account.wxid when WX_ACCOUNT is initially empty
    assert "current_account" in start_sh
    assert "自动识别并绑定" in start_sh


def test_python_version_range_supports_311_to_313_with_lock_fallback():
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["requires-python"] == ">=3.11,<3.14"

    deploy_sh = (REPO_ROOT / "scripts/deploy-local.sh").read_text(encoding="utf-8")
    assert "(3, 11) <= sys.version_info[:2] < (3, 14)" in deploy_sh
    for candidate in ("python3.12", "python3.13", "python3.11", "python3"):
        assert candidate in deploy_sh
    assert "requirements-dev.lock" in deploy_sh
    assert "--require-hashes" in deploy_sh
    assert ".[dev]" in deploy_sh


def test_schema42_and_company_centric_docs_strict_alignment():
    """Ensure zero stale pre-Schema-42 versions or retired pre-Schema-39 contact-level UI copy remain in docs."""
    active_docs = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs/README.md",
        REPO_ROOT / "docs/FEATURES.md",
        REPO_ROOT / "docs/USER_GUIDE.md",
        REPO_ROOT / "docs/MAC_SETUP.md",
        REPO_ROOT / "docs/PRODUCT_DESIGN.md",
        REPO_ROOT / "docs/INTERACTION_DESIGN.md",
        REPO_ROOT / "docs/STATUS.md",
    ]
    retired_phrases = (
        '"schema_version": 40',
        '"schema_version":40',
        "基于 Schema 41",
        "（Schema 41）",
        "五组可折叠跟进日程",
        "补录单号 + ⋯ 更多操作",
        "待回复 / 紧急",
        "报价与核单",
        "弹出独立居中模态日历弹窗",
    )
    for doc in active_docs:
        text = doc.read_text(encoding="utf-8")
        for phrase in retired_phrases:
            assert phrase not in text, f"Retired/stale phrase {phrase!r} still present in {doc}"

    for must_have_schema42 in (
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs/README.md",
        REPO_ROOT / "docs/FEATURES.md",
        REPO_ROOT / "docs/MAC_SETUP.md",
        REPO_ROOT / "docs/PRODUCT_DESIGN.md",
        REPO_ROOT / "docs/STATUS.md",
    ):
        assert f"Schema {SCHEMA_VERSION}" in must_have_schema42.read_text(encoding="utf-8"), (
            f"Missing Schema {SCHEMA_VERSION} in {must_have_schema42}"
        )

    for todo_tab in ("待响应", "破冰与触达", "报价攻坚", "核单与老客", "全部"):
        assert todo_tab in (REPO_ROOT / "docs/USER_GUIDE.md").read_text(encoding="utf-8")
        assert todo_tab in (REPO_ROOT / "docs/INTERACTION_DESIGN.md").read_text(encoding="utf-8")
        assert todo_tab in (REPO_ROOT / "README.md").read_text(encoding="utf-8")
