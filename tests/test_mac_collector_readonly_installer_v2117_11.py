from __future__ import annotations

from contextlib import closing
import importlib.util
from pathlib import Path
import plistlib
import subprocess

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.auth import CLOUD_SHARED_ACCOUNT_ID, hash_password
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_wx_key_module():
    path = REPO_ROOT / "scripts/wx_key_macos_42.py"
    spec = importlib.util.spec_from_file_location("wx_key_macos_42_readonly_v11", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prepare_wechat_never_modifies_bundle_or_quits_wechat(tmp_path: Path):
    mod = _load_wx_key_module()
    app = tmp_path / "WeChat.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    exe = app / "Contents" / "MacOS" / "WeChat"
    exe.write_bytes(b"official-binary")
    prov = app / "Contents" / "embedded.provisionprofile"
    prov.write_bytes(b"official-profile")
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "4.2.2", "CFBundleExecutable": "WeChat"})
    )

    called_cmds: list[list[str]] = []

    def strict_readonly_runner(cmd, **_kw):
        called_cmds.append(list(cmd))
        forbidden = {"xattr", "osascript", "DevToolsSecurity", "dscl"}
        assert not (forbidden & set(cmd)), f"Unexpected invasive command: {cmd}"
        assert "--sign" not in cmd, f"Must never re-sign WeChat.app: {cmd}"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res = mod.prepare_wechat_for_lldb(app, runner=strict_readonly_runner, interactive=False)
    assert res["ok"] is False
    assert res["status"] == "in_place_resign_disabled"
    assert exe.read_bytes() == b"official-binary"
    assert prov.read_bytes() == b"official-profile"
    assert not (app / "Contents" / ".embedded.provisionprofile.bak").exists()


def test_ensure_wx_cli_key_interactive_byok_without_touching_wechat(tmp_path: Path, monkeypatch, capsys):
    mod = _load_wx_key_module()
    # Simulate real macOS host where WeChat.app exists in standard search locations
    fake_home = tmp_path / "mac_host_home"
    simulated_host_wechat = fake_home / "Applications" / "WeChat.app"
    (simulated_host_wechat / "Contents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    fake_bin = tmp_path / "wx-cli"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    db_root = tmp_path / "xwechat_files"
    (db_root / "wxid_work01_1a2b" / "db_storage").mkdir(parents=True)

    saved: list[list[str]] = []
    valid_hex = "ab" * 32

    def runner(cmd, **_kw):
        saved.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    # 1. Mocked runner without explicit app_path must NOT probe host WeChat.app
    rc = mod.ensure_wx_cli_key_non_invasive(
        fake_bin,
        db_root=db_root,
        wxid="wxid_work01",
        input_fn=lambda _prompt: valid_hex,
        probe_fn=lambda _bin: False,
        runner=runner,
    )
    assert rc == 0
    assert saved == [[str(fake_bin), "key", "set", "wxid_work01_1a2b", valid_hex]]

    # 2. Explicit app_path checks signature read-only and warns if ad-hoc damaged
    explicit_cmds: list[list[str]] = []

    def adhoc_warn_runner(cmd, **_kw):
        explicit_cmds.append(list(cmd))
        if cmd[:2] == ["codesign", "-dv"]:
            return subprocess.CompletedProcess(cmd, 0, "", "Signature=adhoc\nCodeDirectory flags=0x2(adhoc)\n")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    capsys.readouterr()
    rc2 = mod.ensure_wx_cli_key_non_invasive(
        fake_bin,
        app_path=simulated_host_wechat,
        db_root=db_root,
        wxid="wxid_work01",
        input_fn=lambda _prompt: valid_hex,
        probe_fn=lambda _bin: False,
        runner=adhoc_warn_runner,
    )
    assert rc2 == 0
    assert explicit_cmds[0][:2] == ["codesign", "-dv"]
    assert explicit_cmds[1] == [str(fake_bin), "key", "set", "wxid_work01_1a2b", valid_hex]
    assert "非官方 ad-hoc 签名" in capsys.readouterr().err


def test_canonical_and_online_installer_use_non_invasive_ensure_key(tmp_path: Path):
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
        session_secret="cloud-v2117-11-readonly-secret32",
    )
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"}).status_code == 200
        tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        online_sh = client.get(f"/api/collector/v1/install.sh?token={tok}").text

    canonical_sh = (REPO_ROOT / "scripts/install-mac-collector.sh").read_text(encoding="utf-8")
    for label, content in (("canonical_sh", canonical_sh), ("online_sh", online_sh)):
        assert "--ensure-key" in content, label
        assert "--auto-extract-key" not in content, label
        syn = subprocess.run(["bash", "-n"], input=content, text=True, capture_output=True, check=False)
        assert syn.returncode == 0, f"{label}: {syn.stderr}"
