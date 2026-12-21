"""Schema 42 TDD suite for the 4-step bounded Business Follow-up Agent, dual-window context,
multi-merchant group isolation, operator_done anti-resurrection, 0-token price-card auto-close,
repeat-customer ('已下单') active follow-up, and empty_delta watermark advancement.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import timedelta
import json

from wechat_agent.storage.db import migrate, open_db
from wechat_agent.time_utils import beijing_today
from wechat_agent.v2.business_agent import run_company_business_agent
from wechat_agent.v2.companies_service import (
    add_company_log,
    create_company,
    create_company_todo,
    create_or_update_shipment,
    get_company_detail,
    list_todos_feed,
    push_price_card_to_unconverted,
    update_company,
    update_company_todo,
    upsert_single_ai_todo,
)
from wechat_agent.v2.rolling_engine import (
    refresh_company_rolling_state,
    run_company_rolling_pipeline_short_conn,
    scan_incremental_conversations,
)


def test_4_step_react_agent_uses_tools_reads_logs_and_pre_watermark_context_for_short_reply(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_de", "德航王总", 0, "merchant", 1),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_de', 'private', '德航王总')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_de', 'c_de')")
        co = create_company(conn, "acc1", "深圳德航厨具", primary_contact_id="c_de", stage="报价促单")
        co_id = co["company_id"]

        # Historical + pre-watermark messages + post-watermark 2-char reply ("好的")
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'c_de', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_old_1", "c_de", "2026-12-10T08:00:00Z", "我们之前德国卡航走过15.8特批价，每周稳定35箱不锈钢锅具"),
                ("m_old_2", "self1", "2026-12-10T08:05:00Z", "记下了王总，35箱不锈钢锅具走德国DTM2"),
                ("m_pre_1", "self1", "2026-12-19T10:00:00Z", "王总，刚向渠道申请到德国卡航15.8/kg含税特批，周五截单，这35箱锅具确认锁舱吗？"),
                ("m_new_ack", "c_de", "2026-12-20T02:00:00Z", "好的"),
            ],
        )
        conn.execute(
            "UPDATE companies SET last_analyzed_at = '2026-12-19T12:00:00Z', last_message_at = '2026-12-20T02:00:00Z' WHERE company_id = ?",
            (co_id,),
        )
        # Operator log written in workbench ("记结果")
        add_company_log(conn, "acc1", co_id, note="电话沟通：客户之前卡在16.5/kg价格偏高，降到15.8后答应周五前建平台单")
        conn.commit()

    step_payloads: list[dict] = []

    async def fake_agent_llm(_sys_prompt: str, user_payload_str: str) -> dict:
        payload = json.loads(user_payload_str)
        step_payloads.append(payload)
        step = payload["step"]
        if step == 1:
            # Verify Step 1 sees BOTH pre-watermark context (m_pre_1) AND post-watermark delta ("好的") AND operator logs!
            pre_ids = [m["msg_id"] for m in payload["pre_context_messages"]]
            delta_ids = [m["msg_id"] for m in payload["delta_messages"]]
            assert "m_pre_1" in pre_ids
            assert delta_ids == ["m_new_ack"]
            assert any("电话沟通：客户之前卡在16.5/kg价格偏高" in lg["note"] for lg in payload["recent_operator_logs"])
            return {
                "action": "search_company_messages",
                "args": {"keyword": "15.8", "limit": 10},
            }
        if step == 2:
            obs = payload["tool_observations"][-1]
            assert obs["tool"] == "search_company_messages"
            assert any(m["msg_id"] == "m_old_1" for m in obs["result"])
            return {
                "action": "get_message_context_window",
                "args": {"message_id": "m_old_1", "window": 3},
            }
        if step == 3:
            obs = payload["tool_observations"][-1]
            assert obs["tool"] == "get_message_context_window"
            assert any(m["msg_id"] == "m_old_2" for m in obs["result"])
            return {
                "action": "get_company_full_history",
                "args": {},
            }
        assert step == 4
        obs = payload["tool_observations"][-1]
        assert obs["tool"] == "get_company_full_history"
        return {
            "action": "commit",
            "updated_rolling_memory": "主营不锈钢锅具，常走德国DTM2卡航（约35箱/周），15.8/kg特批价已口头确认锁舱待建单。",
            "target_markets": "德国 DTM2",
            "preferred_channels": "卡航包税",
            "cargo_category": "不锈钢锅具",
            "typical_volume": "每周35箱",
            "latest_quote_summary": "德国卡航 15.8/kg特批",
            "recommended_stage": "报价促单",
            "blocker_type": "waiting_cargo",
            "blocker_note": "15.8/kg价格卡点已解，等周五前系统建EU-FH平台单与箱单",
            "shipments": [
                {
                    "event_date": beijing_today().isoformat(),
                    "status": "intent",
                    "channel": "卡航",
                    "cargo_summary": "35箱不锈钢锅具",
                    "target_warehouse": "德国DTM2",
                    "quote_note": "15.8/kg含税特批",
                    "evidence_msg_ids": ["m_new_ack"],
                }
            ],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "verify_intent",
                "title": "盯进周五截单前35箱锅具建EU-FH平台单",
                "reason": "客户已回“好的”确认15.8/kg特批锁舱，需盯系统出单",
                "due_date": beijing_today().isoformat(),
                "evidence_msg_id": "m_new_ack",
            },
        }

    res = asyncio.run(run_company_business_agent(db_path, "acc1", co_id, llm_caller=fake_agent_llm))
    assert res["updated"] is True
    assert res["steps_used"] == 4
    assert len(step_payloads) == 4

    with closing(open_db(db_path)) as conn:
        detail = get_company_detail(conn, "acc1", co_id)
        c_out = detail["company"]
        assert c_out["blocker_type"] == "waiting_cargo"
        assert "15.8/kg价格卡点已解" in c_out["blocker_note"]
        assert c_out["followup_mode"] == "active"
        assert c_out["pending_agent_trigger"] == ""
        open_todos = [t for t in detail["todos"] if t["status"] == "open"]
        assert len(open_todos) == 1
        assert open_todos[0]["kind"] == "verify_intent"
        assert "35箱锅具" in open_todos[0]["title"]


def test_multi_merchant_group_strict_isolation_and_dedicated_group_member_coverage(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_a", "盈客王总", 0, "merchant", 1),
                ("c_b", "星辰李总", 0, "merchant", 1),
                ("c_prov", "九方客服", 0, "provider", 1),
            ],
        )
        co_a = create_company(conn, "acc1", "深圳盈客", primary_contact_id="c_a", stage="报价促单")
        co_b = create_company(conn, "acc1", "广州星辰", primary_contact_id="c_b", stage="需求沟通")

        # Public multi-merchant group containing BOTH c_a and c_b + a newly created dedicated group for c_b where c_b hasn't spoken yet!
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, ?, ?)",
            [
                ("c_a", "private", "盈客王总"),
                ("c_b", "private", "星辰李总"),
                ("grp_public", "group", "TEMU欧区半托300人公共大群"),
                ("grp_b_ded", "group", "TEMU-广州星辰专属对接群"),
            ],
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            [
                ("c_a", "c_a"),
                ("c_b", "c_b"),
                ("grp_public", "c_a"),
                ("grp_public", "c_b"),
                ("grp_b_ded", "c_b"),
                ("grp_b_ded", "c_prov"),
            ],
        )
        conn.executemany(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, scene_locked, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', ?, ?, 1, 'm_init', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')",
            [
                ("grp_public", "multi_merchant_group"),
                ("grp_b_ded", "dedicated_group"),
            ],
        )
        # Seed initial messages so c_a and c_b both spoke earlier in grp_public
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, ?, ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_init_a", "grp_public", "c_a", "2026-12-18T08:00:00Z", "大家好"),
                ("m_init_b", "grp_public", "c_b", "2026-12-18T08:01:00Z", "大家好"),
                # Now in grp_public, c_a asks a question and self1 replies @盈客王总 — c_b did NOT speak!
                ("m_pub_a1", "grp_public", "c_a", "2026-12-20T03:00:00Z", "本周德国海运整柜还有舱位吗？"),
                ("m_pub_self_to_a", "grp_public", "self1", "2026-12-20T03:02:00Z", "@盈客王总 本周汉堡整柜还有2个舱位，私发您价格了"),
            ],
        )
        conn.execute(
            "UPDATE conversation_watermarks SET last_scanned_msg_id = 'm_init_b', last_scanned_at = '2026-12-18T08:01:00Z' WHERE conversation_id = 'grp_public'"
        )
        # Give co_b an existing open reply_inquiry todo and watermark after m_init_b
        td_b = upsert_single_ai_todo(
            conn, "acc1", co_b["company_id"], title="回复星辰李总法国空派询价", kind="reply_inquiry", due_date=beijing_today().isoformat()
        )
        conn.execute(
            "UPDATE companies SET last_analyzed_at = '2026-12-19T00:00:00Z', last_message_at = '2026-12-19T00:00:00Z' WHERE company_id = ?",
            (co_b["company_id"],),
        )
        conn.commit()

        async def fake_l1(_sys: str, _payload: str) -> dict:
            return {
                "scene_type": "multi_merchant_group",
                "topic_hint": "公共大群",
                "demand_merchants": [{"sender_id": "c_a", "evidence_msg_id": "m_pub_a1", "reason": "问德国整柜"}],
                "supply_or_internal_ids": [],
            }

        l1_res = asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=fake_l1))
        # CRITICAL: ONLY co_a may be marked dirty; co_b MUST NOT be marked dirty by c_a / self1 talking in grp_public!
        assert co_a["company_id"] in l1_res["dirty_company_ids"]
        assert co_b["company_id"] not in l1_res["dirty_company_ids"]

        # Now add a provider quote in grp_b_ded (where c_b is in members but has NEVER spoken yet!)
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_ded_prov1', 'grp_b_ded', 'c_prov', '2026-12-20T04:00:00Z', 'text', '星辰李总这票法国空派500kg我们可以做29.5/kg包税', 'r1', '{}')"
        )
        conn.commit()

    b_seen_payloads: list[dict] = []

    async def fake_b_agent(_sys: str, user_str: str) -> dict:
        p = json.loads(user_str)
        b_seen_payloads.append(p)
        if p["step"] == 1:
            delta_ids = [m["msg_id"] for m in p["delta_messages"]]
            # Must include dedicated group quote m_ded_prov1 even before c_b spoke, and MUST NOT leak m_pub_a1 or m_pub_self_to_a!
            assert "m_ded_prov1" in delta_ids
            assert "m_pub_a1" not in delta_ids
            assert "m_pub_self_to_a" not in delta_ids
            return {"action": "search_company_messages", "args": {"keyword": "舱位", "limit": 20}}
        # Step 2: verify search_company_messages on co_b ALSO isolates multi_merchant_group!
        obs = p["tool_observations"][-1]
        assert all(m["msg_id"] not in ("m_pub_a1", "m_pub_self_to_a") for m in obs["result"])
        return {
            "action": "commit",
            "updated_rolling_memory": "专属群服务商已报法国空派29.5/kg包税。",
            "latest_quote_summary": "法国空派 29.5/kg包税",
            "recommended_stage": "报价促单",
            "blocker_type": "",
            "blocker_note": "",
            "shipments": [],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "follow_quote",
                "title": "向星辰李总同步法国空派29.5/kg报价",
                "reason": "专群服务商已出价",
                "due_date": beijing_today().isoformat(),
                "evidence_msg_id": "m_ded_prov1",
            },
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_b["company_id"], llm_caller=fake_b_agent))
    assert len(b_seen_payloads) == 2
    with closing(open_db(db_path)) as conn:
        b_open = conn.execute(
            "SELECT todo_id, kind, title FROM company_todos WHERE company_id = ? AND status = 'open'",
            (co_b["company_id"],),
        ).fetchall()
        # Single AI todo replaced in place (td_b updated from reply_inquiry -> follow_quote, no stacking!)
        assert len(b_open) == 1
        assert b_open[0]["todo_id"] == td_b["todo_id"]
        assert b_open[0]["kind"] == "follow_quote"


def test_operator_done_anti_resurrection_and_silence_review_cap(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    today = beijing_today()
    today_iso = today.isoformat()
    tomorrow_iso = (today + timedelta(days=1)).isoformat()

    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'c1', '宁波张总', 0, 'active', 'merchant', 1)")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c1', 'private', '宁波张总')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c1', 'c1')")
        co = create_company(conn, "acc1", "宁波远航", primary_contact_id="c1", stage="报价促单")
        co_id = co["company_id"]
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm1', 'c1', 'c1', '2026-12-19T08:00:00Z', 'text', '50箱灯具发英国海运多少钱？', 'r1', '{}')"
        )
        conn.execute(
            "UPDATE companies SET last_message_at = '2026-12-19T08:00:00Z', last_analyzed_at = '2026-12-19T09:00:00Z' WHERE company_id = ?",
            (co_id,),
        )
        td = upsert_single_ai_todo(conn, "acc1", co_id, title="跟进50箱灯具英国海运报价", kind="follow_quote", due_date=today_iso)

        # Operator clicks ✓ 完成 without any new WeChat message
        update_company_todo(conn, "acc1", td["todo_id"], status="done")
        trig = conn.execute("SELECT pending_agent_trigger FROM companies WHERE company_id = ?", (co_id,)).fetchone()[0]
        assert trig == "operator_done"
        conn.commit()

    # Even if LLM stubbornly tries to recreate a today todo on operator_done, hard invariant MUST convert to wait_and_review (>= tomorrow)!
    async def stubborn_llm(_sys: str, user_str: str) -> dict:
        p = json.loads(user_str)
        if p.get("conversation_id"):
            return {"scene_type": "merchant_chat", "demand_merchants": [], "supply_or_internal_ids": []}
        return {
            "action": "commit",
            "updated_rolling_memory": "已发英国海运报价，待客户反馈。",
            "recommended_stage": "报价促单",
            "blocker_type": "price",
            "blocker_note": "客户对比英国海运单价中",
            "shipments": [],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "follow_quote",
                "title": "立刻再催一次张总",
                "reason": "模型试图原地复活今日待办",
                "due_date": today_iso,
            },
        }

    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=stubborn_llm))

    with closing(open_db(db_path)) as conn:
        row = conn.execute(
            "SELECT followup_mode, next_review_at, pending_agent_trigger FROM companies WHERE company_id = ?",
            (co_id,),
        ).fetchone()
        assert row["pending_agent_trigger"] == ""
        assert row["followup_mode"] == "active"
        assert row["next_review_at"] >= tomorrow_iso
        # ZERO open todos today!
        feed = list_todos_feed(conn, "acc1", include_scheduled=True)
        assert [it for it in feed["items"] if it["company_id"] == co_id] == []

        # Simulate due silence_review when silence_chase_count is already 3 -> circuit breaker parks into price_card_pool!
        conn.execute(
            "UPDATE companies SET next_review_at = ?, silence_chase_count = 3 WHERE company_id = ?",
            (today_iso, co_id),
        )
        conn.commit()

    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=stubborn_llm))
    with closing(open_db(db_path)) as conn:
        row2 = conn.execute(
            "SELECT followup_mode, next_review_at FROM companies WHERE company_id = ?",
            (co_id,),
        ).fetchone()
        assert row2["followup_mode"] == "price_card_pool"
        assert row2["next_review_at"] is None
        assert conn.execute("SELECT COUNT(*) FROM company_todos WHERE company_id = ? AND status = 'open'", (co_id,)).fetchone()[0] == 0


def test_price_card_pool_zero_token_outbound_autoclose_vs_inbound_merchant_wakeup(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_cold", "客套陈总", 0, "merchant", 1),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_cold', 'private', '客套陈总')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_cold', 'c_cold')")
        co = create_company(conn, "acc1", "义乌客套百货", primary_contact_id="c_cold", stage="新建联")
        co_id = co["company_id"]
        update_company(conn, "acc1", co_id, followup_mode="price_card_pool", blocker_type="polite_hold", blocker_note="暂无出货计划，有新价卡再看")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_old', 'c_cold', 'c_cold', '2026-12-01T08:00:00Z', 'text', '有需要联系你', 'r1', '{}')"
        )
        conn.execute(
            "UPDATE conversation_watermarks SET last_scanned_msg_id='m_old', last_scanned_at='2026-12-01T08:00:00Z' WHERE conversation_id='c_cold'"
        )
        conn.execute(
            "UPDATE companies SET last_message_at = '2026-12-01T08:00:00Z', last_analyzed_at = '2026-12-01T08:00:00Z' WHERE company_id = ?",
            (co_id,),
        )
        push_res = push_price_card_to_unconverted(conn, "acc1", note="本周德国卡航14.2特惠")
        assert push_res["pushed_count"] == 1

        # Case A: Operator sends new price card on WeChat (outbound only, merchant hasn't replied)
        # Backdate campaign todo timestamps slightly so outbound message sent_at is strictly after todo creation
        conn.execute(
            "UPDATE company_todos SET created_at = '2026-12-20T01:00:00Z', updated_at = '2026-12-20T01:00:00Z' WHERE company_id = ?",
            (co_id,),
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_send_card', 'c_cold', 'self1', '2026-12-20T05:00:00Z', 'text', '陈总，本周德国卡航特价14.2/kg新价卡发您参考', 'r1', '{}')"
        )
        conn.commit()

    agent_calls = 0

    async def counting_llm(_sys: str, user_str: str) -> dict:
        nonlocal agent_calls
        p = json.loads(user_str)
        if p.get("conversation_id"):
            return {"scene_type": "merchant_chat", "demand_merchants": [], "supply_or_internal_ids": []}
        agent_calls += 1
        return {
            "action": "commit",
            "updated_rolling_memory": "陈总对14.2特价感兴趣，询问下周25箱小商品走德国。",
            "recommended_stage": "需求沟通",
            "blocker_type": "awaiting_quote",
            "blocker_note": "需确认25箱义乌交仓含税细则",
            "shipments": [],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "reply_inquiry",
                "title": "回复陈总14.2/kg含税细则与义乌交仓地址",
                "reason": "价卡触达后客户主动询盘",
                "due_date": beijing_today().isoformat(),
                "evidence_msg_id": "m_merchant_reply",
            },
        }

    # Run pipeline after outbound price card -> 0 Agent LLM calls, campaign todo auto-completed, stays in price_card_pool!
    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=counting_llm))
    assert agent_calls == 0

    with closing(open_db(db_path)) as conn:
        td_row = conn.execute("SELECT status FROM company_todos WHERE company_id = ?", (co_id,)).fetchone()
        co_row = conn.execute("SELECT followup_mode, last_analyzed_at FROM companies WHERE company_id = ?", (co_id,)).fetchone()
        assert td_row["status"] == "done"
        assert co_row["followup_mode"] == "price_card_pool"
        assert co_row["last_analyzed_at"] >= "2026-12-20T05:00:00Z"

        # Case B: Merchant actually replies! Must wake Business Agent, switch to 'active', and create reply_inquiry todo!
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_merchant_reply', 'c_cold', 'c_cold', '2026-12-20T06:00:00Z', 'text', '14.2包税吗？下周刚好有25箱小百货发德国', 'r1', '{}')"
        )
        conn.commit()

    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=counting_llm))
    assert agent_calls == 1
    with closing(open_db(db_path)) as conn:
        co_row2 = conn.execute("SELECT followup_mode, stage FROM companies WHERE company_id = ?", (co_id,)).fetchone()
        assert co_row2["followup_mode"] == "active"
        assert co_row2["stage"] == "需求沟通"
        open_tds = conn.execute("SELECT kind, title FROM company_todos WHERE company_id = ? AND status = 'open'", (co_id,)).fetchall()
        assert len(open_tds) == 1
        assert open_tds[0]["kind"] == "reply_inquiry"


def test_ordered_repeat_customer_new_batch_active_followup_and_empty_delta_advances_watermark(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_vip", "复购刘总", 0, "merchant", 1),
                ("c_emoji", "表情包卖家", 0, "merchant", 1),
            ],
        )
        for cid in ("c_vip", "c_emoji"):
            conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, cid))
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid, cid))

        # 1) Repeat ordered customer starting a 2nd batch inquiry with a price objection
        co_vip = create_company(conn, "acc1", "佛山咖啡机旗舰", primary_contact_id="c_vip", stage="已下单")
        create_or_update_shipment(
            conn, "acc1", co_vip["company_id"], event_date="2026-11-20", status="ordered", order_no="EU-FH2611200001", channel="海运", cargo_summary="首单100箱咖啡机"
        )
        conn.execute(
            "UPDATE companies SET followup_mode = 'dormant', last_analyzed_at = '2026-12-10T00:00:00Z', last_message_at = '2026-12-20T07:00:00Z' WHERE company_id = ?",
            (co_vip["company_id"],),
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_vip_re', 'c_vip', 'c_vip', '2026-12-20T07:00:00Z', 'text', '第二批40箱咖啡机发法国仓，卡航17.5太贵了能申请特价吗？', 'r1', '{}')"
        )

        # 2) Noise-only delta company (empty_delta must advance last_analyzed_at!)
        co_noise = create_company(conn, "acc1", "静默表情号", primary_contact_id="c_emoji", stage="需求沟通")
        conn.execute(
            "UPDATE companies SET last_analyzed_at = '2026-12-19T00:00:00Z', last_message_at = '2026-12-20T08:00:00Z' WHERE company_id = ?",
            (co_noise["company_id"],),
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_emoji_only', 'c_emoji', 'c_emoji', '2026-12-20T08:00:00Z', 'emoticon', '[动画表情]', 'r1', '{}')"
        )
        conn.commit()

    async def vip_llm(_sys: str, _user: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "历史已出EU-FH海运单；现询第二批40箱咖啡机发法国卡航，嫌17.5/kg偏贵待申请特价。",
            "recommended_stage": "已下单",
            "blocker_type": "price",
            "blocker_note": "第二批40箱法国卡航嫌17.5/kg偏贵，待核特批价",
            "shipments": [
                {
                    "event_date": beijing_today().isoformat(),
                    "status": "intent",
                    "channel": "卡航",
                    "cargo_summary": "第二批40箱咖啡机",
                    "target_warehouse": "法国仓",
                    "quote_note": "客户嫌17.5偏高",
                    "evidence_msg_ids": ["m_vip_re"],
                }
            ],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "follow_quote",
                "title": "申请法国卡航40箱咖啡机特批价并回复刘总",
                "reason": "老客第二批复购询价卡在17.5单价",
                "due_date": beijing_today().isoformat(),
                "evidence_msg_id": "m_vip_re",
            },
        }

    with closing(open_db(db_path)) as conn:
        r_vip = asyncio.run(refresh_company_rolling_state(conn, "acc1", co_vip["company_id"], llm_caller=vip_llm))
        assert r_vip["updated"] is True
        vip_detail = get_company_detail(conn, "acc1", co_vip["company_id"])["company"]
        assert vip_detail["stage"] == "已下单"
        assert vip_detail["followup_mode"] == "active"
        assert vip_detail["blocker_type"] == "price"
        assert "第二批40箱法国卡航" in vip_detail["blocker_note"]

        # Verify empty_delta advances last_analyzed_at with 0 LLM calls!
        async def fail_if_called(_s: str, _u: str) -> dict:
            raise AssertionError("empty_delta must not invoke LLM")

        r_noise = asyncio.run(refresh_company_rolling_state(conn, "acc1", co_noise["company_id"], llm_caller=fail_if_called))
        assert r_noise["updated"] is False
        assert r_noise["reason"] == "empty_delta"
        noise_wm = conn.execute("SELECT last_analyzed_at FROM companies WHERE company_id = ?", (co_noise["company_id"],)).fetchone()[0]
        assert noise_wm >= "2026-12-20T08:00:00Z"


def test_review_fixes_cross_company_eufh_isolation_agent_no_commit_backoff_and_same_timestamp_paging(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, 0, 'active', 'merchant', 1)",
            [
                ("c_owner", "真出单卖家"),
                ("c_victim", "未出单卖家"),
                ("c_stuck", "故障重试卖家"),
                ("c_burst", "同秒连发卖家"),
            ],
        )
        for cid in ("c_owner", "c_victim", "c_stuck", "c_burst"):
            conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, cid))
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid, cid))

        co_owner = create_company(conn, "acc1", "真出单公司", primary_contact_id="c_owner", stage="已下单")
        co_victim = create_company(conn, "acc1", "未出单公司", primary_contact_id="c_victim", stage="报价促单")
        co_stuck = create_company(conn, "acc1", "故障公司", primary_contact_id="c_stuck", stage="报价促单")
        co_burst = create_company(conn, "acc1", "同秒爆发公司", primary_contact_id="c_burst", stage="需求沟通")

        # EU-FH2612207777 exists ONLY in c_owner's private chat, NEVER in c_victim's rooms!
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, ?, ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_own_1", "c_owner", "c_owner", "2026-12-20T01:00:00Z", "我建好单号 EU-FH2612207777 了"),
                ("m_vic_1", "c_victim", "c_victim", "2026-12-20T02:00:00Z", "还在考虑18箱价格，还没建单"),
                ("m_stk_1", "c_stuck", "c_stuck", "2026-12-20T03:00:00Z", "问下德国海运报价"),
            ],
        )
        conn.execute(
            "UPDATE companies SET pending_agent_trigger = 'operator_done', last_message_at = '2026-12-20T03:00:00Z', last_analyzed_at = '2026-12-19T00:00:00Z' WHERE company_id = ?",
            (co_stuck["company_id"],),
        )

        # Important #5: 55 messages at T1 ('2026-12-20T04:00:00Z') + 10 messages sharing identical boundary T2 ('2026-12-20T04:01:00Z')
        conn.execute("UPDATE companies SET last_analyzed_at = '2026-12-20T00:00:00Z' WHERE company_id = ?", (co_burst["company_id"],))
        for i in range(55):
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, 'c_burst', 'c_burst', '2026-12-20T04:00:00Z', 'text', ?, 'r1', '{}')",
                (f"mb_t1_{i:02d}", f"第一批消息 {i}"),
            )
        for j in range(10):
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, 'c_burst', 'c_burst', '2026-12-20T04:01:00Z', 'text', ?, 'r1', '{}')",
                (f"mb_t2_{j:02d}", f"同秒边界消息 {j}"),
            )
        conn.commit()

    # 1) Critical #1: LLM hallucinating c_owner's EU-FH2612207777 onto co_victim MUST be stripped and MUST NOT promote co_victim to 已下单!
    async def cross_leak_llm(_sys: str, _user: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "仍在对比18箱价格",
            "recommended_stage": "报价促单",
            "shipments": [
                {
                    "event_date": "2026-12-20",
                    "status": "ordered",
                    "order_no": "EU-FH2612207777",
                    "channel": "卡航",
                    "cargo_summary": "18箱货物",
                }
            ],
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_victim["company_id"], llm_caller=cross_leak_llm))
    with closing(open_db(db_path)) as conn:
        vic_detail = get_company_detail(conn, "acc1", co_victim["company_id"])
        assert vic_detail["company"]["stage"] == "报价促单"
        assert all(sh["order_no"] == "" and sh["status"] == "intent" for sh in vic_detail["shipments"])

    # 2) Critical #2: LLM failing to commit after 4 steps MUST clear pending_agent_trigger and advance last_analyzed_at so queue does not starve!
    async def broken_loop_llm(_sys: str, _user: str) -> dict:
        return {"action": "search_company_messages", "args": {"keyword": "海运"}}

    r_stuck = asyncio.run(run_company_business_agent(db_path, "acc1", co_stuck["company_id"], llm_caller=broken_loop_llm))
    assert r_stuck["reason"] == "agent_no_commit"
    with closing(open_db(db_path)) as conn:
        from wechat_agent.v2.rolling_engine import select_prioritized_agent_queue

        q_after = select_prioritized_agent_queue(conn, "acc1")
        assert all(cid != co_stuck["company_id"] for cid, _ in q_after)

    # 3) Important #5: Two passes over 55x T1 + 10x T2 messages MUST deliver all 10 T2 messages without dropping mb_t2_05..mb_t2_09!
    seen_burst_ids: list[str] = []

    async def burst_llm(_sys: str, user_str: str) -> dict:
        p = json.loads(user_str)
        for m in p["delta_messages"]:
            seen_burst_ids.append(m["msg_id"])
        return {"action": "commit", "updated_rolling_memory": "分批读取完成", "recommended_stage": "需求沟通"}

    asyncio.run(run_company_business_agent(db_path, "acc1", co_burst["company_id"], llm_caller=burst_llm))
    asyncio.run(run_company_business_agent(db_path, "acc1", co_burst["company_id"], llm_caller=burst_llm))
    for j in range(10):
        assert f"mb_t2_{j:02d}" in seen_burst_ids


def test_agent_rejects_ungrounded_prompt_example_hallucinations_and_cleans_ungrounded_template_cargo(tmp_path):
    """Prevents small models (e.g. glm-4.7-flash) from copying schema example strings like '18箱餐厨刀具 340KG' / '不锈钢餐厨刀具' into unrelated companies ('秒选电子')."""
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', 'c_mx', '黄飞', 0, 'active', 'merchant', 1)"
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_mx', 'private', '黄飞')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_mx', 'c_mx')")
        co = create_company(conn, "acc1", "秒选电子", primary_contact_id="c_mx", stage="报价促单")
        co_id = co["company_id"]
        # Seed previously polluted unlocked cargo & shipment from v41 prompt example ('不锈钢餐厨刀具' / '18箱餐厨刀具 340KG')
        conn.execute(
            "UPDATE companies SET target_markets='德国 DTM2 / 英国', cargo_category='不锈钢餐厨刀具', typical_volume='18箱 · 340KG', latest_quote_summary='德国卡航 16.5/kg含税', pending_agent_trigger='company_merge' WHERE company_id=?",
            (co_id,),
        )
        create_or_update_shipment(
            conn, "acc1", co_id, event_date="2026-12-18", status="intent", channel="卡航",
            cargo_summary="18箱餐厨刀具 340KG", target_warehouse="德国仓", quote_note="16.5/KG含税",
            evidence_msg_ids=[], source="ai", dedupe_key="ai:2026-12-18:18箱餐厨刀具 340KG",
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_mx1', 'c_mx', 'c_mx', '2026-12-20T09:00:00Z', 'text', '带电成人用品走西班牙卡航19.5+2/kg提货费0.2太贵了，我们再对比下', 'r1', '{}')"
        )
        conn.commit()

    async def sloppy_flash_llm(sys_prompt: str, _user: str) -> dict:
        # System prompt must NOT contain '18箱餐厨刀具' or '35箱不锈钢锅具' concrete cargo examples that tempt small models to copy
        assert "餐厨刀具" not in sys_prompt
        assert "不锈钢锅具" not in sys_prompt
        return {
            "action": "commit",
            "updated_rolling_memory": "带电产品咨询西班牙卡航19.5+2/kg，对0.2/kg提货费有异议，商家反馈自行对比。",
            "target_markets": "西班牙",
            "preferred_channels": "卡航包税",
            "cargo_category": "带电成人用品",
            "typical_volume": "<真实货量或留空>",
            "latest_quote_summary": "西班牙卡航 19.5+2/kg",
            "recommended_stage": "报价促单",
            "blocker_type": "price",
            "blocker_note": "不认可东莞0.2/kg提货费加收，自行对比中",
            "shipments": [
                {
                    "event_date": "2026-12-20",
                    "status": "intent",
                    "channel": "卡航",
                    "cargo_summary": "18箱餐厨刀具 340KG",
                    "target_warehouse": "德国仓",
                    "quote_note": "16.5/KG含税",
                    "evidence_msg_ids": [],
                }
            ],
            "followup_plan": {
                "mode": "wait_and_review",
                "next_review_at": "2026-12-24",
            },
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_id, llm_caller=sloppy_flash_llm, trigger="company_merge"))
    with closing(open_db(db_path)) as conn:
        det = get_company_detail(conn, "acc1", co_id)
        cp = det["company"]["cargo_profile"]
        assert cp["target_markets"] == "西班牙"
        assert cp["cargo_category"] == "带电成人用品"
        # Placeholder '<真实货量或留空>' and stale ungrounded '18箱 · 340KG' / '18箱餐厨刀具 340KG' MUST be purged!
        assert cp["typical_volume"] == ""
        assert all("餐厨刀具" not in sh["cargo_summary"] for sh in det["shipments"])


def test_v42_3_pipeline_parallel_concurrency_live_progress_l1_noise_skip_and_failure_cooldown(tmp_path):
    import time
    from wechat_agent.model.contracts import ModelCallError
    from wechat_agent.v2.rolling_engine import (
        reset_agent_failure_cooldowns,
        run_company_rolling_pipeline_short_conn,
        scan_incremental_conversations,
        select_prioritized_agent_queue,
    )

    reset_agent_failure_cooldowns()
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")

        # Company 0: already analyzed at 10:00, new message at 10:05 is ONLY '[表情]' -> L1 fast-path MUST NOT mark dirty!
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', 'c_emoji', '表情商家', 0, 'active', 'merchant', 1)"
        )
        co_emoji = create_company(conn, "acc1", "表情商家", primary_contact_id="c_emoji", stage="新建联")
        conn.execute(
            "UPDATE companies SET last_message_at='2026-12-20T10:00:00Z', last_analyzed_at='2026-12-20T10:05:00Z' WHERE company_id=?",
            (co_emoji["company_id"],),
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_emoji', 'private', '表情商家')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_em1', 'c_emoji', 'c_emoji', '2026-12-20T10:05:00Z', 'text', '[表情]', 'r1', '{}')"
        )

        # 4 companies with real unanalyzed inquiries + 1 failing company with pending_agent_trigger
        co_ids = []
        for idx in range(5):
            cid = f"c_p{idx}"
            conn.execute(
                "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
                "VALUES ('acc1', ?, ?, 0, 'active', 'merchant', 1)",
                (cid, f"并发商家{idx}"),
            )
            co = create_company(conn, "acc1", f"并发商家{idx}", primary_contact_id=cid, stage="需求沟通")
            co_ids.append(co["company_id"])
            conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, f"并发商家{idx}"))
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, ?, ?, '2026-12-20T11:00:00Z', 'text', '请问德国海运20箱怎么收费？', 'r1', '{}')",
                (f"m_p{idx}", cid, cid),
            )
        # Mark company 0 with pending_agent_trigger to verify failure backoff clears trigger and cools down
        conn.execute(
            "UPDATE companies SET pending_agent_trigger='operator_note', last_operator_event_at='2026-12-20T11:01:00Z' WHERE company_id=?",
            (co_ids[0],),
        )
        conn.commit()

        # Verify L1 private noise fast-skip
        async def noop_llm(_s: str, _u: str) -> dict:
            return {"scene_type": "merchant_chat", "demand_merchants": [], "supply_or_internal_ids": []}

        l1_check = asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=noop_llm))
        assert co_emoji["company_id"] not in l1_check["dirty_company_ids"]

    progress_events: list[tuple[str, int]] = []
    active_in_flight = 0
    peak_in_flight = 0

    async def parallel_llm(_sys: str, user_str: str) -> dict:
        nonlocal active_in_flight, peak_in_flight
        active_in_flight += 1
        peak_in_flight = max(peak_in_flight, active_in_flight)
        try:
            await asyncio.sleep(0.06)
            if "并发商家0" in user_str:
                raise ModelCallError("provider_timeout", "Upstream LLM timed out")
            return {
                "action": "commit",
                "updated_rolling_memory": "询问德国海运20箱报价",
                "recommended_stage": "需求沟通",
                "blocker_type": "awaiting_quote",
                "blocker_note": "等待我方报德国海运价",
                "shipments": [],
                "followup_plan": {
                    "mode": "todo_now",
                    "kind": "reply_inquiry",
                    "title": "回复德国海运20箱报价",
                    "reason": "客户刚询价未回",
                    "due_date": "2026-12-20",
                },
            }
        finally:
            active_in_flight -= 1

    t0 = time.monotonic()
    res = asyncio.run(
        run_company_rolling_pipeline_short_conn(
            db_path,
            "acc1",
            None,
            llm_caller=parallel_llm,
            max_concurrency=4,
            on_progress=lambda phase, rem: progress_events.append((phase, rem)),
        )
    )
    elapsed = time.monotonic() - t0

    assert res["companies_refreshed"] == 4
    # 5 calls @ 0.06s serially would take >= 0.30s; 4-way concurrency finishes in ~0.12-0.20s and reaches peak_in_flight >= 3
    assert peak_in_flight >= 3
    assert elapsed < 0.26

    # Progress callback reported live countdown down to 0
    refresh_rems = [rem for ph, rem in progress_events if ph == "refresh_cards"]
    assert len(refresh_rems) >= 5
    assert refresh_rems[0] == 5
    assert refresh_rems[-1] == 0

    # 1st transient failure MUST cool down co_ids[0] (skipped while cooled down) WITHOUT losing pending_agent_trigger in SQLite!
    with closing(open_db(db_path)) as conn:
        trig_after_1 = conn.execute("SELECT pending_agent_trigger FROM companies WHERE company_id=?", (co_ids[0],)).fetchone()[0]
        assert trig_after_1 == "operator_note"
        next_q = select_prioritized_agent_queue(conn, "acc1")
        assert co_ids[0] not in {cid for cid, _ in next_q}

    # Once cooldown expires (simulated via reset_cooldown_timers_only or 2 more consecutive failures -> 3rd failure clears poison trigger)
    from wechat_agent.v2.rolling_engine import expire_agent_failure_cooldowns_for_test

    expire_agent_failure_cooldowns_for_test()
    with closing(open_db(db_path)) as conn:
        q_retry = select_prioritized_agent_queue(conn, "acc1")
        assert (co_ids[0], "operator_note") in q_retry

    # After 2 more consecutive failures (total 3), poisoned pending_agent_trigger IS cleared to ''
    for _ in range(2):
        expire_agent_failure_cooldowns_for_test()
        asyncio.run(
            run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=parallel_llm, max_concurrency=4)
        )
    with closing(open_db(db_path)) as conn:
        trig_after_3 = conn.execute("SELECT pending_agent_trigger FROM companies WHERE company_id=?", (co_ids[0],)).fetchone()[0]
        assert trig_after_3 == ""

    # Verify cooperative should_continue stops launching remaining queued companies & notify_pending_agent tracks _active_cycle_task for pause cancellation
    reset_agent_failure_cooldowns()
    launched = 0

    async def slow_cancel_llm(_s: str, _u: str) -> dict:
        nonlocal launched
        launched += 1
        await asyncio.sleep(0.5)
        return {"action": "commit", "updated_rolling_memory": "ok"}

    with closing(open_db(db_path)) as conn:
        for cid_co in co_ids:
            conn.execute("UPDATE companies SET pending_agent_trigger='operator_note' WHERE company_id=?", (cid_co,))
        conn.commit()

    asyncio.run(
        run_company_rolling_pipeline_short_conn(
            db_path,
            "acc1",
            None,
            llm_caller=slow_cancel_llm,
            max_concurrency=2,
            should_continue=lambda: False,
        )
    )
    assert launched == 0

    # Verify notify_pending_agent tracks _active_cycle_task so set_config(enabled=False) cancels in-flight task
    from wechat_agent.api.app import Services
    from wechat_agent.config import Settings
    from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator

    coord = AutoPipelineCoordinator(
        database_path=db_path,
        settings=Settings(data_dir=tmp_path),
        services=Services(auto_run=False),
        worker_getter=lambda: None,
    )

    async def _test_pause_cancels_pending():
        coord._enabled_cache["acc1"] = True
        coord._interval_cache["acc1"] = 60
        coord.notify_pending_agent("acc1")
        assert coord._active_cycle_task is not None
        await coord.set_config("acc1", enabled=False)
        assert coord._running is False
        assert coord._active_cycle_task.done()

    asyncio.run(_test_pause_cancels_pending())
    reset_agent_failure_cooldowns()


def test_v42_4_unscanned_and_multicompany_group_isolation_evidenceless_shipment_gate_and_startup_repair(tmp_path):
    from wechat_agent.v2.companies_service import (
        create_or_update_shipment,
        extract_structured_cargo_from_text,
        get_company_detail,
        push_price_card_to_unconverted,
        repair_ungrounded_company_cargo_and_shipments,
        update_company,
    )
    from wechat_agent.v2.business_agent import resolve_company_rooms

    # 1) Freight quote regex MUST NOT pick 0.2/kg pickup surcharge over 19.5/17.5+2/kg linehaul quote
    mx_mem = "客户黄飞表示对提货费用有顾虑，已提供0.2/kg的提货费用优惠方案，但客户表示不接受。电动假阳具（带电产品）运输咨询，卡航报价19.5/17.5+2/kg，时效25天，西班牙海外仓无一件代发服务。"
    extracted_mx = extract_structured_cargo_from_text(mx_mem)
    assert extracted_mx["target_markets"] == "西班牙"
    assert "19.5" in extracted_mx["latest_quote_summary"]
    assert extracted_mx["latest_quote_summary"] != "0.2/kg"

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'me', '我', 1, 'active', 'unknown', 0)")
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'c_mx', '商家-一路向北', 0, 'active', 'merchant', 1)")
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'c_zh', '正好电气-杨齐锋', 0, 'active', 'merchant', 1)")
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'c_other', '绿植大卖张总', 0, 'active', 'merchant', 1)")

        # Company A: 秒选电子 contaminated with legacy v41 template echoes ('不锈钢餐厨刀具', '18箱 · 340KG', '德国 DTM2 / 英国', '德国卡航 16.5/kg含税')
        co_mx = create_company(conn, "acc1", "秒选电子", primary_contact_id="c_mx", stage="报价促单")
        conn.execute(
            """
            UPDATE companies SET
                rolling_memory = ?,
                target_markets = '德国 DTM2 / 英国',
                preferred_channels = '卡航包税',
                cargo_category = '不锈钢餐厨刀具',
                typical_volume = '18箱 · 340KG',
                latest_quote_summary = '德国卡航 16.5/kg含税',
                followup_mode = 'price_card_pool'
            WHERE company_id = ?
            """,
            (mx_mem, co_mx["company_id"]),
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_mx', 'private', '商家-一路向北')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_mx_real', 'c_mx', 'c_mx', '2026-12-18T08:00:00Z', 'text', '带电产品发西班牙卡航19.5/17.5+2/kg还要收0.2/kg提货费太贵了', 'r1', '{}')"
        )

        # Company B: 正好电气 in an unscanned public group ('grp_uk_pub', no watermark row yet!) where c_other talked about '仿真绿植 东莞企石 九方通逊1030元/cbm'
        co_zh = create_company(conn, "acc1", "正好电气", primary_contact_id="c_zh", stage="报价促单")
        co_other = create_company(conn, "acc1", "绿植大卖", primary_contact_id="c_other", stage="报价促单")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_uk_pub', 'group', '英区半托商家交流群')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_uk_pub', 'c_zh')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_uk_pub', 'c_other')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_pub_green', 'grp_uk_pub', 'c_other', '2026-12-10T03:00:00Z', 'text', '我们有英区半托仿真绿植等大件产品，东莞企石提货发英国拉格比，九方通逊1030元/cbm贵了', 'r1', '{}')"
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_pub_zh_hi', 'grp_uk_pub', 'c_zh', '2026-12-10T03:05:00Z', 'text', '收到', 'r1', '{}')"
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_zh', 'private', '正好电气-杨齐锋')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_zh_real', 'c_zh', 'c_zh', '2026-12-15T06:00:00Z', 'text', '我们做小家电插座发德国海运25箱，下周出货', 'r1', '{}')"
        )

        # Simulate prior cross-talk contamination on 正好电气 + 3 evidenceless AI intent shipments
        conn.execute(
            """
            UPDATE companies SET
                rolling_memory = '货盘: 仿真绿植等大件产品，英区半托备货，提货东莞企石 航线报价: 九方通逊1030元/cbm',
                target_markets = '英国',
                preferred_channels = '海运',
                cargo_category = '仿真绿植等大件产品，英区半托备货',
                latest_quote_summary = '自税递延，九方通逊1030元/cbm',
                followup_mode = 'price_card_pool'
            WHERE company_id = ?
            """,
            (co_zh["company_id"],),
        )
        for idx_s in range(3):
            create_or_update_shipment(
                conn,
                "acc1",
                co_zh["company_id"],
                event_date="2026-12-10",
                status="intent",
                channel="海运",
                cargo_summary=f"英区半托仿真绿植备货变体{idx_s}，提货东莞企石",
                evidence_msg_ids=[],
                source="ai",
                dedupe_key=f"old_dup_{idx_s}",
            )
        push_price_card_to_unconverted(conn, "acc1")
        conn.commit()

        # Verify resolve_company_rooms NEVER treats unscanned or multi-company group 'grp_uk_pub' as unfiltered dedicated_group!
        all_rooms_zh, multi_zh = resolve_company_rooms(conn, "acc1", ["c_zh"], company_id=co_zh["company_id"])
        assert "grp_uk_pub" not in (set(all_rooms_zh) - multi_zh)

        # Run startup repair -> MUST scrub BOTH 秒选电子's template knives AND 正好电气's cross-talk '仿真绿植' + evidenceless shipments!
        repair_stats = repair_ungrounded_company_cargo_and_shipments(conn)
        assert repair_stats["companies_repaired"] >= 2

        det_mx = get_company_detail(conn, "acc1", co_mx["company_id"])
        assert "餐厨刀具" not in det_mx["company"]["cargo_profile"]["cargo_category"]
        assert det_mx["company"]["cargo_profile"]["target_markets"] == "西班牙"
        assert "19.5" in det_mx["company"]["cargo_profile"]["latest_quote_summary"]
        assert all("餐厨刀具" not in td["reason"] for td in det_mx["todos"])

        det_zh = get_company_detail(conn, "acc1", co_zh["company_id"])
        assert "绿植" not in det_zh["company"]["cargo_profile"]["cargo_category"]
        assert "绿植" not in det_zh["company"]["rolling_memory"]
        assert det_zh["company"]["cargo_profile"]["target_markets"] == "德国"
        assert det_zh["company"]["cargo_profile"]["preferred_channels"] == "海运"
        assert det_zh["shipments"] == []
        assert all("绿植" not in td["reason"] and "德国" in td["reason"] for td in det_zh["todos"])

    # Verify Business Agent REJECTS AI intent shipments that cite 0 verified evidence_msg_ids!
    async def hallucinating_shipment_llm(_sys: str, _usr: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "客户做小家电插座发德国海运25箱，下周出货",
            "target_markets": "德国",
            "preferred_channels": "海运",
            "cargo_category": "小家电插座",
            "typical_volume": "25箱",
            "recommended_stage": "报价促单",
            "shipments": [
                {
                    "event_date": "2026-12-15",
                    "status": "intent",
                    "channel": "海运",
                    "cargo_summary": "无原文依据幻觉绿植批次",
                    "evidence_msg_ids": [],
                },
                {
                    "event_date": "2026-12-15",
                    "status": "intent",
                    "channel": "海运",
                    "cargo_summary": "25箱小家电插座",
                    "target_warehouse": "德国仓",
                    "evidence_msg_ids": ["m_zh_real"],
                },
            ],
            "followup_plan": {"mode": "wait_and_review", "next_review_at": "2026-12-23"},
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_zh["company_id"], llm_caller=hallucinating_shipment_llm, trigger="manual_refresh"))
    with closing(open_db(db_path)) as conn:
        det_zh_after = get_company_detail(conn, "acc1", co_zh["company_id"])
        assert len(det_zh_after["shipments"]) == 1
        assert det_zh_after["shipments"][0]["cargo_summary"] == "25箱小家电插座"
        assert det_zh_after["shipments"][0]["evidence_msg_ids"] == ["m_zh_real"]


def test_v42_5_clean_order_cargo_summary_block_zero_msg_companies_and_require_concrete_demand_for_stage(tmp_path):
    from wechat_agent.v2.business_agent import resolve_company_rooms, run_company_business_agent
    from wechat_agent.v2.companies_service import (
        clean_shipment_cargo_summary,
        create_or_update_shipment,
        get_company_detail,
        list_companies,
        repair_ungrounded_company_cargo_and_shipments,
    )
    from wechat_agent.v2.rolling_engine import (
        scan_incremental_conversations,
        seed_offline_company_signals,
    )

    # --- 1. Unit check on clean_shipment_cargo_summary against exact image_57fee1.jpg cases ---
    assert clean_shipment_cargo_summary("订单号 EU-FH2612180000023", from_raw_order_msg=True) == ""
    assert clean_shipment_cargo_summary("10号天津的 订单号 EU-FH2612180000020", from_raw_order_msg=True) == ""
    assert clean_shipment_cargo_summary("EU-FH2608050000022 EGLV141600894333 全段账单请查收", from_raw_order_msg=True) == ""
    assert clean_shipment_cargo_summary(
        "上海：订单号EU-FH2610120000012 天津：订单号EU-FH2610120002024 盐田：订单号EU-FH2610120002026",
        from_raw_order_msg=True,
    ) == ""
    assert clean_shipment_cargo_summary("EU-FH2608310002011 177KVBPFXVNN3556 请注意如下船东通知！", from_raw_order_msg=True) == ""
    assert clean_shipment_cargo_summary(
        "德国整柜，盐田起运，船名HMM GDANSK 0020W，绕行好望角",
        from_raw_order_msg=True,
    ) == "德国整柜"
    assert clean_shipment_cargo_summary("35箱不锈钢厨具 680kg 订单号 EU-FH2612190000088", from_raw_order_msg=True) == "35箱不锈钢厨具 680kg"

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked, role_source) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?, ?)",
            [
                ("me", "我方运营", 1, "unknown", 0, ""),
                ("c_ord", "老客王总", 0, "merchant", 1, "manual"),
                ("c_chestnut", "🌰", 0, "merchant", 0, "ai"),
                ("c_real_grp_seller", "英区真实卖家", 0, "merchant", 1, "manual"),
                ("c_lin", "商家-lin zelz", 0, "merchant", 0, "ai"),
            ],
        )

        # Setup Company 1 (老客王总) with raw order messages + legacy dirty shipment cargo_summary rows
        co_ord = create_company(conn, "acc1", "老客王总公司", name_confirmed=True, primary_contact_id="c_ord", stage="已下单")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_ord', 'private', '老客王总')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_ord', 'c_ord')")
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'c_ord', 'c_ord', ?, 'text', ?, 'r1', '{}')",
            [
                ("m_o1", "2026-12-18T02:00:00Z", "订单号 EU-FH2612180000023"),
                ("m_o2", "2026-12-18T03:00:00Z", "上海：订单号EU-FH2610120000012 天津：订单号EU-FH2610120002024"),
            ],
        )
        # Pre-existing dirty AI shipment row in DB
        create_or_update_shipment(
            conn,
            "acc1",
            co_ord["company_id"],
            event_date="2026-09-17",
            status="ordered",
            order_no="EU-FH2608310002011",
            cargo_summary="EU-FH2608310002011 177KVBPFXVNN3556 请注意如下船东通知！",
            evidence_msg_ids=["m_o1"],
            source="ai",
            dedupe_key="order:EU-FH2608310002011",
        )

        # Setup Issue 2: '🌰' has ZERO messages anywhere, only sits silently in grp_uk_ded where c_real_grp_seller spoke
        co_real_uk = create_company(conn, "acc1", "英区真实卖家", name_confirmed=True, primary_contact_id="c_real_grp_seller", stage="需求沟通")
        co_ghost_chestnut = create_company(conn, "acc1", "🌰", name_confirmed=False, primary_contact_id="c_chestnut", stage="需求沟通")
        conn.execute(
            "UPDATE companies SET rolling_memory = '商家在群内发起欧区头程需求单，平台同事催促服务商报价' WHERE company_id = ?",
            (co_ghost_chestnut["company_id"],),
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_uk_ded', 'group', '英区头程对接群')")
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'grp_uk_ded', 'dedicated_group', 'm_uk1', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')"
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_uk_ded', ?)",
            [("c_real_grp_seller",), ("c_chestnut",)],
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_uk1', 'grp_uk_ded', 'c_real_grp_seller', '2026-12-19T05:00:00Z', 'text', '我们有30箱小家电发英国仓，请报海运价', 'r1', '{}')"
        )

        # Setup Issue 3: '商家-lin zelz' prematurely in '报价促单' despite ONLY outbound pitch + vague reply (no concrete shipment demand!)
        co_lin = create_company(conn, "acc1", "商家-lin zelz", name_confirmed=False, primary_contact_id="c_lin", stage="报价促单")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_lin', 'private', '商家-lin zelz')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_lin', 'c_lin')")
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'c_lin', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_lin_1", "me", "2026-12-18T09:00:00Z", "老板您好，这边是TEMU欧区半托头程，本周德国卡航15.5/kg包税，英国海运6.5/kg"),
                ("m_lin_2", "c_lin", "2026-12-18T09:10:00Z", "你好，我们是做家居服装的，发份英国德国价卡先看看，目前还没有备货计划"),
            ],
        )
        upsert_single_ai_todo(
            conn, "acc1", co_lin["company_id"], title="跟进lin zelz欧区报价反馈", kind="follow_quote", due_date="2026-12-20"
        )
        conn.commit()

        # Verify resolve_company_rooms does NOT leak grp_uk_ded into silent bystander 🌰
        rooms_chestnut, _ = resolve_company_rooms(conn, "acc1", ["c_chestnut"], company_id=co_ghost_chestnut["company_id"])
        assert "grp_uk_ded" not in rooms_chestnut

        # Run startup repair -> cleans dirty order cargo_summary, purges 0-msg ghost company 🌰, and demotes 商家-lin zelz back to 新建联!
        repair_ungrounded_company_cargo_and_shipments(conn)
        seed_offline_company_signals(conn, "acc1")

        # Check Issue 1: all EU-FH shipments on co_ord have clean '' cargo_summary (zero order numbers in 货量与品名!)
        det_ord = get_company_detail(conn, "acc1", co_ord["company_id"])
        assert {s["order_no"] for s in det_ord["shipments"]} >= {
            "EU-FH2612180000023",
            "EU-FH2610120000012",
            "EU-FH2610120002024",
            "EU-FH2608310002011",
        }
        for s in det_ord["shipments"]:
            assert "EU-FH" not in s["cargo_summary"]
            assert "订单号" not in s["cargo_summary"]
            assert "船东通知" not in s["cargo_summary"]
            assert s["cargo_summary"] == ""

        # Check Issue 2: 0-msg ghost company '🌰' was deleted AND NOT re-seeded by seed_offline_company_signals or L1!
        co_names_after = {c["company_name"] for c in list_companies(conn, "acc1")["items"]}
        assert "🌰" not in co_names_after

        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_uk2', 'grp_uk_ded', 'c_real_grp_seller', '2026-12-20T01:00:00Z', 'text', '@🌰 这票30箱英国海运你跟一下', 'r1', '{}')"
        )
        conn.commit()

        async def hallucinating_l1(_sys: str, _usr: str) -> dict:
            return {
                "scene_type": "multi_merchant_group",
                "topic_hint": "英区头程",
                "demand_merchants": [
                    {"sender_id": "c_chestnut", "evidence_msg_id": "m_uk2", "reason": "被@但本人从未发言"},
                ],
                "supply_or_internal_ids": [],
            }

        asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=hallucinating_l1))
        assert "🌰" not in {c["company_name"] for c in list_companies(conn, "acc1")["items"]}

        # Check Issue 3A: 商家-lin zelz was demoted to '新建联' AND its premature follow_quote todo moved out of 报价攻坚!
        det_lin_repaired = get_company_detail(conn, "acc1", co_lin["company_id"])
        assert det_lin_repaired["company"]["stage"] == "新建联"
        assert all(td["kind"] != "follow_quote" for td in det_lin_repaired["todos"] if td["status"] == "open")

        conn.commit()

    # Automatic pipelines still keep group lurker '🌰' out when create_app runs startup repair
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        co_res = client.get("/api/v2/companies", params={"account_id": "acc1"}).json()
        assert "🌰" not in {c["company_name"] for c in co_res["items"]}

    # Check Issue 3B: Even if Business Agent LLM eagerly recommends '报价促单' or '需求沟通' without concrete demand, stage stays '新建联'!
    async def overeager_stage_llm(_sys: str, _usr: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "已向客户发送欧区价卡，客户表示目前暂无备货计划，先留联系方式。",
            "target_markets": "欧区",
            "recommended_stage": "报价促单",
            "blocker_type": "polite_hold",
            "blocker_note": "目前无备货计划",
            "followup_plan": {"mode": "price_card_pool"},
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_lin["company_id"], llm_caller=overeager_stage_llm, trigger="manual_refresh"))
    with closing(open_db(db_path)) as conn:
        assert get_company_detail(conn, "acc1", co_lin["company_id"])["company"]["stage"] == "新建联"

        # Now merchant sends a REAL concrete shipment demand -> stage CAN advance to '需求沟通' (and '报价促单' once quoted)!
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_lin_3', 'c_lin', 'c_lin', '2026-12-20T06:00:00Z', 'text', '下周有22箱带电小家电380kg发德国DTM2，卡航包税多少钱一公斤？', 'r1', '{}')"
        )
        conn.commit()

    async def real_demand_llm(_sys: str, _usr: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "客户下周有22箱带电小家电380kg发德国DTM2，询问卡航包税报价。",
            "target_markets": "德国 DTM2",
            "preferred_channels": "卡航包税",
            "cargo_category": "带电小家电",
            "typical_volume": "22箱 · 380kg",
            "recommended_stage": "需求沟通",
            "followup_plan": {
                "mode": "todo",
                "kind": "reply_inquiry",
                "title": "回复22箱带电小家电发德国DTM2卡航包税报价",
                "reason": "客户已给出明确箱数重量与目的仓询价",
                "evidence_msg_id": "m_lin_3",
            },
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_lin["company_id"], llm_caller=real_demand_llm, trigger="new_messages"))
    with closing(open_db(db_path)) as conn:
        assert get_company_detail(conn, "acc1", co_lin["company_id"])["company"]["stage"] == "需求沟通"


def test_v42_6_excludes_buyer_merchandising_work_and_searches_emoji_or_renamed_contacts_by_group_and_historical_aliases(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings
    from wechat_agent.v2.business_agent import run_company_business_agent
    from wechat_agent.v2.companies_service import (
        get_company_detail,
        list_companies,
        list_contact_candidates,
        repair_ungrounded_company_cargo_and_shipments,
    )
    from wechat_agent.v2.effective_comm import is_buyer_merchandising_only_message
    from wechat_agent.v2.rolling_engine import scan_incremental_conversations, seed_offline_company_signals

    # 1) Exact message from image_c3c58b.png ('全球-架子类目对接群') is pure buyer/category merchandising work, NOT head-haul!
    buyer_sku_msg = (
        "货品Sku ID 店铺名称 站点名称 参考链接 "
        "22509183865 PrimeFinda 德国站 https://www.amazon.de/dp/B0FQ5HS1L9?th=1&psc=1 "
        "22509183865 PrimeFinda 法国站 https://www.amazon.fr/dp/B0HJLRRXWW"
    )
    assert is_buyer_merchandising_only_message(buyer_sku_msg) is True
    assert is_buyer_merchandising_only_message(
        "这款产品 https://www.amazon.de/dp/B0FQ5HS1L9 下周有20箱发德国海运包税多少钱？"
    ) is False

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, ?, 'active', ?, ?)",
            [
                ("me", "我方头程", "", 1, "unknown", 0),
                ("c_lazy", "懒人i", "", 0, "merchant", 0),
                ("c_buyer_rack", "乐翰择|欧区架子", "", 0, "platform", 1),
                ("c_new_buyer_seller", "选品新卖家", "", 0, "unknown", 0),
                ("c_zh_main", "正好电气-杨齐锋", "", 0, "merchant", 1),
                ("wxid_emoji_he", "🍀✨", "", 0, "merchant", 0),
            ],
        )

        # Group 1: '全球-架子类目对接群' with pure buyer SKU/reference-link message + pre-existing bogus AI todo on 懒人i
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) "
            "VALUES ('acc1', 'grp_rack_cat', 'group', '全球-架子类目对接群')"
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_rack_cat', ?)",
            [("c_lazy",), ("c_buyer_rack",), ("c_new_buyer_seller",)],
        )
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_rack_cat', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_rack_1", "c_lazy", "2026-12-16T03:00:00Z", buyer_sku_msg),
                ("m_rack_2", "c_new_buyer_seller", "2026-12-16T03:05:00Z", buyer_sku_msg),
            ],
        )
        co_lazy = create_company(conn, "acc1", "懒人i", name_confirmed=False, primary_contact_id="c_lazy", stage="新建联")
        upsert_single_ai_todo(
            conn,
            "acc1",
            co_lazy["company_id"],
            title="推动服务商基于已补发的架子类目多站点参考链接，尽快给出德国等站点海运/班列/卡航报价与时效",
            kind="icebreak",
            reason="买手群补发多站点参考链接",
            due_date="2026-12-16",
            evidence_msg_id="m_rack_1",
        )

        # Group 2: '英区-正好电气-头程物流对接群' with emoji-nicknamed colleague wxid_emoji_he ('🍀✨')
        # who has group card '正好-何冬源' and historical old nickname '老何-电气' in contact_names!
        co_zh = create_company(conn, "acc1", "正好电气", name_confirmed=True, primary_contact_id="c_zh_main", stage="报价促单")
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) "
            "VALUES ('acc1', 'grp_zh_dock', 'group', '英区-正好电气-头程物流对接群')"
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) "
            "VALUES ('acc1', 'wxid_emoji_he', 'private', '🍀✨')"
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_zh_dock', ?)",
            [("c_zh_main",), ("wxid_emoji_he",)],
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_zh_he1', 'grp_zh_dock', 'wxid_emoji_he', '2026-12-18T08:00:00Z', 'text', '16箱箱单我发群里了', 'r1', '{}')"
        )
        conn.executemany(
            """
            INSERT INTO contact_names(account_id, contact_id, origin, conversation_id, value, state, observed_at)
            VALUES ('acc1', 'wxid_emoji_he', ?, ?, ?, 'known', '2026-12-18T08:00:00Z')
            """,
            [
                ("group_member", "grp_zh_dock", "正好-何冬源"),
                ("session_sender", "wxid_emoji_he", "老何-电气"),
            ],
        )
        conn.commit()

        # Verify L1 does NOT seed c_new_buyer_seller from pure buyer SKU/Amazon link chat
        async def overeager_l1(_sys: str, _usr: str) -> dict:
            return {
                "scene_type": "multi_merchant_group",
                "topic_hint": "架子类目核价",
                "demand_merchants": [
                    {"sender_id": "c_new_buyer_seller", "evidence_msg_id": "m_rack_2", "reason": "发了德国站参考链接"}
                ],
                "supply_or_internal_ids": [],
            }

        asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=overeager_l1))
        assert "选品新卖家" not in {c["company_name"] for c in list_companies(conn, "acc1")["items"]}

        # Verify startup repair automatically dismisses 懒人i's bogus buyer-reference-link todo!
        repair_ungrounded_company_cargo_and_shipments(conn)
        det_lazy = get_company_detail(conn, "acc1", co_lazy["company_id"])
        assert [t for t in det_lazy["todos"] if t["status"] == "open"] == []

        # Verify seed_offline_company_signals ALSO does NOT re-seed an icebreak todo on pure buyer-merchandising messages!
        seed_offline_company_signals(conn, "acc1")
        det_lazy_after_seed = get_company_detail(conn, "acc1", co_lazy["company_id"])
        assert [t for t in det_lazy_after_seed["todos"] if t["status"] == "open"] == []

        # Verify list_contact_candidates surfaces emoji-nicknamed wxid_emoji_he ('🍀✨') first via shared group,
        # and finds them by group card ('何冬源'), old nickname ('老何'), or group title ('正好电气')!
        cands_default = list_contact_candidates(conn, "acc1", co_zh["company_id"], q="")
        assert cands_default[0]["contact_id"] == "wxid_emoji_he"
        assert "正好电气" in cands_default[0]["shared_group_title"]
        assert "正好-何冬源" in cands_default[0]["alias_hint"]

        for query_kw in ("何冬源", "老何", "正好电气"):
            matched = list_contact_candidates(conn, "acc1", co_zh["company_id"], q=query_kw)
            assert any(x["contact_id"] == "wxid_emoji_he" for x in matched), f"failed query {query_kw}"

    # Verify Business Agent live commit ALSO suppresses any hallucinated buyer-link head-haul todo!
    async def hallucinating_buyer_agent(_sys: str, _usr: str) -> dict:
        assert "参考链接" in _sys and "SKU" in _sys.upper()
        return {
            "action": "commit",
            "updated_rolling_memory": "商家在类目群补发德国站与法国站亚马逊参考链接",
            "recommended_stage": "新建联",
            "followup_plan": {
                "mode": "todo",
                "kind": "chase_provider",
                "title": "推动服务商基于已补发的架子类目多站点参考链接，尽快给出德国等站点海运/班列/卡航报价与时效",
                "reason": "商家已补发参考链接",
                "evidence_msg_id": "m_rack_1",
            },
        }

    asyncio.run(run_company_business_agent(db_path, "acc1", co_lazy["company_id"], llm_caller=hallucinating_buyer_agent, trigger="manual_refresh"))
    with closing(open_db(db_path)) as conn:
        det_lazy_live = get_company_detail(conn, "acc1", co_lazy["company_id"])
        assert [t for t in det_lazy_live["todos"] if t["status"] == "open"] == []
        assert det_lazy_live["company"]["followup_mode"] == "dormant"

    # Verify /api/v2/contacts/directory search also finds emoji contact '🍀✨' by group alias '何冬源' & old nickname '老何'
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        r_dir = client.get("/api/v2/contacts/directory", params={"account_id": "acc1", "q": "何冬源"})
        assert r_dir.status_code == 200
        dir_items = r_dir.json()["items"]
        assert any(it["contact_id"] == "wxid_emoji_he" for it in dir_items)
        assert "正好-何冬源" in next(it["search_aliases"] for it in dir_items if it["contact_id"] == "wxid_emoji_he")


def test_v42_7_unreplied_customer_admission_same_group_recommendations_buyer_group_non_noise_and_group_reply_coverage(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings
    from wechat_agent.v2.business_agent import (
        filter_company_visible_rows,
        load_company_contact_aliases,
        resolve_company_rooms,
    )
    from wechat_agent.v2.companies_service import (
        get_company_detail,
        list_companies,
        list_contact_candidates,
        list_todos_feed,
        resolve_merge_suggestion,
    )
    from wechat_agent.v2.rolling_engine import L1_ROUTER_PROMPT, scan_incremental_conversations

    # Point 3: L1_ROUTER_PROMPT must NOT classify buyer-heavy merchant/category groups as 'noise'!
    assert "纯买手选品" not in L1_ROUTER_PROMPT
    assert "买手" in L1_ROUTER_PROMPT and "绝不能标为 `noise`" in L1_ROUTER_PROMPT

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, ?, 'active', ?, ?)",
            [
                ("me", "我方运营", "", 1, "unknown", 0),
                # Point 1A: Outbound-only 1:1 customer who NEVER replied a single word
                ("c_unreplied_out", "沉默新卖家赵总", "", 0, "unknown", 0),
                # Point 1B: Newly added friend with 0 messages who operator manually clicks [商家] on
                ("c_manual_silent", "刚加未说话孙总", "", 0, "unknown", 0),
                # Point 2 & 4: Company '正好电气-杨齐锋' in docking group with unmerged colleagues, platform buyer, and provider
                ("c_zh_boss", "正好电气-杨齐锋", "", 0, "merchant", 1),
                ("c_zh_colleague_unk", "雨安", "", 0, "unknown", 0),
                ("c_zh_colleague_m", "🍀✨", "", 0, "merchant", 0),
                ("c_plat_buyer", "temuMelody-头程", "", 0, "platform", 1),
                ("c_fwd_prov", "九方客服小周", "", 0, "provider", 1),
                # Point 4: Multi-merchant group with 1-char alias 'Q' and provider un-tagged direct reply
                ("c_q_seller", "商家老张", "", 0, "merchant", 1),
                ("c_other_seller", "别家陈总", "", 0, "merchant", 1),
            ],
        )

        # --- Point 1A setup: We sent outbound pitch in 1:1 private chat, customer NEVER replied ---
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
            "VALUES ('acc1', 'c_unreplied_out', 'private', '沉默新卖家赵总', 'session')"
        )
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_unreplied_out', 'c_unreplied_out')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_out_only_1', 'c_unreplied_out', 'me', '2026-12-20T02:00:00Z', 'text', '赵总您好，这边是TEMU欧区半托头程运营，近期有发欧洲海外仓的计划吗？', 'r1', '{}')"
        )

        async def l1_outbound_priv(_sys: str, _usr: str) -> dict:
            return {
                "scene_type": "merchant_chat",
                "topic_hint": "我方单向破冰问候",
                "demand_merchants": [],
                "supply_or_internal_ids": [],
            }

        asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=l1_outbound_priv))
        co_names_p1 = {c["company_name"] for c in list_companies(conn, "acc1")["items"]}
        assert "沉默新卖家赵总" in co_names_p1, "Outbound-only unreplied 1:1 customer MUST NOT be blocked from creating a company!"

        # --- Point 2 & Point 4A/4B setup: Company named '正好电气-杨齐锋' (with contact suffix!) in unscanned docking group '英区-正好电气-头程物流对接群' ---
        co_zh = create_company(conn, "acc1", "正好电气-杨齐锋", name_confirmed=False, primary_contact_id="c_zh_boss", stage="需求沟通")
        co_he_sep = create_company(conn, "acc1", "🍀✨", name_confirmed=False, primary_contact_id="c_zh_colleague_m", stage="新建联")
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) "
            "VALUES ('acc1', 'grp_zh', 'group', '英区-正好电气-头程物流对接群')"
        )
        for m_cid in ("c_zh_boss", "c_zh_colleague_unk", "c_zh_colleague_m", "c_plat_buyer", "c_fwd_prov"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_zh', ?)", (m_cid,))
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_zh_1', 'grp_zh', 'c_zh_boss', '2026-12-19T08:00:00Z', 'text', '16箱170kg发英国海运', 'r1', '{}')"
        )

        # Point 4B: Even BEFORE L1 scans grp_zh and even with company_name='正好电气-杨齐锋' + second company co_he_sep in grp_zh,
        # stem '正好电气' matches '英区-正好电气-头程物流对接群' -> verified dedicated_group (zero message drop)!
        all_rooms_zh, multi_zh = resolve_company_rooms(conn, "acc1", ["c_zh_boss"], company_id=co_zh["company_id"])
        assert "grp_zh" in all_rooms_zh
        assert "grp_zh" not in multi_zh

        # Point 2: get_company_detail dynamically surfaces same-group non-platform, non-provider contacts ('雨安', '🍀✨') in merge_suggestions,
        # while STRICTLY EXCLUDING platform ('temuMelody-头程') and provider ('九方客服小周')!
        det_zh = get_company_detail(conn, "acc1", co_zh["company_id"])
        sug_cids = {s["contact_id"] for s in det_zh["merge_suggestions"]}
        assert "c_zh_colleague_unk" in sug_cids
        assert "c_zh_colleague_m" in sug_cids
        assert "c_plat_buyer" not in sug_cids
        assert "c_fwd_prov" not in sug_cids

        # Also check list_contact_candidates marks ONLY non-platform/non-provider same-group contacts with is_same_group_recommend=True
        cands_zh = list_contact_candidates(conn, "acc1", co_zh["company_id"], q="")
        rec_cids = {c["contact_id"] for c in cands_zh if c.get("is_same_group_recommend")}
        assert rec_cids == {"c_zh_colleague_unk", "c_zh_colleague_m"}

        # Dismissing a dynamic same-group suggestion persists cleanly so it doesn't nag again
        resolve_merge_suggestion(conn, "acc1", co_zh["company_id"], "c_zh_colleague_unk", "dismiss")
        det_zh_after_dis = get_company_detail(conn, "acc1", co_zh["company_id"])
        assert "c_zh_colleague_unk" not in {s["contact_id"] for s in det_zh_after_dis["merge_suggestions"]}

        # --- Point 4C & 4D: Multi-merchant group @group_card_alias (including 1-char 'Q') + un-tagged provider reply within window ---
        co_q = create_company(conn, "acc1", "大麦佳", name_confirmed=True, primary_contact_id="c_q_seller", stage="报价促单")
        co_other = create_company(conn, "acc1", "别家公司", name_confirmed=True, primary_contact_id="c_other_seller", stage="报价促单")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_multi', 'group', '华南半托公共群')")
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'grp_multi', 'multi_merchant_group', 'mq1', '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')"
        )
        for m_cid in ("c_q_seller", "c_other_seller", "c_fwd_prov", "c_plat_buyer"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_multi', ?)", (m_cid,))
        # c_q_seller's in-group card name in grp_multi is single-letter 'Q'!
        conn.execute(
            "INSERT INTO contact_names(account_id, contact_id, origin, conversation_id, value, state, observed_at) "
            "VALUES ('acc1', 'c_q_seller', 'group_member', 'grp_multi', 'Q', 'known', '2026-12-20T01:00:00Z')"
        )
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_multi', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("mq_ask", "c_q_seller", "2026-12-20T05:00:00Z", "下周25箱厨具发德国卡航什么价？"),
                # Provider replies 25 minutes later WITHOUT @ or quote-reply (no other merchant spoke in between!) -> MUST NOT DROP!
                ("mq_prov_ans", "c_fwd_prov", "2026-12-20T05:25:00Z", "德国卡航包税15.8/kg，周五装车"),
                # Another merchant speaks at 05:40 -> closes c_q_seller's uninterrupted window!
                ("mq_other_ask", "c_other_seller", "2026-12-20T05:40:00Z", "我有10箱衣服发法国多少钱？"),
                ("mq_prov_to_other", "c_fwd_prov", "2026-12-20T05:42:00Z", "法国17.2/kg"),
                # Later provider @mentions c_q_seller using their 1-char group card '@Q ' -> MUST BE CAPTURED!
                ("mq_at_q", "c_fwd_prov", "2026-12-20T06:10:00Z", "卡航整件丢失按40元/kg赔偿 @Q 您看可以接受吗"),
            ],
        )
        cids_q, aliases_q = load_company_contact_aliases(conn, "acc1", ["c_q_seller"])
        assert "Q" in aliases_q
        raw_multi = conn.execute(
            """
            SELECT m.*, COALESCE(c.is_self, 0) AS is_self, COALESCE(c.role, 'unknown') AS role
            FROM messages m LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = 'acc1' AND m.conversation_id = 'grp_multi' ORDER BY m.sent_at ASC
            """
        ).fetchall()
        vis_q = filter_company_visible_rows(conn, "acc1", raw_multi, cids_set=cids_q, aliases=aliases_q, multi_groups={"grp_multi"})
        vis_q_ids = [r["message_id"] for r in vis_q]
        assert "mq_ask" in vis_q_ids
        assert "mq_prov_ans" in vis_q_ids
        assert "mq_at_q" in vis_q_ids
        assert "mq_other_ask" not in vis_q_ids
        assert "mq_prov_to_other" not in vis_q_ids
        conn.commit()

    # Point 1B: Manually clicking [商家] on a 0-message newly added friend MUST create their company + icebreak todo (and survive startup repair)!
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        r_man = client.post("/api/v2/contacts/roles", json={"account_id": "acc1", "contact_ids": ["c_manual_silent"], "role": "merchant"})
        assert r_man.status_code == 200
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client2:
        co_res2 = client2.get("/api/v2/companies", params={"account_id": "acc1"}).json()
        assert "刚加未说话孙总" in {c["company_name"] for c in co_res2["items"]}


def test_v42_8_group_quote_inquiry_sync_todo_noisy_multigroup_isolation_null_json_and_manual_refresh(tmp_path):
    """Regression test for v42.8 ('蓝禾电子' group quote inquiry):
    1) Stale `excluded = 1` / `provider_group` watermark on an active company's docking group ('蓝禾电子-Temu欧区头程')
       is auto-healed, AND `seed_offline_company_signals` deterministically creates an immediate `reply_inquiry` todo
       when a bound merchant asks for a quote in a group chat (even before LLM runs or if LLM is slow).
    2) Noisy 200-person `multi_merchant_group` where a merged contact is a member NEVER crowds out the company's
       dedicated docking group messages during `manual_refresh` ('AI 刷新记忆') or `company_merge` / `new_messages`.
    3) `AgentCommitOutput` tolerates `null` (`None`) on optional string/list JSON fields without raising Pydantic
       `ValidationError`, clears stale `polite_hold` ('客套暂无货') blocker when an active quote todo/shipment lands,
       and `agent_no_commit` on Step 4 NEVER advances `last_analyzed_at` past unanalyzed messages (and `/refresh` returns 502).
    4) `scan_incremental_conversations` prioritizes conversations with bound `company_contacts` ahead of unscanned noise groups,
       and `_reconcile_company_todos_on_merge` checks `updated_at` (not stale `created_at`) so today's open AI todo survives merging.
    """
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings
    from wechat_agent.v2.companies_service import merge_companies
    from wechat_agent.v2.rolling_engine import seed_offline_company_signals

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', 'self1', '胡迪尼', 1, 'active', 'unknown', 0)"
        )
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, '', 0, 'active', ?, 1)",
            [
                ("c_lanhe_main", "商家-A+A+A@@huanggg", "merchant"),
                ("c_lanhe_xiaofang", "小方", "merchant"),
                ("c_other_noisy", "别家刷屏卖家", "unknown"),
                ("c_fwd_yxt", "易兴通物流", "provider"),
            ],
        )

        # Create '蓝禾电子' (ordered veteran merchant) + colleague '小方' (with old polite_hold blocker & older closed todo)
        co_lh = create_company(conn, "acc1", "蓝禾电子", name_confirmed=True, primary_contact_id="c_lanhe_main", stage="已下单")
        co_xf = create_company(conn, "acc1", "小方", name_confirmed=False, primary_contact_id="c_lanhe_xiaofang", stage="新建联")
        conn.execute(
            "UPDATE companies SET rolling_memory = '商家12月7日更新波兰仓300kg手持风扇需求并催报价，当前处于备货中。', "
            "blocker_type = 'polite_hold', blocker_note = '商家小方在群聊中未明确表示有货需求，属于客套暂无货。', "
            "last_message_at = '2026-12-14T16:00:00+08:00', last_analyzed_at = '2026-12-21T03:00:00.500000Z' "
            "WHERE account_id = 'acc1' AND company_id = ?",
            (co_lh["company_id"],),
        )

        # Dedicated docking group '蓝禾电子-Temu欧区头程' was mistakenly marked excluded=1, scene_type='provider_group'!
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_lanhe_ded', 'group', '蓝禾电子-Temu欧区头程')"
        )
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, scene_locked, excluded, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'grp_lanhe_ded', 'provider_group', 1, 1, 'm_old', '2026-12-14T08:00:00Z', '2026-12-14T08:00:00Z')"
        )
        for m_cid in ("c_lanhe_main", "c_fwd_yxt"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_lanhe_ded', ?)", (m_cid,))

        # Noisy 200-person multi_merchant_group where colleague 'c_lanhe_xiaofang' is merely a silent member!
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_big_noisy', 'group', '欧区大件公共交流群')"
        )
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, scene_locked, excluded, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'grp_big_noisy', 'multi_merchant_group', 0, 0, 'm_n0', '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')"
        )
        for idx in range(35):
            uid = f"c_lurk_{idx}"
            conn.execute(
                "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
                "VALUES ('acc1', ?, ?, '', 0, 'active', 'unknown', 0)",
                (uid, f"群友{idx}"),
            )
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_big_noisy', ?)", (uid,))
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_big_noisy', 'c_lanhe_xiaofang')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_big_noisy', 'c_other_noisy')")

        # Add 15 unscanned unrelated groups before grp_lanhe_ded to test L1 scan prioritization
        for g_idx in range(15):
            gid = f"grp_unscanned_{g_idx:02d}"
            conn.execute(
                "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'group', ?)",
                (gid, f"无关未扫描群{g_idx}"),
            )
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, ?, 'c_other_noisy', '2026-12-21T04:00:00+00:00', 'text', '今天天气不错大家吃了吗', 'r1', '{}')",
                (f"m_unsc_{g_idx}", gid),
            )

        # At 12:44 Beijing time (04:44+00:00 UTC), merchant sends new quote request in '蓝禾电子-Temu欧区头程'!
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_lanhe_ded', 'c_lanhe_main', ?, 'text', ?, 'r1', '{}')",
            [
                (
                    "m_lh_1244_a",
                    "2026-12-21T04:44:10+00:00",
                    "波兰仓地址：收件人 QX BOX-13700 邮编 05-825 国家 Poland 重量：300kg 手持风扇 带电有资质 3个渠道 海运快线 铁路 卡航",
                ),
                ("m_lh_1244_b", "2026-12-21T04:44:15+00:00", "报价"),
            ],
        )

        # Between 12:45 and 14:05 (04:45+00:00 to 06:05+00:00), 75 messages from OTHER sellers flood 'grp_big_noisy'!
        noisy_rows = [
            (f"m_noisy_{i:03d}", "c_other_noisy", f"2026-12-21T05:{i // 2:02d}:{i % 60:02d}+00:00", f"别家消息刷屏第{i}条 50箱服装发德国")
            for i in range(75)
        ]
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_big_noisy', ?, ?, 'text', ?, 'r1', '{}')",
            noisy_rows,
        )

        # 1) Deterministic sync signal pass MUST heal 'grp_lanhe_ded' watermark AND immediately seed an open `reply_inquiry` todo!
        sig_stats = seed_offline_company_signals(conn, "acc1")
        assert sig_stats["todos_seeded"] >= 1
        wm_row = conn.execute(
            "SELECT excluded, scene_type FROM conversation_watermarks WHERE account_id = 'acc1' AND conversation_id = 'grp_lanhe_ded'"
        ).fetchone()
        assert int(wm_row["excluded"]) == 0
        assert wm_row["scene_type"] not in ("provider_group", "internal_group", "noise")

        det_after_seed = get_company_detail(conn, "acc1", co_lh["company_id"])
        open_tds = [t for t in det_after_seed["todos"] if t["status"] == "open"]
        assert len(open_tds) == 1
        assert open_tds[0]["kind"] == "reply_inquiry"

        # Simulate that this single AI todo row originally had an old `created_at` ('2026-12-07') and was updated in-place today ('2026-12-21'),
        # while colleague 'co_xf' had a closed `reply_inquiry` todo completed on '2026-12-14'.
        conn.execute(
            "UPDATE company_todos SET created_at = '2026-12-07T02:00:00Z', updated_at = '2026-12-21T04:45:00Z' WHERE todo_id = ?",
            (open_tds[0]["todo_id"],),
        )
        conn.execute(
            """
            INSERT INTO company_todos(todo_id, account_id, company_id, contact_id, kind, title, reason, due_date, status, source, completed_at, created_at, updated_at)
            VALUES ('ctd_xf_old_done', 'acc1', ?, 'c_lanhe_xiaofang', 'reply_inquiry', '回复合同条款咨询', '', '2026-12-14', 'done', 'ai', '2026-12-14T09:00:00Z', '2026-12-14T08:00:00Z', '2026-12-14T09:00:00Z')
            """,
            (co_xf["company_id"],),
        )

        # Merge colleague '小方' into '蓝禾电子' (just like '12-21 14:02 已合并客户档案') -> today's open reply_inquiry todo MUST SURVIVE!
        det_merged = merge_companies(conn, "acc1", co_lh["company_id"], co_xf["company_id"])
        open_after_merge = [t for t in det_merged["todos"] if t["status"] == "open"]
        assert len(open_after_merge) == 1
        assert open_after_merge[0]["kind"] == "reply_inquiry"

        # 2) L1 incremental scan with tight budget (max_conversations=3) MUST scan 'grp_lanhe_ded' FIRST ahead of 15 unscanned noise groups!
        scanned_convs: list[str] = []

        async def tracking_l1(_sys: str, usr: str) -> dict:
            payload = json.loads(usr)
            scanned_convs.append(payload["conversation_id"])
            return {
                "scene_type": "dedicated_group",
                "topic_hint": None,
                "demand_merchants": [{"sender_id": "c_lanhe_main", "evidence_msg_id": "m_lh_1244_a", "reason": None}],
                "supply_or_internal_ids": None,
            }

        l1_res = asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=tracking_l1, max_conversations=3))
        assert "grp_lanhe_ded" in scanned_convs
        assert co_lh["company_id"] in l1_res["dirty_company_ids"]
        conn.commit()

    # 3A) Step-4 `agent_no_commit` MUST NOT advance `last_analyzed_at` past unanalyzed messages, and manual `/refresh` MUST return 502 instead of fake 200!
    with closing(open_db(db_path)) as conn:
        conn.execute(
            "UPDATE companies SET last_analyzed_at = '2026-12-21T03:00:00.500000Z' WHERE account_id = 'acc1' AND company_id = ?",
            (co_lh["company_id"],),
        )
        conn.commit()

    async def stuck_tool_llm(_sys: str, _usr: str) -> dict:
        return {"action": "get_company_full_history", "args": {}}

    res_stuck = asyncio.run(
        run_company_business_agent(db_path, "acc1", co_lh["company_id"], llm_caller=stuck_tool_llm, trigger="manual_refresh")
    )
    assert res_stuck["updated"] is False
    assert res_stuck["reason"] == "agent_no_commit"
    with closing(open_db(db_path)) as conn:
        la_after_stuck = conn.execute(
            "SELECT last_analyzed_at FROM companies WHERE account_id = 'acc1' AND company_id = ?",
            (co_lh["company_id"],),
        ).fetchone()[0]
        assert la_after_stuck == "2026-12-21T03:00:00.500000Z"

    # 3B) Now run `manual_refresh` ('AI 刷新记忆') where 75 noisy messages exist in `grp_big_noisy` AND the LLM emits `null` for optional string/list fields!
    seen_delta_ids_in_manual: list[str] = []

    async def null_fields_agent_llm(_sys: str, usr: str) -> dict:
        payload = json.loads(usr)
        for m in payload.get("delta_messages", []):
            seen_delta_ids_in_manual.append(m["msg_id"])
        return {
            "action": "commit",
            "updated_rolling_memory": "12月21日商家发来波兰仓（邮编05-825）300kg手持风扇（带电有资质）地址与货盘，要求报海运快线、铁路、卡航三渠道价格。",
            "target_markets": "波兰仓",
            "preferred_channels": "海运快线 / 铁路 / 卡航",
            "cargo_category": "手持风扇，带电有资质",
            "typical_volume": "300kg",
            "latest_quote_summary": None,
            "recommended_stage": "已下单",
            "detected_company_name": None,
            "name_evidence_msg_id": None,
            "blocker_type": "polite_hold",
            "blocker_note": None,
            "shipments": [
                {
                    "event_date": "2026-12-21",
                    "shop_id": None,
                    "status": "intent",
                    "order_no": None,
                    "channel": "卡航",
                    "cargo_summary": "300kg 手持风扇 带电有资质",
                    "target_warehouse": "波兰仓",
                    "quote_note": None,
                    "evidence_msg_ids": ["m_lh_1244_a"],
                }
            ],
            "resolve_todo_ids": None,
            "followup_plan": {
                "mode": "todo",
                "kind": "reply_inquiry",
                "title": "核算并回复波兰仓300kg带电手持风扇海运快线/铁路/卡航三渠道报价",
                "reason": "商家12-21在群内发波兰仓收件地址与300kg手持风扇货盘催报价",
                "due_date": "2026-12-21",
                "next_review_at": None,
                "evidence_msg_id": "m_lh_1244_b",
            },
        }

    res_ok = asyncio.run(
        run_company_business_agent(db_path, "acc1", co_lh["company_id"], llm_caller=null_fields_agent_llm, trigger="manual_refresh")
    )
    assert res_ok["updated"] is True
    assert "m_lh_1244_a" in seen_delta_ids_in_manual
    assert "m_lh_1244_b" in seen_delta_ids_in_manual

    with closing(open_db(db_path)) as conn:
        det_final = get_company_detail(conn, "acc1", co_lh["company_id"])
        assert "12月21日" in det_final["company"]["rolling_memory"]
        # Stale polite_hold ('客套暂无货') blocker MUST be cleared when active quote todo + shipment land!
        assert det_final["company"]["blocker_type"] == ""
        assert det_final["company"]["blocker_note"] == ""
        open_final = [t for t in det_final["todos"] if t["status"] == "open"]
        assert len(open_final) == 1
        assert "300kg" in open_final[0]["title"]
        assert open_final[0]["kind"] == "reply_inquiry"
        assert any(s["event_date"] == "2026-12-21" and "手持风扇" in s["cargo_summary"] for s in det_final["shipments"])

    # 4) Verify AutoPipelineCoordinator queues manual sync ('立即同步') instead of dropping it when _lock is held by pending agent pass
    from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator

    coord = AutoPipelineCoordinator(
        database_path=db_path,
        settings=Settings(data_dir=tmp_path),
        services=Services(auto_run=False),
        worker_getter=lambda: None,
    )

    async def _exercise_locked_manual_queue() -> None:
        cycle_calls: list[bool] = []
        orig_run_cycle = coord.run_cycle

        async def _spy_run_cycle(acc_id: str, *, manual: bool = False) -> dict:
            cycle_calls.append(manual)
            return coord.status_snapshot(acc_id)

        coord.run_cycle = _spy_run_cycle  # type: ignore[method-assign]
        async with coord._lock:
            snap_busy = coord.trigger_tick("acc1", force=True, manual=True)
            assert snap_busy["running"] is True
            assert snap_busy["throttled"] is False
            assert coord._queued_manual_account == "acc1"
        await coord.run_pending_agent_only("acc1")
        assert cycle_calls == [True]
        coord.run_cycle = orig_run_cycle  # type: ignore[method-assign]

    asyncio.run(_exercise_locked_manual_queue())


def test_v42_9_tool_key_without_action_never_empty_commits_company_title_group_override_and_concise_highlights(tmp_path):
    """Regression test for v42.9 ('蓝禾电子' AI 刷新记忆 empty-commit bug & concise summary highlights):
    1) When an LLM (`deepseek-chat` in `json_object` mode) emits a tool call on Step 1 using `{"tool": ...}` (or `{"name": ...}`)
       WITHOUT an `"action"` key, `_drive_agent_loop` MUST execute the tool instead of defaulting `action` to `"commit"` and
       committing an all-empty `AgentCommitOutput()` (which previously left `rolling_memory` stuck on `12月7日`, wiped
       `target_markets`, and produced `0` todos).
    2) Nested commit wrappers like `{"commit": {...}}` (without top-level `"action"`) are unwrapped cleanly, while empty
       dict responses with zero commit payload fields are rejected instead of overwriting company state.
    3) Any docking group whose title explicitly matches the company name (`蓝禾电子-Temu欧区头程`, `<= 50` members) is healed
       from `multi_merchant_group` / `internal_group` to `dedicated_group` and classified in `verified_dedicated`.
    4) `seed_offline_company_signals` still seeds an immediate `reply_inquiry` / `chase_provider` todo when a bound merchant
       asked for a quote (`12:44`) and our side only sent a non-price chase reply (`14:00` `@易兴通 帮忙报一下`) while
       `last_message_at` was already synced ahead of `last_analyzed_at`.
    5) Both `BUSINESS_AGENT_SYSTEM_PROMPT` and `L2_COMPANY_MEMORY_PROMPT` enforce concise tagged key-point highlights
       (`【最新动态】` / `【报价基准】` / `【跟进重点】`, `<= 160` chars) and require `mode = "todo"` for active un-ordered batches.
    """
    from wechat_agent.v2.business_agent import (
        BUSINESS_AGENT_SYSTEM_PROMPT,
        heal_bound_company_group_watermarks,
        resolve_company_rooms,
        run_company_business_agent,
    )
    from wechat_agent.v2.companies_service import get_company_detail
    from wechat_agent.v2.rolling_engine import L2_COMPANY_MEMORY_PROMPT, seed_offline_company_signals

    assert "【最新" in BUSINESS_AGENT_SYSTEM_PROMPT
    assert "160" in BUSINESS_AGENT_SYSTEM_PROMPT
    assert "follow_quote" in BUSINESS_AGENT_SYSTEM_PROMPT
    assert "【最新" in L2_COMPANY_MEMORY_PROMPT

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, '', ?, 'active', ?, 1)",
            [
                ("self1", "胡迪尼", 1, "unknown"),
                ("c_lh_main", "商家-A+A+A@@huanggg", 0, "merchant"),
                ("c_fwd_yxt", "易兴通物流", 0, "provider"),
            ],
        )
        co_lh = create_company(conn, "acc1", "蓝禾电子", name_confirmed=True, primary_contact_id="c_lh_main", stage="已下单")
        old_wall_memory = (
            "货盘：手持风扇，带电有全套资质，6000毫安，300kg以上 航线报价：波兰仓：海运鹏易10+2元/KG "
            "商家12月7日更新波兰仓300kg手持风扇需求并催报价。当前处于备货中，平台侧无需介入。"
        )
        conn.execute(
            """
            UPDATE companies
            SET rolling_memory = ?,
                target_markets = '波兰仓',
                preferred_channels = '海运 / 卡航',
                cargo_category = '手持风扇，带电有全套资质',
                typical_volume = '300kg',
                latest_quote_summary = '海运鹏易10+2元/KG',
                blocker_type = 'polite_hold',
                blocker_note = '客套暂无货',
                last_message_at = '2026-12-21T06:00:00+00:00',
                last_analyzed_at = '2026-12-14T08:00:00+00:00'
            WHERE account_id = 'acc1' AND company_id = ?
            """,
            (old_wall_memory, co_lh["company_id"]),
        )
        create_or_update_shipment(
            conn,
            "acc1",
            co_lh["company_id"],
            event_date="2026-12-07",
            status="ordered",
            order_no="EU-FH2612070002016",
            channel="卡航",
            cargo_summary="",
            evidence_msg_ids=["m_old_ord"],
            source="ai",
            dedupe_key="order:EU-FH2612070002016",
        )

        # Group '蓝禾电子-Temu欧区头程' has 33 members and was mis-tagged as 'multi_merchant_group'
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) "
            "VALUES ('acc1', 'grp_lh_eu', 'group', '蓝禾电子-Temu欧区头程')"
        )
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, scene_locked, excluded, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'grp_lh_eu', 'multi_merchant_group', 0, 0, 'm_old_ord', '2026-12-14T08:00:00Z', '2026-12-14T08:00:00Z')"
        )
        for m_cid in ("self1", "c_lh_main", "c_fwd_yxt"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_lh_eu', ?)", (m_cid,))
        for idx in range(30):
            extra_id = f"c_staff_{idx}"
            conn.execute(
                "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
                "VALUES ('acc1', ?, ?, '', 0, 'active', 'platform', 1)",
                (extra_id, f"平台买手{idx}"),
            )
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_lh_eu', ?)", (extra_id,))

        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_lh_eu', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_old_ord", "c_lh_main", "2026-12-07T03:00:00+00:00", "已下单 EU-FH2612070002016"),
                (
                    "m_1221_cargo",
                    "c_lh_main",
                    "2026-12-21T04:44:10+00:00",
                    "波兰仓地址：收件人 QX BOX-13700 邮编 05-825 国家 Poland 重量：300kg 手持风扇 带电有资质 3个渠道 海运快线 铁路 卡航",
                ),
                ("m_1221_quote", "c_lh_main", "2026-12-21T04:44:15+00:00", "报价"),
                ("m_1221_self_chase", "self1", "2026-12-21T06:00:00+00:00", "@易兴通物流 帮忙核一下这票波兰仓三渠道报价"),
            ],
        )
        conn.commit()

        # 1) Company-named group with 33 members is healed and placed in verified_dedicated (NOT multi_groups)
        heal_bound_company_group_watermarks(conn, "acc1")
        all_rooms, multi_groups = resolve_company_rooms(conn, "acc1", ["c_lh_main"], company_id=co_lh["company_id"])
        assert "grp_lh_eu" in all_rooms
        assert "grp_lh_eu" not in multi_groups

        # 2) Even though `last_message_at` was already 14:00 (06:00Z) and last message was `self1` chasing provider (no price yet),
        # `seed_offline_company_signals` catches the unanalyzed 12:44 quote inquiry and seeds an open todo!
        sig = seed_offline_company_signals(conn, "acc1")
        assert sig["todos_seeded"] >= 1
        det_seeded = get_company_detail(conn, "acc1", co_lh["company_id"])
        assert len([t for t in det_seeded["todos"] if t["status"] == "open"]) == 1
        conn.commit()

    # 3) Now simulate clicking `AI 刷新记忆` (`manual_refresh`) with `deepseek-chat` returning:
    #    - Step 1: `{"tool": "get_company_full_history", "args": {}}` (NO `"action"` key!)
    #    - Step 2: `{"commit": {...}}` (nested wrapper without top-level `"action"`)
    call_steps: list[int] = []

    async def deepseek_quirky_llm(_sys: str, usr: str) -> dict:
        payload = json.loads(usr)
        call_steps.append(int(payload["step"]))
        if payload["step"] == 1:
            return {"tool": "get_company_full_history", "arguments": {}}
        assert len(payload["tool_observations"]) == 1
        assert payload["tool_observations"][0]["tool"] == "get_company_full_history"
        return {
            "commit": {
                "updated_rolling_memory": (
                    "【最新动态】12-21 询波兰仓（05-825）300kg 带电手持风扇海运快线/铁路/卡航报价，我方已@易兴通核价\n"
                    "【报价基准】历史波兰海运鹏易 10+2/kg、卡航易兴通 15.2/kg\n"
                    "【跟进重点】盯群内三渠道最新报价回复并推动锁舱下 EU-FH 平台单"
                ),
                "target_markets": "波兰仓",
                "preferred_channels": "海运快线 / 铁路 / 卡航",
                "cargo_category": "手持风扇，带电有资质",
                "typical_volume": "300kg",
                "latest_quote_summary": "海运鹏易10+2元/KG、卡航易兴通15.2元/KG",
                "recommended_stage": "已下单",
                "blocker_type": "awaiting_quote",
                "blocker_note": "12-21 波兰仓300kg手持风扇待服务商报海运快线/铁路/卡航新价",
                "shipments": [
                    {
                        "event_date": "2026-12-21",
                        "status": "intent",
                        "channel": "卡航",
                        "cargo_summary": "300kg 手持风扇 带电有资质",
                        "target_warehouse": "波兰仓",
                        "evidence_msg_ids": ["m_1221_cargo"],
                    }
                ],
                "followup_plan": {
                    "mode": "todo",
                    "kind": "chase_provider",
                    "title": "催易兴通给出波兰仓300kg带电手持风扇海运快线/铁路/卡航报价并回复商家",
                    "reason": "商家12-21发波兰仓地址与300kg手持风扇催三渠道报价，尚未报出具体单价",
                    "due_date": "2026-12-21",
                    "evidence_msg_id": "m_1221_quote",
                },
            }
        }

    res = asyncio.run(
        run_company_business_agent(db_path, "acc1", co_lh["company_id"], llm_caller=deepseek_quirky_llm, trigger="manual_refresh")
    )
    assert res["updated"] is True
    assert call_steps == [1, 2]

    with closing(open_db(db_path)) as conn:
        det = get_company_detail(conn, "acc1", co_lh["company_id"])
        assert "12-21" in det["company"]["rolling_memory"]
        assert "12月7日" not in det["company"]["rolling_memory"]
        assert det["company"]["cargo_profile"]["target_markets"] == "波兰仓"
        # Historical EU-FH2612070002016 in manual_refresh window MUST NOT wipe the newly set awaiting_quote blocker!
        assert det["company"]["blocker_type"] == "awaiting_quote"
        open_tds = [t for t in det["todos"] if t["status"] == "open"]
        assert len(open_tds) == 1
        assert "300kg" in open_tds[0]["title"]
        assert any(s["event_date"] == "2026-12-21" and "300kg" in s["cargo_summary"] for s in det["shipments"])


def test_v42_10_merge_suggestion_409_dedupe_conflict_bind_unbind_restores_solo_todo_and_unreplied_merchant_protection(tmp_path):
    """Regression test for v42.10:
    1) Resolving same-group merge suggestions (`POST /api/v2/companies/{id}/merge-suggestions/{cid}/resolve` with `action='accept'`)
       or merging/binding companies when BOTH companies have an open AI todo with the same `dedupe_key` (e.g. `ai:campaign`
       or `ai:icebreak`) MUST succeed with 200 OK instead of raising `sqlite3.IntegrityError` (`uq_company_todos_dedupe` -> 409 Conflict).
    2) Binding a 1-person company's contact into another company and then unbinding them (`关联再解绑`) MUST restore their standalone
       1-person company AND restore their original open todo (and symmetrically restore the host company's merge-suppressed todo
       if the unbound contact's todo had won during merge).
    3) Unreplied merchants — including 1:1 outbound-only contacts, contacts remarked `商家-...` with 0 replies, and silent merchants
       `@mentioned` inside a docking group — are NEVER hidden as lurkers in `/api/v2/contacts/directory?direct_only=true` or purged
       on startup repair.
    """
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings
    from wechat_agent.v2.companies_service import (
        create_company,
        get_company_detail,
        list_companies,
        list_todos_feed,
        repair_ungrounded_company_cargo_and_shipments,
        upsert_single_ai_todo,
    )
    from wechat_agent.v2.effective_comm import collect_effective_communications

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", "", 1, "unknown", 0),
                ("c_passion", "商家-Passion", "", 0, "merchant", 1),
                ("wxid_o0tzl03ei2k022", "江小江", "", 0, "merchant", 0),
                ("wxid_7oqoipt1mz7822", "LL", "", 0, "merchant", 0),
                ("c_shengtu", "深圳盛途寰宇-灯具", "", 0, "merchant", 1),
                ("c_huikong", "绘空事_", "", 0, "merchant", 0),
                ("c_host2", "老客张总", "", 0, "merchant", 1),
                ("c_urgent_b", "询价小周", "", 0, "merchant", 0),
                ("c_remark_silent", "A🌟", "商家-未回复陈总", 0, "unknown", 0),
                ("c_dock_at_silent", "赛凌王总", "", 0, "unknown", 0),
                ("c_buyer_pull", "买手小李", "", 0, "platform", 1),
            ],
        )

        # Give active merchants 1:1 messages so startup repair recognizes them
        for cid_m, txt in [
            ("c_passion", "好的"),
            ("wxid_o0tzl03ei2k022", "发份德国价卡"),
            ("wxid_7oqoipt1mz7822", "看下海运"),
            ("c_shengtu", "每周20箱灯具发德国卡航"),
            ("c_huikong", "先加一下后面有灯具出货"),
            ("c_host2", "了解欧区渠道"),
            ("c_urgent_b", "明天有15箱灯具发英国海运多少钱？"),
        ]:
            conn.execute(
                "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)",
                (cid_m, cid_m),
            )
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid_m, cid_m))
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, ?, ?, '2026-12-20T03:00:00Z', 'text', ?, 'r1', '{}')",
                (f"m_{cid_m}", cid_m, cid_m, txt),
            )

        # Docking group where `c_dock_at_silent` ('赛凌王总') was pulled in and @mentioned by buyer, with ZERO replies from 赛凌王总
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_dock_sl', 'group', '盛途&赛凌欧区头程对接')"
        )
        for m_cid in ("self1", "c_buyer_pull", "c_dock_at_silent"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_dock_sl', ?)", (m_cid,))
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_dock_at_1', 'grp_dock_sl', 'c_buyer_pull', '2026-12-20T05:00:00Z', 'text', '@赛凌王总 拉群对接一下欧区半托头程海运和卡航报价', 'r1', '{}')"
        )

        # --- Setup 1: 409 Conflict scenario from image_d4ee54.png ---
        co_passion = create_company(conn, "acc1", "商家-Passion", name_confirmed=False, primary_contact_id="c_passion", stage="新建联")
        co_jxj = create_company(conn, "acc1", "江小江", name_confirmed=False, primary_contact_id="wxid_o0tzl03ei2k022", stage="新建联")
        co_ll = create_company(conn, "acc1", "LL", name_confirmed=False, primary_contact_id="wxid_7oqoipt1mz7822", stage="新建联")
        for co_item in (co_passion, co_jxj, co_ll):
            upsert_single_ai_todo(
                conn,
                "acc1",
                co_item["company_id"],
                title="新价卡触达推进：同步最新欧区头程运价并摸底近期货盘",
                kind="campaign",
                reason="未转化客户新价卡全量触达",
                due_date="2026-12-20",
            )

        # --- Setup 2A: Bind then Unbind (`绘空事_` -> `深圳盛途寰宇-灯具` -> 解绑) where solo todo had contact_id = NULL ---
        co_shengtu = create_company(conn, "acc1", "深圳盛途寰宇-灯具", name_confirmed=True, primary_contact_id="c_shengtu", stage="报价促单")
        upsert_single_ai_todo(
            conn,
            "acc1",
            co_shengtu["company_id"],
            title="跟进盛途寰宇20箱灯具德国卡航报价",
            kind="follow_quote",
            due_date="2026-12-21",
            contact_id="c_shengtu",
        )
        co_huikong = create_company(conn, "acc1", "绘空事_", name_confirmed=False, primary_contact_id="c_huikong", stage="新建联")
        td_hk = upsert_single_ai_todo(
            conn,
            "acc1",
            co_huikong["company_id"],
            title="新价卡触达推进：绘空事_欧区灯具货盘摸底",
            kind="campaign",
            due_date="2026-12-20",
        )
        # Simulate legacy/campaign todo where contact_id on 1-person company was NULL
        conn.execute("UPDATE company_todos SET contact_id = NULL WHERE todo_id = ?", (td_hk["todo_id"],))

        # --- Setup 2B: Bind then Unbind where incoming solo todo (`reply_inquiry`) outranks host todo (`icebreak`) ---
        co_host2 = create_company(conn, "acc1", "老客张总", name_confirmed=True, primary_contact_id="c_host2", stage="新建联")
        upsert_single_ai_todo(
            conn, "acc1", co_host2["company_id"], title="破冰了解张总欧区备货计划", kind="icebreak", due_date="2026-12-20", contact_id="c_host2"
        )
        co_urgent = create_company(conn, "acc1", "询价小周", name_confirmed=False, primary_contact_id="c_urgent_b", stage="需求沟通")
        upsert_single_ai_todo(
            conn, "acc1", co_urgent["company_id"], title="回复小周15箱灯具英国海运报价", kind="reply_inquiry", due_date="2026-12-21", contact_id="c_urgent_b"
        )

        # Also seed a 0-message company for `商家-未回复陈总` (`c_remark_silent`) to verify startup repair does NOT delete explicit `商家-` remarked contacts
        co_silent_rem = create_company(conn, "acc1", "商家-未回复陈总", name_confirmed=False, primary_contact_id="c_remark_silent", stage="新建联")
        conn.commit()

        # Verify silent `@mentioned` merchant in docking group enters effective communications
        eff_map = collect_effective_communications(conn, "acc1")
        assert "c_dock_at_silent" in eff_map

        repair_ungrounded_company_cargo_and_shipments(conn)
        assert any(c["company_id"] == co_silent_rem["company_id"] for c in list_companies(conn, "acc1")["items"])
        conn.commit()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1) Both merge-suggestion `accept` calls succeed with 200 OK (zero 409 Conflict!)
        r_m1 = client.post(
            f"/api/v2/companies/{co_passion['company_id']}/merge-suggestions/wxid_o0tzl03ei2k022/resolve",
            json={"account_id": "acc1", "action": "accept"},
        )
        assert r_m1.status_code == 200, r_m1.text
        r_m2 = client.post(
            f"/api/v2/companies/{co_passion['company_id']}/merge-suggestions/wxid_7oqoipt1mz7822/resolve",
            json={"account_id": "acc1", "action": "accept"},
        )
        assert r_m2.status_code == 200, r_m2.text
        assert {c["contact_id"] for c in r_m2.json()["contacts"]} == {
            "c_passion",
            "wxid_o0tzl03ei2k022",
            "wxid_7oqoipt1mz7822",
        }

        # 2A) Bind `c_huikong` into `co_shengtu`, then unbind `c_huikong` -> `绘空事_` 1-person company & its open todo MUST be restored!
        r_bind_hk = client.post(
            f"/api/v2/companies/{co_shengtu['company_id']}/contacts",
            json={"account_id": "acc1", "contact_id": "c_huikong"},
        )
        assert r_bind_hk.status_code == 200
        r_unbind_hk = client.delete(
            f"/api/v2/companies/{co_shengtu['company_id']}/contacts/c_huikong",
            params={"account_id": "acc1"},
        )
        assert r_unbind_hk.status_code == 200
        assert not r_unbind_hk.json().get("company_deleted")

        with closing(open_db(db_path)) as conn:
            all_cos = list_companies(conn, "acc1")["items"]
            hk_co = next((c for c in all_cos if c["primary_contact_id"] == "c_huikong"), None)
            assert hk_co is not None, "Unbinding from multi-contact company MUST restore 1-person company!"
            hk_det = get_company_detail(conn, "acc1", hk_co["company_id"])
            hk_open = [t for t in hk_det["todos"] if t["status"] == "open"]
            assert len(hk_open) == 1
            assert "绘空事_" in hk_open[0]["title"]

        # 2B) Bind `c_urgent_b` into `co_host2`, then unbind -> BOTH `c_urgent_b` (`reply_inquiry`) AND `co_host2` (`icebreak`) have open todos!
        assert client.post(
            f"/api/v2/companies/{co_host2['company_id']}/contacts",
            json={"account_id": "acc1", "contact_id": "c_urgent_b"},
        ).status_code == 200
        assert client.delete(
            f"/api/v2/companies/{co_host2['company_id']}/contacts/c_urgent_b",
            params={"account_id": "acc1"},
        ).status_code == 200

        with closing(open_db(db_path)) as conn:
            feed_titles = [t["title"] for t in list_todos_feed(conn, "acc1")["items"]]
            assert any("回复小周15箱灯具英国海运报价" in t for t in feed_titles)
            assert any("破冰了解张总欧区备货计划" in t for t in feed_titles)

        # 3) `GET /api/v2/contacts/directory?direct_only=true` includes BOTH `商家-未回复陈总` and `@赛凌王总` (not hidden as lurkers!)
        r_dir = client.get("/api/v2/contacts/directory", params={"account_id": "acc1", "direct_only": "true"})
        assert r_dir.status_code == 200
        visible_cids = {it["contact_id"] for it in r_dir.json()["items"]}
        assert "c_remark_silent" in visible_cids
        assert "c_dock_at_silent" in visible_cids
