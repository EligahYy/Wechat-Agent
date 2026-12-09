"""Unit tests for v2 simplified merchant cards, follow-up state management, and summarizer."""
import asyncio
import json
from datetime import date, datetime, timezone

from wechat_agent.api.v2_workspace import compute_follow_up_priority
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db
from wechat_agent.v2.context_loader import format_transcript, load_merchant_context
from wechat_agent.v2.summarizer import extract_json, refresh_merchant_card


def _seed_base(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'wxid_self', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'wxid_m1', '欧洲灯具张总', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'wxid_m2', '德国五金李总', 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'room_eu@chatroom', 'group', '欧区半托大群')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'room_eu@chatroom', 'wxid_m1')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'room_eu@chatroom', 'wxid_m2')")
    conn.commit()


def test_schema_27_and_group_10min_window(tmp_path):
    conn = open_db(tmp_path / "test.sqlite3")
    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION
    cols = {row[1] for row in conn.execute("PRAGMA table_info(merchant_cards)")}
    assert {"next_follow_up_at", "next_action", "last_followed_at"}.issubset(cols)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "follow_up_logs" in tables
    _seed_base(conn)

    # 商家1在群里提问，我方3分钟后未点引用直接回复报价 -> 应归属商家1
    # 随后商家2插话，我方回复商家2 -> 不应归属商家1
    msgs = [
        ("m1", "wxid_m1", "2026-12-01T10:00:00Z", "text", "英国海派12方怎么报价？", None),
        ("m2", "wxid_self", "2026-12-01T10:03:00Z", "text", "英国海派9.5/kg，本周五截单", None),
        ("m3", "wxid_m1", "2026-12-01T10:05:00Z", "file", "", None),
        ("m4", "wxid_m2", "2026-12-01T10:06:00Z", "text", "德国空派多少钱？", None),
        ("m5", "wxid_self", "2026-12-01T10:07:00Z", "text", "德国空派38/kg", None),
    ]
    for mid, sender, ts, kind, body, reply_to in msgs:
        conn.execute(
            "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,reply_to,source_revision,raw_json) "
            "VALUES ('acc1',?,'room_eu@chatroom',?,?,?,?,?,'r1','{}')",
            (mid, sender, ts, kind, body, reply_to),
        )
    conn.execute(
        "INSERT INTO attachments(account_id,attachment_id,message_id,mime,local_path) "
        "VALUES ('acc1','att1','m3','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','/tmp/装箱单.xlsx')"
    )
    conn.commit()

    ctx = load_merchant_context(
        conn,
        ContactKey(account_id="acc1", contact_id="wxid_m1"),
        now=datetime(2026, 12, 1, 15, 5, tzinfo=timezone.utc),
    )
    assert [line.message_id for line in ctx.lines] == ["m1", "m2", "m3"]
    assert "装箱单.xlsx" in ctx.lines[2].text
    assert ctx.awaiting_reply is True
    assert ctx.silent_hours == 5.0
    assert "英国海派9.5/kg" in format_transcript(ctx.lines)
    conn.close()


def test_summarizer_stage_lock_preserves_follow_up_plan(tmp_path):
    conn = open_db(tmp_path / "test2.sqlite3")
    migrate(conn)
    _seed_base(conn)
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','m10','room_eu@chatroom','wxid_m1','2026-12-01T10:00:00Z','text','海运太慢了，怕赶不上圣诞','r1','{}')"
    )
    # 人工锁定阶段为“方案对接”并写入人工备注与排期
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,stage_locked,manual_note,next_follow_up_at,next_action) "
        "VALUES ('acc1','wxid_m1','方案对接',1,'老客户，重点跟进','2026-12-10','核对德国快船截单')"
    )
    conn.commit()

    async def fake_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "stage": "暂缓",  # 应被 stage_locked=1 拦截
            "goods_summary": "圣诞灯具",
            "route_quote": "英国海派",
            "blocker": "嫌海运慢怕赶不上圣诞",
            "summary": "商家担心海运时效，可推空派或快船拼箱",
            "evidence_msg_ids": ["m10", "fake_hallucinated_id"],
        }

    key = ContactKey(account_id="acc1", contact_id="wxid_m1")
    card = asyncio.run(refresh_merchant_card(conn, key, None, caller=fake_caller))
    assert card["stage"] == "方案对接"
    assert card["manual_note"] == "老客户，重点跟进"
    assert card["next_follow_up_at"] == "2026-12-10"
    assert card["next_action"] == "核对德国快船截单"
    assert card["blocker"] == "嫌海运慢怕赶不上圣诞"
    assert json.loads(card["evidence_msg_ids"]) == ["m10"]
    assert extract_json('```json\n{"ok": 1}\n```') == {"ok": 1}
    conn.close()


def test_follow_up_priority_with_due_and_snooze():
    today = date(2026, 12, 8)
    # 已逾期应排最前（P0）
    p_overdue, badge_overdue, sort_overdue = compute_follow_up_priority(
        stage="询价中", awaiting_reply=False, silent_hours=80.0,
        has_messages=True, next_follow_up_at="2026-12-06", today=today,
    )
    assert p_overdue == 0 and "已逾期 2天" in badge_overdue

    # 今日到期也是 P0，排在逾期之后
    p_today, badge_today, sort_today = compute_follow_up_priority(
        stage="询价中", awaiting_reply=False, silent_hours=80.0,
        has_messages=True, next_follow_up_at="2026-12-08", today=today,
    )
    assert p_today == 0 and badge_today == "今日必跟"
    assert sort_overdue < sort_today

    # 排期到未来 3 天后（且没有 72h 内新待回复消息），应自动延后出今日紧急队列
    p_future, badge_future, _ = compute_follow_up_priority(
        stage="询价中", awaiting_reply=False, silent_hours=80.0,
        has_messages=True, next_follow_up_at="2026-12-11", today=today,
    )
    assert p_future == 4 and badge_future == "3天后跟进"

    # 暂缓/无效即使有排期也保持沉底
    p_paused, _, _ = compute_follow_up_priority(
        stage="暂缓", awaiting_reply=True, silent_hours=2.0,
        has_messages=True, next_follow_up_at="2026-12-01", today=today,
    )
    assert p_paused == 5
