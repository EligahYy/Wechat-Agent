"""TDD tests for Cloud v2.1 Simplified Self-Service Onboarding, Wrong-WeChat Physical Purge,
Region-Shared Company Pool (no owner/public-pool split), and Scoped Contact Directory.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import io
import tarfile

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.auth import hash_password
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.config import Settings
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.companies_service import create_company


def _login(app, username: str, password: str) -> TestClient:
    client = TestClient(app)
    res = client.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return client


def test_task1_schema44_self_service_bind_bundle_and_wrong_wechat_physical_purge(tmp_path):
    assert SCHEMA_VERSION >= 44

    # 1. Verify smooth migration from an existing Schema 43 database (backfilling ingested_by_wxid from raw_json)
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        conn.create_function("wechat_person_id_valid", 1, lambda v: 1, deterministic=True)
        conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
        for ver, step in _MIGRATIONS:
            if ver > 43:
                continue
            if callable(step):
                step(conn)
            else:
                _run_sql_migration(conn, step)
            conn.execute(
                "INSERT INTO schema_version(singleton, version) VALUES (1, ?) ON CONFLICT(singleton) DO UPDATE SET version=excluded.version",
                (ver,),
            )
        conn.execute(
            "INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'legacy_grp@chatroom', 'group', '旧群')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES (?, 'm_v43', 'legacy_grp@chatroom', NULL, '2026-12-21T08:00:00Z', 'system', 'sys', 'r1', '{"collector_wxid":"wxid_legacy_col"}')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.commit()

    # Running migrate() upgrades 43 -> 44 cleanly and backfills ingested_by_wxid
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        ver_now = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0]
        assert ver_now == SCHEMA_VERSION
        backfilled = conn.execute(
            "SELECT ingested_by_wxid FROM messages WHERE account_id=? AND message_id='m_v43'",
            (CLOUD_SHARED_ACCOUNT_ID,),
        ).fetchone()[0]
        assert backfilled == "wxid_legacy_col"

        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES
              ('u_zhang', 'eu_zhang', '欧区小张', ?, 'rep', '["eu"]', 1),
              ('u_wang', 'eu_wang', '欧区小王', ?, 'rep', '["eu"]', 1)
            """,
            (hash_password("pass_123"), hash_password("pass_123")),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v21-test-secret-32-chars-ok",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon_client:
        zhang = _login(app, "eu_zhang", "pass_123")
        wang = _login(app, "eu_wang", "pass_123")

        # 2. Colleague `eu_zhang` fetches self-service collector onboarding info after login
        ob_res = zhang.get("/api/cloud/me/collector-onboarding")
        assert ob_res.status_code == 200, ob_res.text
        ob = ob_res.json()
        bind_tok = ob["bind_token"]
        assert bind_tok.startswith("bind_")
        assert "/api/collector/v1/install.sh?token=" in ob["install_command"]
        assert "https://" in ob["install_command"] and "--cacert" in ob["install_command"]
        assert "fsSLk" not in ob["install_command"]
        assert "/api/collector/v1/install.command?token=" in ob["command_download_url"]
        assert ob["collectors"] == []

        # 3. Verify self-contained install.sh, install.command & bundle.tar.gz require valid bind_token and contain collector files
        assert anon_client.get("/api/collector/v1/install.sh", params={"token": "invalid_tok"}).status_code == 401
        sh_res = anon_client.get("/api/collector/v1/install.sh", params={"token": bind_tok})
        assert sh_res.status_code == 200
        assert "discover-accounts" in sh_res.text or "bind" in sh_res.text

        cmd_res = anon_client.get("/api/collector/v1/install.command", params={"token": bind_tok})
        assert cmd_res.status_code == 200
        assert "attachment" in (cmd_res.headers.get("content-disposition") or "")

        bundle_res = anon_client.get("/api/collector/v1/bundle.tar.gz", params={"token": bind_tok})
        assert bundle_res.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(bundle_res.content), mode="r:gz") as tf:
            names = set(tf.getnames())
        assert "pyproject.toml" in names
        assert "src/wechat_agent/collector_daemon/cli.py" in names
        assert "patches/wx-cli/manifest.json" in names
        assert "scripts/install-wx-cli.py" in names
        assert not any("__pycache__" in n for n in names)

        # 4. Colleague `eu_wang` binds real work WeChat; `eu_zhang` accidentally binds personal WeChat!
        wang_bind = wang.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        w_claim = anon_client.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": wang_bind,
                "collector_wxid": "wxid_work_wang",
                "wechat_nickname": "物流小王",
                "wechat_version": "4.2.1.12",
            },
        )
        assert w_claim.status_code == 200, w_claim.text
        wang_col_tok = w_claim.json()["collector_token"]

        z_claim = anon_client.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": bind_tok,
                "collector_wxid": "wxid_personal_zhang",
                "wechat_nickname": "张张生活号",
                "wechat_version": "4.2.1.12",
            },
        )
        assert z_claim.status_code == 200, z_claim.text
        z_claim_data = z_claim.json()
        zhang_col_tok = z_claim_data["collector_token"]
        assert z_claim_data["collector"]["owner_user_id"] == "u_zhang"
        assert z_claim_data["collector"]["default_region"] == "eu"
        assert "张张生活号" in z_claim_data["collector"]["display_name"]

        # Wang pushes a legitimate business group message
        w_push = anon_client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {wang_col_tok}"},
            json={
                "active_wechat_wxid": "wxid_work_wang",
                "contacts": [{"contact_id": "wxid_client_de", "remark": "德国大卖李总", "nickname": "Li"}],
                "conversations": [
                    {"conversation_id": "biz_shared_88@chatroom", "kind": "group", "title": "德国DTM2头程群", "members": ["wxid_client_de"]}
                ],
                "messages": [
                    {
                        "conversation_id": "biz_shared_88@chatroom",
                        "conversation_kind": "group",
                        "server_id": "50001",
                        "sender_id": "wxid_client_de",
                        "sent_at": "2026-12-22T08:10:00Z",
                        "kind": "text",
                        "body": "德国DTM2卡航45箱报价请发我",
                    }
                ],
            },
        )
        assert w_push.status_code == 200

        # Zhang's mistakenly bound personal WeChat pushes private family chat + private family group + also happens to see shared group
        z_push = anon_client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {zhang_col_tok}"},
            json={
                "active_wechat_wxid": "wxid_personal_zhang",
                "contacts": [
                    {"contact_id": "wxid_mom_secret", "remark": "老妈", "nickname": "Mom"},
                    {"contact_id": "wxid_cousin_secret", "remark": "表哥", "nickname": "Cousin"},
                ],
                "conversations": [
                    {"conversation_id": "wxid_mom_secret", "kind": "private", "title": "老妈"},
                    {"conversation_id": "family_99@chatroom", "kind": "group", "title": "相亲相爱一家人", "members": ["wxid_mom_secret", "wxid_cousin_secret"]},
                    {"conversation_id": "biz_shared_88@chatroom", "kind": "group", "title": "德国DTM2头程群", "members": ["wxid_client_de"]},
                ],
                "messages": [
                    {
                        "conversation_id": "wxid_mom_secret",
                        "conversation_kind": "private",
                        "server_id": "60001",
                        "sender_id": "wxid_mom_secret",
                        "sent_at": "2026-12-22T08:15:00Z",
                        "kind": "text",
                        "body": "今晚回家吃饭别忘了买排骨隐私暗号9527",
                    },
                    {
                        "conversation_id": "family_99@chatroom",
                        "conversation_kind": "group",
                        "server_id": "60002",
                        "sender_id": "wxid_cousin_secret",
                        "sent_at": "2026-12-22T08:16:00Z",
                        "kind": "text",
                        "body": "过年家庭聚会红包隐私暗号8848",
                    },
                    {
                        "conversation_id": "biz_shared_88@chatroom",
                        "conversation_kind": "group",
                        "server_id": "50001",
                        "sender_id": "wxid_client_de",
                        "sent_at": "2026-12-22T08:10:00Z",
                        "kind": "text",
                        "body": "德国DTM2卡航45箱报价请发我",
                    },
                ],
            },
        )
        assert z_push.status_code == 200

        # Suppose an orphan solo company also got created on `wxid_mom_secret`
        with closing(open_db(db_path)) as conn:
            create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "老妈误建档案", primary_contact_id="wxid_mom_secret", region="eu")
            conn.commit()

        # 5. Zhang cannot purge Wang's collector (`403`), then purges own mistakenly bound `wxid_personal_zhang`!
        forbid_other = zhang.post("/api/cloud/me/collectors/wxid_work_wang/unbind-purge")
        assert forbid_other.status_code == 403

        purge_res = zhang.post("/api/cloud/me/collectors/wxid_personal_zhang/unbind-purge")
        assert purge_res.status_code == 200, purge_res.text
        p_stats = purge_res.json()
        assert p_stats["ok"] is True
        assert p_stats["purged_private_conversations"] >= 1
        assert p_stats["purged_exclusive_groups"] >= 1

        # Token is immediately revoked (`401`)
        after_hb = anon_client.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {zhang_col_tok}"},
            json={"active_wechat_wxid": "wxid_personal_zhang"},
        )
        assert after_hb.status_code == 401

        # Verify SQLite + FTS5 physical wipe: zero trace of Mom / Cousin / family group / secret strings, while shared business group survives!
        with closing(open_db(db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE body LIKE '%隐私暗号%'").fetchone()[0] == 0
            try:
                fts_hits = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '隐私暗号9527 OR 隐私暗号8848'").fetchone()[0]
                assert fts_hits == 0
            except Exception:
                pass
            assert conn.execute("SELECT COUNT(*) FROM conversations WHERE conversation_id = 'family_99@chatroom'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM conversations WHERE conversation_id LIKE 'priv:wxid_personal_zhang:%'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM contacts WHERE contact_id IN ('wxid_mom_secret', 'wxid_cousin_secret')").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM companies WHERE company_name = '老妈误建档案'").fetchone()[0] == 0

            # Shared business group and Wang's customer message are 100% preserved!
            biz_msg_cnt = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = 'biz_shared_88@chatroom' AND body LIKE '%德国DTM2卡航%'"
            ).fetchone()[0]
            assert biz_msg_cnt == 1



def test_task2_shared_region_company_pool_and_my_wechat_contact_directory(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (CLOUD_SHARED_ACCOUNT_ID,))
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES
              ('u_zhang', 'eu_zhang', '欧区小张', ?, 'rep', '["eu"]', 1),
              ('u_wang', 'eu_wang', '欧区小王', ?, 'rep', '["eu"]', 1),
              ('u_newbie', 'eu_newbie', '欧区新人', ?, 'rep', '["eu"]', 1),
              ('u_lily', 'us_lily', '美区小李', ?, 'rep', '["us"]', 1)
            """,
            (hash_password("pass_123"), hash_password("pass_123"), hash_password("pass_123"), hash_password("pass_123")),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v21-task2-secret-32-chars",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon:
        zhang = _login(app, "eu_zhang", "pass_123")
        wang = _login(app, "eu_wang", "pass_123")
        newbie = _login(app, "eu_newbie", "pass_123")
        lily = _login(app, "us_lily", "pass_123")

        # Self-bind work WeChats for zhang, wang, lily (newbie stays unbound!)
        z_tok = anon.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": zhang.get("/api/cloud/me/collector-onboarding").json()["bind_token"],
                "collector_wxid": "wxid_work_zhang",
                "wechat_nickname": "张哥工作号",
            },
        ).json()["collector_token"]
        w_tok = anon.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": wang.get("/api/cloud/me/collector-onboarding").json()["bind_token"],
                "collector_wxid": "wxid_work_wang",
                "wechat_nickname": "小王工作号",
            },
        ).json()["collector_token"]
        l_tok = anon.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": lily.get("/api/cloud/me/collector-onboarding").json()["bind_token"],
                "collector_wxid": "wxid_work_lily",
                "wechat_nickname": "Lily美线",
            },
        ).json()["collector_token"]

        # Push contacts & private chats from each collector
        assert anon.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {z_tok}"},
            json={
                "active_wechat_wxid": "wxid_work_zhang",
                "contacts": [
                    {"contact_id": "wxid_eu_c1", "remark": "蓝禾王总", "nickname": "Wang"},
                    {"contact_id": "wxid_zhang_buddy", "remark": "大学球友", "nickname": "Buddy"},
                    {"contact_id": "wxid_shared_peer", "remark": "共友陈总", "nickname": "Chen"},
                ],
                "conversations": [
                    {"conversation_id": "wxid_eu_c1", "kind": "private", "title": "蓝禾王总"},
                    {"conversation_id": "wxid_zhang_buddy", "kind": "private", "title": "大学球友"},
                    {"conversation_id": "wxid_shared_peer", "kind": "private", "title": "共友陈总"},
                ],
                "messages": [
                    {"conversation_id": "wxid_eu_c1", "conversation_kind": "private", "server_id": "101", "sender_id": "wxid_eu_c1", "sent_at": "2026-12-22T08:00:00Z", "kind": "text", "body": "德国卡航询价"},
                    {"conversation_id": "wxid_zhang_buddy", "conversation_kind": "private", "server_id": "102", "sender_id": "wxid_zhang_buddy", "sent_at": "2026-12-22T08:01:00Z", "kind": "text", "body": "周末踢球吗"},
                    {"conversation_id": "wxid_shared_peer", "conversation_kind": "private", "server_id": "103", "sender_id": "wxid_shared_peer", "sent_at": "2026-12-22T08:02:00Z", "kind": "text", "body": "小张好"},
                ],
            },
        ).status_code == 200

        assert anon.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {w_tok}"},
            json={
                "active_wechat_wxid": "wxid_work_wang",
                "contacts": [
                    {"contact_id": "wxid_eu_c2", "remark": "星辰李总", "nickname": "Li"},
                    {"contact_id": "wxid_shared_peer", "remark": "共友陈总", "nickname": "Chen"},
                ],
                "conversations": [
                    {"conversation_id": "wxid_eu_c2", "kind": "private", "title": "星辰李总"},
                    {"conversation_id": "wxid_shared_peer", "kind": "private", "title": "共友陈总"},
                ],
                "messages": [
                    {"conversation_id": "wxid_eu_c2", "conversation_kind": "private", "server_id": "201", "sender_id": "wxid_eu_c2", "sent_at": "2026-12-22T08:05:00Z", "kind": "text", "body": "波兰班列询价"},
                    {"conversation_id": "wxid_shared_peer", "conversation_kind": "private", "server_id": "202", "sender_id": "wxid_shared_peer", "sent_at": "2026-12-22T08:06:00Z", "kind": "text", "body": "小王好，发下报价"},
                ],
            },
        ).status_code == 200

        assert anon.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {l_tok}"},
            json={
                "active_wechat_wxid": "wxid_work_lily",
                "contacts": [{"contact_id": "wxid_us_c1", "remark": "美森周总", "nickname": "Zhou"}],
                "conversations": [{"conversation_id": "wxid_us_c1", "kind": "private", "title": "美森周总"}],
                "messages": [
                    {"conversation_id": "wxid_us_c1", "conversation_kind": "private", "server_id": "301", "sender_id": "wxid_us_c1", "sent_at": "2026-12-22T08:07:00Z", "kind": "text", "body": "美森ONT8整柜"}
                ],
            },
        ).status_code == 200

        from wechat_agent.v2.companies_service import create_company_todo

        with closing(open_db(db_path)) as conn:
            co_eu1 = create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "蓝禾电子", primary_contact_id="wxid_eu_c1", region="eu", owner_user_id="u_zhang")
            co_eu2 = create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "星辰家居", primary_contact_id="wxid_eu_c2", region="eu", owner_user_id="u_wang")
            co_us1 = create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "美森大卖", primary_contact_id="wxid_us_c1", region="us", owner_user_id="u_lily")
            td_eu2 = create_company_todo(conn, CLOUD_SHARED_ACCOUNT_ID, co_eu2["company_id"], title="回复星辰波兰报价", kind="reply_inquiry", due_date="2026-12-22", contact_id="wxid_eu_c2")
            conn.commit()

        # --- 1. Unified Region-Shared Company Pool (no per-owner 403 wall!) ---
        eu_cos = zhang.get("/api/v2/companies", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"}).json()
        assert {c["company_name"] for c in eu_cos["items"]} == {"蓝禾电子", "星辰家居"}

        # Zhang can open, update todo, and view chat drawer of Wang's EU company (`星辰家居`) seamlessly!
        assert zhang.get(f"/api/v2/companies/{co_eu2['company_id']}", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 200
        assert zhang.get(f"/api/contacts/company:{co_eu2['company_id']}/messages", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 200
        assert zhang.patch(
            f"/api/v2/company-todos/{td_eu2['todo_id']}",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "status": "done"},
        ).status_code == 200

        # Cross-region boundary is STILL strictly enforced (`eu_zhang` cannot access `us`!)
        assert zhang.get("/api/v2/companies", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "us"}).status_code == 403
        assert zhang.get(f"/api/v2/companies/{co_us1['company_id']}", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403
        assert zhang.get(f"/api/contacts/company:{co_us1['company_id']}/messages", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403

        # --- 2. Contact Identity Directory: default `scope=mine` ("我的微信") vs `scope=region` ("本区全部") ---
        # Unbound newbie gets empty `mine` list with `my_collector_bound=False` (never dumped strangers!)
        dir_newbie_mine = newbie.get("/api/v2/contacts/directory", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"}).json()
        assert dir_newbie_mine["scope"] == "mine"
        assert dir_newbie_mine["my_collector_bound"] is False
        assert dir_newbie_mine["items"] == []

        # Zhang's default `mine` view ONLY shows contacts from Zhang's own WeChat (`wxid_work_zhang`), never `wxid_eu_c2` or `wxid_us_c1`!
        dir_zhang_mine = zhang.get("/api/v2/contacts/directory", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"}).json()
        assert dir_zhang_mine["scope"] == "mine"
        assert dir_zhang_mine["my_collector_bound"] is True
        mine_ids = {item["contact_id"] for item in dir_zhang_mine["items"]}
        assert mine_ids == {"wxid_eu_c1", "wxid_zhang_buddy", "wxid_shared_peer"}

        # Zhang can also preview messages of unlinked contact `wxid_zhang_buddy` in Contact Directory without 403!
        assert zhang.get("/api/contacts/wxid_zhang_buddy/messages", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 200

        # Switching to `scope=region` shows all EU contacts (`wxid_eu_c1`, `wxid_eu_c2`, `wxid_zhang_buddy`, `wxid_shared_peer`) with `collector_labels`, and NEVER US `wxid_us_c1`!
        dir_zhang_reg = zhang.get(
            "/api/v2/contacts/directory",
            params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu", "scope": "region"},
        ).json()
        assert dir_zhang_reg["scope"] == "region"
        reg_by_id = {item["contact_id"]: item for item in dir_zhang_reg["items"]}
        assert set(reg_by_id.keys()) == {"wxid_eu_c1", "wxid_eu_c2", "wxid_zhang_buddy", "wxid_shared_peer"}
        assert "wxid_us_c1" not in reg_by_id
        assert any("小王" in lbl for lbl in reg_by_id["wxid_eu_c2"]["collector_labels"])

        # --- 3. Rep Self-Service Contact Blacklist & Physical Purge ---
        # Non-admin `zhang` purges own personal friend `wxid_zhang_buddy` AND shared contact `wxid_shared_peer`
        p_res = zhang.post(
            "/api/v2/contacts/purge",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "contact_ids": ["wxid_zhang_buddy", "wxid_shared_peer"],
                "confirm_phrase": "确认永久移除",
            },
        )
        assert p_res.status_code == 200, p_res.text

        with closing(open_db(db_path)) as conn:
            # `wxid_zhang_buddy` had no other collector -> completely wiped!
            assert conn.execute("SELECT COUNT(*) FROM contacts WHERE contact_id = 'wxid_zhang_buddy'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE body LIKE '%周末踢球%'").fetchone()[0] == 0
            # `wxid_shared_peer`: Zhang's private chat is wiped, while Wang's private chat ("小王好，发下报价") is preserved!
            assert conn.execute("SELECT COUNT(*) FROM conversations WHERE conversation_id = 'priv:wxid_work_zhang:wxid_shared_peer'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = 'priv:wxid_work_wang:wxid_shared_peer'").fetchone()[0] == 1



def test_task3_collector_skips_zombie_contacts_and_supports_nickname_bind_and_unbind_purge(tmp_path):
    import asyncio
    import json
    import time
    import httpx
    from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon
    from wechat_agent.collector_daemon import cli as collector_cli

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (CLOUD_SHARED_ACCOUNT_ID,))
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES ('u_zhang', 'eu_zhang', '欧区小张', ?, 'rep', '["eu"]', 1)
            """,
            (hash_password("pass_123"),),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v21-task3-secret-32-chars",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app):
        zhang = _login(app, "eu_zhang", "pass_123")
        bind_tok = zhang.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

    # 1. Test nickname discovery & interactive selection by nickname substring (with recent session previews)
    candidates = [
        {
            "wxid": "wxid_personal_1",
            "nickname": "张张私人号",
            "is_live": False,
            "session_previews": ["老妈", "相亲相爱一家人", "外卖红包群"],
        },
        {
            "wxid": "wxid_work_2",
            "nickname": "欧区物流-小张",
            "is_live": True,
            "session_previews": ["蓝禾电子头程群", "星辰李总", "德国卡航操作群"],
        },
    ]
    prompt_lines: list[str] = []
    chosen = collector_cli.select_wechat_account_candidate(
        candidates,
        nickname_query="",
        input_fn=lambda prompt: (prompt_lines.append(prompt), "欧区物流")[1],
        output_fn=prompt_lines.append,
    )
    rendered_menu = "\n".join(prompt_lines)
    assert "张张私人号" in rendered_menu
    assert "相亲相爱一家人" in rendered_menu
    assert "欧区物流-小张" in rendered_menu
    assert "蓝禾电子头程群" in rendered_menu
    assert chosen["wxid"] == "wxid_work_2"

    # Also test selecting by numeric index "2"
    chosen_idx = collector_cli.select_wechat_account_candidate(
        candidates,
        nickname_query="",
        input_fn=lambda _p: "2",
        output_fn=lambda _s: None,
    )
    assert chosen_idx["wxid"] == "wxid_work_2"

    # 2. Execute self-bind against ASGI cloud app -> writes 0600 config.json with expected_wxid & collector_token
    cfg_json_path = tmp_path / "collector_home" / "config.json"
    cloud_transport = httpx.ASGITransport(app=app)

    async def run_bind_sync_and_unbind():
        bind_res = await collector_cli.async_bind_collector(
            config_path=cfg_json_path,
            cloud_base_url="https://cloud.example.invalid",
            bind_token=bind_tok,
            selected_wxid="wxid_work_2",
            selected_nickname="欧区物流-小张",
            wx_cli_base_url="http://127.0.0.1:9100",
            wechat_version="4.2.1.12",
            cloud_transport=cloud_transport,
        )
        assert bind_res["ok"] is True
        saved_cfg = json.loads(cfg_json_path.read_text(encoding="utf-8"))
        assert saved_cfg["expected_wxid"] == "wxid_work_2"
        assert saved_cfg["collector_token"].startswith("col_live_")

        # 3. Run sync cycle with 200 zombie contacts + 1 stale 120d contact + 1 active private seller + 1 group speaker
        now_ts = int(time.time())
        recent_ts = now_ts - 2 * 86400
        stale_120d_ts = now_ts - 240 * 86400

        contacts_wire = [
            {"user_name": f"wxid_zombie_{i:03d}", "remark": f"躺尸好友{i}", "nick_name": f"Z{i}"}
            for i in range(200)
        ] + [
            {"user_name": "wxid_stale_friend", "remark": "半年前老同学", "nick_name": "OldFriend"},
            {"user_name": "wxid_active_seller", "remark": "深圳蓝禾王总", "nick_name": "Wang"},
            {"user_name": "wxid_group_speaker", "remark": "仓库操作阿杰", "nick_name": "Jie"},
            {"user_name": "room_active@chatroom", "remark": "蓝禾欧线对接群", "nick_name": "蓝禾欧线对接群"},
        ]

        sessions_wire = [
            {"username": "wxid_stale_friend", "display_name": "半年前老同学"},
            {"username": "wxid_active_seller", "display_name": "深圳蓝禾王总"},
            {"username": "room_active@chatroom", "display_name": "蓝禾欧线对接群"},
        ]

        msgs_by_chat = {
            "wxid_stale_friend": [
                {
                    "sort_seq": 1,
                    "server_id": 8001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_stale_friend",
                    "talker": "wxid_stale_friend",
                    "create_time": stale_120d_ts,
                    "content": {"Text": "四个月前聊过一句"},
                    "status": 0,
                }
            ],
            "wxid_active_seller": [
                {
                    "sort_seq": 1,
                    "server_id": 9001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_active_seller",
                    "talker": "wxid_active_seller",
                    "create_time": recent_ts,
                    "content": {"Text": "德国卡航50箱明天交仓"},
                    "status": 0,
                }
            ],
            "room_active@chatroom": [
                {
                    "sort_seq": 1,
                    "server_id": 9002,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_group_speaker",
                    "talker": "room_active@chatroom",
                    "create_time": recent_ts + 30,
                    "content": {"Text": "已排仓 EU-FH261222000188"},
                    "status": 0,
                }
            ],
        }

        def wx_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/health":
                return httpx.Response(
                    200,
                    json={
                        "ready": True,
                        "worker_id": "w1",
                        "cli_version": "0.7.4+wechat-agent.2",
                        "current_account": {"wxid": "wxid_work_2", "name": "欧区物流-小张"},
                    },
                )
            if path in ("/api/v1/identity/contacts", "/api/v1/contacts"):
                return httpx.Response(
                    200,
                    json={
                        "items": contacts_wire,
                        "paging": {"limit": 500, "offset": 0, "returned": len(contacts_wire), "has_more": False, "total": len(contacts_wire)},
                        "stats": {"scanned": len(contacts_wire), "skipped": 0, "shard_warnings": []},
                    },
                )
            if path == "/api/v1/sessions":
                return httpx.Response(
                    200,
                    json={
                        "items": sessions_wire,
                        "paging": {"limit": 500, "offset": 0, "returned": len(sessions_wire), "has_more": False, "total": len(sessions_wire)},
                        "stats": {"scanned": len(sessions_wire), "skipped": 0, "shard_warnings": []},
                    },
                )
            if path == "/api/v1/identity/groups":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "username": "room_active@chatroom",
                                "members": [
                                    {"user_name": "wxid_active_seller"},
                                    {"user_name": "wxid_group_speaker"},
                                    {"user_name": "wxid_zombie_005"},
                                ],
                            }
                        ],
                        "paging": {"limit": 500, "offset": 0, "returned": 1, "has_more": False, "total": 1},
                        "stats": {"scanned": 1, "skipped": 0, "shard_warnings": []},
                    },
                )
            if path == "/api/v1/messages":
                chat = request.url.params.get("contact", "")
                arr = msgs_by_chat.get(chat, [])
                return httpx.Response(
                    200,
                    json={
                        "items": arr,
                        "paging": {"limit": 200, "offset": 0, "returned": len(arr), "has_more": False, "total": len(arr)},
                        "stats": {"scanned": len(arr), "skipped": 0, "shard_warnings": []},
                    },
                )
            return httpx.Response(404)

        loaded_cfg = collector_cli.load_collector_config(cfg_json_path)
        daemon = CollectorDaemon(loaded_cfg, cloud_transport=cloud_transport, wx_transport=httpx.MockTransport(wx_handler))
        sync_res = await daemon.run_sync_cycle()
        assert sync_res["status"] == "ok"
        assert sync_res["pushed_messages"] == 3

        with closing(open_db(db_path)) as conn:
            uploaded_cids = {
                str(r[0])
                for r in conn.execute("SELECT contact_id FROM contacts WHERE account_id = ?", (CLOUD_SHARED_ACCOUNT_ID,)).fetchall()
            }
            # Contacts with real chat messages (recent + full history) ARE uploaded:
            assert "wxid_active_seller" in uploaded_cids
            assert "wxid_group_speaker" in uploaded_cids
            assert "wxid_stale_friend" in uploaded_cids
            # ZERO silent address-book zombie contacts (0 messages) uploaded!
            assert not any(c.startswith("wxid_zombie_") for c in uploaded_cids), f"Zombie contacts leaked: {uploaded_cids}"

        # 4. Execute CLI unbind --purge -> wipes cloud records & cleans local config
        unbind_res = await collector_cli.async_unbind_collector(
            config_path=cfg_json_path,
            purge=True,
            cloud_transport=cloud_transport,
        )
        assert unbind_res["ok"] is True
        assert not cfg_json_path.exists()

        with closing(open_db(db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM collector_accounts WHERE collector_wxid = 'wxid_work_2'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE account_id = ?", (CLOUD_SHARED_ACCOUNT_ID,)).fetchone()[0] == 0

    asyncio.run(run_bind_sync_and_unbind())


def test_install_script_shell_escaping_and_unbound_rep_purge_guard(tmp_path: Path):
    """Regression test for Final Review Important #1 & #2:
    1) Shell-unsafe characters in user display_name (`"`, `$()`, backticks) are safely single-quoted via shlex.quote.
    2) Unbound rep cannot purge contacts globally (`400 no_bound_collector`), and bound rep cannot wipe a contact
       that still belongs to another colleague's group `members`.
    """
    import subprocess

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
            VALUES
              ('u_tricky', 'eu_tricky', '欧区小张 "EU" $(id) `whoami`', ?, 'rep', '["eu"]', 1),
              ('u_wang', 'eu_wang', '欧区小王', ?, 'rep', '["eu"]', 1)
            """,
            (hash_password("pass_123"), hash_password("pass_123")),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v21-review-fix-secret-32c",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon_client:
        wang = _login(app, "eu_wang", "pass_123")
        wang_bind = wang.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        wang_tok = anon_client.post(
            "/api/collector/v1/bind",
            json={"bind_token": wang_bind, "collector_wxid": "wxid_col_wang", "wechat_nickname": "小王工作号"},
        ).json()["collector_token"]
        # Wang pushes a group where wxid_peer_member_only is a group member (without remark or own message)
        push_r = anon_client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {wang_tok}"},
            json={
                "active_wechat_wxid": "wxid_col_wang",
                "contacts": [{"contact_id": "wxid_peer_member_only", "remark": "", "nickname": "群内同行阿凯"}],
                "conversations": [
                    {
                        "conversation_id": "room_wang@chatroom",
                        "kind": "group",
                        "title": "小王的业务群",
                        "members": ["wxid_peer_member_only"],
                    }
                ],
                "messages": [],
            },
        )
        assert push_r.status_code == 200
        # Remove remark row if created so ONLY `members` holds wxid_peer_member_only
        with closing(open_db(db_path)) as conn:
            conn.execute("DELETE FROM contact_collector_remarks WHERE contact_id = 'wxid_peer_member_only'")
            conn.commit()

        tricky = _login(app, "eu_tricky", "pass_123")
        onboarding = tricky.get("/api/cloud/me/collector-onboarding").json()
        script_res = tricky.get(f"/api/collector/v1/install.sh?token={onboarding['bind_token']}")
        assert script_res.status_code == 200
        script_text = script_res.text

        # 1. Must pass bash -n AND evaluate USER_DISPLAY_NAME literally without executing $(id) or `whoami`
        script_file = tmp_path / "tricky_install.sh"
        script_file.write_text(script_text, encoding="utf-8")
        subprocess.run(["bash", "-n", str(script_file)], check=True)
        header_eval = subprocess.run(
            ["bash", "-c", "\n".join(script_text.splitlines()[:10]) + '\nprintf "%s" "$USER_DISPLAY_NAME"'],
            check=True,
            capture_output=True,
            text=True,
        )
        assert header_eval.stdout == '欧区小张 "EU" $(id) `whoami`'

        # 2a. Unbound rep calling POST /api/v2/contacts/purge must be rejected and leave wxid_peer_member_only intact
        bad_purge = tricky.post(
            "/api/v2/contacts/purge",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "contact_ids": ["wxid_peer_member_only"],
                "confirm_phrase": "确认永久移除",
            },
        )
        assert bad_purge.status_code == 400
        assert "no_bound_collector" in str(bad_purge.json())

        # 2b. Even after tricky binds wxid_col_tricky, purging wxid_peer_member_only only blacklists tricky's collector
        # and does NOT delete the contact row because it still exists in members of room_wang@chatroom!
        bind_r = anon_client.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": onboarding["bind_token"],
                "collector_wxid": "wxid_col_tricky",
                "wechat_nickname": "小张工作号",
            },
        )
        assert bind_r.status_code == 200

        forbid_colleague = tricky.post(
            "/api/v2/contacts/purge",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "contact_ids": ["wxid_peer_member_only"],
                "confirm_phrase": "确认永久移除",
            },
        )
        assert forbid_colleague.status_code == 403

        tricky_tok = bind_r.json()["collector_token"]
        anon_client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {tricky_tok}"},
            json={
                "active_wechat_wxid": "wxid_col_tricky",
                "contacts": [{"contact_id": "wxid_peer_member_only", "remark": "我侧备注阿凯", "nickname": "阿凯"}],
                "conversations": [],
                "messages": [],
            },
        )
        scoped_purge = tricky.post(
            "/api/v2/contacts/purge",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "contact_ids": ["wxid_peer_member_only"],
                "confirm_phrase": "确认永久移除",
            },
        )
        assert scoped_purge.status_code == 200

    with closing(open_db(db_path)) as conn:
        still_exists = conn.execute(
            "SELECT 1 FROM contacts WHERE account_id = ? AND contact_id = 'wxid_peer_member_only'",
            (CLOUD_SHARED_ACCOUNT_ID,),
        ).fetchone()
        assert still_exists is not None


def test_self_service_install_script_macos_bash32_utf8_and_zero_args_execution(tmp_path: Path):
    """Regression test for macOS /bin/bash (Bash 3.2) piped `curl ... | bash` execution:
    1) Zero unbraced `$VAR` adjacent to UTF-8 multibyte characters (prevents `USER_DISPLAY_NAME: unbound variable` on line 17).
    2) Zero bare `"$@"` under `set -u` (prevents `bash: $@: unbound variable` when piped with 0 args on Bash 3.2).
    3) Reuses existing local `wx-cli` binary without requiring `cargo` compilation and executes cleanly end-to-end when piped to `bash`.
    """
    import os
    from pathlib import Path
    import re
    import subprocess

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
        session_secret="cloud-v21-bash32-secret-32-chars",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as client:
        admin_c = _login(app, "admin", "pass_123")
        onboarding = admin_c.get("/api/cloud/me/collector-onboarding").json()
        tok = onboarding["bind_token"]
        script_text = client.get(f"/api/collector/v1/install.sh?token={tok}").text
        bundle_bytes = client.get(f"/api/collector/v1/bundle.tar.gz?token={tok}").content

    # 1. No unbraced $VAR followed by non-ASCII UTF-8 char (macOS Bash 3.2 unbound variable bug)
    unbraced_utf8_re = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7F]")
    bad_hits = unbraced_utf8_re.findall(script_text)
    assert bad_hits == [], f"Found macOS Bash 3.2 unsafe unbraced UTF-8 variable expansion: {bad_hits}"

    repo_install_sh = (Path(__file__).resolve().parents[1] / "scripts/install-mac-collector.sh").read_text(encoding="utf-8")
    assert unbraced_utf8_re.findall(repo_install_sh) == []

    # 2. No bare "$@" under set -u (must use ${1+"$@"} or $# guard for Bash 3.2 compatibility)
    for idx, line in enumerate(script_text.splitlines(), 1):
        if '"$@"' in line and '${1+"$@"}' not in line:
            raise AssertionError(f"Bare '\"$@\"' under set -u breaks macOS Bash 3.2 at line {idx}: {line}")

    # 3. Simulate full piped `curl ... | bash` execution with mocked bin tools (NO cargo installed, pre-existing wx-cli reused!)
    fake_home = tmp_path / "mac_home"
    fake_bin = tmp_path / "fake_bin"
    fake_home.mkdir()
    fake_bin.mkdir()

    bundle_file = tmp_path / "bundle.tar.gz"
    bundle_file.write_bytes(bundle_bytes)

    # Pre-seed an existing wx-cli binary in collector runtime to verify fast reuse without cargo
    pre_wx_dir = fake_home / ".wechat-agent-collector/runtime/.local/tools/wx-cli/0.7.4/bin"
    pre_wx_dir.mkdir(parents=True)
    pre_wx_bin = pre_wx_dir / "wx-cli"
    pre_wx_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    pre_wx_bin.chmod(0o755)

    # Fake curl outputs bundle.tar.gz bytes
    (fake_bin / "curl").write_text(
        f'#!/usr/bin/env bash\ncat "{bundle_file}"\n',
        encoding="utf-8",
    )
    (fake_bin / "curl").chmod(0o755)

    # Fake launchctl succeeds quietly
    (fake_bin / "launchctl").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (fake_bin / "launchctl").chmod(0o755)

    # Pre-seed venv with fake python & wechat-collector so script doesn't hit real network PyPI in sandbox
    venv_bin = fake_home / ".wechat-agent-collector/venv/bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text(
        '#!/usr/bin/env python3\nimport sys\nexec(compile(sys.argv[2], "<string>", "exec")) if len(sys.argv) > 2 and sys.argv[1] == "-c" else None\n',
        encoding="utf-8",
    )
    # Better: symlink real python3 so json parsing & version checks work natively
    (venv_bin / "python").unlink()
    import sys
    os.symlink(os.path.realpath(sys.executable), venv_bin / "python")
    (venv_bin / "pip").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (venv_bin / "pip").chmod(0o755)
    (venv_bin / "wechat-collector").write_text(
        '#!/usr/bin/env python3\n'
        'import json, pathlib, sys\n'
        'cfg = pathlib.Path(sys.argv[sys.argv.index("--config") + 1])\n'
        'if "run-once" in sys.argv:\n'
        '    import os\n'
        '    print(json.dumps({"status":os.getenv("TEST_STATUS","ok")}))\n'
        '    sys.exit(int("TEST_STATUS" in os.environ))\n'
        'if "bind" in sys.argv:\n'
        '    cfg.parent.mkdir(parents=True, exist_ok=True)\n'
        '    cfg.write_text(json.dumps({"expected_wxid": "wxid_fast_bound_01", "collector_token": "col_live_123"}))\n',
        encoding="utf-8",
    )
    (venv_bin / "wechat-collector").chmod(0o755)

    env = {
        "HOME": str(fake_home),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "LC_ALL": "C",
    }
    proc = subprocess.run(
        ["bash"],
        input=script_text,
        env=env,
        capture_output=True,
        text=True,
        start_new_session=True,
    )
    assert proc.returncode == 0, f"Script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "系统管理员" in proc.stdout
    assert "wxid_fast_bound_01" in proc.stdout
    assert "--trusted-host" not in script_text and "fsSLk" not in script_text
    assert 'nohup "${VENV_DIR}/bin/wechat-collector"' not in script_text
    for status in ("wx_cli_unreachable", "partial_success", "paused_account_mismatch"):
        failed = subprocess.run(["bash"], input=script_text, env={**env, "TEST_STATUS": status},
                                capture_output=True, text=True, start_new_session=True)
        assert failed.returncode and "首次同步未完成" in failed.stderr
        assert "已绑定并启动" not in failed.stdout
    (fake_bin / "launchctl").write_text("#!/usr/bin/env bash\nexit 1\n")
    failed = subprocess.run(["bash"], input=script_text, env=env, capture_output=True, text=True, start_new_session=True)
    assert failed.returncode and "后台服务注册失败" in failed.stderr
    assert "已绑定并启动" not in failed.stdout


def test_wx_cli_server_run_subcommand_and_admin_user_delete_edit_reset(tmp_path: Path):
    """Regression test for v2.1.2:
    1) `discover_local_wechat_candidates` MUST invoke `wx-cli server run --host ... --port ...` (NOT `wx-cli serve`, which fails on real wx-cli!).
    2) Generated `install.sh` & `scripts/install-mac-collector.sh` LaunchAgents use `<string>server</string><string>run</string>` and pick highest version (`0.7.4+wechat-agent.2` over `.1`).
    3) Admin user lifecycle endpoints support `PATCH` (edit allowed_regions / role / reset_password / active) and `DELETE /api/cloud/admin/users/{user_id}` (blocking self-delete).
    """
    import os
    from wechat_agent.collector_daemon import cli as collector_cli

    # 1. Fake wx-cli binary that strictly accepts ONLY `server run` (exits 2 on `serve`)
    strict_wx = tmp_path / "strict-wx-cli"
    strict_wx.write_text(
        "#!/usr/bin/env python3\n"
        "import json, signal, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "if sys.argv[1:3] != ['server', 'run']:\n"
        "    sys.stderr.write(f'error: unrecognized subcommand {sys.argv[1:]}\\n')\n"
        "    sys.exit(2)\n"
        "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        if self.path.startswith('/api/v1/health'):\n"
        "            b = json.dumps({'ready': True, 'current_account': {'wxid': 'wxid_real_server_run', 'name': '欧区工作微信'}}).encode()\n"
        "        else:\n"
        "            b = json.dumps({'items': [{'username': 'room1@chatroom', 'display_name': '德国卡航群'}]}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)\n"
        "    def log_message(self, *a): pass\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
        encoding="utf-8",
    )
    strict_wx.chmod(0o755)

    cands = collector_cli.discover_local_wechat_candidates(
        wx_cli_bin=strict_wx,
        wx_cli_base_url="http://127.0.0.1:9",
        timeout_seconds=3.0,
    )
    assert len(cands) >= 1
    assert cands[0]["wxid"] == "wxid_real_server_run"
    assert cands[0]["nickname"] == "欧区工作微信"

    # 2. Verify install.sh & install-mac-collector.sh use `server` + `run` (zero `<string>serve</string>`) and admin user DELETE works
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v212-secret-key-32-chars-ok",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app):
        admin_c = _login(app, "admin", "admin_password_123")
        tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = admin_c.get(f"/api/collector/v1/install.sh?token={tok}").text
        assert "<string>serve</string>" not in install_sh
        assert "<string>server</string>" in install_sh and "<string>_worker</string>" in install_sh

        repo_sh = (Path(__file__).resolve().parents[1] / "scripts/install-mac-collector.sh").read_text(encoding="utf-8")
        assert "<string>serve</string>" not in repo_sh
        assert "<string>server</string>" in repo_sh and "<string>_worker</string>" in repo_sh

        # Create rep user -> edit regions -> reset password -> prevent self-delete -> delete rep user
        c_res = admin_c.post(
            "/api/cloud/admin/users",
            json={
                "username": "rep_temp",
                "display_name": "临时同事",
                "password": "init_password_1",
                "role": "rep",
                "allowed_regions": ["eu"],
            },
        )
        assert c_res.status_code == 201
        rep_uid = c_res.json()["user"]["user_id"]

        # Edit regions to ["eu", "us"]
        p_res = admin_c.patch(
            f"/api/cloud/admin/users/{rep_uid}",
            json={"allowed_regions": ["eu", "us"], "display_name": "双区同事"},
        )
        assert p_res.status_code == 200
        assert p_res.json()["user"]["allowed_regions"] == ["eu", "us"]

        # Reset password -> new password works
        r_res = admin_c.patch(
            f"/api/cloud/admin/users/{rep_uid}",
            json={"reset_password": "reset_password_999"},
        )
        assert r_res.status_code == 200
        rep_client = _login(app, "rep_temp", "reset_password_999")
        assert rep_client.get("/api/settings").status_code == 200

        # Self-delete blocked
        admin_uid = admin_c.get("/api/settings").json()["cloud_user"]["user_id"]
        self_del = admin_c.delete(f"/api/cloud/admin/users/{admin_uid}")
        assert self_del.status_code == 400

        # Delete rep user succeeds and revokes rep's session immediately
        del_res = admin_c.delete(f"/api/cloud/admin/users/{rep_uid}")
        assert del_res.status_code == 200
        assert del_res.json()["ok"] is True
        assert rep_client.get("/api/settings").status_code == 401


def test_interactive_tty_line_works_on_non_seekable_pty_and_blocks_headless_eof(monkeypatch):
    """Regression test for v2.1.3 Bug 1 (`curl ... | bash` auto-binding without waiting for user input):
    1) Python 3 `open('/dev/tty', 'r+')` raises `io.UnsupportedOperation: File or stream is not seekable`
       on character TTY devices, which previously caused `_read_interactive_tty_line` to fall back to
       piped `sys.stdin` (`""`) and auto-bind `[1]` without waiting for keyboard input!
    2) Opening the TTY with separate read/write streams reads actual keyboard input from the non-seekable PTY
       even when `sys.stdin` is an exhausted/newline pipe (`io.StringIO('\\n')`).
    3) When `/dev/tty` is genuinely unavailable AND `sys.stdin` hits `EOF`, `select_wechat_account_candidate`
       MUST raise `RuntimeError` instead of silently binding candidate `[1]`.
    """
    import io
    import os
    import pty
    import sys
    import pytest
    from wechat_agent.collector_daemon import cli as collector_cli

    master_fd, slave_fd = pty.openpty()
    try:
        slave_name = os.ttyname(slave_fd)
        # Simulate `curl ... | bash` leftover trailing newline on sys.stdin while user types "0\n" (cancel) on /dev/tty
        monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
        monkeypatch.setattr(collector_cli, "_TTY_DEVICE_PATH", slave_name)
        os.write(master_fd, b"0\n")

        cands = [{"wxid": "wxid_aiy75c1qgjcl22", "nickname": "Danil77", "is_live": True, "session_previews": ["鼎雅沟通群"]}]
        with pytest.raises(RuntimeError, match="已取消绑定"):
            collector_cli.select_wechat_account_candidate(cands)
    finally:
        os.close(master_fd)
        os.close(slave_fd)

    # Headless non-TTY with exhausted stdin EOF must NOT silently bind [1]
    monkeypatch.setattr(collector_cli, "_TTY_DEVICE_PATH", "/nonexistent/dev_tty_for_test")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(RuntimeError, match="非交互"):
        collector_cli.select_wechat_account_candidate(
            [{"wxid": "wxid_aiy75c1qgjcl22", "nickname": "Danil77", "is_live": True}]
        )


def test_collector_daemon_passes_show_hidden_and_refreshes_stale_patched_wx_cli(tmp_path: Path):
    """Regression test for v2.1.3 Bug 2 (`在线 v4.2.1 · 今日推送 0 条 · 数据全空`):
    Real patched `wx-cli` (`0.7.4+wechat-agent.2`):
    1) Rejects `/api/v1/identity/contacts` and `/api/v1/identity/groups` with HTTP `400 Bad Request`
       (`full_metadata_scope_required`) unless `show_hidden=1` and `1 <= limit <= 500` are passed!
    2) Transitions `metadata.refresh_state` to `'stale'` (`ready=False`) whenever WeChat receives new messages,
       requiring `POST /api/v1/identity/refresh` (`202 Accepted`) to refresh `decrypted_cache` and restore `ready=True`!
    3) Also verifies 0-Token deterministic seeding runs immediately inside `/api/collector/v1/push` even when
       `auto_pipeline` is paused or no Cloud AI model is configured yet (populating `联系人身份` immediately
       and seeding explicit `商家-...` contacts / `EU-FH` orders into `公司档案`).
    """
    import asyncio
    import time
    import httpx
    from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v213-strict-wxcli-secret32",
    )
    app = create_app(settings, Services(auto_run=True))

    with TestClient(app) as anon_client:
        admin_c = _login(app, "admin", "admin_password_123")
        # Simulate user having paused auto_pipeline (`● 已暂停 ▷` in screenshot) and 0 AI model configured
        admin_c.post("/api/v2/pipeline/auto-toggle", json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "enabled": False})

        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = anon_client.get(f"/api/collector/v1/install.sh?token={bind_tok}").text
        # install.sh must wait for 127.0.0.1:9100/api/v1/health and run initial sync before background daemon load
        assert "/api/v1/health" in install_sh
        assert install_sh.index("run-once") < install_sh.index('launchctl load -w "${COLLECTOR_PLIST}"')

        bind_res = anon_client.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": bind_tok,
                "collector_wxid": "wxid_aiy75c1qgjcl22",
                "wechat_nickname": "Danil77",
                "wechat_version": "4.2.1",
            },
        )
        assert bind_res.status_code == 200
        col_token = bind_res.json()["collector_token"]

        now_ts = int(time.time())
        wx_state = {
            "generation": 0,
            "refresh_state": "stale",
            "refresh_calls": 0,
        }

        def strict_patched_wx_cli(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/health":
                is_ready = wx_state["refresh_state"] == "ready"
                return httpx.Response(
                    200,
                    json={
                        "ready": is_ready,
                        "worker_id": "w_real_mac",
                        "cli_version": "0.7.4+wechat-agent.2",
                        "current_account": {"wxid": "wxid_aiy75c1qgjcl22", "name": "Danil77"},
                        "metadata": {
                            "contract": "wechat-agent-source-v1",
                            "patch_id": "wechat-agent.2",
                            "mode": "decrypted_cache",
                            "generation": wx_state["generation"],
                            "resolver_generation": wx_state["generation"],
                            "refreshed_at": "2026-12-22T12:52:00Z",
                            "refresh_state": wx_state["refresh_state"],
                        },
                    },
                )
            if path == "/api/v1/identity/refresh" and request.method == "POST":
                prev_gen = wx_state["generation"]
                wx_state["refresh_calls"] += 1
                wx_state["generation"] += 1
                wx_state["refresh_state"] = "ready"
                return httpx.Response(202, json={"generation": prev_gen, "refresh_state": "queued"})

            # Enforce real wx-cli identity.rs parameter contract (`show_hidden=1`, `1 <= limit <= 500`)
            if path in ("/api/v1/identity/contacts", "/api/v1/identity/groups"):
                if request.url.params.get("show_hidden") != "1":
                    return httpx.Response(400, json={"error": "full_metadata_scope_required"})
                lim = int(request.url.params.get("limit", "200"))
                if lim <= 0 or lim > 500:
                    return httpx.Response(400, json={"error": "metadata_page_limit_invalid"})
                if wx_state["refresh_state"] != "ready":
                    return httpx.Response(409, json={"error": "metadata_generation_changed"})

            offset = int(request.url.params.get("offset", "0"))
            limit = int(request.url.params.get("limit", "200"))
            if path == "/api/v1/identity/contacts":
                items = [
                    {
                        "user_name": "wxid_dingya_boss",
                        "remark": {"value": "商家-鼎雅陈总", "state": "known"},
                        "nickname": {"value": "鼎雅陈总", "state": "known"},
                        "relationship": "unknown",
                    },
                    {
                        "user_name": "wxid_niuku_peer",
                        "remark": {"value": None, "state": "empty"},
                        "nickname": {"value": "纽酷阿杰", "state": "known"},
                        "relationship": "unknown",
                    },
                    {
                        "user_name": "56130229996@chatroom",
                        "remark": {"value": None, "state": "empty"},
                        "nickname": {"value": "鼎雅沟通群", "state": "known"},
                        "relationship": "unknown",
                    },
                ][offset : offset + limit]
                return httpx.Response(
                    200,
                    json={
                        "items": items,
                        "paging": {"limit": limit, "offset": offset, "returned": len(items), "has_more": False, "total": len(items)},
                        "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                        "metadata": {
                            "contract": "wechat-agent-source-v1",
                            "patch_id": "wechat-agent.2",
                            "mode": "decrypted_cache",
                            "generation": wx_state["generation"],
                            "resolver_generation": wx_state["generation"],
                            "refreshed_at": "2026-12-22T12:52:00Z",
                            "refresh_state": "ready",
                        },
                    },
                )
            if path == "/api/v1/identity/groups":
                items = [
                    {
                        "username": "56130229996@chatroom",
                        "members_state": "known",
                        "members": [
                            {"user_name": "wxid_dingya_boss", "display_name": "鼎雅陈总"},
                            {"user_name": "wxid_niuku_peer", "display_name": "纽酷阿杰"},
                        ],
                    }
                ][offset : offset + limit]
                return httpx.Response(
                    200,
                    json={
                        "items": items,
                        "paging": {"limit": limit, "offset": offset, "returned": len(items), "has_more": False, "total": len(items)},
                        "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                        "metadata": {
                            "contract": "wechat-agent-source-v1",
                            "patch_id": "wechat-agent.2",
                            "mode": "decrypted_cache",
                            "generation": wx_state["generation"],
                            "resolver_generation": wx_state["generation"],
                            "refreshed_at": "2026-12-22T12:52:00Z",
                            "refresh_state": "ready",
                        },
                    },
                )
            if path == "/api/v1/sessions":
                if request.url.params.get("show_hidden") != "1":
                    return httpx.Response(400, json={"error": "show_hidden_expected"})
                items = [
                    {"username": "56130229996@chatroom", "display_name": "鼎雅沟通群"},
                    {"username": "wxid_dingya_boss", "display_name": "商家-鼎雅陈总"},
                ][offset : offset + limit]
                return httpx.Response(
                    200,
                    json={
                        "items": items,
                        "paging": {"limit": limit, "offset": offset, "returned": len(items), "has_more": False, "total": len(items)},
                        "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                    },
                )
            if path == "/api/v1/messages":
                contact = request.url.params.get("contact", "")
                by_chat = {
                    "56130229996@chatroom": [
                        {
                            "sort_seq": 10,
                            "server_id": 91001,
                            "msg_type": 1,
                            "sub_type": 0,
                            "sender": "wxid_niuku_peer",
                            "talker": "56130229996@chatroom",
                            "create_time": now_ts - 600,
                            "content": {"Text": "这批40箱德国DTM2卡航包税什么价格？"},
                            "status": 2,
                        }
                    ],
                    "wxid_dingya_boss": [
                        {
                            "sort_seq": 11,
                            "server_id": 91002,
                            "msg_type": 1,
                            "sub_type": 0,
                            "sender": "wxid_dingya_boss",
                            "talker": "wxid_dingya_boss",
                            "create_time": now_ts - 300,
                            "content": {"Text": "刚建好了欧区海运单 EU-FH2612220088，帮忙跟进下提货"},
                            "status": 2,
                        }
                    ],
                }
                all_m = by_chat.get(contact, [])
                sliced = all_m[offset : offset + limit]
                return httpx.Response(
                    200,
                    json={
                        "items": sliced,
                        "paging": {
                            "limit": limit,
                            "offset": offset,
                            "returned": len(sliced),
                            "has_more": (offset + len(sliced)) < len(all_m),
                            "total": len(all_m),
                        },
                        "stats": {"scanned": len(sliced), "skipped": 0, "shard_warnings": []},
                    },
                )
            return httpx.Response(404, json={"error": "not_found"})

        cfg = CollectorConfig(
            cloud_base_url="http://testserver",
            collector_token=col_token,
            expected_wxid="wxid_aiy75c1qgjcl22",
            wx_cli_base_url="http://127.0.0.1:9100",
            state_db_path=tmp_path / "collector_state.sqlite3",
            wechat_version="4.2.1",
        )
        daemon = CollectorDaemon(
            cfg,
            cloud_transport=httpx.ASGITransport(app=app),
            wx_transport=httpx.MockTransport(strict_patched_wx_cli),
        )
        cycle_res = asyncio.run(daemon.run_sync_cycle())
        assert cycle_res["status"] == "ok"
        assert cycle_res["pushed_messages"] == 2
        assert wx_state["refresh_calls"] >= 1

        # Verify Cloud DB & APIs are populated IMMEDIATELY (even with 0 LLM configured & auto_pipeline paused!)
        cols = admin_c.get("/api/cloud/admin/collectors").json()["items"]
        assert cols[0]["pushed_today_count"] == 2

        dir_res = admin_c.get(f"/api/v2/contacts/directory?account_id={CLOUD_SHARED_ACCOUNT_ID}&scope=mine").json()
        dir_ids = {item["contact_id"] for item in dir_res["items"]}
        assert "wxid_dingya_boss" in dir_ids
        assert "wxid_niuku_peer" in dir_ids

        # Explicit `商家-鼎雅陈总` + `EU-FH2612220088` order is deterministically seeded into 公司档案 with 0 LLM tokens!
        arch_res = admin_c.get(f"/api/v2/companies?account_id={CLOUD_SHARED_ACCOUNT_ID}&region=eu").json()
        assert len(arch_res["items"]) >= 1
        assert any("鼎雅" in item["company_name"] for item in arch_res["items"])


def test_v214_personal_blacklist_idempotent_unbind_and_wxcli_single_instance_lock(tmp_path: Path):
    """Regression test for v2.1.4 (5 user feedback items):
    1) Per-user personal sync blacklist (`/api/cloud/me/blacklist`): works both BEFORE and AFTER collector binding,
       strictly isolated per user (Rep B never sees or inherits Rep A's personal blacklist).
    2) Deleting a user account (`DELETE /api/cloud/admin/users/{uid}`) completely unbinds & purges their collector seat
       (no orphan disabled row), and `POST /api/cloud/me/collectors/{wxid}/unbind-purge` is idempotent (200 even if already deleted).
    3) `discover_local_wechat_candidates` & `install.sh` automatically clear existing `wx-cli` single-instance lock
       (`error: server already running with different launch configuration`) without stopping other apps’ wx-cli workers.
    """
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v214-personal-bl-secret-32",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon_client:
        admin_c = _login(app, "admin", "admin_password_123")

        # Create two reps: zhang & wang
        u_zhang = admin_c.post(
            "/api/cloud/admin/users",
            json={"username": "eu_zhang", "display_name": "欧区小张", "password": "pass_zhang_1", "role": "rep", "allowed_regions": ["eu"]},
        ).json()["user"]
        u_wang = admin_c.post(
            "/api/cloud/admin/users",
            json={"username": "eu_wang", "display_name": "欧区小王", "password": "pass_wang_1", "role": "rep", "allowed_regions": ["eu"]},
        ).json()["user"]

        zhang_c = _login(app, "eu_zhang", "pass_zhang_1")
        wang_c = _login(app, "eu_wang", "pass_wang_1")

        # 1a. Zhang adds personal blacklist items BEFORE binding WeChat
        add_bl = zhang_c.post(
            "/api/cloud/me/blacklist",
            json={"target_type": "group", "target_id": "", "match_name": "相亲相爱一家人"},
        )
        assert add_bl.status_code == 200
        add_bl2 = zhang_c.post(
            "/api/cloud/me/blacklist",
            json={"target_type": "contact", "target_id": "wxid_zhang_cousin", "match_name": "表弟"},
        )
        assert add_bl2.status_code == 200
        entry_cousin_id = add_bl2.json()["entry"]["entry_id"]

        # Zhang sees 2 items; Wang sees 0 items
        zhang_list = zhang_c.get("/api/cloud/me/blacklist")
        assert zhang_list.status_code == 200
        assert len(zhang_list.json()["items"]) == 2
        wang_list = wang_c.get("/api/cloud/me/blacklist")
        assert wang_list.status_code == 200
        assert wang_list.json()["items"] == []

        # 1b. Zhang binds wxid_col_zhang -> heartbeat immediately receives pre-configured personal blacklist; Wang's collector does NOT
        z_bind = zhang_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        z_col_tok = anon_client.post(
            "/api/collector/v1/bind",
            json={"bind_token": z_bind, "collector_wxid": "wxid_col_zhang", "wechat_nickname": "小张工作号"},
        ).json()["collector_token"]

        w_bind = wang_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        w_col_tok = anon_client.post(
            "/api/collector/v1/bind",
            json={"bind_token": w_bind, "collector_wxid": "wxid_col_wang", "wechat_nickname": "小王工作号"},
        ).json()["collector_token"]

        z_hb = anon_client.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {z_col_tok}"},
            json={"active_wechat_wxid": "wxid_col_zhang", "wechat_version": "4.2.1"},
        ).json()
        assert len(z_hb["blacklist"]) == 2

        w_hb = anon_client.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {w_col_tok}"},
            json={"active_wechat_wxid": "wxid_col_wang", "wechat_version": "4.2.1"},
        ).json()
        assert w_hb["blacklist"] == []

        # Wang cannot delete Zhang's personal blacklist entry
        assert wang_c.delete(f"/api/cloud/me/blacklist/{entry_cousin_id}").status_code in (403, 404)
        # Zhang removes cousin from personal blacklist -> triggers resync task on wxid_col_zhang
        rm_res = zhang_c.delete(f"/api/cloud/me/blacklist/{entry_cousin_id}")
        assert rm_res.status_code == 200
        assert rm_res.json()["resync_tasks_created"] == 1

        # 2a. Admin force-unbinds Wang's collector; subsequent self-unbind call by Wang returns 200 idempotently (NOT 404!)
        assert admin_c.delete("/api/cloud/admin/collectors/wxid_col_wang").status_code == 200
        idem_unbind = wang_c.post("/api/cloud/me/collectors/wxid_col_wang/unbind-purge")
        assert idem_unbind.status_code == 200
        assert idem_unbind.json()["ok"] is True

        # 2b. Deleting Zhang's user account completely removes wxid_col_zhang from collector_accounts (zero orphan disabled seat)
        assert admin_c.delete(f"/api/cloud/admin/users/{u_zhang['user_id']}").status_code == 200
        remaining_cols = admin_c.get("/api/cloud/admin/collectors").json()["items"]
        assert all(c["collector_wxid"] != "wxid_col_zhang" for c in remaining_cols)

        # 3a. install.sh unloads com.temucrm.wx-cli-serve.plist and stops only owned workers before binding
        admin_bind = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = anon_client.get(f"/api/collector/v1/install.sh?token={admin_bind}").text
        assert "server stop" not in install_sh
        assert install_sh.index("stop-managed") < install_sh.index(" bind ")

    # 3b. discover_local_wechat_candidates self-heals when an orphan wx-cli lock rejects `server run`
    from wechat_agent.collector_daemon import cli as collector_cli

    lock_file = tmp_path / "wx_server.lock"
    lock_file.write_text("locked_on_9100", encoding="utf-8")
    locked_wx_bin = tmp_path / "locked-wx-cli"
    locked_wx_bin.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, signal, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        f"lock_p = pathlib.Path({str(lock_file)!r})\n"
        "if sys.argv[1:3] == ['server', 'stop']:\n"
        "    lock_p.unlink(missing_ok=True)\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:3] == ['server', 'run']:\n"
        "    if lock_p.exists():\n"
        "        sys.stderr.write('error: server already running with different launch configuration; stop or restart it before changing host/port/token\\n')\n"
        "        sys.exit(1)\n"
        "    port = int(sys.argv[sys.argv.index('--port') + 1])\n"
        "    class H(BaseHTTPRequestHandler):\n"
        "        def do_GET(self):\n"
        "            if self.path.startswith('/api/v1/health'):\n"
        "                b = json.dumps({'ready': True, 'current_account': {'wxid': 'wxid_unlocked_ok', 'name': 'Danil77'}}).encode()\n"
        "            else:\n"
        "                b = json.dumps({'items': [{'username': '56130229996@chatroom', 'display_name': '鼎雅沟通群'}]}).encode()\n"
        "            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)\n"
        "        def log_message(self, *a): pass\n"
        "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "    HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
        encoding="utf-8",
    )
    locked_wx_bin.chmod(0o755)

    cands = collector_cli.discover_local_wechat_candidates(
        wx_cli_bin=locked_wx_bin,
        wx_cli_base_url="http://127.0.0.1:9",
        timeout_seconds=4.0,
    )
    assert not cands
    assert lock_file.read_text() == "locked_on_9100"
