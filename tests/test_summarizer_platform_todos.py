"""Tests for platform-scoped AI todo rules, dynamic stale-suggestion sweep, and watermark stage lock / paused wake / invalid mute."""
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


def test_prompt_enforces_platform_boundary_and_provider_reply_exclusion():
    assert CURRENT_ANALYSIS_VERSION == 2
    for required in ("服务商", "平台同事", "严禁生成待办", "海运", "班列", "卡航", "EU-FH"):
        assert required in SUMMARIZE_PROMPT


def test_ai_refresh_records_intent_quietly_without_instant_todo_and_sweeps_resolved_suggestions(tmp_path):
    conn = open_db(tmp_path / "sum.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")

    # Pre-seed:
    # 1) an outdated unconfirmed AI suggestion (quote already answered by provider!)
    # 2) a user-confirmed 'open' todo
    # 3) a user-dismissed todo pointing to message m10
    conn.executemany(
        """
        INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, evidence_msg_id, dedupe_key)
        VALUES (?, 'acc1', 'm1', ?, ?, 'ai', ?, ?)
        """,
        [
            ("td_old_quote", "提供英国和德国卡航报价及截单时间", "suggested", "m10", "ai|m10|oldquote1234"),
            ("td_user_open", "跟进上周大货计划", "open", None, "ai|none|openkeep1234"),
            ("td_dismissed", "已忽略的历史报价待办", "dismissed", "m10", "ai|m10|dismissed123"),
            ("td_patrol", "催服务商响应：测试巡检待办保留", "suggested", "m12", "provider_timeout:m12"),
        ],
    )
    conn.commit()

    seen_user_prompts: list[str] = []

    async def fake_caller(_conn, _acc, _creds, _sys, user_msg, **_kw):
        seen_user_prompts.append(user_msg)
        return {
            "has_business_update": True,
            "stage": "询价中",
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
                    # Attempt to resurrect a rephrased todo on already-dismissed evidence m10!
                    "title": "再次发送报价单给客户",
                    "due_date": "",
                    "evidence_msg_id": "m10",
                },
            ],
        }

    card = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=fake_caller))
    assert card["analysis_version"] == 2
    assert "服务商: 现在德国DDP的价格是14.5元/kg" in seen_user_prompts[0]
    assert "跟进上周大货计划" in seen_user_prompts[0]

    # 1) Fresh unverified_intent saved quietly WITHOUT instant verify_intent:* todo!
    intents = conn.execute("SELECT order_status, channel FROM merchant_demand_entries WHERE contact_id='m1'").fetchall()
    assert len(intents) == 1 and intents[0]["order_status"] == "unverified_intent"
    assert not conn.execute("SELECT 1 FROM merchant_todos WHERE dedupe_key LIKE 'verify_intent:%'").fetchone()

    # 2) Stale 'td_old_quote' swept away; 'td_user_open' & 'td_patrol' kept; 'm10' dismissed NOT resurrected; new 'm12' policy todo added!
    rows = conn.execute("SELECT title, status, dedupe_key FROM merchant_todos WHERE contact_id='m1'").fetchall()
    by_status = {(r["title"], r["status"]) for r in rows}
    assert ("提供英国和德国卡航报价及截单时间", "suggested") not in by_status
    assert ("再次发送报价单给客户", "suggested") not in by_status
    assert ("跟进上周大货计划", "open") in by_status
    assert ("催服务商响应：测试巡检待办保留", "suggested") in by_status
    assert ("确认平台下单减附加费2元/kg政策", "suggested") in by_status
    conn.close()


def test_stage_lock_holds_on_same_watermark_unlocks_on_new_message_wakes_paused_and_mutes_invalid(tmp_path):
    conn = open_db(tmp_path / "lock.sqlite3")
    migrate(conn)
    _seed(conn)
    key = ContactKey(account_id="acc1", contact_id="m1")

    # 1. Manually locked at '需求沟通' on current watermark 'm12' -> force refresh with NO new messages holds '需求沟通'
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, last_analyzed_msg_id) "
        "VALUES ('acc1', 'm1', '需求沟通', 1, 'm12')"
    )
    conn.commit()

    async def caller_advance(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "方案对接",
            "summary": "推进方案",
            "evidence_msg_ids": ["m12"],
            "suggested_todos": [{"title": "确认平台补贴方案", "evidence_msg_id": "m12"}],
        }

    card_same = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=caller_advance))
    assert card_same["stage"] == "需求沟通"
    assert card_same["stage_locked"] in (1, True)

    # 2. Now a NEW message m13 arrives -> stage_locked automatically unlocks and advances to '方案对接'!
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm13', 'g1@chatroom', 'm1', '2026-12-09T09:00:00Z', 'text', '好的，按这个方案下周发200箱', 'r1', '{}')"
    )
    conn.commit()
    card_new = asyncio.run(refresh_merchant_card(conn, key, None, force=False, caller=caller_advance))
    assert card_new["stage"] == "方案对接"
    assert card_new["stage_locked"] in (0, False)

    # 3. User sets merchant to '暂缓' at watermark 'm13'; normal business chat m14 arrives -> stays silent '暂缓' with 0 new suggested todos!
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

    # 4. New EU-FH platform order m15 arrives -> auto-wakes paused merchant to '备货中'
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm15', 'g1@chatroom', 'm1', '2026-12-10T04:00:00Z', 'text', '平台新单 EU-FH261210777 走海运', 'r1', '{}')"
    )
    conn.commit()
    card_woken = asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=caller_advance))
    assert card_woken["stage"] == "备货中"
    assert card_woken["stage_locked"] in (0, False)
    conn.close()
