from __future__ import annotations

import asyncio
from contextlib import closing
import inspect
from pathlib import Path
import struct
import subprocess

from fastapi.testclient import TestClient
import httpx

from wechat_agent.api.app import Services, create_app
from wechat_agent.api.cloud_auth_admin import _installer_command
from wechat_agent.cloud.auth import CLOUD_SHARED_ACCOUNT_ID, hash_password
from wechat_agent.collector_daemon import cli as collector_cli
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_macho_arm64_stub() -> bytes:
    # Mach-O 64-bit little-endian magic (0xFEEDFACF) + CPU_TYPE_ARM64 (0x0100000C) + padding
    return struct.pack("<II", 0xFEEDFACF, 0x0100000C) + b"\x00" * 64


def test_cli_default_45s_discovery_upload_wx_cli_extract_key_and_rebind_plist_cleanup(tmp_path: Path, monkeypatch):
    # 1. Default discovery timeout is >= 45.0s with no 8.0s hard cap
    sig = inspect.signature(collector_cli.discover_local_wechat_candidates)
    assert float(sig.parameters["timeout_seconds"].default) >= 45.0
    cli_src = inspect.getsource(collector_cli.discover_local_wechat_candidates)
    assert "min(timeout_seconds, 8.0)" not in cli_src

    # 2. select_wechat_account_candidate supports on-demand 'e' key extraction callback when unkeyed accounts exist
    extracted_called = [0]

    def _on_extract():
        extracted_called[0] += 1
        return [
            {"wxid": "wxid_personal", "nickname": "私人号", "is_live": False},
            {"wxid": "wxid_work_new", "nickname": "工作新号", "is_live": True},
        ]

    inputs = iter(["e", "2"])
    picked = collector_cli.select_wechat_account_candidate(
        [{"wxid": "wxid_personal", "nickname": "私人号", "is_live": False}],
        input_fn=lambda _prompt: next(inputs),
        prefer_gui=False,
        extract_more_fn=_on_extract,
    )
    assert extracted_called[0] == 1
    assert picked["wxid"] == "wxid_work_new"

    # 3. `upload-wx-cli` uploads valid Mach-O binary to `/api/collector/v1/wx-cli-bin`
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute(
            "INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES ('u_admin', 'admin', '管理员', ?, 'admin', '["eu"]', 1)
            """,
            (hash_password("pass_123"),),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v2117-10-test-secret-32chr",
    )
    app = create_app(settings, Services(auto_run=False))
    fake_macho = tmp_path / "wx-cli-arm64"
    fake_macho.write_bytes(_make_macho_arm64_stub())
    fake_macho.chmod(0o755)

    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"}).status_code == 200
        bind_tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        up_res = asyncio.run(
            collector_cli.async_upload_wx_cli_binary(
                cloud_base_url="http://127.0.0.1:8000",
                bind_token=bind_tok,
                wx_cli_bin=fake_macho,
                arch="arm64",
                cloud_transport=httpx.ASGITransport(app=app),
            )
        )
        assert up_res["ok"] is True
        dl = client.get(f"/api/collector/v1/wx-cli-bin?token={bind_tok}&arch=arm64")
        assert dl.status_code == 200
        assert dl.content == fake_macho.read_bytes()

        # 4. `async_rebind_collector` removes legacy ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist
        fake_home = tmp_path / "fake_home"
        la_dir = fake_home / "Library" / "LaunchAgents"
        la_dir.mkdir(parents=True)
        legacy_wx_plist = la_dir / "com.temucrm.wx-cli-serve.plist"
        legacy_wx_plist.write_text("<plist/>", encoding="utf-8")
        monkeypatch.setenv("HOME", str(fake_home))

        cfg_p = fake_home / ".wechat-agent-collector" / "config.json"
        asyncio.run(
            collector_cli.async_bind_collector(
                config_path=cfg_p,
                cloud_base_url="http://127.0.0.1:8000",
                bind_token=bind_tok,
                selected_wxid="wxid_old_work",
                selected_nickname="旧工作号",
                cloud_transport=httpx.ASGITransport(app=app),
            )
        )
        asyncio.run(
            collector_cli.async_rebind_collector(
                config_path=cfg_p,
                selected_wxid="wxid_new_work",
                selected_nickname="新工作号",
                cloud_transport=httpx.ASGITransport(app=app),
            )
        )
        assert not legacy_wx_plist.exists()

    # 5. CLI subparsers recognize both `extract-key` and `upload-wx-cli`
    called_extract = {}
    monkeypatch.setattr(
        collector_cli,
        "run_extract_key_command",
        lambda **kw: called_extract.setdefault("kw", kw) and 0,
    )
    rc = collector_cli.main(["extract-key", "--wx-cli-bin", str(fake_macho), "--timeout", "90", "--yes"])
    assert rc == 0
    assert called_extract["kw"]["timeout"] == 90.0
    assert called_extract["kw"]["yes"] is True


def test_unified_single_source_installer_atomic_ca_refresh_and_step0_checks(tmp_path: Path):
    # 1. Outer _installer_command overwrites stale non-empty collector-ca.crt
    fake_home = tmp_path / "ca_home"
    col_dir = fake_home / ".wechat-agent-collector"
    col_dir.mkdir(parents=True)
    ca_file = col_dir / "collector-ca.crt"
    ca_file.write_text("STALE_OLD_CERT\n", encoding="utf-8")

    fresh_pem = "-----BEGIN CERTIFICATE-----\nFRESH_CERT_BODY\n-----END CERTIFICATE-----\n"
    cmd_str = _installer_command("https://127.0.0.1:9/install.sh", ca_pem=fresh_pem)
    assert "[ ! -s " not in cmd_str
    ca_only = cmd_str.split("set --;")[0] + ")"
    subprocess.run(["bash", "-c", ca_only], env={"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}, check=True)
    assert ca_file.read_text(encoding="utf-8") == fresh_pem

    # 2. Online `/api/collector/v1/install.sh` is generated directly from `scripts/install-mac-collector.sh`
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute(
            "INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES ('u_admin', 'admin', '管理员', ?, 'admin', '["eu"]', 1)
            """,
            (hash_password("pass_123"),),
        )
        conn.commit()

    (tmp_path / "collector-ca.crt").write_text(fresh_pem, encoding="utf-8")
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v2117-10-unified-secret-32",
    )
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"}).status_code == 200
        tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        online_sh = client.get(f"/api/collector/v1/install.sh?token={tok}").text

    canonical_sh = (REPO_ROOT / "scripts/install-mac-collector.sh").read_text(encoding="utf-8")
    canonical_body = "\n".join(canonical_sh.splitlines()[1:]).strip()
    assert canonical_body in online_sh
    assert "PlistBuddy" in canonical_sh
    assert "_MASReceipt" in canonical_sh
    assert "暂不支持免关 SIP 的 arm64 LLDB 自动提取" not in canonical_sh

    for label, text in (("online_sh", online_sh), ("canonical_sh", canonical_sh)):
        syn = subprocess.run(["bash", "-n"], input=text, text=True, capture_output=True, check=False)
        assert syn.returncode == 0, f"{label}: {syn.stderr}"


def test_darwin_host_isolation_never_polls_live_lsof_or_debugserver_under_mock_runners(tmp_path: Path, monkeypatch):
    import sys
    import time
    from tests import test_wx_key_macos_lldb_bootstrap as boot_tests

    monkeypatch.setattr(sys, "platform", "darwin")
    for sub in ("g1", "g2", "g3"):
        (tmp_path / sub).mkdir()

    def _forbid_real_subproc(*a, **kw):
        raise AssertionError(f"Unit test with mocked runner leaked real subprocess call on darwin: {a}")

    monkeypatch.setattr(subprocess, "run", _forbid_real_subproc)

    boot_tests.test_check_signature_and_prepare_wechat_for_lldb_guards(tmp_path / "g1")
    boot_tests.test_probe_wx_cli_has_account_checks_key_list_and_candidates(tmp_path / "g2", monkeypatch)

    t0 = time.monotonic()
    boot_tests.test_capture_raw_key_via_lldb_existing_and_virgin_first_login(tmp_path / "g3")
    assert (time.monotonic() - t0) < 5.0
