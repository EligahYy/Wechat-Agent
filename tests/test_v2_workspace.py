"""Unit & API integration tests for v2 merchant cards, batch signals, follow-up state, and summarizer."""
import asyncio
import json
from datetime import date, datetime, timezone

import pytest

from wechat_agent.api.v2_workspace import compute_follow_up_priority
from wechat_agent.model.contracts import ModelCallError
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db
from wechat_agent.v2.context_loader import batch_merchant_signals, format_transcript, load_merchant_context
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


def test_schema_28_triggers_removed_and_group_10min_window(tmp_path):
    conn = open_db(tmp_path / "test.sqlite3")
    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION
    assert SCHEMA_VERSION >= 28

    cols = {row[1] for row in conn.execute("PRAGMA table_info(merchant_cards)")}
    assert {"next_follow_up_at", "next_action", "last_followed_at"}.issubset(cols)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "follow_up_logs" in tables
    triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"agent_message_created", "agent_message_changed", "agent_message_deleted", "agent_attachment_created"}.isdisjoint(triggers)
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_merchant_cards_follow_up" in indexes

    _seed_base(conn)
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
    assert conn.execute("SELECT COUNT(*) FROM archive_changes").fetchone()[0] == 0

    now = datetime(2026, 12, 1, 15, 5, tzinfo=timezone.utc)
    ctx = load_merchant_context(conn, ContactKey(account_id="acc1", contact_id="wxid_m1"), now=now)
    assert [line.message_id for line in ctx.lines] == ["m1", "m2", "m3"]
    assert "装箱单.xlsx" in ctx.lines[2].text
    assert ctx.awaiting_reply is True
    assert ctx.silent_hours == 5.0
    assert "英国海派9.5/kg" in format_transcript(ctx.lines)

    signals = batch_merchant_signals(conn, "acc1", {"wxid_m1", "wxid_m2"}, now=now)
    assert signals["wxid_m1"].awaiting_reply is True
    assert signals["wxid_m1"].silent_hours == 5.0
    assert signals["wxid_m2"].awaiting_reply is False
    conn.close()


def test_summarizer_stage_lock_and_validation_error(tmp_path):
    conn = open_db(tmp_path / "test2.sqlite3")
    migrate(conn)
    _seed_base(conn)
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','m10','room_eu@chatroom','wxid_m1','2026-12-01T10:00:00Z','text','海运太慢了，怕赶不上圣诞','r1','{}')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,stage_locked,manual_note,next_follow_up_at,next_action) "
        "VALUES ('acc1','wxid_m1','报价促单',1,'老客户，重点跟进','2026-12-10','核对德国快船截单')"
    )
    conn.commit()

    async def fake_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "stage": "暂缓",
            "goods_summary": "圣诞灯具",
            "route_quote": "英国海派",
            "blocker": "嫌海运慢怕赶不上圣诞",
            "summary": "商家担心海运时效，可推空派或快船拼箱",
            "evidence_msg_ids": ["m10", "fake_hallucinated_id"],
        }

    key = ContactKey(account_id="acc1", contact_id="wxid_m1")
    card = asyncio.run(refresh_merchant_card(conn, key, None, caller=fake_caller))
    assert card["stage"] == "报价促单"
    assert card["manual_note"] == "老客户，重点跟进"
    assert card["next_follow_up_at"] == "2026-12-10"
    assert card["next_action"] == "核对德国快船截单"
    assert json.loads(card["evidence_msg_ids"]) == ["m10"]
    assert extract_json('```json\n{"ok": 1}\n```') == {"ok": 1}

    async def bad_shape_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        return {"stage": "报价促单", "evidence_msg_ids": "not-a-list"}

    with pytest.raises(ModelCallError) as exc_info:
        asyncio.run(refresh_merchant_card(conn, key, None, caller=bad_shape_caller, force=True))
    assert exc_info.value.code == "output_invalid"
    conn.close()


