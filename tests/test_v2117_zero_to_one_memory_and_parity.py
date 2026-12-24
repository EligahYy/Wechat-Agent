from __future__ import annotations

import pytest

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.config import Settings
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db
from wechat_agent.v2.companies_service import create_company


def test_schema_45_migration_adds_provider_and_history_columns(tmp_path: Path):
    db_path = tmp_path / "archive.sqlite3"
    assert SCHEMA_VERSION == 45
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        ver = conn.execute("SELECT version FROM schema_version WHERE singleton = 1").fetchone()[0]
        assert ver == 45
        ship_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_shipments)").fetchall()}
        assert "provider_name" in ship_cols
        co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
        for col in ("history_initialized", "history_min_msg_ts", "suspected_role", "suspected_role_reason"):
            assert col in co_cols


def test_shipment_crud_provider_name_and_memory_ledger_v3_rollup(tmp_path: Path):
    data_dir = tmp_path / "local_v2117"
    app = create_app(Settings(data_dir=data_dir), Services(auto_run=False))
    db_path = data_dir / "archive.sqlite3"
    acc = "wxid_operator_1"

    with TestClient(app) as client:
        with closing(open_db(db_path)) as conn:
            conn.execute(
                "INSERT INTO accounts (account_id, display_name) VALUES (?, ?)",
                (acc, "Operator"),
            )
            conn.execute(
                "INSERT INTO contacts (account_id, contact_id, remark, nickname, role, role_locked) VALUES (?, ?, ?, ?, 'merchant', 1)",
                (acc, "wxid_m1", "钧坤照明-李总", "李总"),
            )
            co = create_company(conn, acc, company_name="深圳钧坤照明有限公司", primary_contact_id="wxid_m1")
            conn.commit()
            co_id = co["company_id"]

        # 1. Manually seed a custom provider note in memory-doc first to ensure shipment rollup never wipes manual notes
        r_mem_seed = client.patch(
            f"/api/v2/companies/{co_id}/memory-doc",
            json={
                "account_id": acc,
                "preferred_providers": [
                    {
                        "provider_name": "安骏物流",
                        "channels": "空派",
                        "price_note": "紧急补货备选 36/kg",
                        "batch_count": 1,
                        "status_note": "手工备注备选",
                    }
                ],
            },
        )
        assert r_mem_seed.status_code == 200

        # 2. Add Batch 1 (ordered with 云途货运)
        r_s1 = client.post(
            f"/api/v2/companies/{co_id}/shipments",
            json={
                "account_id": acc,
                "event_date": "2026-10-12",
                "status": "ordered",
                "order_no": "EU-FH2610120001",
                "provider_name": "云途货运",
                "channel": "卡航",
                "cargo_summary": "户外草坪灯 32箱 480KG",
                "target_warehouse": "德国DTM2",
                "quote_note": "14.5/kg包税",
            },
        )
        assert r_s1.status_code == 200
        s1 = r_s1.json()
        assert s1["provider_name"] == "云途货运"

        # 3. Add Batch 2 (ordered with 云途货运 again) & Batch 3 (intent quote from 九方通逊)
        r_s2 = client.post(
            f"/api/v2/companies/{co_id}/shipments",
            json={
                "account_id": acc,
                "event_date": "2026-11-05",
                "status": "ordered",
                "order_no": "EU-FH2611050009",
                "provider_name": "云途货运",
                "channel": "班列",
                "cargo_summary": "户外壁灯 40箱 620KG",
                "target_warehouse": "德国FRA1",
                "quote_note": "11.2/kg包税",
            },
        )
        assert r_s2.status_code == 200

        r_s3 = client.post(
            f"/api/v2/companies/{co_id}/shipments",
            json={
                "account_id": acc,
                "event_date": "2026-12-18",
                "status": "intent",
                "provider_name": "九方通逊",
                "channel": "海运",
                "cargo_summary": "太阳能庭院灯 6.5CBM",
                "target_warehouse": "波兰WRO5",
                "quote_note": "850/CBM包税",
            },
        )
        assert r_s3.status_code == 200

        # 4. Patch Batch 3 quote & provider to verify PATCH support
        s3_id = r_s3.json()["shipment_id"]
        r_s3_patch = client.patch(
            f"/api/v2/companies/{co_id}/shipments/{s3_id}",
            json={
                "account_id": acc,
                "provider_name": "九方通逊",
                "quote_note": "830/CBM包税",
            },
        )
        assert r_s3_patch.status_code == 200
        assert r_s3_patch.json()["provider_name"] == "九方通逊"
        assert r_s3_patch.json()["quote_note"] == "830/CBM包税"

        # 5. Fetch full company detail + memory-doc and verify automatic batch -> long-term memory rollup
        detail = client.get(f"/api/v2/companies/{co_id}?account_id={acc}").json()
        assert len(detail["shipments"]) == 3
        assert {sh["provider_name"] for sh in detail["shipments"]} == {"云途货运", "九方通逊"}

        mem = detail["memory_doc"]
        assert mem["schema_version"] >= 3
        providers = {p["provider_name"]: p for p in mem["profile"]["preferred_providers"]}
        assert "云途货运" in providers
        assert providers["云途货运"]["batch_count"] == 2
        assert "卡航" in providers["云途货运"]["channels"] and "班列" in providers["云途货运"]["channels"]
        assert "已走" in providers["云途货运"]["status_note"] or "承运" in providers["云途货运"]["status_note"]
        assert "九方通逊" in providers
        assert "询价" in providers["九方通逊"]["status_note"] or "比价" in providers["九方通逊"]["status_note"]
        # Manual seeded provider entry preserved!
        assert "安骏物流" in providers

        # Quote matrix tracks provider_name + volume_hint across distinct routes/providers
        qm = mem["quote_matrix"]
        yuntu_dtm = [q for q in qm if q.get("provider_name") == "云途货运" and "DTM2" in q["route_key"]]
        assert len(yuntu_dtm) == 1
        assert yuntu_dtm[0]["quote_text"] == "14.5/kg包税"
        assert "480KG" in yuntu_dtm[0].get("volume_hint", "")

        jiufang_wro = [q for q in qm if q.get("provider_name") == "九方通逊" and "WRO5" in q["route_key"]]
        assert len(jiufang_wro) == 1
        assert jiufang_wro[0]["quote_text"] == "830/CBM包税"
        assert "6.5CBM" in jiufang_wro[0].get("volume_hint", "")


def _cloud_test_settings(data_dir: Path) -> Settings:
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=data_dir,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminPassword2026",
        session_secret="test-secret-v2117-key-32-chars-min",
    )


