"""TDD regression suite for holistic code review fixes (v2.1.14 on top of 64419ff):
1. P0-1: Self-signed HTTPS CA auto-provisioning in authenticated collector onboarding command & install.command.
2. P0-2: Cloud-mode lockdown of local-only legacy routes (/api/imports, POST /api/operations, /api/contacts*, /api/v2/merchants*)
   and strict region/seat isolation on /api/v2/contacts/roles, /api/v2/contacts/{id}/remark, and 1-on-1 private chat timelines.
3. P0-3: Collector resync completion (0-session '*' resync, un-blacklisted friend in raw_contacts not in raw_sessions,
   global vs personal `user:` blacklist resync resolution).
4. P1-4: `seed_from_local` `_promote` runs XML sanitization, backfills `last_analyzed_ingest_seq`, hides un-tokenized
   placeholder collector from `bound_collectors` until bound, and reconciles CLI `--owner-user-id` placeholder with bootstrap admin.
5. P1-5: Sync `v2_companies` routes (`logs`, `todos`, `merge`, `bind`) schedule `notify_pending_agent` across AnyIO worker threads.
6. P1-6: `wechat_xml` detects Chinese/non-ASCII sender-prefixed `<msg><appmsg...>` payloads while keeping normal prose (`请确认 <appmsg> 标签`) untouched.
7. P2-7: `pusher` tolerates `stats.skipped > 0` without halting conversation sync, while still failing on `shard_warnings`.
8. P2-8: `/api/cloud/auth/login` sliding-window brute-force rate limit (429) and mutating API `Origin` / `Sec-Fetch-Site` CSRF guard (403).
9. P2-9: `signal_owned_process` matches reordered CLI flags and symlinked paths (`/var` vs `/private/var`) while rejecting unrelated PIDs.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import gzip
import json
from pathlib import Path
import signal
from threading import Event
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.cloud.seed_from_local import seed_cloud_from_local_sqlite
from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon, signal_owned_process
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.companies_service import create_company
from wechat_agent.wechat_xml import is_wechat_xml_payload, parse_wechat_xml_message, sanitize_display_name


def _cloud_settings(data_dir: Path) -> Settings:
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=data_dir,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v214-review-fixes-secret-32c",
    )


def _login(app, username: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_p0_1_onboarding_embeds_ca_cert_for_zero_ssh_self_signed_tls(tmp_path: Path):
    data_dir = tmp_path / "cloud_ca" / "crm"
    settings = _cloud_settings(data_dir)
    fake_ca = "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUFAKECADDYROOTCERT==\n-----END CERTIFICATE-----\n"
    (data_dir / "collector-ca.crt").write_text(fake_ca, encoding="utf-8")

    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as anon:
        admin_c = _login(app, "admin", "admin_password_123")
        ob = admin_c.get("/api/cloud/me/collector-onboarding")
        assert ob.status_code == 200
        cmd = ob.json()["install_command"]
        bind_tok = ob.json()["bind_token"]
        # Must NOT use insecure `-k`, AND must self-materialize collector-ca.crt so a colleague without SSH succeeds in 1 paste!
        assert "-fsSLk" not in cmd
        assert "collector-ca.crt" in cmd
        assert "base64" in cmd

        # Double-clickable install.command must also materialize collector-ca.crt before curl bundle download
        icmd = anon.get(f"/api/collector/v1/install.command?token={bind_tok}")
        assert icmd.status_code == 200
        assert "collector-ca.crt" in icmd.text
        assert "base64" in icmd.text


def test_p0_2_cloud_legacy_routes_locked_and_cross_region_roles_and_private_chats_isolated(tmp_path: Path):
    data_dir = tmp_path / "cloud_rbac"
    settings = _cloud_settings(data_dir)
    app = create_app(settings, Services(auto_run=False))
    db_path = data_dir / "archive.sqlite3"

    with TestClient(app):
        admin_c = _login(app, "admin", "admin_password_123")
        r_eu = admin_c.post(
            "/api/cloud/admin/users",
            json={"username": "rep_eu", "display_name": "欧区小王", "password": "password_123", "role": "rep", "allowed_regions": ["eu"]},
        )
        assert r_eu.status_code in (200, 201)
        eu_uid = r_eu.json()["user"]["user_id"]

        r_us = admin_c.post(
            "/api/cloud/admin/users",
            json={"username": "rep_us", "display_name": "美区小美", "password": "password_123", "role": "rep", "allowed_regions": ["us"]},
        )
        assert r_us.status_code in (200, 201)
        us_uid = r_us.json()["user"]["user_id"]

        with closing(open_db(db_path)) as conn:
            conn.executemany(
                """
                INSERT INTO collector_accounts (collector_wxid, display_name, owner_user_id, default_region, token_hash, enabled, status)
                VALUES (?, ?, ?, ?, ?, 1, 'online')
                """,
                [
                    ("wxid_col_eu", "欧区号", eu_uid, "eu", "th_eu"),
                    ("wxid_col_us", "美区号", us_uid, "us", "th_us"),
                ],
            )
            conn.executemany(
                """
                INSERT INTO contacts (account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state)
                VALUES (?, ?, ?, ?, 0, 'merchant', 1, 'active')
                """,
                [
                    (CLOUD_SHARED_ACCOUNT_ID, "wxid_us_only", "美森客户A", "USA",),
                    (CLOUD_SHARED_ACCOUNT_ID, "wxid_dual_vip", "双区大卖B", "DualVIP"),
                ],
            )
            co_us = create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "美森专属公司", primary_contact_id="wxid_us_only", region="us", owner_user_id=us_uid)
            co_dual_eu = create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "双区大卖欧区", primary_contact_id="wxid_dual_vip", region="eu", owner_user_id=eu_uid)
            co_dual_us = create_company(conn, CLOUD_SHARED_ACCOUNT_ID, "双区大卖美区", primary_contact_id="wxid_dual_vip", region="us", owner_user_id=us_uid)

            # Separate 1-on-1 private chats for wxid_dual_vip on EU seat vs US seat
            conn.executemany(
                """
                INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
                VALUES (?, ?, 'private', '双区大卖B', ?, 'wxid_dual_vip')
                """,
                [
                    (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_eu:wxid_dual_vip", "wxid_col_eu"),
                    (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_us:wxid_dual_vip", "wxid_col_us"),
                ],
            )
            conn.executemany(
                """
                INSERT INTO messages (account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
                VALUES (?, ?, ?, 'wxid_dual_vip', ?, 'text', ?, ?, '{}')
                """,
                [
                    (CLOUD_SHARED_ACCOUNT_ID, "m_eu_priv", "priv:wxid_col_eu:wxid_dual_vip", "2026-12-22T01:00:00Z", "欧区波兰仓询价 15/kg", "r_eu"),
                    (CLOUD_SHARED_ACCOUNT_ID, "m_us_priv", "priv:wxid_col_us:wxid_dual_vip", "2026-12-22T02:00:00Z", "美区机密底价美森 9/kg", "r_us"),
                ],
            )
            conn.commit()

        eu_c = _login(app, "rep_eu", "password_123")

        # 1) Local-only /api/imports & POST /api/operations & legacy /api/contacts & /api/v2/merchants blocked for rep in cloud mode
        assert eu_c.post("/api/imports", json={"mode": "preview", "account_id": CLOUD_SHARED_ACCOUNT_ID, "format": "json", "namespace": "x", "content": "[]"}).status_code == 403
        assert eu_c.post("/api/operations", json={"action": "sync", "scope": {"kind": "global", "account_id": CLOUD_SHARED_ACCOUNT_ID}, "idempotency_key": "k1"}).status_code == 403
        assert eu_c.get(f"/api/contacts?account_id={CLOUD_SHARED_ACCOUNT_ID}").status_code == 403
        assert eu_c.get(f"/api/v2/merchants?account_id={CLOUD_SHARED_ACCOUNT_ID}").status_code == 403
        # Read-only GET /api/operations stays 200 empty/safe so App useOperations hook never errors
        assert eu_c.get(f"/api/operations?account_id={CLOUD_SHARED_ACCOUNT_ID}").status_code == 200

        # 2) EU rep CANNOT reclassify a US-only contact or destroy the US company via /api/v2/contacts/roles or remark
        r_cross_role = eu_c.post(
            "/api/v2/contacts/roles",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["wxid_us_only"], "role": "provider"},
        )
        assert r_cross_role.status_code == 403
        r_cross_rem = eu_c.patch(
            "/api/v2/contacts/wxid_us_only/remark",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "custom_remark": "越权改名"},
        )
        assert r_cross_rem.status_code == 403

        # Even on dual-region contact `wxid_dual_vip`, EU rep cannot reclassify it to non-merchant (which would wipe US company) or overwrite global remark
        assert eu_c.post(
            "/api/v2/contacts/roles",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["wxid_dual_vip"], "role": "provider"},
        ).status_code == 403
        assert eu_c.patch(
            "/api/v2/contacts/wxid_dual_vip/remark",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "custom_remark": "双区越权改名"},
        ).status_code == 403
        with closing(open_db(db_path)) as conn:
            assert conn.execute("SELECT 1 FROM companies WHERE company_id = ?", (co_us["company_id"],)).fetchone() is not None
            assert conn.execute("SELECT 1 FROM companies WHERE company_id = ?", (co_dual_us["company_id"],)).fetchone() is not None

        # 3) EU rep viewing messages for `company:<co_dual_eu>` or `wxid_dual_vip` sees EU private chat, NEVER US collector's private chat!
        tl_res = eu_c.get(f"/api/contacts/company:{co_dual_eu['company_id']}/messages?account_id={CLOUD_SHARED_ACCOUNT_ID}")
        assert tl_res.status_code == 200
        bodies = [m["body"] for m in tl_res.json()["items"]]
        assert "欧区波兰仓询价 15/kg" in bodies
        assert "美区机密底价美森 9/kg" not in bodies


def test_p0_3_and_p2_7_resync_handles_zero_sessions_contact_lookup_target_user_scope_and_skipped_rows(tmp_path: Path):
    # Part A: Cloud blacklist global vs user-scoped resync creation
    data_dir = tmp_path / "cloud_bl_resync"
    settings = _cloud_settings(data_dir)
    app = create_app(settings, Services(auto_run=False))
    db_path = data_dir / "archive.sqlite3"

    with TestClient(app):
        admin_c = _login(app, "admin", "admin_password_123")
        bind_info = admin_c.get("/api/cloud/me/collector-onboarding").json()
        admin_uid = admin_c.get("/api/cloud/auth/me").json()["user"]["user_id"]
        with TestClient(app) as anon:
            anon.post(
                "/api/collector/v1/bind",
                json={"bind_token": bind_info["bind_token"], "collector_wxid": "wxid_adm_seat", "wechat_nickname": "AdminSeat"},
            )
        # Personal blacklist entry (`scope_collector_wxid = 'user:<admin_uid>'`) must NOT pollute global `/api/cloud/admin/blacklist`
        p_add = admin_c.post("/api/cloud/me/blacklist", json={"target_type": "contact", "target_id": "wxid_priv_friend", "reason": "私人"})
        assert p_add.status_code in (200, 201)
        p_entry_id = p_add.json()["entry"]["entry_id"]

        g_list = admin_c.get("/api/cloud/admin/blacklist").json()["items"]
        assert all(not str(it["scope_collector_wxid"]).startswith("user:") for it in g_list)

        # Even if admin calls admin delete on a `user:` entry_id, resync task must resolve `wxid_adm_seat` (NEVER `collector_wxid='user:...'`)!
        del_r = admin_c.delete(f"/api/cloud/admin/blacklist/{p_entry_id}")
        assert del_r.status_code == 200
        with closing(open_db(db_path)) as conn:
            bad_tasks = conn.execute("SELECT * FROM collector_resync_tasks WHERE collector_wxid LIKE 'user:%'").fetchall()
            assert bad_tasks == []
            good_tasks = conn.execute("SELECT collector_wxid, target_id FROM collector_resync_tasks WHERE status = 'pending'").fetchall()
            assert [(r[0], r[1]) for r in good_tasks] == [("wxid_adm_seat", "wxid_priv_friend")]

    # Part B: Collector acks `*` on 0-session brand-new WeChat, scans un-blacklisted friend from `raw_contacts` even when absent from `raw_sessions`,
    # and tolerates `stats.skipped = 1` without aborting the conversation!
    tasks = {"t_all": "*", "t_friend": "wxid_quiet_friend"}
    acks: list[list[str]] = []
    pushed_bodies: list[str] = []
    sessions_list: list[dict] = []

    def wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/health"):
            return httpx.Response(200, json={"ready": True, "current_account": {"wxid": "wxid_work"}})
        if req.url.path.endswith("/contacts"):
            return httpx.Response(
                200,
                json={
                    "items": [{"user_name": "wxid_quiet_friend", "remark": "老客户张总", "nick_name": "张总"}],
                    "stats": {},
                    "paging": {"has_more": False},
                },
            )
        if req.url.path.endswith("/sessions"):
            return httpx.Response(200, json={"items": sessions_list, "stats": {"skipped": 1}, "paging": {"has_more": False}})
        if req.url.path.endswith("/messages"):
            cid = req.url.params.get("contact")
            if cid == "wxid_quiet_friend":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "server_id": 501,
                                "talker": "wxid_quiet_friend",
                                "sender": "wxid_quiet_friend",
                                "sort_seq": 1,
                                "msg_type": 1,
                                "content": "之前聊过的德国卡航箱单",
                                "create_time": int(time.time()) - 60,
                            }
                        ],
                        "stats": {"skipped": 1},
                        "paging": {"has_more": False},
                    },
                )
            return httpx.Response(200, json={"items": [], "stats": {}, "paging": {"has_more": False}})
        return httpx.Response(200, json={"items": [], "stats": {}, "paging": {"has_more": False}})

    def cloud_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/heartbeat"):
            return httpx.Response(
                200,
                json={"pending_resync_targets": [{"task_id": k, "target_id": v} for k, v in tasks.items()]},
            )
        if req.url.path.endswith("/push"):
            data = json.loads(gzip.decompress(req.content))
            pushed_bodies.extend(m["body"] for m in data["messages"])
            return httpx.Response(200, json={"inserted_messages": len(data["messages"])})
        if req.url.path.endswith("/resync-ack"):
            ids = json.loads(req.content)["task_ids"]
            acks.append(ids)
            for tid in ids:
                tasks.pop(tid, None)
            return httpx.Response(200, json={"acked_count": len(ids)})
        return httpx.Response(200, json={"ok": True})

    daemon = CollectorDaemon(
        CollectorConfig("https://mock.invalid", "tok", state_db_path=tmp_path / "col_state.db"),
        cloud_transport=httpx.MockTransport(cloud_handler),
        wx_transport=httpx.MockTransport(wx_handler),
    )
    res = asyncio.run(daemon.run_sync_cycle())
    assert res["status"] == "ok"
    assert pushed_bodies == ["之前聊过的德国卡航箱单"]
    assert set(acks[-1]) == {"t_all", "t_friend"}


def test_p1_4_promote_cleans_xml_backfills_ingest_seq_hides_untokenized_seat_and_reconciles_cli_owner(tmp_path: Path):
    src = tmp_path / "local_mac.sqlite3"
    dst = tmp_path / "cloud_promoted" / "archive.sqlite3"
    raw_xml = '<msg><appmsg appid="" sdkver="0"><title>报价收到</title><type>57</type><refermsg><svrid>10</svrid></refermsg></appmsg></msg>'

    with closing(open_db(src)) as c:
        migrate(c)
        c.executescript(
            """
            INSERT INTO accounts(account_id, display_name) VALUES ('wxid_mac_op', 'MacOp');
            INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES
                ('wxid_mac_op', 'wxid_cust1', '商家-蓝禾', '蓝禾', 0, 'merchant'),
                ('wxid_mac_op', 'wxid_polluted_peer', '', '<msg><appmsg appid="" sdkver="0"><title>污染昵称</title><type>57</type></appmsg></msg>', 0, 'unknown');
            INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES
                ('wxid_mac_op', 'wxid_cust1', 'private', '商家-蓝禾'),
                ('wxid_mac_op', '7788@chatroom', 'group', '蓝禾对接群');
            INSERT INTO members(account_id, conversation_id, contact_id) VALUES
                ('wxid_mac_op', '7788@chatroom', 'wxid_cust1'),
                ('wxid_mac_op', '7788@chatroom', 'wxid_polluted_peer');
            """
        )
        c.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('wxid_mac_op', 'wx-cli:7788%40chatroom:11', '7788@chatroom', 'wxid_cust1', '2026-12-20T01:00:00Z', 'text', ?, 'r11', '{}')
            """,
            (raw_xml,),
        )
        co = create_company(c, "wxid_mac_op", "蓝禾电子", name_confirmed=True, primary_contact_id="wxid_cust1")
        c.execute(
            "UPDATE companies SET last_analyzed_at = '2026-12-20T02:00:00Z' WHERE company_id = ?",
            (co["company_id"],),
        )
        c.commit()

    # Promote via CLI-style `owner_user_id='usr_cli_owner'` (without Settings), then boot Cloud App!
    seed_cloud_from_local_sqlite(src, dst, owner_user_id="usr_cli_owner", region="eu")

    settings = _cloud_settings(dst.parent)
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app):
        admin_c = _login(app, "admin", "admin_password_123")
        # 1) Un-tokenized placeholder seat (`token_hash == ''`) must NOT show up as a bound offline collector in /api/settings!
        st = admin_c.get("/api/settings").json()
        assert st["bound_collectors"] == []

        # 2) Bootstrap admin adopted `usr_cli_owner` so seeded companies belong directly to the active admin!
        admin_uid = st["cloud_user"]["user_id"]
        assert admin_uid == "usr_cli_owner"

        # 3) XML pollution in promoted snapshot WAS cleaned (no raw `<msg><appmsg` in contacts or messages),
        #    and `last_analyzed_ingest_seq` was backfilled to MAX(ingest_seq) > 0!
        with closing(open_db(dst)) as c:
            nick = c.execute("SELECT nickname FROM contacts WHERE contact_id = 'wxid_polluted_peer'").fetchone()[0]
            assert nick == ""
            m_body = c.execute("SELECT body FROM messages WHERE conversation_id = '7788@chatroom'").fetchone()[0]
            assert m_body == "报价收到"
            co_seq = c.execute("SELECT last_analyzed_ingest_seq FROM companies WHERE company_id = ?", (co["company_id"],)).fetchone()[0]
            max_seq = c.execute("SELECT MAX(ingest_seq) FROM messages").fetchone()[0]
            assert co_seq == max_seq and co_seq > 0


