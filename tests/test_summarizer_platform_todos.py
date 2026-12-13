"""Tests for platform-scoped direct-open AI todo rules (max 1 per merchant, ordered-stage silence),
dynamic stale-AI-todo sweep, icebreak auto-clear, and watermark stage lock / paused wake.
"""
import asyncio

from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.summarizer import CURRENT_ANALYSIS_VERSION, SUMMARIZE_PROMPT, refresh_merchant_card


def _seed(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'self1', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', '聚.', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'prov1', '服务商F', 'provider')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g1@chatroom', 'group', '跨境通&喜盈甄选 对接群-ZZ')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g1@chatroom', ?)",
        [("self1",), ("m1",), ("prov1",)],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g1@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("m10", "m1", "2026-12-09T07:33:00Z", "看看什么价格"),
            ("m11", "prov1", "2026-12-09T07:36:00Z", "现在德国DDP的价格是14.5元/kg，英国16元/kg"),
            ("m12", "m1", "2026-12-09T07:37:00Z", "平台下单减附加2元/kg是么"),
        ],
    )
    conn.commit()


def test_prompt_enforces_platform_boundary_single_todo_cap_and_ordered_exclusion():
    assert CURRENT_ANALYSIS_VERSION == 2
    for required in ("服务商", "平台同事", "严禁生成待办", "海运", "班列", "卡航", "EU-FH", "0~1 条", "已下单"):
        assert required in SUMMARIZE_PROMPT


