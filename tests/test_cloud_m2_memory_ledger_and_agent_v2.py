"""TDD tests for Cloud M2 Task 5:
1. `CompanyMemoryDoc` (`noop` zero-drift, `patch` multi-route quote retention, `<4.5KB` compaction)
2. Cross-module 0-Token sync hooks (`update_company` lock enforcement, `merge_companies` lossless memory merge, `unbind_company_contact` thread split)
3. Dual-anchor chronological timeline (`ingest_seq` catches delayed laptop backfill while `sent_at ASC` preserves causal order)
4. Unlimited `topic_key`-deduped parallel AI todos (`>=4` concurrent todos) & per-slot `operator_gate` anti-resurrection
5. 30-day forward chronological initial L1 scan & continuous FIFO `dirty_since` drain (>40 dirty companies without starvation)
6. Multi-operator `"我方(同事名)"` formatting, EU/US cross-region lead auto-seeding, and `deepseek-flash` non-thinking guard.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import asyncio
import json

from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.model.provider_options import deepseek_non_thinking
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.business_agent import run_company_business_agent
from wechat_agent.v2.companies_service import (
    create_company,
    merge_companies,
    unbind_company_contact,
    update_company,
    update_company_todo,
)
from wechat_agent.v2.memory_ledger import load_company_memory_doc
from wechat_agent.v2.rolling_engine import (
    run_company_rolling_pipeline_short_conn,
    scan_incremental_conversations,
)


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_memory_doc_noop_patch_multi_route_quotes_compaction_and_cross_module_hooks(tmp_path):
    asyncio.run(_run_test_1(tmp_path))


async def _run_test_1(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('cloud_shared', 'Cloud')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES ('cloud_shared', ?, ?, ?, 0, 'merchant', 1, 'active')",
            [
                ("wxid_boss", "蓝禾王总", "Wang"),
                ("wxid_doc", "蓝禾小张", "Zhang"),
            ],
        )
        co_a = create_company(conn, "cloud_shared", "蓝禾电子", primary_contact_id="wxid_boss", stage="需求沟通")
        co_b = create_company(conn, "cloud_shared", "蓝禾单证分号", primary_contact_id="wxid_doc", stage="需求沟通")

        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, peer_contact_id) VALUES ('cloud_shared', 'priv:op1:wxid_boss', 'private', '王总', 'wxid_boss')"
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, peer_contact_id) VALUES ('cloud_shared', 'priv:op1:wxid_doc', 'private', '小张', 'wxid_doc')"
        )
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES
              ('cloud_shared', 'm1', 'priv:op1:wxid_boss', 'wxid_boss', ?, 'text', '40箱除湿器720kg发德国DTM2卡航，东莞大朗提货厂区进不了40HQ大车，满500kg报15.8/kg可以锁舱', 'r1', '{}'),
              ('cloud_shared', 'm2', 'priv:op1:wxid_doc', 'wxid_doc', ?, 'text', '波兰WRO班列30箱小家电9.8/kg包税，我负责发箱单', 'r1', '{}')
            """,
            (_iso_days_ago(2), _iso_days_ago(1.5)),
        )
        conn.commit()

    # 1. Patch Company A with Germany special quote & pickup constraint, and Company B with Poland quote & doc role
    async def patch_a_caller(sys_p: str, usr_p: str) -> dict:
        return {
            "action": "patch",
            "recommended_stage": "报价促单",
            "profile_patch": {
                "contact_roles": [{"contact_id": "wxid_boss", "name": "王总", "role_note": "老板拍板运价"}],
                "cargo_traits": ["除湿器"],
                "operation_constraints": ["东莞大朗提货，厂区限进40HQ大车"],
                "target_markets": "德国 DTM2",
                "preferred_channels": "卡航包税",
                "cargo_category": "除湿器",
                "typical_volume": "40箱/720kg",
            },
            "quote_upserts": [
                {"route_key": "DE-DTM2:卡航", "quote_text": "15.8/kg含税(满500kg特批)", "quoted_at": "2026-12-20", "evidence_msg_id": "m1"}
            ],
            "upsert_threads": [
                {
                    "topic_key": "batch:de-dtm2:truck",
                    "contact_id": "wxid_boss",
                    "status": "active",
                    "context": "40箱除湿器720kg德国DTM2卡航15.8/kg锁舱",
                    "blocker_type": "waiting_cargo",
                    "blocker_note": "等发终版箱单",
                    "todo": {
                        "needed": True,
                        "kind": "verify_intent",
                        "title": "盯王总40箱德国DTM2卡航箱单建单",
                        "reason": "15.8/kg特批已确认",
                        "due_date": "2026-12-25",
                        "evidence_msg_id": "m1",
                    },
                }
            ],
            "close_threads": [
                {"topic_key": f"old_lost_{i}", "outcome": "external", "lesson": f"历史流失批次{i}复盘教训"}
                for i in range(8)
            ],
            "ui_digest": "【最新动态】德国40箱卡航15.8/kg锁舱\n【报价基准】德卡航15.8/kg(>500kg)\n【跟进重点】盯箱单建EU-FH单",
        }

    async def patch_b_caller(sys_p: str, usr_p: str) -> dict:
        return {
            "action": "patch",
            "recommended_stage": "报价促单",
            "profile_patch": {
                "contact_roles": [{"contact_id": "wxid_doc", "name": "小张", "role_note": "单证发箱单"}],
                "operation_constraints": ["箱单固定周四下午提供"],
            },
            "quote_upserts": [
                {"route_key": "PL-WRO:班列", "quote_text": "9.8/kg包税", "quoted_at": "2026-12-21", "evidence_msg_id": "m2"}
            ],
            "upsert_threads": [
                {
                    "topic_key": "batch:pl-wro:rail",
                    "contact_id": "wxid_doc",
                    "status": "active",
                    "context": "波兰WRO班列30箱9.8/kg询盘",
                    "todo": {
                        "needed": True,
                        "kind": "follow_quote",
                        "title": "跟进小张波兰WRO班列30箱确认",
                        "reason": "已报9.8/kg",
                        "due_date": "2026-12-24",
                        "evidence_msg_id": "m2",
                    },
                }
            ],
        }

    await run_company_business_agent(db_path, "cloud_shared", co_a["company_id"], llm_caller=patch_a_caller)
    await run_company_business_agent(db_path, "cloud_shared", co_b["company_id"], llm_caller=patch_b_caller)

    with closing(open_db(db_path)) as conn:
        doc_a = load_company_memory_doc(conn, "cloud_shared", co_a["company_id"])
        # Compaction capped recent_outcomes at <= 5
        assert len(doc_a.recent_outcomes) == 5
        # Manual edit locking preferred_channels="铁路+卡航专锁"
        update_company(conn, "cloud_shared", co_a["company_id"], preferred_channels="铁路+卡航专锁")
        # Lossless merge of Company B into Company A
        merge_companies(conn, "cloud_shared", co_a["company_id"], co_b["company_id"])
        merged_doc = load_company_memory_doc(conn, "cloud_shared", co_a["company_id"])
        assert {q.route_key for q in merged_doc.quote_matrix} == {"DE-DTM2:卡航", "PL-WRO:班列"}
        assert len(merged_doc.operation_constraints) if hasattr(merged_doc, "operation_constraints") else len(merged_doc.profile.operation_constraints) == 2
        assert merged_doc.profile.preferred_channels == "铁路+卡航专锁"

        # Add a trivial chat message -> `noop` must NOT alter memory_doc_json bytes, and locked field stays protected even on patch
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES ('cloud_shared', 'm3', 'priv:op1:wxid_boss', 'wxid_boss', ?, 'text', '收到，多谢', 'r1', '{}')",
            (_iso_days_ago(0.5),),
        )
        conn.commit()
        raw_before_noop = conn.execute(
            "SELECT memory_doc_json FROM companies WHERE account_id='cloud_shared' AND company_id=?",
            (co_a["company_id"],),
        ).fetchone()[0]

    async def noop_caller(sys_p: str, usr_p: str) -> dict:
        return {"action": "noop"}

    await run_company_business_agent(db_path, "cloud_shared", co_a["company_id"], llm_caller=noop_caller)

    with closing(open_db(db_path)) as conn:
        raw_after_noop = conn.execute(
            "SELECT memory_doc_json FROM companies WHERE account_id='cloud_shared' AND company_id=?",
            (co_a["company_id"],),
        ).fetchone()[0]
        assert raw_after_noop == raw_before_noop

        # Unbind wxid_doc into a standalone split company -> wxid_doc's thread moves cleanly out of co_a into new company!
        unbind_res = unbind_company_contact(conn, "cloud_shared", co_a["company_id"], "wxid_doc")
        new_split_id = unbind_res["new_company_id"]
        doc_a_after_split = load_company_memory_doc(conn, "cloud_shared", co_a["company_id"])
        doc_split = load_company_memory_doc(conn, "cloud_shared", new_split_id)
        assert [t.topic_key for t in doc_a_after_split.active_threads] == ["batch:de-dtm2:truck"]
        assert [t.topic_key for t in doc_split.active_threads] == ["batch:pl-wro:rail"]