def test_p1_5_sync_company_mutation_routes_schedule_pending_agent_across_threads(tmp_path: Path, monkeypatch):
    settings = _cloud_settings(tmp_path / "cloud_thread_notify")
    app = create_app(settings, Services(auto_run=False))
    triggered = Event()

    async def fake_pending_only(account_id: str):
        if account_id == CLOUD_SHARED_ACCOUNT_ID:
            triggered.set()
        return app.state.auto_pipeline.status_snapshot(account_id)

    with TestClient(app):
        admin_c = _login(app, "admin", "admin_password_123")
        monkeypatch.setattr(app.state.auto_pipeline, "run_pending_agent_only", fake_pending_only)
        app.state.services.auto_run = True

        r_co = admin_c.post(
            "/api/v2/companies",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "company_name": "线程触发测试公司", "region": "eu"},
        )
        assert r_co.status_code in (200, 201)
        co_id = r_co.json()["company_id"]

        r_log = admin_c.post(
            f"/api/v2/companies/{co_id}/logs",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "note": "已电话沟通下周发波兰仓", "action_type": "note"},
        )
        assert r_log.status_code == 200
        assert triggered.wait(2.0), "Sync route POST /companies/{id}/logs failed to schedule run_pending_agent_only on event loop!"


def test_p1_6_wechat_xml_detects_chinese_sender_prefix_without_matching_normal_chat_prose():
    cn_prefixed = '蓝禾-小陈: <msg><appmsg appid="" sdkver="0"><title>这地址写在最前面...</title><type>57</type><refermsg><svrid>99</svrid></refermsg></appmsg></msg>'
    assert is_wechat_xml_payload(cn_prefixed) is True
    assert sanitize_display_name(cn_prefixed, "wxid_x") == ""
    assert parse_wechat_xml_message(cn_prefixed) == ("text", "这地址写在最前面...", "", "99")

    # Normal human prose mentioning XML tag names or brackets must NEVER match!
    assert is_wechat_xml_payload("请确认 <appmsg> 标签") is False
    assert is_wechat_xml_payload("提示: 请检查 <msg> 字段") is False
    assert is_wechat_xml_payload("<蓝禾>小王: 明天发货") is False