def test_summarizer_caps_direct_open_llm_todo_at_one_and_sweeps_stale_ai_open_todo(tmp_path):
    conn = open_db(tmp_path / "sum.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")

    # Pre-seed:
    # 1) an outdated direct-open LLM todo ('ai|...') -> MUST be swept on refresh
    # 2) a manual 'open' todo -> MUST be preserved & injected into prompt
    # 3) a user-dismissed todo pointing to message m10 -> MUST block resurrection
    # 4) a patrol 'open' todo ('provider_timeout:...') -> MUST be preserved
    # 5) a completed 'done' AI todo -> MUST be preserved
    conn.executemany(
        """
        INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, evidence_msg_id, dedupe_key)
        VALUES (?, 'acc1', 'm1', ?, ?, ?, ?, ?)
        """,
        [
            ("td_old_quote", "提供英国和德国卡航报价及截单时间", "open", "ai", "m10", "ai|m10|oldquote1234"),
            ("td_manual_open", "跟进上周大货计划", "open", "manual", None, None),
            ("td_dismissed", "已忽略的历史报价待办", "dismissed", "ai", "m10", "ai|m10|dismissed123"),
            ("td_patrol", "催服务商响应：测试巡检待办保留", "open", "ai", "m12", "provider_timeout:m12"),
            ("td_ai_done", "历史已完结AI待办", "done", "ai", "m11", "ai|m11|done123"),
        ],
    )
    conn.commit()

    seen_user_prompts: list[str] = []

    async def fake_caller_two_todos(_conn, _acc, _creds, _sys, user_msg, **_kw):
        seen_user_prompts.append(user_msg)
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "goods_summary": "英国59件、德国68件",
            "route_quote": "服务商已报德国14.5/kg、英国16/kg",
            "blocker": "待确认平台下单减附加费政策",
            "summary": "服务商已报价，商家追问平台下单减2元/kg政策",
            "evidence_msg_ids": ["m11", "m12"],
            "demand_entries": [
                {
                    "event_date": "2026-12-09",
                    "category": "备货意向",
                    "order_no": "",
                    "channel": "卡航",
                    "summary": "英国59件/2.01CBM，德国68件/2.31CBM",
                    "evidence_msg_ids": ["m12"],
                }
            ],
            "suggested_todos": [
                {
                    "title": "确认平台下单减附加费2元/kg政策",
                    "due_date": "",
                    "evidence_msg_id": "m12",
                },
                {
                    "title": "第二条多余的AI待办应被截断",
                    "due_date": "",
                    "evidence_msg_id": "m11",
                },
            ],
        }

    card = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=fake_caller_two_todos))
    assert card["analysis_version"] == 2
    assert "服务商: 现在德国DDP的价格是14.5元/kg" in seen_user_prompts[0]
    assert "跟进上周大货计划" in seen_user_prompts[0]
    # Stale ai|* open todo was NOT injected into prompt to self-suppress fresh evaluation
    assert "提供英国和德国卡航报价及截单时间" not in seen_user_prompts[0]

    # 1) Fresh unverified_intent saved quietly WITHOUT instant verify_intent:* todo
    intents = conn.execute("SELECT order_status, channel FROM merchant_demand_entries WHERE contact_id='m1'").fetchall()
    assert len(intents) == 1 and intents[0]["order_status"] == "unverified_intent"
    assert not conn.execute("SELECT 1 FROM merchant_todos WHERE dedupe_key LIKE 'verify_intent:%'").fetchone()

    # 2) Capped at 1 direct-open AI todo; stale 'td_old_quote' swept; manual, patrol & done preserved; 0 'suggested'
    rows = conn.execute("SELECT title, status, source, dedupe_key FROM merchant_todos WHERE contact_id='m1'").fetchall()
    assert not any(r["status"] == "suggested" for r in rows)
    by_title = {r["title"]: (r["status"], r["source"]) for r in rows}
    assert "提供英国和德国卡航报价及截单时间" not in by_title
    assert "第二条多余的AI待办应被截断" not in by_title
    assert by_title["确认平台下单减附加费2元/kg政策"] == ("open", "ai")
    assert by_title["跟进上周大货计划"] == ("open", "manual")
    assert by_title["催服务商响应：测试巡检待办保留"] == ("open", "ai")
    assert by_title["历史已完结AI待办"] == ("done", "ai")

    # 3) Dismissed message m10 cannot be resurrected
    async def fake_caller_dismissed(_conn, _acc, _creds, _sys, _user_msg, **_kw):
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "summary": "测试忽略防复活",
            "evidence_msg_ids": ["m10"],
            "suggested_todos": [{"title": "再次发送报价单给客户", "due_date": "", "evidence_msg_id": "m10"}],
        }

    asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=fake_caller_dismissed))
    titles_after_dis = {
        r["title"]
        for r in conn.execute("SELECT title FROM merchant_todos WHERE contact_id='m1' AND status='open'").fetchall()
    }
    assert "再次发送报价单给客户" not in titles_after_dis
    assert "确认平台下单减附加费2元/kg政策" not in titles_after_dis
    assert titles_after_dis == {"跟进上周大货计划", "催服务商响应：测试巡检待办保留"}
    conn.close()


def test_summarizer_blocks_todos_for_ordered_merchants_while_recording_new_demand_intent(tmp_path):
    conn = open_db(tmp_path / "ord_sum.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")

    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm1', '已下单', 0)")
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', 'm1', ?, 'open', ?, ?)",
        [
            ("td_old_ai", "遗留AI待办应被清除", "ai", "ai|m10|legacy"),
            ("td_keep_man", "人工复购提醒保留", "manual", None),
        ],
    )
    conn.commit()

    async def fake_ordered_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "已下单",
            "goods_summary": "德国二批80箱",
            "summary": "老客沟通第二批德国80箱计划",
            "evidence_msg_ids": ["m12"],
            "demand_entries": [
                {
                    "event_date": "2026-12-09",
                    "category": "备货意向",
                    "order_no": "",
                    "channel": "海运",
                    "summary": "第二批德国80箱海运",
                    "evidence_msg_ids": ["m12"],
                }
            ],
            "suggested_todos": [
                {"title": "不应落库的已下单AI待办", "due_date": "", "evidence_msg_id": "m12"}
            ],
        }

    card = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=fake_ordered_caller))
    assert card["stage"] == "已下单"
    intents = conn.execute("SELECT summary, order_status FROM merchant_demand_entries WHERE contact_id='m1'").fetchall()
    assert len(intents) == 1 and intents[0]["order_status"] == "unverified_intent"

    todos = conn.execute("SELECT todo_id, title, source, status FROM merchant_todos WHERE contact_id='m1'").fetchall()
    assert [(r["todo_id"], r["source"], r["status"]) for r in todos] == [("td_keep_man", "manual", "open")]
    conn.close()


