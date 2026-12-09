"""Tests for v2 context_loader bot filtering, group isolation, and substantive content flag."""
from datetime import date, datetime, timezone

from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.context_loader import format_transcript, load_merchant_context


def test_group_filters_bots_unknowns_and_unrelated_provider_messages(tmp_path):
    conn = open_db(tmp_path / "ctx.db")
    migrate(conn)
    acct = "acct-1"
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES(?, 'Me')", (acct,))
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES(?, ?, ?, ?, ?)",
        [
            (acct, "self-1", "我方销售", 1, "unknown"),
            (acct, "m-1", "德国收纳王总", 0, "merchant"),
            (acct, "bot-1", "荣达AI客服（发面单）", 0, "provider"),
            (acct, "prov-1", "货代客服小李", 0, "provider"),
            (acct, "unk-1", "群里未识别路人", 0, "unknown"),
        ],
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES(?, 'grp-1', 'group', '欧区头程群')",
        (acct,),
    )
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES(?, 'grp-1', ?)",
        [(acct, cid) for cid in ("self-1", "m-1", "bot-1", "prov-1", "unk-1")],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES(?, ?, 'grp-1', ?, ?, 'text', ?, '1', '{}')",
        [
            (acct, "msg-1", "m-1", "2026-12-09T01:00:00Z", "下周有5方货要发德国海外仓，海卡怎么报？"),
            (acct, "msg-2", "bot-1", "2026-12-09T01:01:00Z", "自动播报：面单已生成 SF123456"),
            (acct, "msg-3", "unk-1", "2026-12-09T01:02:00Z", "我这边还有一批美国玩具要发"),
            (acct, "msg-4", "prov-1", "2026-12-09T01:03:00Z", "尾程退件面单已处理完毕"),
            (acct, "msg-5", "self-1", "2026-12-09T01:04:00Z", "王总，德国海卡这周截单周四，我发您报价表"),
        ],
    )
    conn.commit()

    ctx = load_merchant_context(
        conn,
        ContactKey(account_id=acct, contact_id="m-1"),
        now=datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc),
    )
    kept_ids = [line.message_id for line in ctx.lines]
    assert kept_ids == ["msg-1", "msg-5"]
    assert ctx.has_substantive_content is True

    transcript = format_transcript(ctx.lines, today=date(2026, 12, 9))
    assert "当前日期：2026-12-09" in transcript
    assert "msg-1" in transcript and "msg-5" in transcript
    conn.close()


def test_only_closing_acks_sets_has_substantive_content_false(tmp_path):
    conn = open_db(tmp_path / "ack.db")
    migrate(conn)
    acct = "acct-1"
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES(?, 'Me')", (acct,))
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES(?, ?, ?, ?, ?)",
        [(acct, "self-1", "Me", 1, "unknown"), (acct, "m-1", "商家A", 0, "merchant")],
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES(?, 'dm-1', 'private', 'DM')",
        (acct,),
    )
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES(?, 'dm-1', ?)",
        [(acct, "self-1"), (acct, "m-1")],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES(?, ?, 'dm-1', ?, ?, 'text', ?, '1', '{}')",
        [
            (acct, "m1", "self-1", "2026-12-09T01:00:00Z", "好的"),
            (acct, "m2", "m-1", "2026-12-09T01:01:00Z", "收到谢谢🙏"),
        ],
    )
    conn.commit()

    ctx = load_merchant_context(conn, ContactKey(account_id=acct, contact_id="m-1"))
    assert len(ctx.lines) == 2
    assert ctx.has_substantive_content is False
    conn.close()