def test_p2_8_login_rate_limiting_and_csrf_origin_guard(tmp_path: Path):
    settings = _cloud_settings(tmp_path / "cloud_sec")
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as client:
        # 1) 5 failed logins -> 6th attempt rate-limited with 429
        for _ in range(5):
            r_bad = client.post("/api/cloud/auth/login", json={"username": "admin", "password": "wrong_password"})
            assert r_bad.status_code == 401
        r_lim = client.post("/api/cloud/auth/login", json={"username": "admin", "password": "wrong_password"})
        assert r_lim.status_code == 429
        assert r_lim.json()["code"] == "login_rate_limited"

        # Different username is not locked out; valid login for another account or after reset works
        admin_c = TestClient(app)
        # Clear limiter state for admin to test CSRF guard
        app.state.login_rate_limiter.clear()
        r_ok = admin_c.post("/api/cloud/auth/login", json={"username": "admin", "password": "admin_password_123"})
        assert r_ok.status_code == 200

        # 2) Cross-origin or cross-port Origin / Sec-Fetch-Site on cookie-authenticated write route is rejected with 403
        r_csrf_origin = admin_c.post(
            "/api/cloud/admin/users",
            headers={"Origin": "https://evil.attacker.invalid"},
            json={"username": "u_evil", "display_name": "Evil", "password": "password_123", "role": "rep", "allowed_regions": ["eu"]},
        )
        assert r_csrf_origin.status_code == 403
        assert r_csrf_origin.json()["code"] == "csrf_origin_mismatch"

        r_csrf_port = admin_c.post(
            "/api/cloud/admin/users",
            headers={"Origin": "http://testserver:9999", "Sec-Fetch-Site": "same-site"},
            json={"username": "u_port", "display_name": "Port", "password": "password_123", "role": "rep", "allowed_regions": ["eu"]},
        )
        assert r_csrf_port.status_code == 403
        assert r_csrf_port.json()["code"] == "csrf_origin_mismatch"

        # Same-origin Origin succeeds
        r_same = admin_c.post(
            "/api/cloud/admin/users",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
            json={"username": "u_good", "display_name": "Good", "password": "password_123", "role": "rep", "allowed_regions": ["eu"]},
        )
        assert r_same.status_code in (200, 201)