def test_summarizer_clears_open_icebreak_todo_once_stage_advances_past_icebreak(tmp_path):
    conn = open_db(tmp_path / "ice_open.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")

    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm1', '新建联', 0)")
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('td_ice_open', 'acc1', 'm1', '新客破冰：了解欧区头程货品与目的国需求', 'open', 'ai', 'icebreak:m1')"
    )
    conn.commit()

    async def fake_advance(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "需求沟通",
            "summary": "已初步沟通货品",
            "evidence_msg_ids": ["m10"],
            "suggested_todos": [],
        }

    asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=fake_advance))
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1'").fetchone()[0] == 0
    conn.close()


def test_stage_lock_holds_on_same_watermark_unlocks_on_new_message_wakes_paused_and_mutes_invalid(tmp_path):
    conn = open_db(tmp_path / "lock.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")

    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, last_analyzed_msg_id) "
        "VALUES ('acc1', 'm1', '需求沟通', 1, 'm12')"
    )
    conn.commit()

    async def caller_advance(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "summary": "推进方案",
            "evidence_msg_ids": ["m12"],
            "suggested_todos": [{"title": "确认平台补贴方案", "evidence_msg_id": "m12"}],
        }

    card_same = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=caller_advance))
    assert card_same["stage"] == "需求沟通"
    assert card_same["stage_locked"] in (1, True)

    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm13', 'g1@chatroom', 'm1', '2026-12-09T09:00:00Z', 'text', '好的，按这个方案下周发200箱', 'r1', '{}')"
    )
    conn.commit()
    card_new = asyncio.run(refresh_merchant_card(conn, key, None, force=False, caller=caller_advance))
    assert card_new["stage"] == "报价促单"
    assert card_new["stage_locked"] in (0, False)

    conn.execute("UPDATE merchant_cards SET stage='暂缓', stage_locked=1, last_analyzed_msg_id='m13', updated_at='2026-12-10T01:00:00Z' WHERE contact_id='m1'")
    conn.execute("DELETE FROM merchant_todos WHERE contact_id='m1'")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm14', 'g1@chatroom', 'm1', '2026-12-10T02:00:00Z', 'text', '年后开工了，300箱德国海运平台有仓位吗', 'r1', '{}')"
    )
    conn.commit()
    card_muted = asyncio.run(refresh_merchant_card(conn, key, None, force=False, caller=caller_advance))
    assert card_muted["stage"] == "暂缓"
    assert card_muted["stage_locked"] in (1, True)
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1'").fetchone()[0] == 0

    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm15', 'g1@chatroom', 'm1', '2026-12-10T04:00:00Z', 'text', '平台新单 EU-FH261210777 走海运', 'r1', '{}')"
    )
    conn.commit()
    card_woken = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=caller_advance))
    assert card_woken["stage"] == "已下单"
    assert card_woken["stage_locked"] in (0, False)
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1'").fetchone()[0] == 0
    conn.close()


def test_no_business_update_refresh_still_clears_leftover_open_icebreak_when_past_icebreak(tmp_path):
    conn = open_db(tmp_path / "ice_noupd.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm1', '需求沟通', 0)")
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('td_ice_left', 'acc1', 'm1', '新客破冰', 'open', 'ai', 'icebreak:m1')"
    )
    conn.commit()

    async def fake_no_upd(_conn, _acc, _creds, _sys, _user, **_kw):
        return {"has_business_update": False, "stage": "需求沟通", "suggested_todos": []}

    asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=fake_no_upd))
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1'").fetchone()[0] == 0
    conn.close()