def test_follow_up_priority_with_due_snooze_and_check_in():
    today = date(2026, 12, 8)
    p_overdue, badge_overdue, sort_overdue = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=False, silent_hours=80.0,
        has_messages=True, next_follow_up_at="2026-12-06", today=today,
    )
    assert p_overdue == 0 and "已逾期 2天" in badge_overdue

    p_today, badge_today, sort_today = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=False, silent_hours=80.0,
        has_messages=True, next_follow_up_at="2026-12-08", today=today,
    )
    assert p_today == 0 and badge_today == "今日待办"
    assert sort_overdue < sort_today

    # 商家刚发消息但人工已打卡跟进并延后 3 天 -> 应移出 P0
    p_snoozed, badge_snoozed, _ = compute_follow_up_priority(
        stage="报价促单",
        awaiting_reply=True,
        silent_hours=2.0,
        has_messages=True,
        next_follow_up_at="2026-12-11",
        last_message_at="2026-12-08T08:00:00Z",
        last_followed_at="2026-12-08T09:00:00Z",
        today=today,
    )
    assert p_snoozed == 4 and badge_snoozed == "3天后跟进"

    p_paused, _, _ = compute_follow_up_priority(
        stage="暂缓", awaiting_reply=True, silent_hours=2.0,
        has_messages=True, next_follow_up_at="2026-12-01", today=today,
    )
    assert p_paused == 5


def test_v2_api_end_to_end_and_sync_operation(client):
    from wechat_agent.storage.db import open_existing_db

    with open_existing_db(client.app.state.database_path) as conn:
        _seed_base(conn)
        conn.execute(
            "INSERT INTO settings(account_id, name, value_json, version) VALUES ('acc1', 'preferences', '{}', 1)"
        )
        conn.commit()

    # 1. 不存在的联系人应返回 404 而非 500
    missing = client.patch(
        "/api/v2/merchants/not_exists",
        json={"account_id": "acc1", "stage": "报价促单"},
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "contact_not_found"

    # 2. 阶段变更自动写入 follow_up_logs
    patched = client.patch(
        "/api/v2/merchants/wxid_m1",
        json={"account_id": "acc1", "stage": "报价促单", "next_action": "确认德国海派报价"},
    )
    assert patched.status_code == 200
    assert patched.json()["stage"] == "报价促单"
    assert patched.json()["stage_locked"] is True

    # 3. 跟进打卡写入流水并更新排期
    checked = client.post(
        "/api/v2/merchants/wxid_m1/follow-up",
        json={
            "account_id": "acc1",
            "note": "已电话沟通，周四核对装箱单",
            "next_follow_up_at": "2099-12-31",
            "next_action": "核对装箱单",
        },
    )
    assert checked.status_code == 200
    assert checked.json()["log"]["action_type"] == "check_in"
    assert checked.json()["card"]["next_follow_up_at"] == "2099-12-31"

    logs = client.get("/api/v2/merchants/wxid_m1/logs", params={"account_id": "acc1"})
    assert logs.status_code == 200
    assert [item["action_type"] for item in logs.json()["items"]] == ["check_in", "stage_change"]

    # 4. 列表接口正常返回且包含 due_count
    listed = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "all"})
    assert listed.status_code == 200
    body = listed.json()
    assert "due_count" in body
    assert body["funnel_counts"]["报价促单"] == 1


def test_v2_merchants_returns_evidence_snippets(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import create_app
    from wechat_agent.config import Settings
    from wechat_agent.storage.db import migrate, open_db

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES('acct-1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES('acct-1', 'self-1', 'Me', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES('acct-1', 'm-1', '德国商家', 0, 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES('acct-1', 'dm-1', 'private', 'DM')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES('acct-1', 'dm-1', ?)",
        [("self-1",), ("m-1",)],
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES('acct-1', 'ev-1', 'dm-1', 'm-1', '2026-12-09T01:00:00Z', 'text', '下周发5方到德国仓', '1', '{}')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, evidence_msg_ids, updated_at) "
        "VALUES('acct-1', 'm-1', '报价促单', '准备发5方德国仓', '[\"ev-1\", \"missing-id\"]', '2026-12-09T01:05:00Z')"
    )
    conn.commit()
    conn.close()

    client = TestClient(create_app(Settings(data_dir=tmp_path)))
    resp = client.get("/api/v2/merchants", params={"account_id": "acct-1", "stage": "everything"})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    snippets = items[0]["evidence_snippets"]
    assert len(snippets) == 1
    assert snippets[0]["message_id"] == "ev-1"
    assert snippets[0]["sender_label"] == "商家"
    assert "德国仓" in snippets[0]["text"]
