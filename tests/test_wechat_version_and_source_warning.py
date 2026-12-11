"""Tests for local macOS WeChat version detection and wx-cli compatibility warnings."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import plistlib

from fastapi.testclient import TestClient
import httpx

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db

ACCOUNT = "wxid_owner_01"


def _make_fake_wechat_app(base: Path, *, version: str = "4.0.3", app_store: bool = False) -> Path:
    app_dir = base / "WeChat.app"
    contents = app_dir / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    with (contents / "Info.plist").open("wb") as f:
        plistlib.dump(
            {
                "CFBundleIdentifier": "com.tencent.xinWeChat",
                "CFBundleShortVersionString": version,
                "CFBundleVersion": "28501",
            },
            f,
        )
    if app_store:
        receipt_dir = contents / "_MASReceipt"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        (receipt_dir / "receipt").write_bytes(b"mas-receipt")
    return app_dir


def _setup_client(tmp_path: Path) -> TestClient:
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id) VALUES (?)", (ACCOUNT,))
        conn.commit()
    src_cfg = tmp_path / "source.json"
    src_cfg.write_text(
        json.dumps({"base_url": "http://127.0.0.1:9100", "expected_account_id": ACCOUNT}),
        encoding="utf-8",
    )
    app = create_app(Settings(data_dir=tmp_path, source_config=src_cfg), Services(auto_run=False))
    return TestClient(app)


def test_detect_macos_wechat_app_plist_and_mas_receipt(tmp_path: Path):
    from wechat_agent.source.wechat_app import detect_macos_wechat_app

    missing = detect_macos_wechat_app(tmp_path / "NotInstalled.app")
    assert missing == {"installed": False, "version": "", "is_app_store": False}

    dmg_app = _make_fake_wechat_app(tmp_path / "dmg", version="4.0.5", app_store=False)
    assert detect_macos_wechat_app(dmg_app) == {
        "installed": True,
        "version": "4.0.5",
        "is_app_store": False,
    }

    mas_app = _make_fake_wechat_app(tmp_path / "mas", version="4.0.6", app_store=True)
    assert detect_macos_wechat_app(mas_app) == {
        "installed": True,
        "version": "4.0.6",
        "is_app_store": True,
    }


def test_source_status_reports_healthy_patched_wx_cli_and_wechat_version(tmp_path: Path, monkeypatch):
    import wechat_agent.api.v2_workspace as v2_mod

    fake_app = _make_fake_wechat_app(tmp_path, version="4.0.3", app_store=False)
    monkeypatch.setattr(v2_mod, "DEFAULT_WECHAT_APP_PATH", fake_app, raising=False)

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ready": True,
                "worker_id": "w1",
                "cli_version": "0.7.4+wechat-agent.2",
                "current_account": {"wxid": ACCOUNT, "name": "我"},
                "metadata": {
                    "contract": "wechat-agent-source-v1",
                    "patch_id": "wechat-agent.2",
                    "mode": "sqlcipher",
                    "generation": 2,
                    "resolver_generation": 2,
                    "refreshed_at": "2026-12-11T06:00:00Z",
                    "refresh_state": "ready",
                },
            },
        )

    monkeypatch.setattr(
        v2_mod,
        "_build_probe_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=2.0),
        raising=False,
    )

    client = _setup_client(tmp_path)
    resp = client.get(f"/api/v2/source/status?account_id={ACCOUNT}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ready"] is True
    assert data["warning_level"] == "none"
    assert data["cli_version"] == "0.7.4+wechat-agent.2"
    assert data["wechat_version"] == "4.0.3"
    assert data["wechat_is_app_store"] is False


def test_source_status_warns_incompatible_on_wechat_upgrade_or_unpatched_wx_cli(tmp_path: Path, monkeypatch):
    import wechat_agent.api.v2_workspace as v2_mod

    fake_app = _make_fake_wechat_app(tmp_path, version="4.1.0", app_store=True)
    monkeypatch.setattr(v2_mod, "DEFAULT_WECHAT_APP_PATH", fake_app, raising=False)

    # Case 1: wx-cli running without identity patch (vanilla 0.7.4)
    def _unpatched_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ready": True,
                "worker_id": "w1",
                "cli_version": "0.7.4",
                "current_account": {"wxid": ACCOUNT, "name": "我"},
            },
        )

    monkeypatch.setattr(
        v2_mod,
        "_build_probe_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_unpatched_handler), timeout=2.0),
        raising=False,
    )
    client = _setup_client(tmp_path)
    r1 = client.get(f"/api/v2/source/status?account_id={ACCOUNT}").json()
    assert r1["ready"] is False
    assert r1["warning_level"] == "incompatible"
    assert "补丁" in r1["message"] or "0.7.4+wechat-agent" in r1["message"]

    # Case 2: WeChat upgraded to 4.1.0 and wx-cli metadata refresh failed / DB read failed
    def _failed_refresh_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ready": False,
                "worker_id": "w1",
                "cli_version": "0.7.4+wechat-agent.2",
                "current_account": {"wxid": ACCOUNT, "name": "我"},
                "metadata": {
                    "contract": "wechat-agent-source-v1",
                    "patch_id": "wechat-agent.2",
                    "mode": "sqlcipher",
                    "generation": 1,
                    "resolver_generation": 0,
                    "refreshed_at": "2026-12-11T06:00:00Z",
                    "refresh_state": "failed",
                },
            },
        )

    monkeypatch.setattr(
        v2_mod,
        "_build_probe_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_failed_refresh_handler), timeout=2.0),
        raising=False,
    )
    r2 = client.get(f"/api/v2/source/status?account_id={ACCOUNT}").json()
    assert r2["ready"] is False
    assert r2["warning_level"] == "incompatible"
    assert "4.1.0" in r2["message"]


def test_source_status_warns_account_mismatch_when_other_wxid_active(tmp_path: Path, monkeypatch):
    import wechat_agent.api.v2_workspace as v2_mod

    fake_app = _make_fake_wechat_app(tmp_path, version="4.0.3", app_store=False)
    monkeypatch.setattr(v2_mod, "DEFAULT_WECHAT_APP_PATH", fake_app, raising=False)

    def _mismatch_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ready": True,
                "worker_id": "w1",
                "cli_version": "0.7.4+wechat-agent.2",
                "current_account": {"wxid": "wxid_someone_else", "name": "别人"},
                "metadata": {
                    "contract": "wechat-agent-source-v1",
                    "patch_id": "wechat-agent.2",
                    "mode": "sqlcipher",
                    "generation": 1,
                    "resolver_generation": 1,
                    "refreshed_at": "2026-12-11T06:00:00Z",
                    "refresh_state": "ready",
                },
            },
        )

    monkeypatch.setattr(
        v2_mod,
        "_build_probe_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_mismatch_handler), timeout=2.0),
        raising=False,
    )
    client = _setup_client(tmp_path)
    data = client.get(f"/api/v2/source/status?account_id={ACCOUNT}").json()
    assert data["ready"] is False
    assert data["warning_level"] == "account_mismatch"
    assert data["active_account_id"] == "wxid_someone_else"


def test_source_status_treats_stale_or_running_metadata_cache_as_ready(tmp_path: Path, monkeypatch):
    import wechat_agent.api.v2_workspace as v2_mod

    fake_app = _make_fake_wechat_app(tmp_path, version="4.2.1", app_store=False)
    monkeypatch.setattr(v2_mod, "DEFAULT_WECHAT_APP_PATH", fake_app, raising=False)

    def _stale_handler(request: httpx.Request) -> httpx.Response:
        # Real wx-cli behavior when WeChat receives new messages: data_version changes -> refresh_state='stale', top-level ready=False
        return httpx.Response(
            200,
            json={
                "ready": False,
                "worker_id": "w1",
                "cli_version": "0.7.4+wechat-agent.2 (7bed9e7 2026-11-16)",
                "current_account": {"wxid": ACCOUNT, "name": "我"},
                "metadata": {
                    "contract": "wechat-agent-source-v1",
                    "patch_id": "wechat-agent.2",
                    "mode": "sqlcipher",
                    "generation": 1,
                    "resolver_generation": 1,
                    "refreshed_at": "2026-12-11T06:00:00Z",
                    "refresh_state": "stale",
                },
            },
        )

    monkeypatch.setattr(
        v2_mod,
        "_build_probe_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_stale_handler), timeout=2.0),
        raising=False,
    )
    client = _setup_client(tmp_path)
    data = client.get(f"/api/v2/source/status?account_id={ACCOUNT}").json()
    assert data["ready"] is True
    assert data["warning_level"] == "none"
    assert "在线" in data["message"]