def test_p2_9_signal_owned_process_handles_reordered_flags_and_symlinks(tmp_path: Path, monkeypatch):
    real_dir = tmp_path / "real_home"
    real_dir.mkdir()
    cfg_real = real_dir / "config.json"
    cfg_real.write_text("{}", encoding="utf-8")
    link_dir = tmp_path / "symlink_home"
    link_dir.symlink_to(real_dir)
    cfg_via_symlink = link_dir / "config.json"

    killed: list[tuple[int, int]] = []

    class FakeCompleted:
        def __init__(self, stdout: str):
            self.stdout = stdout

    # Process started with reordered flags (`daemon --interval 180 --config <real_path>`) while caller passes symlink path!
    ps_line = f"/Users/op/.wechat-agent-collector/venv/bin/python -m wechat_agent.collector_daemon.cli daemon --interval 180 --config {cfg_real}\n"
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: FakeCompleted(ps_line))
    monkeypatch.setattr("os.kill", lambda pid, sig: killed.append((pid, sig)))

    ok = signal_owned_process(
        43210,
        f"--config {cfg_via_symlink} daemon",
        signal.SIGTERM,
        required_tokens=("collector_daemon", "daemon"),
        required_paths=(cfg_via_symlink,),
    )
    assert ok is True
    assert killed == [(43210, signal.SIGTERM)]

    # Unrelated process must NEVER be signaled
    killed.clear()
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: FakeCompleted("/usr/sbin/syslogd\n"))
    ok_bad = signal_owned_process(
        43210,
        f"--config {cfg_via_symlink} daemon",
        signal.SIGTERM,
        required_tokens=("collector_daemon", "daemon"),
        required_paths=(cfg_via_symlink,),
    )
    assert ok_bad is False
    assert killed == []