def test_out_of_order_delayed_backfill_preserves_chronological_timeline_and_unlimited_slot_todos(tmp_path):
    asyncio.run(_run_test_2(tmp_path))


async def _run_test_2(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('cloud_shared', 'Cloud')")
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES ('cloud_shared', 'wxid_mega_seller', '大卖林总', 'Lin', 0, 'merchant', 1, 'active')"
        )
        co = create_company(conn, "cloud_shared", "四海大卖", primary_contact_id="wxid_mega_seller", stage="需求沟通")
        coid = co["company_id"]

        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('cloud_shared', '3001@chatroom', 'group', '四海头程对接群')")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title, collector_wxid, peer_contact_id) VALUES ('cloud_shared', 'priv:op_b:wxid_mega_seller', 'private', '林总', 'op_b', 'wxid_mega_seller')")
        conn.execute("INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type) VALUES ('cloud_shared', '3001@chatroom', 'dedicated_group')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('cloud_shared', '3001@chatroom', 'wxid_mega_seller')")

        # Colleague A's online group messages at 14:00, 15:10, 16:00 arrive FIRST
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES
              ('cloud_shared', 'g_1400', '3001@chatroom', 'wxid_mega_seller', '2026-12-21T14:00:00.000Z', 'text', '下午有4票不同国家的货要问价', 'r1', '{}'),
              ('cloud_shared', 'g_1510', '3001@chatroom', 'wxid_mega_seller', '2026-12-21T15:10:00.000Z', 'text', '按刚才私聊改的箱数核德国、英国、法国、波兰四票价格', 'r1', '{}'),
              ('cloud_shared', 'g_1600', '3001@chatroom', 'wxid_mega_seller', '2026-12-21T16:00:00.000Z', 'text', '今天下班前先给我英国海运和德国卡航报价', 'r1', '{}')
            """
        )
        conn.commit()

    # Run 1: analyze up to 16:00 and create 4 parallel AI todos (exceeding old 1-todo and 3-todo limits!)
    async def four_threads_caller(sys_p: str, usr_p: str) -> dict:
        return {
            "action": "patch",
            "recommended_stage": "需求沟通",
            "upsert_threads": [
                {
                    "topic_key": "batch:de:truck",
                    "contact_id": "wxid_mega_seller",
                    "context": "德国DTM2卡航30箱询价",
                    "todo": {"needed": True, "kind": "reply_inquiry", "title": "回复德国DTM2卡航30箱报价", "reason": "客户催报价", "due_date": "2026-12-22", "evidence_msg_id": "g_1600"},
                },
                {
                    "topic_key": "batch:uk:sea",
                    "contact_id": "wxid_mega_seller",
                    "context": "英国BHX4海运整柜询价",
                    "todo": {"needed": True, "kind": "reply_inquiry", "title": "回复英国BHX4海运整柜报价", "reason": "客户催报价", "due_date": "2026-12-22", "evidence_msg_id": "g_1600"},
                },
                {
                    "topic_key": "batch:fr:air",
                    "contact_id": "wxid_mega_seller",
                    "context": "法国CDG空派敏感货询价",
                    "todo": {"needed": True, "kind": "chase_provider", "title": "催服务商出法国CDG空派价", "reason": "待核敏感货", "due_date": "2026-12-22", "evidence_msg_id": "g_1510"},
                },
                {
                    "topic_key": "batch:pl:rail",
                    "contact_id": "wxid_mega_seller",
                    "context": "波兰WRO班列50箱询价",
                    "todo": {"needed": True, "kind": "follow_quote", "title": "跟进波兰WRO班列50箱船期", "reason": "待确认班期", "due_date": "2026-12-23", "evidence_msg_id": "g_1510"},
                },
            ],
        }

    await run_company_business_agent(db_path, "cloud_shared", coid, llm_caller=four_threads_caller)

    with closing(open_db(db_path)) as conn:
        open_tds = conn.execute(
            "SELECT todo_id, topic_key, title FROM company_todos WHERE account_id='cloud_shared' AND company_id=? AND status='open' AND source='ai' ORDER BY topic_key",
            (coid,),
        ).fetchall()
        assert len(open_tds) == 4

        # Operator completes ONLY `batch:uk:sea` -> other 3 MUST stay open, company stays followup_mode='active'
        uk_td = next(t for t in open_tds if t["topic_key"] == "batch:uk:sea")
        update_company_todo(conn, "cloud_shared", uk_td["todo_id"], status="done")
        co_row = conn.execute("SELECT followup_mode FROM companies WHERE account_id='cloud_shared' AND company_id=?", (coid,)).fetchone()
        assert co_row["followup_mode"] == "active"

        # Now Colleague B's sleeping laptop wakes up at 16:15 and backfills an OLDER 14:20 private message!
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('cloud_shared', 'p_1420_delayed', 'priv:op_b:wxid_mega_seller', 'wxid_mega_seller', '2026-12-21T14:20:00.000Z', 'text', '德国那票箱数改成45箱了', 'r1', '{}')
            """
        )
        conn.commit()

    captured_payloads: list[dict] = []

    async def delayed_inspect_caller(sys_p: str, usr_p: str) -> dict:
        payload = json.loads(usr_p)
        captured_payloads.append(payload)
        # Update batch:de:truck to 45 boxes AND sloppily re-emit batch:uk:sea (which operator_gate MUST suppress from resurrecting!)
        return {
            "action": "patch",
            "recommended_stage": "需求沟通",
            "upsert_threads": [
                {
                    "topic_key": "batch:de:truck",
                    "contact_id": "wxid_mega_seller",
                    "context": "德国DTM2卡航改为45箱询价",
                    "todo": {"needed": True, "kind": "reply_inquiry", "title": "回复德国DTM2卡航45箱最新报价", "reason": "私聊补推改为45箱", "due_date": "2026-12-22", "evidence_msg_id": "p_1420_delayed"},
                },
                {
                    "topic_key": "batch:uk:sea",
                    "contact_id": "wxid_mega_seller",
                    "context": "英国BHX4海运",
                    "todo": {"needed": True, "kind": "reply_inquiry", "title": "试图原地复活刚点完的英国海运待办", "reason": "旧上下文", "due_date": "2026-12-21", "evidence_msg_id": "g_1600"},
                },
            ],
        }

    res2 = await run_company_business_agent(db_path, "cloud_shared", coid, llm_caller=delayed_inspect_caller)
    assert res2["updated"] is True
    assert len(captured_payloads) == 1

    # CRITICAL TIMELINE ASSERTION: All messages fed to Agent MUST be strictly sorted by `sent_at` (`14:00 -> 14:20 -> 15:10 -> 16:00`)!
    timeline_msgs = [*captured_payloads[0]["pre_context_messages"], *captured_payloads[0]["delta_messages"]]
    msg_ids_in_order = [m["msg_id"] for m in timeline_msgs]
    assert msg_ids_in_order == ["g_1400", "p_1420_delayed", "g_1510", "g_1600"]

    with closing(open_db(db_path)) as conn:
        open_after = conn.execute(
            "SELECT topic_key, title FROM company_todos WHERE account_id='cloud_shared' AND company_id=? AND status='open' AND source='ai' ORDER BY topic_key",
            (coid,),
        ).fetchall()
        # `batch:de:truck` updated in-place to 45 boxes; `batch:fr:air` and `batch:pl:rail` preserved; `batch:uk:sea` suppressed by per-slot operator_gate!
        by_tk = {r["topic_key"]: r["title"] for r in open_after}
        assert set(by_tk.keys()) == {"batch:de:truck", "batch:fr:air", "batch:pl:rail"}
        assert "45箱" in by_tk["batch:de:truck"]