def _cloud_login(app, username: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_cloud_ingest_rule_prescreen_suspected_conflict_and_out_of_order_backfill_reset(tmp_path: Path):
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID

    data_dir = tmp_path / "cloud_t2_ingest"
    app = create_app(_cloud_test_settings(data_dir), Services(auto_run=False))
    db_path = data_dir / "archive.sqlite3"

    with TestClient(app):
        admin_c = _cloud_login(app, "admin", "AdminPassword2026")
        bind_info = admin_c.get("/api/cloud/me/collector-onboarding").json()
        with TestClient(app) as col_c:
            b_res = col_c.post(
                "/api/collector/v1/bind",
                json={
                    "bind_token": bind_info["bind_token"],
                    "collector_wxid": "wxid_seat_eu1",
                    "wechat_nickname": "EU_Op1",
                },
            ).json()
            col_token = b_res["collector_token"]
            headers = {"Authorization": f"Bearer {col_token}"}

            # Push 1: 3 contacts (1 forwarder remark, 1 explicit merchant remark, 1 unknown) + initial Nov message
            p1 = col_c.post(
                "/api/collector/v1/push",
                headers=headers,
                json={
                    "active_wxid": "wxid_seat_eu1",
                    "contacts": [
                        {"contact_id": "wxid_fwd_yuntu", "remark": "云途货运-温斯媚", "nickname": "温斯媚"},
                        {"contact_id": "wxid_mer_jk", "remark": "商家-钧坤照明李总", "nickname": "李总"},
                        {"contact_id": "wxid_unk_wang", "remark": "", "nickname": "大海"},
                    ],
                    "conversations": [
                        {
                            "conversation_id": "485001@chatroom",
                            "kind": "group",
                            "title": "钧坤头程沟通群",
                            "members": ["wxid_seat_eu1", "wxid_fwd_yuntu", "wxid_mer_jk", "wxid_unk_wang"],
                        }
                    ],
                    "messages": [
                        {
                            "conversation_id": "485001@chatroom",
                            "conversation_kind": "group",
                            "server_id": "1001",
                            "sender_id": "wxid_mer_jk",
                            "sent_at": "2026-11-10T08:00:00Z",
                            "kind": "text",
                            "body": "德国DTM2有500KG灯具走卡航",
                        },
                        {
                            "conversation_id": "485001@chatroom",
                            "conversation_kind": "group",
                            "server_id": "1002",
                            "sender_id": "wxid_unk_wang",
                            "sent_at": "2026-11-10T08:05:00Z",
                            "kind": "text",
                            "body": "我们波兰仓下周也有30箱小家电要询价",
                        },
                    ],
                },
            )
            assert p1.status_code == 200

            with closing(open_db(db_path)) as conn:
                r_fwd = conn.execute(
                    "SELECT role, role_source FROM contacts WHERE account_id = ? AND contact_id = 'wxid_fwd_yuntu'",
                    (CLOUD_SHARED_ACCOUNT_ID,),
                ).fetchone()
                assert (r_fwd["role"], r_fwd["role_source"]) == ("provider", "rule")

                r_mer = conn.execute(
                    "SELECT role, role_source FROM contacts WHERE account_id = ? AND contact_id = 'wxid_mer_jk'",
                    (CLOUD_SHARED_ACCOUNT_ID,),
                ).fetchone()
                assert (r_mer["role"], r_mer["role_source"]) == ("merchant", "rule")

                co_id = create_company(
                    conn,
                    CLOUD_SHARED_ACCOUNT_ID,
                    company_name="钧坤照明",
                    primary_contact_id="wxid_mer_jk",
                    lock_contact_role=False,
                )["company_id"]
                conn.execute(
                    "UPDATE companies SET history_initialized = 1, history_min_msg_ts = '2026-11-10T08:00:00Z' WHERE account_id = ? AND company_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, co_id),
                )
                conn.commit()

            # Push 2: Normal newer message (Dec) MUST keep history_initialized == 1
            p2 = col_c.post(
                "/api/collector/v1/push",
                headers=headers,
                json={
                    "active_wxid": "wxid_seat_eu1",
                    "messages": [
                        {
                            "conversation_id": "485001@chatroom",
                            "conversation_kind": "group",
                            "server_id": "1003",
                            "sender_id": "wxid_mer_jk",
                            "sent_at": "2026-12-01T09:00:00Z",
                            "kind": "text",
                            "body": "这周再发一票300KG",
                        }
                    ],
                },
            )
            assert p2.status_code == 200
            with closing(open_db(db_path)) as conn:
                hi = conn.execute(
                    "SELECT history_initialized FROM companies WHERE account_id = ? AND company_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, co_id),
                ).fetchone()[0]
                assert hi == 1

            # Push 3: Out-of-order older historical private chat (Aug < Nov) MUST reset history_initialized = 0!
            p3 = col_c.post(
                "/api/collector/v1/push",
                headers=headers,
                json={
                    "active_wxid": "wxid_seat_eu1",
                    "conversations": [
                        {"conversation_id": "wxid_mer_jk", "kind": "private", "title": "李总"}
                    ],
                    "messages": [
                        {
                            "conversation_id": "wxid_mer_jk",
                            "conversation_kind": "private",
                            "server_id": "501",
                            "sender_id": "wxid_mer_jk",
                            "sent_at": "2026-08-15T06:00:00Z",
                            "kind": "text",
                            "body": "你好，我们全称是深圳市钧坤光电科技有限公司",
                        }
                    ],
                },
            )
            assert p3.status_code == 200
            with closing(open_db(db_path)) as conn:
                hi_after = conn.execute(
                    "SELECT history_initialized FROM companies WHERE account_id = ? AND company_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, co_id),
                ).fetchone()[0]
                assert hi_after == 0

            # Push 4: Unlocked merchant gets updated remark matching freight forwarder -> flags suspected_role on company
            p4 = col_c.post(
                "/api/collector/v1/push",
                headers=headers,
                json={
                    "active_wxid": "wxid_seat_eu1",
                    "contacts": [
                        {"contact_id": "wxid_mer_jk", "remark": "九方通逊物流-李经理", "nickname": "李总"},
                    ],
                },
            )
            assert p4.status_code == 200

        dir_res = admin_c.get(f"/api/v2/contacts/directory?account_id={CLOUD_SHARED_ACCOUNT_ID}&scope=mine").json()
        assert dir_res["pending_ai_classify_count"] >= 1
        by_cid = {it["contact_id"]: it for it in dir_res["items"]}
        assert by_cid["wxid_mer_jk"]["is_on_my_collector"] is True
        assert by_cid["wxid_mer_jk"]["is_suspected"] is True
        assert by_cid["wxid_mer_jk"]["suggested_role"] == "provider"


async def test_cloud_ai_batch_contact_classifier_excludes_seats_rechecks_new_messages_and_seeds_company(tmp_path: Path):
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.contacts.classifier import classify_unknown_contacts_short_conn

    data_dir = tmp_path / "cloud_t2_cls"
    app = create_app(_cloud_test_settings(data_dir), Services(auto_run=False))
    db_path = data_dir / "archive.sqlite3"

    with TestClient(app):
        admin_c = _cloud_login(app, "admin", "AdminPassword2026")
        bind_info = admin_c.get("/api/cloud/me/collector-onboarding").json()
        with TestClient(app) as col_c:
            b_res = col_c.post(
                "/api/collector/v1/bind",
                json={
                    "bind_token": bind_info["bind_token"],
                    "collector_wxid": "wxid_seat_eu2",
                    "wechat_nickname": "EU_Op2",
                },
            ).json()
            headers = {"Authorization": f"Bearer {b_res['collector_token']}"}
            col_c.post(
                "/api/collector/v1/push",
                headers=headers,
                json={
                    "active_wxid": "wxid_seat_eu2",
                    "contacts": [
                        {"contact_id": "wxid_unknown_mer", "remark": "东莞老周", "nickname": "老周"},
                        {"contact_id": "wxid_unknown_vague", "remark": "", "nickname": "阿强"},
                    ],
                    "conversations": [
                        {"conversation_id": "wxid_unknown_mer", "kind": "private", "title": "老周"},
                        {"conversation_id": "wxid_unknown_vague", "kind": "private", "title": "阿强"},
                    ],
                    "messages": [
                        {
                            "conversation_id": "wxid_unknown_mer",
                            "conversation_kind": "private",
                            "server_id": "201",
                            "sender_id": "wxid_unknown_mer",
                            "sent_at": "2026-12-10T10:00:00Z",
                            "kind": "text",
                            "body": "我们工厂下周有800KG五金工具发德国仓，卡航报个价",
                        },
                        {
                            "conversation_id": "wxid_unknown_vague",
                            "conversation_kind": "private",
                            "server_id": "202",
                            "sender_id": "wxid_unknown_vague",
                            "sent_at": "2026-12-10T10:01:00Z",
                            "kind": "text",
                            "body": "在吗",
                        },
                    ],
                },
            )

            llm_calls: list[str] = []

            async def _fake_cls_llm(sys_prompt: str, user_payload: str):
                llm_calls.append(user_payload)
                assert "wxid_seat_eu2" not in user_payload
                if "wxid_unknown_mer" in user_payload:
                    assert "东莞老周" in user_payload
                items = []
                if "wxid_unknown_mer" in user_payload:
                    items.append(
                        {
                            "contact_id": "wxid_unknown_mer",
                            "role": "merchant",
                            "confidence": "high",
                            "reason": "询问工厂800KG五金工具发德国卡航报价",
                        }
                    )
                if "wxid_unknown_vague" in user_payload:
                    if "发波兰仓海运" in user_payload:
                        items.append(
                            {
                                "contact_id": "wxid_unknown_vague",
                                "role": "merchant",
                                "confidence": "high",
                                "reason": "补充询问波兰仓海运备货",
                            }
                        )
                    else:
                        items.append(
                            {
                                "contact_id": "wxid_unknown_vague",
                                "role": "unknown",
                                "confidence": "low",
                                "reason": "仅打招呼信息不足",
                            }
                        )
                return {"items": items}

            res1 = await classify_unknown_contacts_short_conn(
                db_path,
                CLOUD_SHARED_ACCOUNT_ID,
                None,
                skip_zero_messages=True,
                caller=_fake_cls_llm,
            )
            assert res1["ai_updated"] == 1
            assert "wxid_unknown_mer" in res1["new_merchant_ids"]
            assert len(llm_calls) == 1

            # Verify company was automatically seeded for newly classified merchant
            with closing(open_db(db_path)) as conn:
                co_row = conn.execute(
                    "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = 'wxid_unknown_mer'",
                    (CLOUD_SHARED_ACCOUNT_ID,),
                ).fetchone()
                assert co_row is not None

            # Second run with NO new messages MUST NOT call LLM again (0 wasted tokens!)
            res2 = await classify_unknown_contacts_short_conn(
                db_path,
                CLOUD_SHARED_ACCOUNT_ID,
                None,
                skip_zero_messages=True,
                caller=_fake_cls_llm,
            )
            assert res2["scanned"] == 0
            assert len(llm_calls) == 1

            # Now wxid_unknown_vague sends a real business inquiry later -> classifier automatically re-evaluates!
            col_c.post(
                "/api/collector/v1/push",
                headers=headers,
                json={
                    "active_wxid": "wxid_seat_eu2",
                    "messages": [
                        {
                            "conversation_id": "wxid_unknown_vague",
                            "conversation_kind": "private",
                            "server_id": "203",
                            "sender_id": "wxid_unknown_vague",
                            "sent_at": "2099-01-01T00:00:00Z",
                            "kind": "text",
                            "body": "我们有12CBM家居用品发波兰仓海运",
                        }
                    ],
                },
            )
            res3 = await classify_unknown_contacts_short_conn(
                db_path,
                CLOUD_SHARED_ACCOUNT_ID,
                None,
                skip_zero_messages=True,
                caller=_fake_cls_llm,
            )
            assert res3["ai_updated"] == 1
            assert len(llm_calls) == 2


async def test_collector_push_schedules_debounced_initial_auto_pipeline_wakeup(tmp_path: Path):
    import asyncio
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID

    data_dir = tmp_path / "cloud_t2_wake"
    app = create_app(_cloud_test_settings(data_dir), Services(auto_run=True))
    triggered_accounts: list[str] = []

    with TestClient(app):
        coord = app.state.auto_pipeline
        orig_trigger = coord.trigger_tick

        def _spy_trigger(acc_id: str, **kwargs):
            triggered_accounts.append(acc_id)
            return {"triggered": True}

        coord.trigger_tick = _spy_trigger
        # Seed a configured model row so wakeup sees model_ready=True
        with closing(open_db(data_dir / "archive.sqlite3")) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO settings (account_id, name, value_json, version)
                VALUES (?, 'model_config', '{"model_id":"deepseek-chat","endpoint":"https://api.example.com/v1"}', 1)
                """,
                (CLOUD_SHARED_ACCOUNT_ID,),
            )
            conn.commit()

        coord.schedule_debounced_push_wakeup(CLOUD_SHARED_ACCOUNT_ID, delay_seconds=0.08)
        await asyncio.sleep(0.2)
        coord.trigger_tick = orig_trigger
        assert CLOUD_SHARED_ACCOUNT_ID in triggered_accounts


def test_denoiser_strips_greetings_stickers_buyer_links_preserves_post_quote_confirm_and_coalesces_bursts(tmp_path: Path):
    from wechat_agent.v2.business_agent import build_denoised_company_history

    db_path = tmp_path / "denoise.sqlite3"
    acc = "acc_denoise"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Op')", (acc,))
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES (?, ?, ?, ?, ?, ?, 1, 'active')",
            [
                (acc, "self_op", "我方运营", "小张", 1, "unknown"),
                (acc, "m_li", "钧坤李总", "李总", 0, "merchant"),
                (acc, "p_yuntu", "云途货运-温斯媚", "温斯媚", 0, "provider"),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'grp1@chatroom', 'group', '钧坤头程群')", (acc,))
        raw_msgs = [
            ("m1", "m_li", "2026-07-01T08:00:00Z", "text", "我通过了你的朋友验证请求，现在我们可以开始聊天了"),
            ("m2", "m_li", "2026-07-01T08:01:00Z", "text", "你好"),
            ("m3", "m_li", "2026-07-01T08:01:30Z", "sticker", "[动画表情]"),
            ("m4", "m_li", "2026-07-01T08:05:00Z", "text", "Sku ID: 8899112233 参考链接 https://www.amazon.de/dp/B09XXXXXXX 帮忙核价"),
            # 3-minute burst from same merchant -> should coalesce into 1 entry while preserving all 3 msg_ids
            ("m5", "m_li", "2026-07-02T09:00:00Z", "text", "下周有一批户外草坪灯要发德国DTM2"),
            ("m6", "m_li", "2026-07-02T09:01:10Z", "text", "大概32箱 480KG 内置锂电有MSDS"),
            ("m7", "m_li", "2026-07-02T09:02:00Z", "text", "提货地址：东莞市凤岗镇祥新东路28号 王厂长13800138000"),
            # Provider quote with question -> followed by short merchant confirmation ("好的，安排") which MUST be preserved!
            ("m8", "p_yuntu", "2026-07-02T09:10:00Z", "text", "德国DTM2卡航带电14.5/kg包税，周五截单走吗？"),
            ("m9", "m_li", "2026-07-02T09:12:00Z", "text", "好的"),
            # Long WeChat quote block -> quoted text collapsed
            (
                "m10",
                "m_li",
                "2026-07-02T09:20:00Z",
                "quote",
                "「云途货运-温斯媚：德国DTM2卡航带电14.5/kg包税，普货13.5/kg，波兰仓13.8/kg，最低起收100KG，周五截单下周一发车」\n- - - - - - - - - - - - - - -\n已建平台单 EU-FH2607020088 按云途卡航走",
            ),
            # Trailing isolated greeting hours later -> stripped
            ("m11", "p_yuntu", "2026-07-03T10:00:00Z", "text", "谢谢"),
        ]
        for mid, sid, ts, kind, body in raw_msgs:
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES (?, ?, 'grp1@chatroom', ?, ?, ?, ?, 'r1', '{}')",
                (acc, mid, sid, ts, kind, body),
            )
        conn.commit()

        rows = conn.execute(
            """
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ?
            ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
            """,
            (acc,),
        ).fetchall()

        denoised, all_valid_ids = build_denoised_company_history(
            rows,
            {"m_li"},
            operator_map={},
            group_alias_map={},
        )

    texts = [item["text"] for item in denoised]
    joined = "\n".join(texts)
    assert "朋友验证" not in joined
    assert "[动画表情]" not in joined
    assert "amazon.de" not in joined
    assert not any(t.strip() in ("你好", "谢谢") for t in texts)
    # Burst m5+m6+m7 coalesced into single item and all 3 msg_ids tracked in all_valid_ids
    burst_items = [it for it in denoised if "户外草坪灯" in it["text"]]
    assert len(burst_items) == 1
    assert "480KG" in burst_items[0]["text"] and "凤岗镇" in burst_items[0]["text"]
    assert {"m5", "m6", "m7"}.issubset(all_valid_ids)
    # Short confirmation '好的' right after provider's quote question m8 IS preserved!
    assert any(it["text"] == "好的" for it in denoised)
    # Long quote block collapsed while preserving order number
    q_item = next(it for it in denoised if "EU-FH2607020088" in it["text"])
    assert len(q_item["text"]) < 95


async def test_zero_to_one_full_history_single_shot_and_silent_veteran_todo_suppression_and_offline_window_provider(tmp_path: Path):
    from wechat_agent.v2.business_agent import run_company_business_agent
    from wechat_agent.v2.companies_service import create_or_update_shipment, get_company_detail, update_company
    from wechat_agent.v2.rolling_engine import seed_offline_company_signals

    db_path = tmp_path / "vet.sqlite3"
    acc = "acc_vet"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Op')", (acc,))
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
            [
                (acc, "self_op", "我方运营", "小张", 1, "unknown", 0),
                (acc, "m_vet", "老客陈总", "陈总", 0, "merchant", 0),
                (acc, "p_yuntu", "云途货运-温斯媚", "温斯媚", 0, "provider", 1),
                (acc, "p_jiufang", "九方通逊-小周", "小周", 0, "provider", 1),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'vet_grp@chatroom', 'group', '深圳华耀灯饰头程群')", (acc,))
        for mid_c in ("self_op", "m_vet", "p_yuntu", "p_jiufang"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, 'vet_grp@chatroom', ?)", (acc, mid_c))

        co = create_company(conn, acc, company_name="陈总", name_confirmed=False, primary_contact_id="m_vet", lock_contact_role=False)
        co_id = co["company_id"]
        # Lock typical_volume manually + insert 1 manual shipment to verify 0->1 backfill preserves manual assets
        update_company(conn, acc, co_id, typical_volume="人工锁定：单票500KG")
        create_or_update_shipment(
            conn,
            acc,
            co_id,
            event_date="2026-05-20",
            status="ordered",
            order_no="EU-FH2605200001",
            provider_name="人工录入货代",
            channel="海运",
            cargo_summary="人工录入老批次 300KG",
            source="manual",
        )

        # Build 95 messages from June to Sept 2026 (>60 days ago so veteran is silent >30d!):
        # Earliest messages contain company full name & batch 1; middle contains 70 noise msgs; end of Sept contains batch 2
        msgs_to_insert = [
            ("v001", "m_vet", "2026-06-10T08:00:00Z", "text", "我们公司全称是深圳市华耀光电有限公司，主做户外太阳能灯具"),
            ("v002", "m_vet", "2026-06-12T09:00:00Z", "text", "有一票45箱 520KG户外壁灯发德国DTM2卡航，麻烦报个价"),
            ("v003", "p_yuntu", "2026-06-12T09:05:00Z", "text", "德国DTM2卡航包税14.5/kg，时效18天"),
            ("v004", "m_vet", "2026-06-12T09:15:00Z", "text", "已下单 EU-FH2606120011 走云途"),
        ]
        for idx in range(75):
            msgs_to_insert.append(
                (f"v_noise_{idx:03d}", "m_vet", f"2026-07-{(idx % 25) + 1:02d}T10:00:00Z", "text", "收到" if idx % 2 == 0 else "好的")
            )
        msgs_to_insert.extend(
            [
                ("v090", "m_vet", "2026-09-15T08:00:00Z", "text", "波兰WRO5仓有8CBM太阳能草坪灯走海运拼箱报个价"),
                ("v091", "p_jiufang", "2026-09-15T08:10:00Z", "text", "波兰WRO5海运拼箱 820/CBM包税"),
                ("v092", "m_vet", "2026-09-15T09:00:00Z", "text", "单号出来了 EU-FH2609150022"),
            ]
        )
        for mid, sid, ts, kind, body in msgs_to_insert:
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES (?, ?, 'vet_grp@chatroom', ?, ?, ?, ?, 'r1', '{}')",
                (acc, mid, sid, ts, kind, body),
            )
        conn.commit()

        # 1) Verify offline +-6 window order miner extracts BOTH historical orders (>60 msgs back!) WITH provider_name!
        seed_res = seed_offline_company_signals(conn, acc)
        assert seed_res["orders_captured"] == 2
        sh_rows = {
            r["order_no"]: dict(r)
            for r in conn.execute("SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ?", (acc, co_id)).fetchall()
        }
        assert "EU-FH2606120011" in sh_rows and "EU-FH2609150022" in sh_rows
        assert "云途" in sh_rows["EU-FH2606120011"]["provider_name"]
        assert "九方" in sh_rows["EU-FH2609150022"]["provider_name"]

    # 2) Run 0->1 full-history Business Agent (<=260 denoised messages -> single LLM call!)
    llm_payloads: list[dict] = []

    async def _vet_llm(_sys: str, user_str: str) -> dict:
        p = json.loads(user_str)
        llm_payloads.append(p)
        # Verify earliest June message v001 is present in full-history payload (no 55-message tail cutoff!)
        all_txt = json.dumps(p, ensure_ascii=False)
        assert "深圳市华耀光电有限公司" in all_txt
        return {
            "action": "patch",
            "recommended_stage": "已下单",
            "detected_company_name": "深圳市华耀光电有限公司",
            "name_evidence_msg_id": "v001",
            "profile_patch": {
                "target_markets": "德国 / 波兰",
                "preferred_channels": "卡航 / 海运",
                "cargo_category": "户外照明灯具",
                "typical_volume": "AI试图覆盖520KG",
                "cargo_traits": ["太阳能灯具"],
            },
            "shipments": [
                {
                    "event_date": "2026-06-12",
                    "status": "ordered",
                    "order_no": "EU-FH2606120011",
                    "provider_name": "云途货运",
                    "channel": "卡航",
                    "cargo_summary": "45箱 520KG户外壁灯",
                    "target_warehouse": "德国DTM2",
                    "quote_note": "14.5/kg包税",
                    "evidence_msg_ids": ["v002", "v004"],
                },
                {
                    "event_date": "2026-09-15",
                    "status": "ordered",
                    "order_no": "EU-FH2609150022",
                    "provider_name": "九方通逊",
                    "channel": "海运",
                    "cargo_summary": "8CBM太阳能草坪灯",
                    "target_warehouse": "波兰WRO5",
                    "quote_note": "820/CBM包税",
                    "evidence_msg_ids": ["v090", "v092"],
                },
            ],
            "upsert_threads": [
                {
                    "topic_key": "stale:chase",
                    "status": "active",
                    "context": "模型误尝试给9月老客出催单待办",
                    "todo": {
                        "needed": True,
                        "kind": "follow_quote",
                        "title": "过期催单待办（应被30天沉默保护拦截）",
                        "due_date": "2026-12-23",
                        "evidence_msg_id": "v092",
                    },
                }
            ],
            "ui_digest": "【最新动态】9月波兰WRO5海运8CBM已出单\n【报价基准】德国卡航14.5/kg · 波兰海运820/CBM",
        }

    res = await run_company_business_agent(db_path, acc, co_id, llm_caller=_vet_llm)
    assert res["updated"] is True
    assert len(llm_payloads) == 1

    with closing(open_db(db_path)) as conn:
        detail = get_company_detail(conn, acc, co_id)
        co_row = conn.execute("SELECT * FROM companies WHERE account_id = ? AND company_id = ?", (acc, co_id)).fetchone()
        assert co_row["history_initialized"] == 1
        assert co_row["history_min_msg_ts"] == "2026-06-10T08:00:00Z"
        assert detail["company"]["ai_suggested_name"] == "深圳市华耀光电有限公司"
        # Grounded habitual category '户外照明灯具' preserved (not killed by overly strict bigram filter!)
        assert detail["company"]["cargo_profile"]["cargo_category"] == "户外照明灯具"
        # Manual lock on typical_volume strictly preserved!
        assert detail["company"]["cargo_profile"]["typical_volume"] == "人工锁定：单票500KG"
        # Manual shipment + 2 AI historical shipments all preserved with provider_name!
        by_ord = {s["order_no"]: s for s in detail["shipments"]}
        assert by_ord["EU-FH2605200001"]["provider_name"] == "人工录入货代"
        assert by_ord["EU-FH2606120011"]["provider_name"] == "云途货运"
        assert by_ord["EU-FH2609150022"]["provider_name"] == "九方通逊"
        # Preferred providers rolled up in memory_doc!
        p_names = {p["provider_name"] for p in detail["memory_doc"]["profile"]["preferred_providers"]}
        assert {"人工录入货代", "云途货运", "九方通逊"}.issubset(p_names)
        # >30d silent veteran MUST have 0 open todos and dormant followup_mode!
        open_tds = [t for t in detail["todos"] if t["status"] == "open"]
        assert open_tds == []
        assert co_row["followup_mode"] == "dormant"


async def test_zero_to_one_ultra_long_history_chunked_rolling_fold_prevents_token_explosion(tmp_path: Path):
    from wechat_agent.v2.business_agent import run_company_business_agent
    from wechat_agent.v2.companies_service import get_company_detail

    db_path = tmp_path / "chunked.sqlite3"
    acc = "acc_chunk"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Op')", (acc,))
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES (?, ?, ?, ?, ?, ?, 1, 'active')",
            [
                (acc, "self_op", "我方运营", "小张", 1, "unknown"),
                (acc, "m_heavy", "大客户赵总", "赵总", 0, "merchant"),
                (acc, "p_yuntu", "云途货运-温斯媚", "温斯媚", 0, "provider"),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'heavy@chatroom', 'group', '宁波巨匠五金头程群')", (acc,))
        for cid_m in ("self_op", "m_heavy", "p_yuntu"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, 'heavy@chatroom', ?)", (acc, cid_m))

        co_id = create_company(conn, acc, company_name="赵总", primary_contact_id="m_heavy")["company_id"]

        # Insert 300 distinct substantive alternating messages (> 260 threshold -> 2 chunks of <= 240 each)
        for i in range(300):
            month = (i // 30) + 1
            day = (i % 28) + 1
            hour = (i % 10) + 8
            sid = "m_heavy" if i % 2 == 0 else "p_yuntu"
            if i == 5:
                body = "1月首票 50箱五金套筒 750KG 发德国DTM2 已建单 EU-FH2601060001"
            elif i == 295:
                body = "12月新票 80箱电动扳手 1100KG 发法国CDG1 卡航询价 15.2/kg"
            else:
                body = f"第{i}次排仓确认：德国仓{10 + (i % 40)}箱五金件 {200 + i}KG 报价{13 + (i % 4)}.5/kg"
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES (?, ?, 'heavy@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
                (acc, f"hm_{i:03d}", sid, f"2026-{month:02d}-{day:02d}T{hour:02d}:{(i % 50):02d}:00Z", body),
            )
        conn.commit()

    chunk_sizes: list[int] = []

    async def _chunk_llm(_sys: str, user_str: str) -> dict:
        p = json.loads(user_str)
        msgs = p.get("delta_messages") or []
        chunk_sizes.append(len(msgs))
        assert len(msgs) <= 260
        blob = json.dumps(msgs, ensure_ascii=False)
        ships = []
        if "EU-FH2601060001" in blob:
            ships.append(
                {
                    "event_date": "2026-01-06",
                    "status": "ordered",
                    "order_no": "EU-FH2601060001",
                    "provider_name": "云途货运",
                    "channel": "卡航",
                    "cargo_summary": "50箱五金套筒 750KG",
                    "target_warehouse": "德国DTM2",
                    "quote_note": "14.0/kg",
                    "evidence_msg_ids": ["hm_005"],
                }
            )
        if "1100KG" in blob:
            ships.append(
                {
                    "event_date": "2026-10-16",
                    "status": "intent",
                    "provider_name": "云途货运",
                    "channel": "卡航",
                    "cargo_summary": "80箱电动扳手 1100KG",
                    "target_warehouse": "法国CDG1",
                    "quote_note": "15.2/kg",
                    "evidence_msg_ids": ["hm_295"],
                }
            )
        return {
            "action": "commit",
            "recommended_stage": "已下单",
            "detected_company_name": "宁波巨匠五金",
            "target_markets": "德国 / 法国",
            "preferred_channels": "卡航",
            "cargo_category": "五金工具",
            "typical_volume": "750-1100KG/票",
            "shipments": ships,
            "updated_rolling_memory": "【最新动态】法国CDG1 1100KG卡航15.2/kg推进中",
            "followup_plan": {"mode": "dormant"},
        }

    res = await run_company_business_agent(db_path, acc, co_id, llm_caller=_chunk_llm)
    assert res["updated"] is True
    assert len(chunk_sizes) == 2

    with closing(open_db(db_path)) as conn:
        detail = get_company_detail(conn, acc, co_id)
        co_row = conn.execute("SELECT history_initialized FROM companies WHERE account_id = ? AND company_id = ?", (acc, co_id)).fetchone()
        assert co_row["history_initialized"] == 1
        # Both Chunk 1 (January EU-FH order) and Chunk 2 (latest 1100KG France inquiry) shipments were folded and persisted!
        summaries = " | ".join(s["cargo_summary"] for s in detail["shipments"])
        assert "750KG" in summaries and "1100KG" in summaries


def test_v2117_blacklist_masking_and_admin_grouped_overview_with_403_guard(tmp_path: Path):
    from fastapi.testclient import TestClient

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.auth import hash_password
    from wechat_agent.cloud.blacklist import (
        add_personal_blacklist_entry,
        add_to_cloud_blacklist,
        mask_private_label,
        mask_private_wxid,
        purge_contact_for_user_collectors,
    )
    from wechat_agent.cloud.ingest import register_or_update_collector
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.config import Settings

    assert mask_private_label("王") == "*"
    assert mask_private_label("老婆") == "老*"
    assert mask_private_label("老婆-李敏") == "老**"
    assert "李敏" not in mask_private_label("老婆-李敏")
    masked_wx = mask_private_wxid("wxid_wife_secret88")
    assert masked_wx.startswith("wxid_") and "***" in masked_wx
    assert "secret" not in masked_wx
    masked_room = mask_private_wxid("48123456789@chatroom")
    assert masked_room.endswith("@chatroom") and "***" in masked_room
    assert "1234567" not in masked_room

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (CLOUD_SHARED_ACCOUNT_ID,))
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES
              ('u_admin', 'admin', '管理员老周', ?, 'admin', '["eu","us"]', 1),
              ('u_wang', 'rep_wang', '王销售', ?, 'rep', '["eu"]', 1)
            """,
            (hash_password("AdminPass123"), hash_password("RepPass123")),
        )
        register_or_update_collector(conn, collector_wxid="wxid_col_admin", display_name="老周工作号", owner_user_id="u_admin", default_region="eu")
        register_or_update_collector(conn, collector_wxid="wxid_col_wang_1", display_name="王销售1号", owner_user_id="u_wang", default_region="eu")
        register_or_update_collector(conn, collector_wxid="wxid_col_wang_2", display_name="王销售2号", owner_user_id="u_wang", default_region="eu")

        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, identity_state) VALUES (?, ?, ?, ?, 0, 'active')",
            [
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_spam_global", "违规推销号", "推销A"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_admin_pal", "老同学阿杰", "阿杰"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_wife_secret88", "老婆-李敏", "李敏"),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_landlord_99", "房东张姐", "张姐"),
            ],
        )
        conn.commit()

        # 1) Global blacklist entry
        g_res = add_to_cloud_blacklist(
            conn,
            target_type="contact",
            target_id="wxid_spam_global",
            match_name="违规推销号",
            scope_collector_wxid="*",
            reason="global_spam",
            actor="管理员老周",
        )
        global_entry_id = g_res["entry"]["entry_id"]

        # 2) Admin's own personal blacklist entry
        adm_p = add_personal_blacklist_entry(
            conn,
            user_id="u_admin",
            target_type="contact",
            target_id="wxid_admin_pal",
            match_name="老同学阿杰",
            reason="self_directory_purge",
        )
        admin_personal_id = adm_p["entry"]["entry_id"]

        # 3) Rep Wang purges across BOTH bound collectors (2 rows for wxid_wife_secret88 + 2 rows for wxid_landlord_99)
        purge_contact_for_user_collectors(
            conn,
            contact_id="wxid_wife_secret88",
            collector_wxids=["wxid_col_wang_1", "wxid_col_wang_2"],
            actor="王销售",
        )
        purge_contact_for_user_collectors(
            conn,
            contact_id="wxid_landlord_99",
            collector_wxids=["wxid_col_wang_1", "wxid_col_wang_2"],
            actor="王销售",
        )
        wang_entry_id = str(
            conn.execute(
                "SELECT entry_id FROM sync_blacklist WHERE target_id = 'wxid_wife_secret88' AND active = 1 LIMIT 1"
            ).fetchone()["entry_id"]
        )

        # 4) Orphan / deleted former member personal blacklist row
        conn.execute(
            """
            INSERT INTO sync_blacklist (
                entry_id, target_type, target_id, match_name, scope_collector_wxid,
                active, reason, updated_by, created_at, updated_at
            ) VALUES (
                'bl_former_01', 'contact', 'wxid_former_mom77', '前员工妈妈', 'user:u_deleted_ex',
                1, 'self_directory_purge', 'user:u_deleted_ex', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z'
            )
            """
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminPass123",
        session_secret="v2117-blacklist-overview-secret-32chars",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as admin_c, TestClient(app) as wang_c:
        assert admin_c.post("/api/cloud/auth/login", json={"username": "admin", "password": "AdminPass123"}).status_code == 200
        assert wang_c.post("/api/cloud/auth/login", json={"username": "rep_wang", "password": "RepPass123"}).status_code == 200

        # Non-admin cannot access admin overview
        assert wang_c.get("/api/cloud/admin/blacklist/overview").status_code == 403

        ov_resp = admin_c.get("/api/cloud/admin/blacklist/overview")
        assert ov_resp.status_code == 200, ov_resp.text
        raw_text = ov_resp.text
        ov = ov_resp.json()

        # Zero cleartext leakage of other members' or former members' private names / wxids over the wire!
        for secret_token in ("李敏", "老婆", "张姐", "妈妈", "wxid_wife_secret88", "wxid_landlord_99", "wxid_former_mom77"):
            assert secret_token not in raw_text, f"leaked private token {secret_token} in overview response"

        # Global items are cleartext & removable by admin
        assert len(ov["global_items"]) == 1
        assert ov["global_items"][0]["target_id"] == "wxid_spam_global"
        assert ov["global_items"][0]["resolved_name"] == "违规推销号"
        assert ov["global_items"][0]["can_remove"] is True
        assert ov["global_items"][0]["masked"] is False

        groups_by_key = {g["account_key"]: g for g in ov["account_groups"]}
        # Admin's own group is cleartext & removable
        adm_grp = groups_by_key["user:u_admin"]
        assert adm_grp["is_self"] is True
        assert adm_grp["can_remove"] is True
        assert len(adm_grp["items"]) == 1
        assert adm_grp["items"][0]["resolved_name"] == "老同学阿杰"
        assert adm_grp["items"][0]["target_id"] == "wxid_admin_pal"
        assert adm_grp["items"][0]["can_remove"] is True

        # Wang's group deduplicates multi-collector rows (4 DB rows -> 2 items), masked & read-only
        wang_grp = groups_by_key["user:u_wang"]
        assert wang_grp["account_name"] == "王销售"
        assert wang_grp["is_self"] is False
        assert wang_grp["can_remove"] is False
        assert len(wang_grp["items"]) == 2
        assert all(it["masked"] is True and it["can_remove"] is False for it in wang_grp["items"])

        # Former deleted member group is also present, masked & read-only
        former_grps = [g for k, g in groups_by_key.items() if k != "user:u_admin" and k != "user:u_wang"]
        assert len(former_grps) == 1
        assert former_grps[0]["can_remove"] is False
        assert former_grps[0]["items"][0]["masked"] is True

        # Admin attempting to DELETE Wang's personal entry or former member's personal entry -> HTTP 403!
        forbid_wang = admin_c.delete(f"/api/cloud/admin/blacklist/{wang_entry_id}")
        assert forbid_wang.status_code == 403
        assert forbid_wang.json()["code"] == "forbidden_other_member_blacklist"

        forbid_former = admin_c.delete("/api/cloud/admin/blacklist/bl_former_01")
        assert forbid_former.status_code == 403

        # Admin CAN delete own personal entry and global entry -> HTTP 200
        assert admin_c.delete(f"/api/cloud/admin/blacklist/{admin_personal_id}").status_code == 200
        assert admin_c.delete(f"/api/cloud/admin/blacklist/{global_entry_id}").status_code == 200

        # Rep Wang sees own cleartext entries on /api/cloud/me/blacklist and CAN restore own entry across both seats!
        me_list = wang_c.get("/api/cloud/me/blacklist").json()["items"]
        assert len(me_list) == 2
        names = {it["resolved_name"] for it in me_list}
        assert "老婆-李敏" in names and "房东张姐" in names
        wife_eid = next(it["entry_id"] for it in me_list if it["resolved_name"] == "老婆-李敏")
        assert wang_c.delete(f"/api/cloud/me/blacklist/{wife_eid}").status_code == 200
        me_after = wang_c.get("/api/cloud/me/blacklist").json()["items"]
        assert len(me_after) == 1 and me_after[0]["resolved_name"] == "房东张姐"


def test_v2117_contacts_purge_role_and_collector_ownership_matrix(tmp_path: Path):
    from fastapi.testclient import TestClient

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.auth import hash_password
    from wechat_agent.cloud.ingest import register_or_update_collector
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.config import Settings

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (CLOUD_SHARED_ACCOUNT_ID,))
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES
              ('u_adm_unbound', 'adm_unbound', '无微信管理员', ?, 'admin', '["eu","us"]', 1),
              ('u_adm_bound', 'adm_bound', '带微信管理员', ?, 'admin', '["eu","us"]', 1),
              ('u_rep_unbound', 'rep_unbound', '未绑销售', ?, 'rep', '["eu"]', 1),
              ('u_rep_wang', 'rep_wang', '王销售', ?, 'rep', '["eu"]', 1),
              ('u_rep_li', 'rep_li', '李销售', ?, 'rep', '["eu"]', 1)
            """,
            (
                hash_password("Pass123456"),
                hash_password("Pass123456"),
                hash_password("Pass123456"),
                hash_password("Pass123456"),
                hash_password("Pass123456"),
            ),
        )
        register_or_update_collector(conn, collector_wxid="wxid_col_adm", display_name="管理员席位", owner_user_id="u_adm_bound", default_region="eu")
        register_or_update_collector(conn, collector_wxid="wxid_col_wang", display_name="小王席位", owner_user_id="u_rep_wang", default_region="eu")
        register_or_update_collector(conn, collector_wxid="wxid_col_li", display_name="小李席位", owner_user_id="u_rep_li", default_region="eu")

        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, identity_state) VALUES (?, ?, ?, ?, 0, 'active')",
            [
                (CLOUD_SHARED_ACCOUNT_ID, "c_li_only", "小李专属亲友", "亲友A"),
                (CLOUD_SHARED_ACCOUNT_ID, "c_wang_own", "小王私人朋友", "朋友B"),
                (CLOUD_SHARED_ACCOUNT_ID, "c_unbound_adm_target", "全团广告号", "广告C"),
                (CLOUD_SHARED_ACCOUNT_ID, "c_adm_shared_personal", "管理员与小李共友", "共友D"),
                (CLOUD_SHARED_ACCOUNT_ID, "c_adm_shared_global", "跨席位违规号", "违规E"),
            ],
        )
        conn.executemany(
            "INSERT INTO contact_collector_remarks(collector_wxid, contact_id, remark, nickname, updated_at) VALUES (?, ?, ?, ?, '2026-10-10T00:00:00Z')",
            [
                ("wxid_col_li", "c_li_only", "小李专属亲友", "亲友A"),
                ("wxid_col_wang", "c_wang_own", "小王私人朋友", "朋友B"),
                ("wxid_col_li", "c_unbound_adm_target", "全团广告号", "广告C"),
                ("wxid_col_adm", "c_adm_shared_personal", "管理员私人备注", "共友D"),
                ("wxid_col_li", "c_adm_shared_personal", "小李侧客户备注", "共友D"),
                ("wxid_col_adm", "c_adm_shared_global", "违规号", "违规E"),
                ("wxid_col_li", "c_adm_shared_global", "违规号", "违规E"),
            ],
        )
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, collector_wxid, peer_contact_id) VALUES (?, ?, 'private', '私聊', ?, ?)",
            [
                (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_adm:c_adm_shared_personal", "wxid_col_adm", "c_adm_shared_personal"),
                (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_li:c_adm_shared_personal", "wxid_col_li", "c_adm_shared_personal"),
                (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_adm:c_adm_shared_global", "wxid_col_adm", "c_adm_shared_global"),
                (CLOUD_SHARED_ACCOUNT_ID, "priv:wxid_col_li:c_adm_shared_global", "wxid_col_li", "c_adm_shared_global"),
            ],
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="adm_unbound",
        admin_init_password="Pass123456",
        session_secret="v2117-purge-matrix-secret-32chars!!",
    )
    app = create_app(settings, Services(auto_run=False))

    def _client_for(username: str) -> TestClient:
        c = TestClient(app)
        r = c.post("/api/cloud/auth/login", json={"username": username, "password": "Pass123456"})
        assert r.status_code == 200
        return c

    with (
        _client_for("rep_unbound") as rep_unb,
        _client_for("rep_wang") as rep_wang,
        _client_for("adm_unbound") as adm_unb,
        _client_for("adm_bound") as adm_bnd,
    ):
        # 1) Unbound rep -> 400 no_bound_collector
        r1 = rep_unb.post(
            "/api/v2/contacts/purge",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["c_li_only"], "confirm_phrase": "确认永久移除"},
        )
        assert r1.status_code == 400 and "no_bound_collector" in r1.text

        # 2) Bound rep targeting colleague-only contact -> 403 forbidden_not_on_my_collector
        r2 = rep_wang.post(
            "/api/v2/contacts/purge",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["c_li_only"], "confirm_phrase": "确认永久移除"},
        )
        assert r2.status_code == 403 and "forbidden_not_on_my_collector" in r2.text

        # 3) Bound rep requesting global scope even on own contact -> 403
        r3 = rep_wang.post(
            "/api/v2/contacts/purge",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "contact_ids": ["c_wang_own"],
                "confirm_phrase": "确认永久移除",
                "purge_scope": "global",
            },
        )
        assert r3.status_code == 403

        # 4) Bound rep purging own contact -> 200 personal scope
        r4 = rep_wang.post(
            "/api/v2/contacts/purge",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["c_wang_own"], "confirm_phrase": "确认永久移除"},
        )
        assert r4.status_code == 200 and r4.json()["applied_scope"] == "personal"

        # 5) Unbound admin purging colleague contact (auto) -> 200 global scope
        r5 = adm_unb.post(
            "/api/v2/contacts/purge",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["c_unbound_adm_target"], "confirm_phrase": "确认永久移除"},
        )
        assert r5.status_code == 200 and r5.json()["applied_scope"] == "global"

        # 6) Bound admin purging own contact with default auto -> 200 personal scope (colleague Li's chat preserved!)
        r6 = adm_bnd.post(
            "/api/v2/contacts/purge",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "contact_ids": ["c_adm_shared_personal"], "confirm_phrase": "确认永久移除"},
        )
        assert r6.status_code == 200 and r6.json()["applied_scope"] == "personal"

        # 7) Bound admin purging own contact with explicit global -> 200 global scope (both seats wiped!)
        r7 = adm_bnd.post(
            "/api/v2/contacts/purge",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "contact_ids": ["c_adm_shared_global"],
                "confirm_phrase": "确认永久移除",
                "purge_scope": "global",
            },
        )
        assert r7.status_code == 200 and r7.json()["applied_scope"] == "global"

    with closing(open_db(db_path)) as conn:
        # Verify c_adm_shared_personal kept Li's private chat while wiping Admin's
        assert conn.execute("SELECT COUNT(*) FROM conversations WHERE conversation_id = 'priv:wxid_col_adm:c_adm_shared_personal'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM conversations WHERE conversation_id = 'priv:wxid_col_li:c_adm_shared_personal'").fetchone()[0] == 1
        # Verify c_adm_shared_global wiped BOTH seats and entered global '*' blacklist with preserved match_name
        assert conn.execute("SELECT COUNT(*) FROM conversations WHERE peer_contact_id = 'c_adm_shared_global'").fetchone()[0] == 0
        g_row = conn.execute("SELECT scope_collector_wxid, match_name FROM sync_blacklist WHERE target_id = 'c_adm_shared_global' AND active = 1").fetchone()
        assert g_row["scope_collector_wxid"] == "*"
        assert g_row["match_name"] != ""


def test_v2117_review_fix_single_rollup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import wechat_agent.v2.memory_ledger as ml
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.v2.companies_service import create_company, create_or_update_shipment

    db_path = tmp_path / "rollup_once.sqlite3"
    acc = CLOUD_SHARED_ACCOUNT_ID
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (acc,))
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, identity_state, role) VALUES (?, 'c_r1', '陈总', '陈总', 0, 'active', 'merchant')",
            (acc,),
        )
        co_id = create_company(conn, acc, "星航客户", primary_contact_id="c_r1")["company_id"]
        create_or_update_shipment(
            conn,
            acc,
            co_id,
            event_date="2026-09-01",
            status="ordered",
            order_no="EU-FH2609010001",
            provider_name="云途货运",
            channel="卡航",
            cargo_summary="20箱睡袋 300KG",
            target_warehouse="德国DTM2",
            quote_note="14.5/kg",
            source="manual",
        )
        orig_rollup = ml._rollup_shipments_into_doc_in_place
        rollup_calls = 0

        def _counted_rollup(*args, **kwargs):
            nonlocal rollup_calls
            rollup_calls += 1
            return orig_rollup(*args, **kwargs)

        monkeypatch.setattr(ml, "_rollup_shipments_into_doc_in_place", _counted_rollup)
        ml.sync_shipments_into_memory_ledger(conn, acc, co_id)
        assert rollup_calls == 1, f"expected 1 rollup pass, got {rollup_calls}"


def test_v2117_review_fix_multiseat_resync_and_global_purged_guard(tmp_path: Path):
    from wechat_agent.cloud.auth import hash_password
    from wechat_agent.cloud.blacklist import (
        add_personal_blacklist_entry,
        add_to_cloud_blacklist,
        purge_contact_for_user_collectors,
        remove_from_cloud_blacklist,
        remove_personal_blacklist_entry,
    )
    from wechat_agent.cloud.ingest import register_or_update_collector
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID

    db_path = tmp_path / "multiseat_bl.sqlite3"
    acc = CLOUD_SHARED_ACCOUNT_ID
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (acc,))
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES ('u_adm2', 'adm2', '双席位管理员', ?, 'admin', '["eu"]', 1)
            """,
            (hash_password("AdminPass123"),),
        )
        register_or_update_collector(conn, collector_wxid="wxid_adm_seat1", display_name="管理员1号", owner_user_id="u_adm2", default_region="eu")
        register_or_update_collector(conn, collector_wxid="wxid_adm_seat2", display_name="管理员2号", owner_user_id="u_adm2", default_region="eu")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, identity_state) VALUES (?, ?, ?, ?, 0, 'active')",
            [
                (acc, "c_adm_multi", "双席位私友", "私友"),
                (acc, "c_global_and_personal", "全局兼个人拉黑号", "拉黑号"),
            ],
        )
        conn.commit()

        purge_contact_for_user_collectors(
            conn,
            contact_id="c_adm_multi",
            collector_wxids=["wxid_adm_seat1", "wxid_adm_seat2"],
            actor="双席位管理员",
        )
        one_seat_eid = str(
            conn.execute(
                "SELECT entry_id FROM sync_blacklist WHERE target_id = 'c_adm_multi' AND scope_collector_wxid = 'wxid_adm_seat1' AND active = 1"
            ).fetchone()["entry_id"]
        )
        rem_multi = remove_from_cloud_blacklist(conn, entry_id=one_seat_eid, actor="双席位管理员", actor_user_id="u_adm2")
        assert rem_multi["resync_tasks_created"] == 2, f"expected resync tasks for both seats, got {rem_multi}"

        add_to_cloud_blacklist(
            conn,
            target_type="contact",
            target_id="c_global_and_personal",
            match_name="全局兼个人拉黑号",
            scope_collector_wxid="*",
            reason="global_block",
            actor="双席位管理员",
        )
        p_res = add_personal_blacklist_entry(
            conn,
            user_id="u_adm2",
            target_type="contact",
            target_id="c_global_and_personal",
            match_name="全局兼个人拉黑号",
            reason="personal_dup",
        )
        conn.execute(
            "INSERT OR REPLACE INTO purged_contacts(account_id, contact_id, purged_at) VALUES (?, 'c_global_and_personal', '2026-10-10T00:00:00Z')",
            (acc,),
        )
        conn.commit()
        remove_personal_blacklist_entry(conn, user_id="u_adm2", entry_id=p_res["entry"]["entry_id"])
        still_purged = conn.execute(
            "SELECT COUNT(*) FROM purged_contacts WHERE account_id = ? AND contact_id = 'c_global_and_personal'",
            (acc,),
        ).fetchone()[0]
        assert still_purged == 1, "purged_contacts must stay intact while an active global (*) blacklist entry exists"


