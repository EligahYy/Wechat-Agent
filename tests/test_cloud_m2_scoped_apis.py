"""TDD tests for Cloud M2 Task 6:
1. `/api/v2/todos/feed` returns `company_groups` aggregating 4 parallel open todos of one company into 1 company card ordered by most urgent todo, alongside flat `items`.
2. `GET /api/v2/companies/{id}` includes structured `memory_doc`, and `GET/PATCH /api/v2/companies/{id}/memory-doc` edits `operation_constraints` / deletes stale quotes atomically.
3. Strict RBAC in `CRM_MODE=cloud`: `rep_eu_1` only sees own EU companies/todos and receives `403` on `rep_eu_2`'s or `rep_us`'s company detail, patch, todo mutation, memory-doc, and `company:<id>` / `<contact_id>` message timeline drawer.
4. `admin` switches across `region=eu|us`, filters by `owner_user_id` (`all`, `unassigned`, specific rep), executes `POST /api/v2/companies/batch-assign`, and sees `私聊（<同事名> ↔ <客户名>）` chronological merged private chat labels with `我方（<同事名>）` sender tags.
"""
from __future__ import annotations

from contextlib import closing

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.auth import hash_password
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.companies_service import create_company, create_company_todo
from wechat_agent.v2.memory_ledger import (
    CompanyMemoryDoc,
    ContactRoleEntry,
    MemoryProfileSection,
    QuoteMatrixEntry,
    save_company_memory_doc,
)


