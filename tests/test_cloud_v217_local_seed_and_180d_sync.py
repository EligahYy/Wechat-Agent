"""Regression tests for v2.1.8:
1. Initial collector sync lookback window defaults to unrestricted full history (`initial_lookback_days = 0`),
   and admin `resync-history` (`target_id = '*'`) resets collector cursors to backfill full chat history.
2. Automatic one-time Cloud startup bootstrap from Local Edition SQLite (`auto_seed_cloud_on_first_boot`),
   with ZERO manual UI import button or admin seed HTTP endpoint:
   - Only an absent cloud DB permits whole-file promotion. Preserve existing unconfirmed rows.
   - Marks `initial_local_seed_done = 1` (and renames `init_seed.sqlite3` -> `init_seed.sqlite3.done`) so subsequent
     restarts NEVER overwrite or disturb live team-maintained CRM data.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import shutil
from pathlib import Path
import sqlite3
import time

from fastapi.testclient import TestClient
import httpx

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.collector_daemon.cli import async_bind_collector, load_collector_config
from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db


def _make_cloud_settings(cloud_dir: Path) -> Settings:
    cloud_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=cloud_dir,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v218-auto-seed-secret-32ch",
    )


def _login(app, username: str = "admin", password: str = "admin_password_123") -> TestClient:
    c = TestClient(app)
    r = c.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_default_initial_lookback_is_unlimited_full_history_and_admin_resync_backfills_all(tmp_path: Path):
    assert CollectorConfig(cloud_base_url="http://x", collector_token="t").initial_lookback_days == 0

    settings = _make_cloud_settings(tmp_path / "cloud_data")
    app = create_app(settings, Services(auto_run=False))
    now_ts = int(time.time())
    ts_20d = now_ts - 20 * 86400
    ts_150d = now_ts - 150 * 86400
    ts_540d = now_ts - 540 * 86400

    def wx_mock(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/api/v1/health":
            return httpx.Response(
                200,
                json={
                    "ready": True,
                    "current_account": {"wxid": "wxid_aiy75c1qgjcl22", "name": "Danil77"},
                    "metadata": {"refresh_state": "ready", "generation": 1},
                },
            )
        if p in ("/api/v1/identity/contacts", "/api/v1/contacts", "/api/v1/identity/groups"):
            return httpx.Response(200, json={"items": [], "paging": {"has_more": False, "total": 0}})
        if p == "/api/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "items": [{"username": "56994524217@chatroom", "display_name": "Temu&云途货运半托欧海沟通群"}],
                    "paging": {"has_more": False, "total": 1},
                },
            )
        if p == "/api/v1/messages":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "sort_seq": 1,
                            "server_id": 70001,
                            "msg_type": 1,
                            "sub_type": 0,
                            "sender": "wxid_yuntu_peer",
                            "talker": "56994524217@chatroom",
                            "create_time": ts_540d,
                            "content": {"Text": "540天前的一年半跨年合作记录"},
                            "status": 2,
                        },
                        {
                            "sort_seq": 2,
                            "server_id": 70002,
                            "msg_type": 1,
                            "sub_type": 0,
                            "sender": "wxid_yuntu_peer",
                            "talker": "56994524217@chatroom",
                            "create_time": ts_150d,
                            "content": {"Text": "150天前的半年内历史合作报价记录"},
                            "status": 2,
                        },
                        {
                            "sort_seq": 3,
                            "server_id": 70003,
                            "msg_type": 1,
                            "sub_type": 0,
                            "sender": "wxid_yuntu_peer",
                            "talker": "56994524217@chatroom",
                            "create_time": ts_20d,
                            "content": {"Text": "20天前的近期发货记录"},
                            "status": 2,
                        },
                    ],
                    "paging": {"has_more": False, "total": 3},
                },
            )
        return httpx.Response(404)

    with TestClient(app):
        admin_c = _login(app)
        tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = admin_c.get(f"/api/collector/v1/install.sh?token={tok}").text
        assert "全量历史" in install_sh

        cfg_path = tmp_path / "collector" / "config.json"
        asyncio.run(
            async_bind_collector(
                config_path=cfg_path,
                cloud_base_url="http://testserver",
                bind_token=tok,
                selected_wxid="wxid_aiy75c1qgjcl22",
                selected_nickname="Danil77",
                cloud_transport=httpx.ASGITransport(app=app),
            )
        )
        loaded_cfg = load_collector_config(cfg_path)
        assert loaded_cfg.initial_lookback_days == 0

        short_cfg = CollectorConfig(
            cloud_base_url="http://testserver",
            collector_token=loaded_cfg.collector_token,
            expected_wxid="wxid_aiy75c1qgjcl22",
            state_db_path=loaded_cfg.state_db_path,
            initial_lookback_days=30,
        )
        short_daemon = CollectorDaemon(
            short_cfg,
            cloud_transport=httpx.ASGITransport(app=app),
            wx_transport=httpx.MockTransport(wx_mock),
        )
        first_res = asyncio.run(short_daemon.run_sync_cycle())
        assert first_res["status"] == "ok"
        assert first_res["pushed_messages"] == 1

        trigger_res = admin_c.post("/api/cloud/admin/collectors/wxid_aiy75c1qgjcl22/resync-history")
        assert trigger_res.status_code == 200
        assert trigger_res.json()["ok"] is True

        second_res = asyncio.run(short_daemon.run_sync_cycle())
        assert second_res["status"] == "ok"
        assert second_res["pushed_messages"] == 3


def test_auto_seed_on_first_boot_runs_exactly_once_without_ui_endpoint_and_never_overwrites_team_edits(tmp_path: Path):
    # 1. Build a curated Local Edition Schema 42 SQLite DB
    local_db_path = tmp_path / "local_edition" / "archive.sqlite3"
    local_db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(open_db(local_db_path)) as lconn:
        from unittest.mock import patch
        from wechat_agent.storage import db
        with patch.object(db, "_MIGRATIONS", tuple(m for m in db._MIGRATIONS if m[0] <= 42)):
            migrate(lconn)
        now = "2026-12-20T10:00:00.000000Z"
        src_wxid = "wxid_aiy75c1qgjcl22"
        lconn.execute("INSERT INTO accounts (account_id, display_name, created_at) VALUES (?, 'Danil77', ?)", (src_wxid, now))
        lconn.execute("INSERT INTO purged_contacts (account_id, contact_id, purged_at) VALUES (?, 'wxid_private_friend', ?)", (src_wxid, now))
        lconn.execute(
            """
            INSERT INTO contacts (account_id, contact_id, remark, custom_remark, nickname, is_self, role, role_locked, role_source, contact_note)
            VALUES
              (?, 'wxid_merchant_boss', '老周', '云途老周(核心大客)', 'Zhou', 0, 'merchant', 1, 'manual', '每周三固定走两柜'),
              (?, 'wxid_merchant_ops', '小陈', '云途单证小陈', 'Chen', 0, 'merchant', 1, 'manual', '负责箱单发票')
            """,
            (src_wxid, src_wxid),
        )
        lconn.execute(
            "INSERT INTO conversations (account_id, conversation_id, kind, title) VALUES (?, 'wxid_merchant_boss', 'private', '老周')",
            (src_wxid,),
        )
        lconn.execute(
            """
            INSERT INTO messages (account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, revision, raw_json)
            VALUES (?, 'wx-cli:wxid_merchant_boss:5001', 'wxid_merchant_boss', 'wxid_merchant_boss', '2026-08-15T09:00:00Z', 'text', '8月份德国海运普船两柜已装完', '1', 1, '{}')
            """,
            (src_wxid,),
        )
        lconn.execute(
            """
            INSERT INTO companies (
                account_id, company_id, company_name, name_confirmed, primary_contact_id,
                stage, stage_locked, rolling_memory, manual_note, last_message_at,
                target_markets, preferred_channels, cargo_category, typical_volume,
                created_at, updated_at
            ) VALUES (
                ?, 'co_curated_yuntu', '深圳云途欧洲贸易有限公司', 1, 'wxid_merchant_boss',
                '报价促单', 1, '长期稳定走德国海运整柜', '重点VIP客户', '2026-12-20T09:00:00Z',
                'DE,FR', '欧线海运普船', '家居大件', '每周2*40HQ',
                ?, ?
            )
            """,
            (src_wxid, now, now),
        )
        lconn.execute(
            """
            INSERT INTO company_contacts (account_id, contact_id, company_id, created_at)
            VALUES
              (?, 'wxid_merchant_boss', 'co_curated_yuntu', ?),
              (?, 'wxid_merchant_ops', 'co_curated_yuntu', ?)
            """,
            (src_wxid, now, src_wxid, now),
        )
        lconn.execute(
            """
            INSERT INTO company_shops (account_id, shop_id, company_id, shop_name, merchant_entity_id, route_note, created_at)
            VALUES (?, 'shop_de_888', 'co_curated_yuntu', 'Yuntu Home DE', 'ent_888', '德国半托主店', ?)
            """,
            (src_wxid, now),
        )
        lconn.execute(
            """
            INSERT INTO company_todos (
                todo_id, account_id, company_id, contact_id, kind, title, reason, status, source, created_at, updated_at
            ) VALUES (
                'td_curated_1', ?, 'co_curated_yuntu', 'wxid_merchant_boss', 'manual', '跟进下周四德国整柜订舱', '客户已确认货好时间', 'open', 'manual', ?, ?
            )
            """,
            (src_wxid, now, now),
        )

        lconn.commit()

    # 2. Pre-populate Cloud DB with raw unconfirmed collector rows (as if collector ran before initial seed),
    #    then place `init_seed.sqlite3` in `cloud_dir` and boot the Cloud app!
    cloud_dir = tmp_path / "cloud_data"
    settings = _make_cloud_settings(cloud_dir)
    cloud_db_path = cloud_dir / "archive.sqlite3"
    app_pre = create_app(settings, Services(auto_run=False))
    with TestClient(app_pre) as anon_pre:
        admin_pre = _login(app_pre)
        bind_tok = admin_pre.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        col_tok = anon_pre.post(
            "/api/collector/v1/bind",
            json={"bind_token": bind_tok, "collector_wxid": "wxid_aiy75c1qgjcl22", "wechat_nickname": "Danil77"},
        ).json()["collector_token"]

        with closing(open_db(cloud_db_path)) as cconn:
            now_c = "2026-12-22T15:00:00.000000Z"
            cconn.execute(
                """
                INSERT INTO contacts (account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state)
                VALUES
                  (?, 'wxid_merchant_boss', '老周', 'Zhou', 0, 'unknown', 0, 'active'),
                  (?, 'wxid_private_friend', '发小', 'Buddy', 0, 'unknown', 0, 'active')
                """,
                (CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID),
            )
            cconn.execute(
                """
                INSERT INTO companies (account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, region, created_at, updated_at)
                VALUES (?, 'co_auto_shell', '老周', 0, 'wxid_merchant_boss', '新建联', 'eu', ?, ?)
                """,
                (CLOUD_SHARED_ACCOUNT_ID, now_c, now_c),
            )
            cconn.execute(
                "INSERT INTO company_contacts (account_id, region, contact_id, company_id, created_at) VALUES (?, 'eu', 'wxid_merchant_boss', 'co_auto_shell', ?)",
                (CLOUD_SHARED_ACCOUNT_ID, now_c),
            )
            cconn.execute(
                "INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id) VALUES (?, 'priv:wxid_aiy75c1qgjcl22:wxid_private_friend', 'private', '发小', 'wxid_aiy75c1qgjcl22', 'wxid_private_friend')",
                (CLOUD_SHARED_ACCOUNT_ID,),
            )
            cconn.execute(
                """
                INSERT INTO messages (account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, revision, raw_json)
                VALUES (?, 'wx-cli:priv%3Awxid_aiy75c1qgjcl22%3Awxid_private_friend:9001', 'priv:wxid_aiy75c1qgjcl22:wxid_private_friend', 'wxid_private_friend', ?, 'text', '周末出来吃饭吗', '1', 1, '{}')
                """,
                (CLOUD_SHARED_ACCOUNT_ID, now_c),
            )
            cconn.commit()

    shutil.copy2(local_db_path, cloud_dir / "init_seed.sqlite3")
    with TestClient(app_pre) as anon, closing(open_db(cloud_db_path)) as cconn:
        assert cconn.execute("SELECT company_id FROM companies").fetchone()[0] == "co_auto_shell"
        assert cconn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        assert anon.post("/api/collector/v1/heartbeat", headers={"Authorization": f"Bearer {col_tok}"},
                         json={"active_wechat_wxid": src_wxid}).status_code == 200

    cloud_dir = tmp_path / "fresh"
    settings = _make_cloud_settings(cloud_dir)
    cloud_db_path = cloud_dir / "archive.sqlite3"
    shutil.copy2(local_db_path, cloud_dir / "init_seed.sqlite3")

    # 3. Boot Cloud app -> lifespan MUST auto-seed from `init_seed.sqlite3` ONCE and rename it to `.done`!
    app_boot1 = create_app(settings, Services(auto_run=False))
    with TestClient(app_boot1) as anon:
        admin_c = _login(app_boot1)

        # Manual HTTP seed endpoints MUST NOT exist (zero UI misclick risk!)
        assert admin_c.get("/api/cloud/admin/seed-from-local/detect").status_code in (404, 405)
        assert admin_c.post("/api/cloud/admin/seed-from-local?region=eu", content=b"123").status_code in (404, 405)

        assert not (cloud_dir / "init_seed.sqlite3").exists()
        assert (cloud_dir / "init_seed.sqlite3.done").is_file()

        # Original local DB remains untouched at Schema 42
        with closing(sqlite3.connect(local_db_path)) as raw_lconn:
            assert raw_lconn.execute("SELECT version FROM schema_version WHERE singleton = 1").fetchone()[0] == 42

        # Bind the same Mac to the new deployment. Historical replay must not duplicate messages.
        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        col_tok = anon.post("/api/collector/v1/bind", json={
            "bind_token": bind_tok, "collector_wxid": src_wxid, "wechat_nickname": "Danil77",
        }).json()["collector_token"]
        push = anon.post("/api/collector/v1/push", headers={"Authorization": f"Bearer {col_tok}"}, json={
            "active_wechat_wxid": src_wxid, "messages": [
                {"conversation_id": "wxid_merchant_boss", "conversation_kind": "private", "server_id": sid,
                 "sender_id": "wxid_merchant_boss", "sent_at": now, "kind": "text", "body": "新消息"}
                for sid in ("5001", "5002")
            ],
        })
        assert push.status_code == 200, push.text
        with closing(open_db(cloud_db_path)) as cconn:
            assert cconn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert [r[0] for r in cconn.execute("SELECT body FROM messages ORDER BY ingest_seq")] == [
                "8月份德国海运普船两柜已装完", "新消息"]
            assert cconn.execute("SELECT count(*) FROM messages WHERE ingested_by_wxid=?", (src_wxid,)).fetchone()[0] == 2
            assert cconn.execute("SELECT contact_note FROM contacts WHERE contact_id='wxid_merchant_ops'").fetchone()[0] == "负责箱单发票"
            assert cconn.execute("SELECT shop_name FROM company_shops").fetchone()[0] == "Yuntu Home DE"
            assert cconn.execute("SELECT title FROM company_todos WHERE todo_id='td_curated_1'").fetchone()[0].startswith("跟进")

        hb = anon.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {col_tok}"},
            json={"active_wechat_wxid": "wxid_aiy75c1qgjcl22", "wechat_version": "4.2.1"},
        )
        assert hb.status_code == 200
        assert any(b["target_id"] == "wxid_private_friend" for b in hb.json()["blacklist"])

        with closing(open_db(cloud_db_path)) as cconn:
            assert cconn.execute(
                "SELECT 1 FROM companies WHERE account_id = ? AND company_id = 'co_auto_shell'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone() is None
            curated_co = cconn.execute(
                "SELECT company_name, stage, manual_note FROM companies WHERE account_id = ? AND company_id = 'co_curated_yuntu'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()
            assert curated_co is not None
            assert curated_co["company_name"] == "深圳云途欧洲贸易有限公司"
            assert curated_co["stage"] == "报价促单"

            # Team now updates live CRM data (`stage = '已下单'`, `manual_note = '团队已跟进成交'`)
            cconn.execute(
                "UPDATE companies SET stage = '已下单', manual_note = '团队已跟进成交' WHERE account_id = ? AND company_id = 'co_curated_yuntu'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            )
            cconn.commit()

    # 4. Even if `init_seed.sqlite3` is copied back and Cloud app restarts, one-time sentinel MUST NOT overwrite team data!
    shutil.copy2(local_db_path, cloud_dir / "init_seed.sqlite3")
    app_boot2 = create_app(settings, Services(auto_run=False))
    with TestClient(app_boot2):
        with closing(open_db(cloud_db_path)) as cconn:
            after_reboot = cconn.execute(
                "SELECT stage, manual_note FROM companies WHERE account_id = ? AND company_id = 'co_curated_yuntu'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()
            assert after_reboot["stage"] == "已下单"
            assert after_reboot["manual_note"] == "团队已跟进成交"
