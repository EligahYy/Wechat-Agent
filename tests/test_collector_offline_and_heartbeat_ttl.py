from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.auth import CLOUD_SHARED_ACCOUNT_ID, hash_password
from wechat_agent.collector_daemon.cli import async_uninstall_collector
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db


def _setup_cloud_app(tmp_path: Path):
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
            VALUES ('u_admin', 'admin', '系统管理员', ?, 'admin', '["eu","us"]', 1)
            """,
            (hash_password("pass_123"),),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-offline-ttl-secret-32-chars",
    )
    return create_app(settings, Services(auto_run=False)), db_path


def test_stale_heartbeat_expires_to_offline_across_all_cloud_surfaces_while_preserving_mismatch(tmp_path: Path):
    app, db_path = _setup_cloud_app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"}).status_code == 200
        created = client.post(
            "/api/cloud/admin/collectors",
            json={
                "collector_wxid": "wxid_aiy75c1qgjcl22",
                "display_name": "系统管理员 (Danil77)",
                "owner_user_id": "u_admin",
                "default_region": "eu",
                "enabled": True,
            },
        )
        assert created.status_code == 201
        raw_token = created.json()["raw_token"]

        # 1. Fresh heartbeat -> online across admin monitor, onboarding, and sidebar source/status
        hb = client.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {raw_token}"},
            json={
                "active_wechat_wxid": "wxid_aiy75c1qgjcl22",
                "wechat_version": "4.2.1",
                "collector_version": "2.1.17",
                "wechat_unlocked": True,
            },
        )
        assert hb.status_code == 200
        assert client.get("/api/cloud/admin/collectors").json()["items"][0]["status"] == "online"
        assert client.get("/api/cloud/me/collector-onboarding").json()["collectors"][0]["status"] == "online"
        src_online = client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert src_online["ready"] is True
        assert src_online["warning_level"] == "none"

        # 2. Age last_heartbeat_at by 90 minutes (reproducing 18:37 vs 20:08 after collector stopped/uninstalled)
        #    and set pushed_today_date to yesterday -> status becomes offline & pushed_today_count resets to 0
        stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with closing(open_db(db_path)) as conn:
            conn.execute(
                """
                UPDATE collector_accounts
                SET last_heartbeat_at = ?, pushed_today_count = 2550, pushed_today_date = '2020-01-01'
                WHERE collector_wxid = 'wxid_aiy75c1qgjcl22'
                """,
                (stale_ts,),
            )
            conn.commit()

        admin_item = client.get("/api/cloud/admin/collectors").json()["items"][0]
        assert admin_item["status"] == "offline"
        assert admin_item["pushed_today_count"] == 0

        onboard_item = client.get("/api/cloud/me/collector-onboarding").json()["collectors"][0]
        assert onboard_item["status"] == "offline"
        assert onboard_item["pushed_today_count"] == 0

        src_stale = client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert src_stale["ready"] is False
        assert src_stale["warning_level"] == "offline"

        # 3. Account-mismatch circuit breaker remains sticky even when heartbeat ages past TTL
        with closing(open_db(db_path)) as conn:
            conn.execute(
                """
                UPDATE collector_accounts
                SET status = 'account_mismatch', active_wechat_wxid = 'wxid_personal_99', last_heartbeat_at = ?
                WHERE collector_wxid = 'wxid_aiy75c1qgjcl22'
                """,
                (stale_ts,),
            )
            conn.commit()
        assert client.get("/api/cloud/admin/collectors").json()["items"][0]["status"] == "account_mismatch"
        src_mis = client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert src_mis["warning_level"] == "account_mismatch"


def test_local_uninstall_without_purge_immediately_marks_cloud_collector_offline(tmp_path: Path, monkeypatch):
    app, _db_path = _setup_cloud_app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"}).status_code == 200
        created = client.post(
            "/api/cloud/admin/collectors",
            json={
                "collector_wxid": "wxid_aiy75c1qgjcl22",
                "display_name": "系统管理员 (Danil77)",
                "owner_user_id": "u_admin",
                "default_region": "eu",
                "enabled": True,
            },
        )
        raw_token = created.json()["raw_token"]

        assert (
            client.post(
                "/api/collector/v1/heartbeat",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={
                    "active_wechat_wxid": "wxid_aiy75c1qgjcl22",
                    "wechat_version": "4.2.1",
                    "collector_version": "2.1.17",
                    "wechat_unlocked": True,
                },
            ).status_code
            == 200
        )
        assert client.get("/api/cloud/admin/collectors").json()["items"][0]["status"] == "online"

    # Simulate local `wechat-collector uninstall` (purge_cloud=False) against ASGI transport
    fake_home = tmp_path / "mac_home"
    col_home = fake_home / ".wechat-agent-collector"
    col_home.mkdir(parents=True)
    (fake_home / "Library" / "LaunchAgents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    import wechat_agent.collector_daemon.cli as daemon_cli

    monkeypatch.setattr(daemon_cli, "stop_managed", lambda *a, **kw: None)

    cfg_path = col_home / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "cloud_base_url": "https://testserver",
                "collector_token": raw_token,
                "wx_cli_base_url": "http://127.0.0.1:9100",
                "state_db_path": str(col_home / "state.sqlite3"),
            }
        ),
        encoding="utf-8",
    )

    transport = httpx.ASGITransport(app=app)
    res = asyncio.run(
        async_uninstall_collector(
            config_path=cfg_path,
            purge_cloud=False,
            cloud_transport=transport,
        )
    )
    assert res["ok"] is True
    assert res["purged_cloud"] is False
    assert res["notified_offline"] is True

    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"}).status_code == 200
        items = client.get("/api/cloud/admin/collectors").json()["items"]
        assert len(items) == 1
        assert items[0]["collector_wxid"] == "wxid_aiy75c1qgjcl22"
        assert items[0]["status"] == "offline"
        src = client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert src["ready"] is False
        assert src["warning_level"] == "offline"
