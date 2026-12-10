"""Tests for focus_id timeline navigation across self-sent and context messages."""
import pytest

from wechat_agent.api.messages import read_timeline
from wechat_agent.operations.service import OperationError
from wechat_agent.storage.db import migrate, open_db


def test_read_timeline_focus_id_allows_self_sent_message_and_rejects_unrelated(tmp_path):
    conn = open_db(tmp_path / "focus.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES ('acc1', 'wxid_self', '我', 1, 'unknown')"
    )
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) "
        "VALUES ('acc1', 'm1', '欧洲灯具张总', 'merchant')"
    )
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) "
        "VALUES ('acc1', 'm2', '无关客户', 'merchant')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) "
        "VALUES ('acc1', 'priv_m1', 'private', '欧洲灯具张总')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) "
        "VALUES ('acc1', 'priv_m2', 'private', '无关客户')"
    )
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'priv_m1', 'm1')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'priv_m2', 'm2')")
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','msg_m1','priv_m1','m1','2026-12-09T02:00:00Z','text','德国海派多少钱？','r1','{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','msg_self','priv_m1','wxid_self','2026-12-09T02:05:00Z','text','德国海派 9.8/kg，周五截单','r1','{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','msg_unrelated','priv_m2','m2','2026-12-09T02:10:00Z','text','其他客户消息','r1','{}')"
    )
    conn.commit()

    page = read_timeline(conn, "acc1", "m1", day="2026-12-09", focus_id="msg_self")
    assert any(item["message_id"] == "msg_self" for item in page["items"])

    with pytest.raises(OperationError) as exc_info:
        read_timeline(conn, "acc1", "m1", day="2026-12-09", focus_id="msg_unrelated")
    assert exc_info.value.code == "message_focus_not_found"
    assert exc_info.value.status == 404
    conn.close()


def test_read_timeline_focus_id_in_group_on_day_only_provider_or_buyer_spoke(tmp_path):
    conn = open_db(tmp_path / "group_focus.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, ?, ?)",
        [
            ("wxid_self", "我", 1, "unknown"),
            ("m_target", "德国卖家", 0, "merchant"),
            ("p_forwarder", "顺航货代", 0, "provider"),
            ("m_other", "其他群卖家", 0, "merchant"),
        ],
    )
    # Group 1: merchant spoke on Nov 20, provider replied with EU-FH order on Nov 21 (merchant silent on Nov 21)
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) "
        "VALUES ('acc1', '49353132689@chatroom', 'group', '欧区三方对接群')"
    )
    for cid in ("wxid_self", "m_target", "p_forwarder"):
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', '49353132689@chatroom', ?)",
            (cid,),
        )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, '49353132689@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("wx-cli:49353132689%40chatroom:1001", "m_target", "2026-11-20T10:00:00+08:00", "这批货明天帮我出单"),
            ("wx-cli:49353132689%40chatroom:8789232920872233392", "p_forwarder", "2026-11-21T11:30:00+08:00", "已出单 EU-FH26112100088"),
        ],
    )
    # Group 2: unrelated group where m_target is NOT a member and never spoke
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) "
        "VALUES ('acc1', '99999@chatroom', 'group', '无关群')"
    )
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', '99999@chatroom', 'm_other')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_other_grp', '99999@chatroom', 'm_other', '2026-11-21T11:30:00+08:00', 'text', '无关群消息', 'r1', '{}')"
    )
    conn.commit()

    # Clicking '看原文' on the Nov 21 provider message must succeed (200 OK), NOT 404!
    page = read_timeline(
        conn,
        "acc1",
        "m_target",
        day="2026-11-21",
        focus_id="wx-cli:49353132689%40chatroom:8789232920872233392",
    )
    assert any(
        item["message_id"] == "wx-cli:49353132689%40chatroom:8789232920872233392"
        for item in page["items"]
    )

    # Unrelated group where m_target is neither speaker nor member must still 404
    with pytest.raises(OperationError) as exc_info:
        read_timeline(conn, "acc1", "m_target", day="2026-11-21", focus_id="msg_other_grp")
    assert exc_info.value.status == 404
    conn.close()