def test_p0_4_cross_region_delete_preserves_other_region_merchant_and_startup_cleans_ai_populated_false_leads(tmp_path: Path):
    from wechat_agent.cloud.regions import detect_cross_region_signals, strip_quoted_context_for_region_detect
    from wechat_agent.v2.companies_service import create_company_todo, create_or_update_shipment

    # 1) Idiom "美中不足" and quoted operator intro must NEVER trigger false `us` cross-region signals
    assert "us" not in detect_cross_region_signals("德国卡航价格可以，就是时效有点美中不足")
    quoted_txt = "「我方物流顾问：主营欧洲卡航、美国美森快船」\n- - - - - - - - - - - - - - -\n下周发30箱德国海卡"
    assert detect_cross_region_signals(strip_quoted_context_for_region_detect(quoted_txt)) == {"eu"}

    # 2) Startup repair v215 cleans AI-populated false-positive US cross-region leads (even when v214 already ran,
    #    name_evidence_msg_id & AI shipments/todos exist, and AI rolling_memory echoed "暂未提及美区/美国")
    data_dir = tmp_path / "cloud_cross_clean"
    db_path = data_dir / "archive.sqlite3"
    data_dir.mkdir(parents=True, exist_ok=True)
    quote_xml = (
        '<msg><appmsg appid="" sdkver="0"><title>波兰仓走海卡多少钱</title><type>57</type>'
        '<refermsg><svrid>88</svrid><content>我司主营欧洲卡航、美国美森专线</content></refermsg></appmsg></msg>'
    )
    with closing(open_db(db_path)) as c:
        migrate(c)
        c.executescript(
            """
            INSERT INTO accounts(account_id, display_name) VALUES ('cloud_shared', 'Cloud Shared');
            INSERT INTO cloud_meta(meta_key, int_value) VALUES ('startup_repairs_v214', 1);
            INSERT INTO contacts(account_id, contact_id, custom_remark, remark, nickname, is_self, role, role_locked, identity_state)
            VALUES
                ('cloud_shared', 'wxid_jinniu', '金牛区远行泰商贸', '远行泰商贸', '远行泰', 0, 'merchant', 1, 'active'),
                ('cloud_shared', 'wxid_damaijia', '武汉大麦佳', '武汉大麦佳', '大麦佳', 0, 'merchant', 1, 'active');
            INSERT INTO conversations(account_id, conversation_id, kind, title)
            VALUES ('cloud_shared', 'eu_vip@chatroom', 'group', '欧区头程对接群');
            INSERT INTO members(account_id, conversation_id, contact_id)
            VALUES ('cloud_shared', 'eu_vip@chatroom', 'wxid_jinniu'),
                   ('cloud_shared', 'eu_vip@chatroom', 'wxid_damaijia');
            """
        )
        c.executemany(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('cloud_shared', ?, 'eu_vip@chatroom', ?, '2026-12-21T03:00:00Z', 'text', ?, 'r1', '{}')
            """,
            [
                ("wx-cli:eu_vip%40chatroom:101", "wxid_jinniu", "德国海运和卡航怎么报价，上次班列时效有点美中不足"),
                ("wx-cli:eu_vip%40chatroom:102", "wxid_jinniu", quote_xml),
                ("wx-cli:eu_vip%40chatroom:103", "wxid_damaijia", "英国海运15箱周五出货"),
            ],
        )
        co_jn_eu = create_company(c, "cloud_shared", "金牛区远行泰商贸", primary_contact_id="wxid_jinniu", region="eu", lead_source="native")
        co_jn_us = create_company(c, "cloud_shared", "金牛区远行泰商贸", primary_contact_id="wxid_jinniu", region="us", lead_source="cross_region")
        # Simulate AI having analyzed the false US shadow company (setting name_evidence_msg_id, AI rolling_memory echoing "暂未提及美区", AI shipment, AI open todo)
        c.execute(
            """
            UPDATE companies
            SET name_evidence_msg_id = 'wx-cli:eu_vip%40chatroom:101',
                target_markets = '德国',
                preferred_channels = '海运、卡航、空派',
                rolling_memory = '客户主发德国海运与卡航，当前聊天中暂未提及美区或美国仓备货需求'
            WHERE company_id = ?
            """,
            (co_jn_us["company_id"],),
        )
        create_or_update_shipment(c, "cloud_shared", co_jn_us["company_id"], source="ai", cargo_summary="德国卡航30箱")
        create_company_todo(c, "cloud_shared", co_jn_us["company_id"], title="跟进德国卡航报价", kind="follow_quote", due_date="2026-12-23", source="ai")

        # Second merchant `武汉大麦佳`: simulate operator having touched the US shadow company so startup keeps it, then operator manually deletes it in US!
        co_dm_eu = create_company(c, "cloud_shared", "武汉大麦佳", primary_contact_id="wxid_damaijia", region="eu", lead_source="native")
        co_dm_us = create_company(c, "cloud_shared", "武汉大麦佳", primary_contact_id="wxid_damaijia", region="us", lead_source="cross_region", manual_note="待确认是否误建")
        c.commit()

    settings = _cloud_settings(data_dir)
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app):
        with closing(open_db(db_path)) as c:
            # False-positive AI-only US `金牛区远行泰商贸` was automatically purged on startup, while EU `金牛区远行泰商贸` is untouched!
            assert c.execute("SELECT 1 FROM companies WHERE company_id = ?", (co_jn_us["company_id"],)).fetchone() is None
            assert c.execute("SELECT 1 FROM companies WHERE company_id = ?", (co_jn_eu["company_id"],)).fetchone() is not None
            assert c.execute("SELECT role FROM contacts WHERE contact_id = 'wxid_jinniu'").fetchone()[0] == "merchant"

        # Manual deletion of `co_dm_us` in US (even if caller passes `mark_contacts_role=unknown` or `keep`)
        # MUST NOT demote `wxid_damaijia` to `unknown` because `wxid_damaijia` still belongs to EU `co_dm_eu`!
        admin_c = _login(app, "admin", "admin_password_123")
        del_res = admin_c.delete(
            f"/api/v2/companies/{co_dm_us['company_id']}?account_id=cloud_shared&mark_contacts_role=unknown"
        )
        assert del_res.status_code == 200
        with closing(open_db(db_path)) as c:
            assert c.execute("SELECT 1 FROM companies WHERE company_id = ?", (co_dm_us["company_id"],)).fetchone() is None
            assert c.execute("SELECT 1 FROM companies WHERE company_id = ?", (co_dm_eu["company_id"],)).fetchone() is not None
            dm_role = c.execute("SELECT role FROM contacts WHERE contact_id = 'wxid_damaijia'").fetchone()[0]
            assert dm_role == "merchant"
            # Anti-resurrection suppression tombstone recorded for `us`
            sup = c.execute("SELECT 1 FROM cloud_meta WHERE meta_key = 'suppress_cross_region:us:wxid_damaijia'").fetchone()
            assert sup is not None


def test_provider_identity_passed_to_ai_and_provider_payment_dunning_never_creates_todos(tmp_path: Path):
    from wechat_agent.v2.business_agent import run_company_business_agent
    from wechat_agent.v2.companies_service import create_company_todo, merge_companies

    data_dir = tmp_path / "cloud_provider_role"
    db_path = data_dir / "archive.sqlite3"
    data_dir.mkdir(parents=True, exist_ok=True)

    with closing(open_db(db_path)) as c:
        migrate(c)
        c.executescript(
            """
            INSERT INTO accounts(account_id, display_name) VALUES ('cloud_shared', 'Cloud Shared');
            INSERT INTO collector_accounts(collector_wxid, display_name, default_region, token_hash, enabled, status)
            VALUES ('wxid_op_dan', 'Danll77', 'eu', 'th_dan', 1, 'online');
            INSERT INTO contacts(account_id, contact_id, custom_remark, remark, nickname, is_self, role, role_locked, identity_state)
            VALUES
                ('cloud_shared', 'wxid_chen_zp', '陈志鹏', '陈志鹏', '陈志鹏', 0, 'merchant', 1, 'active'),
                ('cloud_shared', 'wxid_cici', '陈小姐CICI', '陈小姐CICI', 'CICI', 0, 'merchant', 1, 'active'),
                ('cloud_shared', 'wxid_seven', 'Seven', 'Seven', 'Seven', 0, 'merchant', 1, 'active'),
                ('cloud_shared', 'wxid_sun_prov', '', '孙玉慧', '孙玉慧', 0, 'provider', 1, 'active');
            INSERT INTO conversations(account_id, conversation_id, kind, title)
            VALUES ('cloud_shared', 'junkun@chatroom', 'group', '钧坤科技欧区头程群');
            INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, scene_locked, excluded)
            VALUES ('cloud_shared', 'junkun@chatroom', 'dedicated_group', 1, 0);
            INSERT INTO members(account_id, conversation_id, contact_id)
            VALUES
                ('cloud_shared', 'junkun@chatroom', 'wxid_chen_zp'),
                ('cloud_shared', 'junkun@chatroom', 'wxid_cici'),
                ('cloud_shared', 'junkun@chatroom', 'wxid_seven'),
                ('cloud_shared', 'junkun@chatroom', 'wxid_sun_prov');
            """
        )
        c.executemany(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('cloud_shared', ?, 'junkun@chatroom', ?, ?, 'text', ?, 'r1', '{}')
            """,
            [
                ("m_jk_1", "wxid_chen_zp", "2026-12-22T02:00:00Z", "EU-FH2609240002022 这票德国柏林地垫货已到海外仓，运费账单我们财务还在走付款审核"),
                ("m_jk_2", "wxid_sun_prov", "2026-12-23T08:10:00Z", "@陈小姐CICI @陈志鹏 @Seven 您好 运费账单麻烦看下安排付款[抱拳]"),
                ("m_jk_3", "wxid_sun_prov", "2026-12-23T08:20:00Z", "@陈志鹏 @Seven 您好 麻烦看下呢"),
            ],
        )
        co_main = create_company(c, "cloud_shared", "钧坤科技", primary_contact_id="wxid_chen_zp", stage="已下单", region="eu")
        co_cici = create_company(c, "cloud_shared", "陈小姐CICI", primary_contact_id="wxid_cici", stage="报价促单", region="eu")
        co_seven = create_company(c, "cloud_shared", "Seven", primary_contact_id="wxid_seven", stage="报价促单", region="eu")
        # Simulate pre-existing bogus inverted `chase_provider` AI todos pointing to provider `孙玉慧` messages!
        create_company_todo(
            c, "cloud_shared", co_cici["company_id"],
            title="催服务商给出仅头程不进海外仓报价并回应费用结构",
            kind="chase_provider", due_date="2026-12-23", source="ai", contact_id="wxid_cici", evidence_msg_id="m_jk_2",
        )
        create_company_todo(
            c, "cloud_shared", co_seven["company_id"],
            title="催服务商报波兰卡派价格并确认截单时间",
            kind="chase_provider", due_date="2026-12-23", source="ai", contact_id="wxid_seven", evidence_msg_id="m_jk_3",
        )
        merge_companies(c, "cloud_shared", co_main["company_id"], co_cici["company_id"])
        merge_companies(c, "cloud_shared", co_main["company_id"], co_seven["company_id"])
        c.commit()

    # 1) Booting Cloud App runs `startup_repairs_v215` and automatically cleans existing inverted provider-evidenced `chase_provider` AI todos!
    settings = _cloud_settings(data_dir)
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app):
        with closing(open_db(db_path)) as c:
            open_tds = c.execute(
                "SELECT title FROM company_todos WHERE company_id = ? AND status = 'open'",
                (co_main["company_id"],),
            ).fetchall()
            assert open_tds == []

    # 2) Live BusinessAgent pass MUST include explicit `participants_directory` + `speaker_role` ("provider" & name "孙玉慧"),
    #    AND even if a sloppy LLM still proposes a `chase_provider` / freight-payment-dunning todo on `m_jk_2`, the engineering gate blocks it!
    captured_Prompts: list[tuple[str, dict]] = []

    async def fake_llm(sys_prompt: str, user_json: str) -> dict:
        payload = json.loads(user_json)
        captured_Prompts.append((sys_prompt, payload))
        return {
            "action": "commit",
            "updated_rolling_memory": "【最新动态】德国柏林地垫已到仓，服务商催付运费中\n【报价基准】头程5.9/kg\n【跟进重点】商家财务付款审核中",
            "recommended_stage": "已下单",
            "blocker_type": "other",
            "blocker_note": "商家财务审核中，服务商多次催款",
            "followup_plan": {
                "mode": "todo",
                "kind": "chase_provider",
                "title": "催服务商确认运费账单付款进度",
                "reason": "服务商孙玉慧在群内@商家催促支付货运款项",
                "due_date": "2026-12-23",
                "evidence_msg_id": "m_jk_2",
            },
        }

    asyncio.run(
        run_company_business_agent(
            db_path,
            "cloud_shared",
            co_main["company_id"],
            llm_caller=fake_llm,
            trigger="manual_refresh",
        )
    )
    assert len(captured_Prompts) == 1
    sys_p, step_p = captured_Prompts[0]
    assert "服务商" in sys_p and "催款" in sys_p
    pdir = step_p["participants_directory"]
    merchant_names = {m["name"] for m in pdir["company_merchants"]}
    assert {"陈志鹏", "陈小姐CICI", "Seven"} <= merchant_names
    other_by_name = {p["name"]: p for p in pdir["other_participants"]}
    assert "孙玉慧" in other_by_name
    assert other_by_name["孙玉慧"]["role"] == "provider"

    delta_by_id = {m["msg_id"]: m for m in step_p["delta_messages"]}
    assert delta_by_id["m_jk_2"]["speaker_role"] == "provider"
    assert "物流服务商:孙玉慧" in delta_by_id["m_jk_2"]["speaker"]
    assert delta_by_id["m_jk_1"]["speaker_role"] == "merchant"
    assert "商家(本司沟通人):陈志鹏" in delta_by_id["m_jk_1"]["speaker"]

    with closing(open_db(db_path)) as c:
        open_after = c.execute(
            "SELECT title FROM company_todos WHERE company_id = ? AND status = 'open'",
            (co_main["company_id"],),
        ).fetchall()
        assert open_after == []