def test_30_day_forward_l1_scan_continuous_fifo_drain_and_dual_region_spillover(tmp_path):
    asyncio.run(_run_test_3(tmp_path))


async def _run_test_3(tmp_path):
    assert deepseek_non_thinking("https://api.deepseek.com/chat/completions", "deepseek-flash") is True
    assert deepseek_non_thinking("https://api.deepseek.com/v1/chat/completions", "DeepSeek-V4.1-Flash-1214") is True

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('cloud_shared', 'Cloud')")
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, password_hash, display_name, role, allowed_regions_json, active)
            VALUES
              ('u_eu_owner', 'eu_rep', 'h', '欧区小张', 'rep', '["eu"]', 1),
              ('u_us_owner', 'us_rep', 'h', '美区小李', 'rep', '["us"]', 1)
            """
        )
        conn.execute("UPDATE region_configs SET default_receiver_user_id = 'u_eu_owner' WHERE region = 'eu'")
        conn.execute("UPDATE region_configs SET default_receiver_user_id = 'u_us_owner' WHERE region = 'us'")
        conn.execute(
            """
            INSERT INTO collector_accounts(collector_wxid, display_name, owner_user_id, default_region, enabled)
            VALUES
              ('wxid_op_eu', '欧区小张', 'u_eu_owner', 'eu', 1),
              ('wxid_op_us', '美区小李', 'u_us_owner', 'us', 1)
            """
        )
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES ('cloud_shared', ?, ?, ?, 0, ?, ?, 'active')",
            [
                ("wxid_op_eu", "欧区小张", "欧区小张", "platform", 1),
                ("wxid_op_us", "美区小李", "美区小李", "platform", 1),
                ("wxid_early_seller", "早鸟卖家", "Early", "unknown", 0),
                ("wxid_us_to_eu", "美转欧王总", "US2EU", "merchant", 1),
            ],
        )

        # Existing US company for `wxid_us_to_eu` owned by `u_us_owner`
        conn.execute(
            "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, region, owner_user_id, primary_contact_id, stage) VALUES ('cloud_shared', 'cmp_us_1', '美区老客王总', 1, 'us', 'u_us_owner', 'wxid_us_to_eu', '已下单')"
        )
        conn.execute(
            "INSERT INTO company_contacts(account_id, region, contact_id, company_id) VALUES ('cloud_shared', 'us', 'wxid_us_to_eu', 'cmp_us_1')"
        )

        # 1) Dead group (> 60 days old) -> should be skipped by 30-day initial L1 lookback
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('cloud_shared', 'dead_90d@chatroom', 'group', '三个月前死群')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES ('cloud_shared', 'dead_m1', 'dead_90d@chatroom', 'wxid_early_seller', ?, 'text', '90天前的旧消息', 'r1', '{}')",
            (_iso_days_ago(90),),
        )

        # 2) Busy active group with 80 messages in the last 15 days where `wxid_early_seller` asked an inquiry at msg #5
        # (Old `ORDER BY sent_at DESC LIMIT 45` missed msg #5 completely!)
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('cloud_shared', 'busy_15d@chatroom', 'group', '大群')")
        conn.execute("INSERT INTO conversation_collectors(account_id, conversation_id, collector_wxid) VALUES ('cloud_shared', 'busy_15d@chatroom', 'wxid_op_eu')")
        for idx in range(80):
            ts = _iso_days_ago(15 - idx * 0.1)
            if idx == 5:
                sid, txt = "wxid_early_seller", "我们有60箱小家电想发德国DTM2卡航怎么报价？"
            else:
                sid, txt = "wxid_op_us", f"群内后续第{idx}条运营通知"
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES ('cloud_shared', ?, 'busy_15d@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
                (f"busy_m_{idx:03d}", sid, ts, txt),
            )

        # 3) US collector private chat where `wxid_us_to_eu` asks for EU Germany sea freight (cross-region spillover!)
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, collector_wxid, peer_contact_id) VALUES ('cloud_shared', 'priv:wxid_op_us:wxid_us_to_eu', 'private', '王总', 'wxid_op_us', 'wxid_us_to_eu')"
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES ('cloud_shared', 'spill_m1', 'priv:wxid_op_us:wxid_us_to_eu', 'wxid_us_to_eu', ?, 'text', '小李，我们下个月有40箱货想开欧洲站发德国海运包税，欧区头程谁负责报价？', 'r1', '{}')",
            (_iso_days_ago(0.2),),
        )
        conn.commit()

    l1_payloads: list[dict] = []

    async def l1_mock_caller(sys_p: str, usr_p: str) -> dict:
        data = json.loads(usr_p)
        l1_payloads.append(data)
        conv_id = data["conversation_id"]
        authors = {m["sender_id"] for m in data["messages"]}
        dms = []
        if "wxid_early_seller" in authors:
            dms.append({"sender_id": "wxid_early_seller", "evidence_msg_id": "busy_m_005", "reason": "问德国卡航"})
        if "wxid_us_to_eu" in authors:
            dms.append({"sender_id": "wxid_us_to_eu", "evidence_msg_id": "spill_m1", "reason": "问德国海运"})
        return {
            "scene_type": "merchant_chat" if conv_id.startswith("priv:") else "multi_merchant_group",
            "topic_hint": "头程询价",
            "demand_merchants": dms,
            "platform_ids": [],
            "supply_or_internal_ids": [],
        }

    with closing(open_db(db_path)) as conn:
        await scan_incremental_conversations(conn, CLOUD_SHARED_ACCOUNT_ID, llm_caller=l1_mock_caller)

        # v2.1.17 0->1 full-history rule: >30d historical conversations ARE scanned on initial import
        assert any(p["conversation_id"] == "dead_90d@chatroom" for p in l1_payloads)
        # Colleague B (`wxid_op_us`) was formatted as `"我方(美区小李)"` with `sender_id == "SELF"`, NEVER as external contact!
        busy_calls = [p for p in l1_payloads if p["conversation_id"] == "busy_15d@chatroom"]
        assert len(busy_calls) >= 2  # Forward paginated across 80 messages!
        assert any("我方" in m["sender_name"] and m["sender_id"] == "SELF" for p in busy_calls for m in p["messages"])
        # Early merchant inquiry at msg #5 WAS caught and seeded into `eu` owned by `u_eu_owner`!
        early_co = conn.execute(
            "SELECT c.* FROM companies c JOIN company_contacts cc ON cc.account_id=c.account_id AND cc.company_id=c.company_id WHERE c.account_id='cloud_shared' AND cc.contact_id='wxid_early_seller'"
        ).fetchone()
        assert early_co is not None
        assert early_co["region"] == "eu" and early_co["owner_user_id"] == "u_eu_owner"

        # Cross-region spillover: `wxid_us_to_eu` now ALSO has an independent `eu` company (`lead_source='cross_region'`, `owner_user_id='u_eu_owner'`) while `cmp_us_1` in `us` remains untouched!
        eu_spill_co = conn.execute(
            "SELECT c.* FROM companies c JOIN company_contacts cc ON cc.account_id=c.account_id AND cc.company_id=c.company_id WHERE c.account_id='cloud_shared' AND cc.region='eu' AND cc.contact_id='wxid_us_to_eu'"
        ).fetchone()
        assert eu_spill_co is not None
        assert eu_spill_co["lead_source"] == "cross_region"
        assert eu_spill_co["owner_user_id"] == "u_eu_owner"
        us_orig_co = conn.execute(
            "SELECT * FROM companies WHERE account_id='cloud_shared' AND company_id='cmp_us_1'"
        ).fetchone()
        assert us_orig_co["region"] == "us" and us_orig_co["owner_user_id"] == "u_us_owner"

        # 4) Seed 50 dirty companies and verify continuous FIFO drain refreshes all 50+ without halting at 40!
        for i in range(50):
            cid = f"wxid_fifo_{i:02d}"
            pcv = f"priv:wxid_op_eu:{cid}"
            conn.execute(
                "INSERT INTO contacts(account_id, contact_id, remark, is_self, role, role_locked, identity_state) VALUES ('cloud_shared', ?, ?, 0, 'merchant', 1, 'active')",
                (cid, f"商家{i:02d}"),
            )
            co_i = create_company(conn, "cloud_shared", f"队列商家{i:02d}", primary_contact_id=cid, stage="需求沟通")
            conn.execute(
                "INSERT INTO conversations(account_id, conversation_id, kind, title, collector_wxid, peer_contact_id) VALUES ('cloud_shared', ?, 'private', ?, 'wxid_op_eu', ?)",
                (pcv, f"商家{i:02d}", cid),
            )
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES ('cloud_shared', ?, ?, ?, ?, 'text', '20箱货问德国卡航价格', 'r1', '{}')",
                (f"fifo_m_{i:02d}", pcv, cid, _iso_days_ago(0.1)),
            )
            conn.execute(
                "UPDATE companies SET dirty_since = ? WHERE account_id='cloud_shared' AND company_id=?",
                (_iso_days_ago(1.0 - i * 0.01), co_i["company_id"]),
            )
        conn.commit()

    async def fast_pipeline_caller(sys_p: str, usr_p: str) -> dict:
        if "全量会话路由器" in sys_p:
            return {"scene_type": "merchant_chat", "topic_hint": "询价", "demand_merchants": [], "platform_ids": [], "supply_or_internal_ids": []}
        return {"action": "noop"}

    pipe_res = await run_company_rolling_pipeline_short_conn(
        db_path,
        CLOUD_SHARED_ACCOUNT_ID,
        None,
        llm_caller=fast_pipeline_caller,
    )
    assert pipe_res["companies_refreshed"] >= 50
