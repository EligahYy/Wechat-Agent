"""Tests for L1 full-conversation incremental router and L2 per-company rolling-memory AI engine."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json

from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.companies_service import (
    create_company,
    create_company_todo,
    create_or_update_shipment,
    delete_companies,
    ensure_seed_company_for_contact,
    get_company_detail,
    list_companies,
)
from wechat_agent.v2.rolling_engine import (
    refresh_company_rolling_state,
    run_company_rolling_pipeline_short_conn,
    scan_incremental_conversations,
)


def test_l1_full_message_visibility_seeds_demand_merchants_blocks_provider_groups_and_suggests_colleague_merge(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', 'self1', '胡迪尼', 1, 'active', 'unknown')"
        )
        # 1) 30-person large buyer group where a merchant speaks WITHOUT @mentioning self or private chat
        members_30 = [(f"lurk_{i}", f"潜水群友{i}", "unknown", 0) for i in range(28)]
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, 0, 'active', ?, ?)",
            [
                *members_30,
                ("c_big_seller", "汉堡大卖陈总", "unknown", 0),
                ("c_fwd_sales", "九方专线业务员", "unknown", 0),
                ("c_yk_boss", "王总-睡个好觉", "merchant", 1),
                ("c_yk_colleague", "小李-盈客船务", "unknown", 0),
                ("c_deleted_spam", "误判过的同行", "unknown", 0),
            ],
        )
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'group', ?)",
            [
                ("grp_large_30", "TEMU欧区半托商家大群"),
                ("grp_provider_only", "九方谷仓欧美头程报价群"),
                ("grp_dedicated_yk", "TEMU-深圳盈客头程对接群"),
            ],
        )
        for cid, _, _, _ in members_30:
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_large_30', ?)", (cid,))
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_large_30', 'c_big_seller')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_provider_only', 'c_fwd_sales')")
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_dedicated_yk', ?)",
            [("c_yk_boss",), ("c_yk_colleague",)],
        )

        # Existing company for c_yk_boss
        yk_co = create_company(conn, "acc1", "深圳盈客", primary_contact_id="c_yk_boss")

        # Seed and immediately delete c_deleted_spam to verify anti-resurrection on new messages
        spam_co_id = ensure_seed_company_for_contact(conn, "acc1", "c_deleted_spam")
        delete_companies(conn, "acc1", [spam_co_id], mark_contacts_role="provider", exclude_groups=False)

        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, ?, ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_large_1", "grp_large_30", "c_big_seller", "2026-12-14T09:00:00Z", "我们下周有 2 个整柜户外家具发德国汉堡仓，平台海运渠道哪家能接？"),
                ("m_large_spam", "grp_large_30", "c_deleted_spam", "2026-12-14T09:02:00Z", "我这边也有柜子报价"),
                ("m_prov_1", "grp_provider_only", "c_fwd_sales", "2026-12-14T09:05:00Z", "本周美森欧线卡航特价 15.8/KG 包税清关，欢迎同行询价"),
                ("m_ded_1", "grp_dedicated_yk", "c_yk_colleague", "2026-12-14T09:10:00Z", "王总让我把这批 18 箱餐厨刀具的箱单发群里，明天可以交义乌仓"),
            ],
        )
        conn.commit()

        async def fake_l1_llm(_sys: str, user_payload: str) -> dict:
            data = json.loads(user_payload)
            cid = data["conversation_id"]
            if cid == "grp_large_30":
                return {
                    "scene_type": "multi_merchant_group",
                    "topic_hint": "欧区半托商家公共群",
                    "demand_merchants": [
                        {"sender_id": "c_big_seller", "evidence_msg_id": "m_large_1", "reason": "询问2个整柜德国汉堡海运"},
                        {"sender_id": "c_deleted_spam", "evidence_msg_id": "m_large_spam", "reason": "测试被删账号即使大模型返回也不复活"},
                    ],
                    "supply_or_internal_ids": [],
                }
            if cid == "grp_provider_only":
                return {
                    "scene_type": "provider_group",
                    "topic_hint": "头程货代同行报价群",
                    "demand_merchants": [],
                    "supply_or_internal_ids": ["c_fwd_sales"],
                }
            if cid == "grp_dedicated_yk":
                return {
                    "scene_type": "dedicated_group",
                    "topic_hint": "深圳盈客头程专属对接群",
                    "demand_merchants": [
                        {"sender_id": "c_yk_colleague", "evidence_msg_id": "m_ded_1", "reason": "同公司船务交接箱单"},
                    ],
                    "supply_or_internal_ids": [],
                }
            return {"scene_type": "noise", "demand_merchants": [], "supply_or_internal_ids": []}

        res = asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=fake_l1_llm))
        assert res["conversations_scanned"] == 3

        all_cos = list_companies(conn, "acc1")["items"]
        co_names = {c["company_name"] for c in all_cos}
        # 1) Large-group merchant was discovered WITHOUT direct_comm, named after contact (NOT group title!)
        assert "汉堡大卖陈总" in co_names
        assert "TEMU欧区半托商家大群" not in co_names
        # 2) Provider quote group created ZERO companies!
        assert "九方谷仓欧美头程报价群" not in co_names
        assert "九方专线业务员" not in co_names
        # 3) Deleted/locked provider contact did NOT resurrect!
        assert "误判过的同行" not in co_names
        # 4) Dedicated group colleague did NOT explode into a separate company card; recorded as merge_suggestion on yk_co!
        assert "小李-盈客船务" not in co_names
        yk_detail = get_company_detail(conn, "acc1", yk_co["company_id"])
        assert [m["contact_id"] for m in yk_detail["merge_suggestions"]] == ["c_yk_colleague"]
        from wechat_agent.v2.rolling_engine import seed_offline_company_signals
        conn.execute("UPDATE contacts SET role = 'merchant' WHERE account_id = 'acc1' AND contact_id = 'c_yk_colleague'")
        seed_offline_company_signals(conn, "acc1")
        assert "小李-盈客船务" not in {c["company_name"] for c in list_companies(conn, "acc1")["items"]}


def test_l2_rolling_memory_updates_shipments_respects_locks_and_auto_resolves_ai_todos_only(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?)",
            [
                ("self1", "胡迪尼", 1, "unknown"),
                ("c_boss", "王总", 0, "merchant"),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_boss', 'private', '王总')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_boss', 'c_boss')")

        co_id = ensure_seed_company_for_contact(conn, "acc1", "c_boss")
        # Existing manual shipment field lock on target_warehouse + open AI todo + open Manual todo
        sh_intent = create_or_update_shipment(
            conn, "acc1", co_id,
            event_date="2026-12-13", status="intent", channel="卡航",
            cargo_summary="18箱餐厨刀具", target_warehouse="德国DTM2(人工锁)", source="manual",
        )
        # Keep status unlocked so AI can upgrade intent -> ordered when EU-FH arrives, while target_warehouse stays locked
        conn.execute(
            "UPDATE company_shipments SET field_locks_json = ? WHERE shipment_id = ?",
            (json.dumps({"target_warehouse": True}), sh_intent["shipment_id"]),
        )
        ai_td = create_company_todo(
            conn, "acc1", co_id,
            title="回复王总德国卡航单价", kind="reply_inquiry", reason="客户昨日询价未回", source="ai",
        )
        manual_td = create_company_todo(
            conn, "acc1", co_id,
            title="月底寄样品册", kind="manual", source="manual",
        )

        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'c_boss', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m1", "self1", "2026-12-14T10:00:00Z", "王总，德国卡航本周含税 16.5/KG"),
                ("m2", "c_boss", "2026-12-14T10:05:00Z", "可以，我们公司抬头是深圳盈客贸易有限公司，这批单号 EU-FH2612148899 已经在系统建好了，帮忙盯下入仓"),
            ],
        )
        conn.commit()

        async def fake_l2_llm(_sys: str, _user: str) -> dict:
            return {
                "updated_rolling_memory": "主营餐厨刀具，常走德国卡航（含税16.5/KG），单批约18箱，已建平台单出货。" * 15,
                "recommended_stage": "已下单",
                "detected_company_name": "深圳盈客贸易有限公司",
                "name_evidence_msg_id": "m2",
                "shipments": [
                    {
                        "event_date": "2026-12-14",
                        "status": "ordered",
                        "order_no": "EU-FH2612148899",
                        "channel": "卡航",
                        "cargo_summary": "18箱餐厨刀具",
                        "target_warehouse": "AI试图覆盖法兰克福仓",
                        "quote_note": "16.5/KG含税",
                        "evidence_msg_ids": ["m2"],
                    }
                ],
                "upsert_todos": [
                    {
                        "kind": "follow_quote",
                        "title": "跟进下一批圣诞备货计划",
                        "reason": "首单已下，顺势确认下周补货节奏",
                        "due_date": "2026-12-18",
                        "evidence_msg_id": "m2",
                    }
                ],
                "resolve_todo_ids": [ai_td["todo_id"], manual_td["todo_id"]],
            }

        asyncio.run(refresh_company_rolling_state(conn, "acc1", co_id, llm_caller=fake_l2_llm))
        detail = get_company_detail(conn, "acc1", co_id)
        co = detail["company"]

        # 1) Rolling memory capped cleanly at <= 400 chars
        assert 0 < len(co["rolling_memory"]) <= 400
        # 2) company_name NOT silently overwritten; stored in ai_suggested_name with evidence
        assert co["company_name"] == "王总"
        assert co["ai_suggested_name"] == "深圳盈客贸易有限公司"
        assert co["name_evidence_msg_id"] == "m2"
        assert co["stage"] == "已下单"

        # 3) Single intent shipment upgraded to ordered with EU-FH order_no, preserving locked target_warehouse!
        assert len(detail["shipments"]) == 1
        sh = detail["shipments"][0]
        assert sh["status"] == "ordered"
        assert sh["order_no"] == "EU-FH2612148899"
        assert sh["target_warehouse"] == "德国DTM2(人工锁)"

        # 4) Answered AI todo resolved to 'done', manual todo NEVER closed by AI, and new AI todo added!
        todo_by_id = {t["todo_id"]: t for t in detail["todos"]}
        assert todo_by_id[ai_td["todo_id"]]["status"] == "done"
        assert todo_by_id[manual_td["todo_id"]]["status"] == "open"
        assert any(t["title"] == "跟进下一批圣诞备货计划" and t["status"] == "open" for t in detail["todos"])


def test_short_conn_pipeline_works_offline_and_online(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', 'c_new', '新加德国卖家', 0, 'active', 'merchant')"
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_new', 'private', '新加德国卖家')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_new', 'c_new')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_new_1', 'c_new', 'c_new', '2026-12-14T11:00:00Z', 'text', '你好，请问走英国海运怎么发？单号 EU-FH2612140077', 'r1', '{}')"
        )
        conn.commit()

    # Run without LLM credentials configured -> deterministic offline pass still seeds company, extracts EU-FH order & reply todo!
    res = asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None))
    assert res["companies_seeded"] >= 1
    with closing(open_db(db_path)) as conn:
        items = list_companies(conn, "acc1")["items"]
        assert len(items) == 1
        assert items[0]["ordered_shipment_count"] == 1
        assert items[0]["open_todo_count"] >= 1