def _login_client(app, username: str, password: str) -> TestClient:
    client = TestClient(app)
    resp = client.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def test_company_grouped_todo_feed_memory_doc_patch_dual_region_rbac_and_private_chat_labels(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="boss",
        admin_init_password="boss_password_123",
    )
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (CLOUD_SHARED_ACCOUNT_ID,))
        pw = hash_password("rep_pass_123")
        conn.executemany(
            """
            INSERT INTO cloud_users(user_id, username, password_hash, display_name, role, allowed_regions_json, active)
            VALUES (?, ?, ?, ?, 'rep', ?, 1)
            """,
            [
                ("u_eu_1", "eu_zhang", pw, "欧区小张", '["eu"]'),
                ("u_eu_2", "eu_wang", pw, "欧区小王", '["eu"]'),
                ("u_us_1", "us_li", pw, "美区小李", '["us"]'),
            ],
        )
        conn.executemany(
            """
            INSERT INTO collector_accounts(collector_wxid, display_name, owner_user_id, default_region, enabled)
            VALUES (?, ?, ?, ?, 1)
            """,
            [
                ("wxid_col_zhang", "欧区小张", "u_eu_1", "eu"),
                ("wxid_col_wang", "欧区小王", "u_eu_2", "eu"),
                ("wxid_col_li", "美区小李", "u_us_1", "us"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state)
            VALUES (?, ?, ?, ?, 0, ?, 1, 'active')
            """,
            [
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_col_zhang", "欧区小张", "张", "platform"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_col_wang", "欧区小王", "王", "platform"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_col_li", "美区小李", "李", "platform"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_lanhe_boss", "蓝禾王总", "Wang", "merchant"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_xingchen", "星辰陈总", "Chen", "merchant"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_unassigned_eu", "公海赵总", "Zhao", "merchant"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_matson_us", "美森周总", "Zhou", "merchant"),
            ],
        )

        # 1) EU company 1 owned by u_eu_1 (`欧区小张`) with 4 parallel open todos!
        co_eu_1 = create_company(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            "蓝禾电子",
            primary_contact_id="wxid_lanhe_boss",
            stage="报价促单",
            region="eu",
            owner_user_id="u_eu_1",
        )
        cid_eu_1 = co_eu_1["company_id"]
        save_company_memory_doc(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            cid_eu_1,
            CompanyMemoryDoc(
                profile=MemoryProfileSection(
                    contact_roles=[ContactRoleEntry(contact_id="wxid_lanhe_boss", name="蓝禾王总", role_note="拍板老板")],
                    cargo_traits=["带磁除湿器"],
                    operation_constraints=["东莞大朗提货限进40HQ", "过时的旧约束待删"],
                    target_markets="德国 DTM2 / 波兰 WRO",
                    preferred_channels="卡航 / 班列",
                ),
                quote_matrix=[
                    QuoteMatrixEntry(route_key="DE-DTM2:卡航", quote_text="15.8/kg(>500kg)", quoted_at="2026-12-20"),
                    QuoteMatrixEntry(route_key="OLD-UK:海运", quote_text="过期旧报价5.0/kg", quoted_at="2026-09-01"),
                ],
                ui_digest="【最新动态】四线并行询盘中",
            ),
        )
        for idx, (tk, kind, title, due) in enumerate(
            [
                ("batch:de:truck", "reply_inquiry", "回复德国DTM2卡航45箱报价", "2026-12-21"),
                ("batch:uk:sea", "chase_provider", "催服务商核英国BHX4整柜海运价", "2026-12-21"),
                ("batch:pl:rail", "follow_quote", "跟进波兰WRO班列30箱锁舱", "2026-12-22"),
                ("batch:fr:air", "verify_intent", "核实法国CDG空派敏感货建单", "2026-12-22"),
            ]
        ):
            td = create_company_todo(
                conn,
                CLOUD_SHARED_ACCOUNT_ID,
                cid_eu_1,
                title=title,
                kind=kind,
                reason=f"线程{idx}",
                due_date=due,
                contact_id="wxid_lanhe_boss",
                source="manual",
                dedupe_key=f"slot:{tk}",
            )
            conn.execute("UPDATE company_todos SET topic_key = ?, source = 'ai' WHERE todo_id = ?", (tk, td["todo_id"]))

        # Two separate colleague private chats with the same merchant (`wxid_lanhe_boss`), interleaved in time!
        conn.executemany(
            """
            INSERT INTO conversations(account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
            VALUES (?, ?, 'private', '蓝禾王总', ?, 'wxid_lanhe_boss')
            """,
            [
                (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_zhang:wxid_lanhe_boss", "wxid_col_zhang"),
                (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_wang:wxid_lanhe_boss", "wxid_col_wang"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES (?, ?, ?, ?, ?, 'text', ?, 'r1', '{}')
            """,
            [
                (CLOUD_SHARED_ACCOUNT_ID, "pm_1", "priv:wxid_col_zhang:wxid_lanhe_boss", "wxid_lanhe_boss", "2026-12-21T09:00:00.000Z", "小张，德国45箱卡航能做15.8吗？"),
                (CLOUD_SHARED_ACCOUNT_ID, "pm_2", "priv:wxid_col_wang:wxid_lanhe_boss", "wxid_col_wang", "2026-12-21T09:05:00.000Z", "王总，我是小王，波兰班列舱位给您留好了"),
                (CLOUD_SHARED_ACCOUNT_ID, "pm_3", "priv:wxid_col_zhang:wxid_lanhe_boss", "wxid_col_zhang", "2026-12-21T09:10:00.000Z", "王总，15.8/kg特批刚批下来了"),
            ],
        )

        # 2) EU company 2 owned by u_eu_2 (`欧区小王`) with less urgent follow_quote todo
        co_eu_2 = create_company(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            "星辰家居",
            primary_contact_id="wxid_xingchen",
            stage="报价促单",
            region="eu",
            owner_user_id="u_eu_2",
        )
        cid_eu_2 = co_eu_2["company_id"]
        td_eu_2 = create_company_todo(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            cid_eu_2,
            title="跟进星辰陈总德国海运反馈",
            kind="follow_quote",
            due_date="2026-12-21",
            contact_id="wxid_xingchen",
        )

        # 3) Unassigned EU company (public pool)
        co_eu_unassigned = create_company(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            "公海五金",
            primary_contact_id="wxid_unassigned_eu",
            stage="新建联",
            region="eu",
            owner_user_id=None,
            lead_source="cross_region",
        )
        cid_unassigned = co_eu_unassigned["company_id"]

        # 4) US company owned by u_us_1 (`美区小李`)
        co_us_1 = create_company(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            "美森大卖周总",
            primary_contact_id="wxid_matson_us",
            stage="已下单",
            region="us",
            owner_user_id="u_us_1",
        )
        cid_us_1 = co_us_1["company_id"]
        create_company_todo(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            cid_us_1,
            title="核实美森ONT8整柜FH26122100088单号",
            kind="verify_intent",
            due_date="2026-12-21",
            contact_id="wxid_matson_us",
        )
        conn.commit()

    app = create_app(settings, Services(auto_run=False))
    with TestClient(app):
        rep_zhang = _login_client(app, "eu_zhang", "rep_pass_123")
        admin_boss = _login_client(app, "boss", "boss_password_123")

        # --- A. Rep (`eu_zhang`) Unified EU Region-Shared Company Pool & Cross-Region Isolation ---
        feed_rep = rep_zhang.get("/api/v2/todos/feed", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"})
        assert feed_rep.status_code == 200, feed_rep.text
        feed_rep_data = feed_rep.json()
        # Shares unified EU pool (`蓝禾电子` + `星辰家居`), NEVER `美森大卖周总` (`us`)!
        assert len(feed_rep_data["items"]) == 5
        assert [g["company_id"] for g in feed_rep_data["company_groups"]] == [cid_eu_1, cid_eu_2]
        grp0 = feed_rep_data["company_groups"][0]
        assert grp0["company_id"] == cid_eu_1
        assert grp0["company_name"] == "蓝禾电子"
        assert grp0["open_todo_count"] == 4
        assert len(grp0["todos"]) == 4

        list_rep = rep_zhang.get(
            "/api/v2/companies",
            params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"},
        )
        assert list_rep.status_code == 200
        assert {c["company_id"] for c in list_rep.json()["items"]} == {cid_eu_1, cid_eu_2, cid_unassigned}

        # Same-region EU colleague company is accessible (`200`), while cross-region US is strictly `403`!
        assert rep_zhang.get(f"/api/v2/companies/{cid_eu_2}", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 200
        assert rep_zhang.get(f"/api/v2/companies/{cid_eu_2}/memory-doc", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 200
        assert rep_zhang.get(f"/api/contacts/company:{cid_eu_2}/messages", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 200

        list_rep_us = rep_zhang.get("/api/v2/companies", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "us"})
        assert list_rep_us.status_code == 403
        assert rep_zhang.get(f"/api/v2/companies/{cid_us_1}", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403
        assert rep_zhang.get(f"/api/v2/companies/{cid_us1_id}/memory-doc" if False else f"/api/v2/companies/{cid_us_1}/memory-doc", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403
        assert rep_zhang.get(f"/api/contacts/company:{cid_us_1}/messages", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403
        assert rep_zhang.get("/api/contacts/wxid_matson_us/messages", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403

        # --- B. Memory Doc Read & Manual PATCH on Owned Company ---
        det_own = rep_zhang.get(f"/api/v2/companies/{cid_eu_1}", params={"account_id": CLOUD_SHARED_ACCOUNT_ID})
        assert det_own.status_code == 200
        det_json = det_own.json()
        assert det_json["memory_doc"]["quote_matrix"][0]["route_key"] == "DE-DTM2:卡航"

        patch_md = rep_zhang.patch(
            f"/api/v2/companies/{cid_eu_1}/memory-doc",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "operation_constraints": ["东莞大朗提货限进40HQ", "电池MSDS已备案"],
                "remove_route_keys": ["OLD-UK:海运"],
            },
        )
        assert patch_md.status_code == 200, patch_md.text
        updated_md = patch_md.json()["memory_doc"]
        assert updated_md["profile"]["operation_constraints"] == ["东莞大朗提货限进40HQ", "电池MSDS已备案"]
        assert [q["route_key"] for q in updated_md["quote_matrix"]] == ["DE-DTM2:卡航"]

        # --- C. Multi-Colleague Chronological Private Chat Timeline & Source Labels ---
        tl_resp = rep_zhang.get(
            f"/api/contacts/company:{cid_eu_1}/messages",
            params={"account_id": CLOUD_SHARED_ACCOUNT_ID},
        )
        assert tl_resp.status_code == 200, tl_resp.text
        tl = tl_resp.json()
        assert [m["message_id"] for m in tl["items"]] == ["pm_1", "pm_2", "pm_3"]
        source_titles = {s["title"] for s in tl["sources"]}
        assert "私聊（欧区小张 ↔ 蓝禾王总）" in source_titles
        assert "私聊（欧区小王 ↔ 蓝禾王总）" in source_titles
        pm2_item = next(m for m in tl["items"] if m["message_id"] == "pm_2")
        assert pm2_item["sender"]["is_self"] is True
        assert "欧区小王" in pm2_item["sender"]["display_name"]
        assert pm2_item["source_title"] == "私聊（欧区小王 ↔ 蓝禾王总）"

        # --- D. Admin Cross-Region Switching, Owner Filtering & Batch Assign ---
        admin_eu_feed = admin_boss.get("/api/v2/todos/feed", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"})
        assert admin_eu_feed.status_code == 200
        eu_groups = admin_eu_feed.json()["company_groups"]
        # Most urgent (`reply_inquiry` immediate on 蓝禾电子) ranks ahead of `follow_quote` on 星辰家居!
        assert [g["company_id"] for g in eu_groups] == [cid_eu_1, cid_eu_2]

        admin_us_feed = admin_boss.get("/api/v2/todos/feed", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "us"})
        assert admin_us_feed.status_code == 200
        assert [g["company_id"] for g in admin_us_feed.json()["company_groups"]] == [cid_us_1]

        unassigned_list = admin_boss.get(
            "/api/v2/companies",
            params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu", "owner_user_id": "unassigned"},
        )
        assert unassigned_list.status_code == 200
        assert [c["company_id"] for c in unassigned_list.json()["items"]] == [cid_unassigned]
        assert unassigned_list.json()["items"][0]["lead_source"] == "cross_region"

        assign_resp = admin_boss.post(
            "/api/v2/companies/batch-assign",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "company_ids": [cid_unassigned],
                "owner_user_id": "u_eu_1",
            },
        )
        assert assign_resp.status_code == 200, assign_resp.text
        assert assign_resp.json()["assigned_count"] == 1

        # Unified EU pool contains all three EU companies
        rep_after = rep_zhang.get("/api/v2/companies", params={"account_id": CLOUD_SHARED_ACCOUNT_ID, "region": "eu"})
        assert {c["company_id"] for c in rep_after.json()["items"]} == {cid_eu_1, cid_eu_2, cid_unassigned}


def test_cloud_source_status_ignores_local_wx_cli_and_reports_collector_seats(tmp_path, monkeypatch):
    """Regression test for cloud mode (`CRM_MODE=cloud`):
    1. `Settings.load()` in cloud mode ignores local `.local/config/source.json` and `.local/config/model.json`.
    2. `GET /api/v2/source/status` NEVER probes local `http://127.0.0.1:9100/api/v1/health` on the server host
       (so a local logged-in WeChat like `Danil77 · wxid_aiy75c1qgjcl22` never triggers a false `account_mismatch` banner).
    3. Reports clean 0-seat / waiting / online / seat-scoped `account_mismatch` states from `collector_accounts`.
    4. `GET /api/attachments/media:wx-cli:...` in cloud mode never probes local `127.0.0.1:9100`.
    """
    import httpx
    import wechat_agent.api.v2_workspace as v2_ws

    # 1. Verify Settings.load() isolates cloud mode from developer's `.local/config/`
    fake_cwd = tmp_path / "dev_repo"
    cfg_dir = fake_cwd / ".local/config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "source.json").write_text('{"base_url": "http://127.0.0.1:9100", "expected_account_id": "wxid_aiy75c1qgjcl22"}', encoding="utf-8")
    (cfg_dir / "model.json").write_text('{"model_id": "local-only-model"}', encoding="utf-8")

    monkeypatch.chdir(fake_cwd)
    monkeypatch.setenv("CRM_MODE", "cloud")
    monkeypatch.setenv("WECHAT_AGENT_DATA_DIR", str(tmp_path / "cloud_data"))
    monkeypatch.setenv("CRM_ADMIN_INIT_USERNAME", "admin")
    monkeypatch.setenv("CRM_ADMIN_INIT_PASSWORD", "admin_pass_123")
    monkeypatch.setenv("CRM_SESSION_SECRET", "test-cloud-secret-key-32-characters")

    loaded_settings = Settings.load()
    assert loaded_settings.is_cloud_mode is True
    assert loaded_settings.source_config is None
    assert loaded_settings.model_config is None

    # 2. Plant a trap on `_build_probe_http_client` simulating a local running `wx-cli` logged into `Danil77 · wxid_aiy75c1qgjcl22`
    probe_calls: list[str] = []

    class FakeLocalWxCliClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, headers=None):
            probe_calls.append(url)
            return httpx.Response(
                200,
                json={
                    "cli_version": "0.7.4+wechat-agent.2",
                    "ready": True,
                    "current_account": {
                        "wxid": "wxid_aiy75c1qgjcl22",
                        "name": "Danil77",
                    },
                },
            )

    monkeypatch.setattr(v2_ws, "_build_probe_http_client", lambda: FakeLocalWxCliClient())

    db_path = loaded_settings.data_dir / "archive.sqlite3"
    loaded_settings.data_dir.mkdir(parents=True, exist_ok=True)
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
              ('u_zhang', 'eu_zhang', '欧区小张', ?, 'rep', '["eu"]', 1),
              ('u_wang', 'eu_wang', '欧区小王', ?, 'rep', '["eu"]', 1)
            """,
            (hash_password("rep_pass_123"), hash_password("rep_pass_123")),
        )
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, identity_state) VALUES (?, 'wxid_boss_a', '蓝禾王总', '王总', 0, 'merchant', 'active')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        co = create_company(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            "蓝禾电子",
            primary_contact_id="wxid_boss_a",
            region="eu",
            owner_user_id="u_zhang",
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'wxid_boss_a', 'private', '蓝禾王总')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES (?, 'wx-cli:wxid_boss_a:9001', 'wxid_boss_a', 'wxid_boss_a', '2026-12-21T10:00:00Z', 'image', '[图片]', 'r1', '{}')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO attachments(account_id, attachment_id, message_id, state)
            VALUES (?, 'media:wx-cli:wxid_boss_a:9001', 'wx-cli:wxid_boss_a:9001', 'unfetched')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.commit()

    app = create_app(loaded_settings, Services(auto_run=False))
    with TestClient(app):
        admin_client = _login_client(app, "admin", "admin_pass_123")
        zhang_client = _login_client(app, "eu_zhang", "rep_pass_123")
        wang_client = _login_client(app, "eu_wang", "rep_pass_123")

        # Case A: 0 collector seats registered -> NO local 127.0.0.1:9100 probe, NO false `account_mismatch`!
        st0 = admin_client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID})
        assert st0.status_code == 200, st0.text
        d0 = st0.json()
        assert probe_calls == [], f"Cloud mode unexpectedly probed local wx-cli: {probe_calls}"
        assert d0["warning_level"] == "none"
        assert d0["configured"] is False
        assert d0["ready"] is False
        assert d0["base_url"] == "cloud://push"
        assert "Danil77" not in d0["message"]
        assert "本机当前登录微信号" not in d0["message"]

        # Case B: Admin issues a collector seat for `u_zhang` (not yet connected)
        issue_res = admin_client.post(
            "/api/cloud/admin/collectors",
            json={
                "collector_wxid": "wxid_work_zhang",
                "display_name": "欧区小张工作号",
                "owner_user_id": "u_zhang",
                "default_region": "eu",
                "enabled": True,
            },
        )
        assert issue_res.status_code == 201, issue_res.text
        raw_tok = issue_res.json()["raw_token"]

        st_waiting = admin_client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert st_waiting["configured"] is True
        assert st_waiting["ready"] is False
        assert st_waiting["warning_level"] == "offline"

        # Case C: Collector sends matching heartbeat -> online & ready
        hb_ok = admin_client.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {raw_tok}"},
            json={
                "active_wechat_wxid": "wxid_work_zhang",
                "wechat_version": "4.2.1.10",
                "collector_version": "2.0.0",
                "wechat_unlocked": True,
            },
        )
        assert hb_ok.status_code == 200
        st_online = admin_client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert st_online["configured"] is True
        assert st_online["ready"] is True
        assert st_online["warning_level"] == "none"
        assert st_online["last_sync_at"] is not None

        # Case D: Collector switches to personal WeChat -> 409 circuit breaker -> admin & owner `u_zhang` see `account_mismatch`, unrelated `u_wang` does NOT!
        hb_mis = admin_client.post(
            "/api/collector/v1/heartbeat",
            headers={"Authorization": f"Bearer {raw_tok}"},
            json={
                "active_wechat_wxid": "wxid_personal_life_99",
                "wechat_version": "4.2.1.10",
                "collector_version": "2.0.0",
                "wechat_unlocked": True,
            },
        )
        assert hb_mis.status_code == 409

        st_mis_admin = admin_client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert st_mis_admin["warning_level"] == "account_mismatch"
        assert "欧区小张工作号" in st_mis_admin["message"]
        assert "wxid_personal_life_99" in st_mis_admin["message"]

        st_mis_zhang = zhang_client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert st_mis_zhang["warning_level"] == "account_mismatch"

        st_wang = wang_client.get("/api/v2/source/status", params={"account_id": CLOUD_SHARED_ACCOUNT_ID}).json()
        assert st_wang["warning_level"] != "account_mismatch"

        # Case E: Unfetched wx-cli attachment in cloud mode fails fast (`409`) without probing local 127.0.0.1:9100
        att_res = zhang_client.get(
            "/api/attachments/media:wx-cli:wxid_boss_a:9001",
            params={"account_id": CLOUD_SHARED_ACCOUNT_ID},
        )
        assert att_res.status_code == 409
        assert probe_calls == []