async def test_v2117_review_fix_chunked_carry_forward_and_commit_dedupe(tmp_path: Path):
    import time
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.v2.business_agent import run_company_business_agent
    from wechat_agent.v2.companies_service import create_company, get_company_detail

    db_path = tmp_path / "chunk_carry.sqlite3"
    acc = CLOUD_SHARED_ACCOUNT_ID
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (acc,))
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, identity_state, role) VALUES (?, ?, ?, ?, ?, 'active', ?)",
            [
                (acc, "c_star", "星航陈总", "陈总", 0, "merchant"),
                (acc, "wxid_staff", "我方运营", "小周", 1, "unknown"),
            ],
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, peer_contact_id) VALUES (?, 'priv:c_star', 'private', '星航陈总', 'c_star')",
            (acc,),
        )
        co_id = create_company(conn, acc, "星航客户", primary_contact_id="c_star", name_confirmed=False, lock_contact_role=False)["company_id"]
        base_epoch = 1767225600
        rows = []
        for i in range(285):
            ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_epoch + i * 600))
            mid = f"rfm_{i:03d}"
            sender = "c_star" if i % 2 == 0 else "wxid_staff"
            body = f"第{i}轮询价：波兰WRO2 户外帐篷 {200 + i}KG 卡航报价确认"
            rows.append((acc, mid, "priv:c_star", sender, ts_iso, body))
        conn.executemany(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES (?, ?, ?, ?, ?, 'text', ?, 'r1', '{}')
            """,
            rows,
        )
        conn.commit()

    chunk_calls = 0
    chunk2_saw_chunk1_pickup = False

    async def _review_chunk_llm(sys_prompt: str, user_prompt: str):
        nonlocal chunk_calls, chunk2_saw_chunk1_pickup
        chunk_calls += 1
        payload = json.loads(user_prompt)
        if chunk_calls == 1:
            return {
                "action": "commit",
                "recommended_stage": "报价促单",
                "detected_company_name": "义乌星航户外用品有限公司",
                "name_evidence_msg_id": "rfm_000",
                "suspected_non_merchant_role": "provider",
                "suspected_role_reason": "首段自称专做欧洲卡航清关同行庄家",
                "pickup_locations": ["义乌北苑工业区春晗路8号"],
                "target_markets": "波兰",
                "preferred_channels": "卡航",
                "cargo_category": "户外帐篷",
                "typical_volume": "200-400KG/票",
                "shipments": [
                    {
                        "event_date": "2026-10-16",
                        "status": "intent",
                        "provider_name": "云途货运",
                        "channel": "卡航",
                        "cargo_summary": "35箱户外帐篷 410KG",
                        "target_warehouse": "波兰WRO2",
                        "quote_note": "14.5/kg包税",
                        "evidence_msg_ids": ["rfm_001"],
                    },
                    {
                        "event_date": "2026-10-16",
                        "status": "intent",
                        "provider_name": "九方通逊",
                        "channel": "卡航",
                        "cargo_summary": "35箱户外帐篷 410KG",
                        "target_warehouse": "波兰WRO2",
                        "quote_note": "14.2/kg包税",
                        "evidence_msg_ids": ["rfm_002"],
                    },
                ],
                "updated_rolling_memory": "【首段归纳】客户在义乌北苑提货，比价云途与九方卡航",
                "followup_plan": {"mode": "dormant"},
            }
        mem_pickups = ((payload.get("memory_doc") or {}).get("profile") or {}).get("pickup_locations") or []
        if "义乌北苑工业区春晗路8号" in mem_pickups:
            chunk2_saw_chunk1_pickup = True
        return {
            "action": "commit",
            "recommended_stage": "报价促单",
            "updated_rolling_memory": "【最新动态】波兰WRO2 户外帐篷多服务商比价推进中",
            "followup_plan": {"mode": "dormant"},
        }

    res = await run_company_business_agent(db_path, acc, co_id, llm_caller=_review_chunk_llm)
    assert res["updated"] is True
    assert chunk_calls == 2
    assert chunk2_saw_chunk1_pickup is True, "Chunk 2 did not receive carried-forward pickup_locations from Chunk 1"

    with closing(open_db(db_path)) as conn:
        detail = get_company_detail(conn, acc, co_id)
        co_row = conn.execute(
            "SELECT suspected_role, suspected_role_reason FROM companies WHERE account_id = ? AND company_id = ?",
            (acc, co_id),
        ).fetchone()
        assert co_row["suspected_role"] == "provider"
        intent_providers = {s["provider_name"] for s in detail["shipments"] if s["status"] == "intent"}
        assert {"云途货运", "九方通逊"} <= intent_providers, f"same-day multi-provider intent quotes overwrote each other: {detail['shipments']}"


def test_v2117_gzip_bomb_413_guard_and_contact_only_push_wakeup(tmp_path: Path):
    import gzip
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.ingest import register_or_update_collector
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.config import Settings

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')", (CLOUD_SHARED_ACCOUNT_ID,))
        _, raw_tok = register_or_update_collector(conn, collector_wxid="wxid_col_gz", display_name="测试采集器", default_region="eu")
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminPass123",
        session_secret="v2117-gzip-guard-secret-32chars!!",
    )
    app = create_app(settings, Services(auto_run=True))
    wakeup_accounts: list[str] = []
    app.state.auto_pipeline.schedule_debounced_push_wakeup = lambda acc_id, delay_seconds=12.0: wakeup_accounts.append(acc_id)

    with TestClient(app) as client:
        # 1) Contact-only push (0 messages) still schedules debounced auto_pipeline wakeup for contact classification
        r_ok = client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {raw_tok}"},
            json={
                "active_wechat_wxid": "wxid_col_gz",
                "contacts": [{"contact_id": "wxid_new_lead_01", "remark": "宁波照明周总", "nickname": "周总"}],
                "conversations": [],
                "messages": [],
            },
        )
        assert r_ok.status_code == 200
        assert CLOUD_SHARED_ACCOUNT_ID in wakeup_accounts

        # 2) Gzip payload expanding > 25 MB is rejected with HTTP 413 without OOM
        bomb_gz = gzip.compress(b" " * (26 * 1024 * 1024), compresslevel=1)
        assert len(bomb_gz) < 200_000
        r_bomb = client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {raw_tok}", "Content-Encoding": "gzip"},
            content=bomb_gz,
        )
        assert r_bomb.status_code == 413


def test_v2117_opencloudos9_deploy_https_port_and_fast_seed_promotion(tmp_path: Path):
    import subprocess
    import time
    from wechat_agent.cloud.seed_from_local import seed_cloud_from_local_sqlite
    from wechat_agent.config import Settings
    from wechat_agent.storage import db as db_mod

    repo_root = Path(__file__).resolve().parents[1]
    deploy_sh = repo_root / "scripts/deploy-cloud.sh"
    subprocess.run(["bash", "-n", str(deploy_sh)], check=True)
    sh_txt = deploy_sh.read_text(encoding="utf-8")
    assert "--https-port" in sh_txt
    assert "CRM_HTTPS_PORT" in sh_txt

    compose_txt = (repo_root / "deploy/cloud/docker-compose.yml").read_text(encoding="utf-8")
    assert "CRM_HTTPS_PORT" in compose_txt
    assert ":z" in compose_txt

    caddy_txt = (repo_root / "deploy/cloud/Caddyfile").read_text(encoding="utf-8")
    assert "CRM_HTTPS_PORT" in caddy_txt

    cloud_doc = (repo_root / "docs/CLOUD_SETUP.md").read_text(encoding="utf-8")
    for tok in ("OpenCloudOS 9", "root@", "--https-port 8443", "mirror.ccs.tencentyun.com"):
        assert tok in cloud_doc, f"docs/CLOUD_SETUP.md missing {tok}"
    assert "WeChat CRM 采集助手" not in cloud_doc

    # Fast Schema-42 -> Schema-45 local seed promotion benchmark (150 companies, 15,000 messages < 3.0s)
    src_db = tmp_path / "mac_local.sqlite3"
    conn = open_db(src_db)
    orig_migs = db_mod._MIGRATIONS
    db_mod._MIGRATIONS = tuple(m for m in orig_migs if m[0] <= 42)
    db_mod.SCHEMA_VERSION = 42
    migrate(conn)
    db_mod._MIGRATIONS = orig_migs
    db_mod.SCHEMA_VERSION = 45

    acc = "wxid_local_mac"
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'MacLocal')", (acc,))
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES (?, ?, '我', '我', 1, 'unknown')", (acc, acc))
    for g in range(3):
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, ?, 'group', ?)", (acc, f"biggrp_{g}@chatroom", f"头程大群{g}"))
    for i in range(150):
        cid = f"wxid_m_{i:04d}"
        coid = f"cmp_{i:04d}"
        conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES (?, ?, ?, ?, 0, 'merchant')", (acc, cid, f"商家{i}", f"老板{i}"))
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, ?, 'private', ?)", (acc, cid, f"商家{i}"))
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, ?, ?)", (acc, f"biggrp_{i%3}@chatroom", cid))
        conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, last_analyzed_at) VALUES (?, ?, ?, 1, ?, '需求沟通', '2026-11-01T00:00:00Z')", (acc, coid, f"测试公司{i}", cid))
        conn.execute("INSERT INTO company_contacts(account_id, company_id, contact_id) VALUES (?, ?, ?)", (acc, coid, cid))
    msg_rows = [
        (acc, f"wx-cli:biggrp_{m%3}@chatroom:{100000+m}", f"biggrp_{m%3}@chatroom", f"wxid_m_{m%150:04d}", f"2026-10-{(m%28)+1:02d}T10:00:00Z", "text", "宝安区福永街道物流园提货询价 500KG 卡航", "r1", "{}")
        for m in range(15000)
    ]
    conn.executemany("INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", msg_rows)
    for extra_i in range(150, 1650):
        cid_e = f"wxid_m_{extra_i:04d}"
        conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES (?, ?, 'r', 'n', 0, 'unknown')", (acc, cid_e))
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, ?, 'private', 't')", (acc, cid_e))
    conn.executemany(
        "INSERT OR IGNORE INTO contact_names(account_id, contact_id, origin, conversation_id, value, state, current, observed_at) VALUES (?, ?, 'group_member', ?, '别名', 'known', 1, '2026-10-01T00:00:00Z')",
        [(acc, f"wxid_m_{i%1650:04d}", f"wxid_m_{(i//1650)*15 + (i%15):04d}") for i in range(35000)],
    )
    conn.commit()
    conn.close()

    t0 = time.perf_counter()
    cloud_db = tmp_path / "cloud" / "archive.sqlite3"
    settings = Settings(data_dir=tmp_path / "cloud", run_mode="cloud", admin_init_username="admin", admin_init_password="AdminPass123", session_secret="s" * 32)
    seed_cloud_from_local_sqlite(src_db, cloud_db, settings=settings)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"seed_cloud_from_local_sqlite took {elapsed:.2f}s (expected < 2.0s)"


def test_v2117_seed_promotion_handles_existing_message_revisions_on_xml_repair(tmp_path: Path):
    from wechat_agent.cloud.seed_from_local import seed_cloud_from_local_sqlite
    from wechat_agent.config import Settings

    src_db = tmp_path / "mac_with_revisions.sqlite3"
    xml_body = '<msg><appmsg><title>下周一安排提货500KG</title><type>57</type></appmsg></msg>'
    with closing(open_db(src_db)) as c:
        migrate(c)
        c.executescript("""
            INSERT INTO accounts(account_id, display_name) VALUES('wxid_work', 'Mac');
            INSERT INTO contacts(account_id, contact_id, remark) VALUES('wxid_work', 'wxid_c1', '客户A');
            INSERT INTO conversations(account_id, conversation_id, kind) VALUES('wxid_work', 'g@chatroom', 'group');
        """)
        c.execute(
            """INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, revision, source_revision, raw_json)
               VALUES('wxid_work', 'wx-cli:g%40chatroom:88', 'g@chatroom', 'wxid_c1', '2026-10-01T00:00:00Z', 'text', ?, 1, 'r1', '{}')""",
            (xml_body,),
        )
        # Pre-existing message_revisions row at revision=1 (exact state of real single-machine DB!)
        c.execute(
            """INSERT INTO message_revisions(account_id, message_id, revision, source_revision, sender_id, sent_at, kind, body, raw_json)
               VALUES('wxid_work', 'wx-cli:g%40chatroom:88', 1, 'r0', 'wxid_c1', '2026-10-01T00:00:00Z', 'text', ?, '{}')""",
            (xml_body,),
        )
        c.commit()

    dst_db = tmp_path / "cloud_out.sqlite3"
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminPassword123",
        session_secret="s" * 32,
    )
    seed_cloud_from_local_sqlite(src_db, dst_db, settings=settings)
    with closing(open_db(dst_db)) as c:
        row = c.execute("SELECT body, revision FROM messages WHERE message_id='wx-cli:g%40chatroom:88'").fetchone()
        assert row["body"] == "下周一安排提货500KG"
        assert row["revision"] >= 2
