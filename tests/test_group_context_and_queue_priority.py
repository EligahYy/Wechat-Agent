"""Tests for dedicated 3-party group provider context (including overnight replies) and 5-bucket todo status."""
from datetime import date, datetime, timezone

from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.context_loader import batch_merchant_signals, format_transcript, load_merchant_context


def test_dedicated_group_includes_overnight_provider_reply_while_multimerchant_group_isolates(tmp_path):
    conn = open_db(tmp_path / "grp.sqlite3")
    migrate(conn)
    acct = "acc1"
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Me')", (acct,))
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES (?, ?, ?, ?, ?)",
        [
            (acct, "self1", "我方产品", 1, "unknown"),
            (acct, "m1", "聚.", 0, "merchant"),
            (acct, "m2", "另一位卖家", 0, "merchant"),
            (acct, "prov1", "服务商F", 0, "provider"),
            (acct, "plat1", "平台运营小二", 0, "platform"),
        ],
    )
    # 1. Dedicated 1-merchant 3-party group (like 跨境通&喜盈甄选 对接群-ZZ)
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'room_ded@chatroom', 'group', '对接专群')",
        (acct,),
    )
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, 'room_ded@chatroom', ?)",
        [(acct, cid) for cid in ("self1", "m1", "prov1", "plat1")],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES (?, ?, 'room_ded@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            # Merchant asks at 21:30 UTC-equiv, provider replies 12 hours later next morning!
            (acct, "d1", "m1", "2026-12-08T13:30:00Z", "看看什么价格"),
            (acct, "d2", "prov1", "2026-12-09T01:35:00Z", "现在德国DDP的价格是14.5元/kg，英国16元/kg"),
            (acct, "d3", "plat1", "2026-12-09T01:40:00Z", "现在14.5可以走"),
        ],
    )

    # 2. Shared multi-merchant group (2 merchants: m1 and m2)
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'room_mix@chatroom', 'group', '欧区大群')",
        (acct,),
    )
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, 'room_mix@chatroom', ?)",
        [(acct, cid) for cid in ("self1", "m1", "m2", "prov1")],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES (?, ?, 'room_mix@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            (acct, "s1", "m2", "2026-12-09T02:00:00Z", "波兰班列多少钱？"),
            (acct, "s2", "prov1", "2026-12-09T02:05:00Z", "波兰班列12元/kg"),
        ],
    )
    conn.commit()

    now = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)
    ctx = load_merchant_context(conn, ContactKey(account_id=acct, contact_id="m1"), now=now)
    ids = [line.message_id for line in ctx.lines]
    assert ids == ["d1", "d2", "d3"]
    labels = {line.message_id: line.sender_label for line in ctx.lines}
    assert labels["d2"] == "服务商"
    assert labels["d3"] == "平台同事"
    assert ctx.awaiting_reply is False
    assert "服务商: 现在德国DDP的价格是14.5元/kg" in format_transcript(ctx.lines, today=date(2026, 12, 9))

    sigs = batch_merchant_signals(conn, acct, {"m1", "m2"}, now=now)
    assert sigs["m1"].awaiting_reply is False
    assert sigs["m1"].private_awaiting_reply is False
    assert sigs["m2"].awaiting_reply is False
    conn.close()


def test_private_vs_group_awaiting_signal_split(tmp_path):
    conn = open_db(tmp_path / "sig.sqlite3")
    migrate(conn)
    acct = "acc1"
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES (?, 'Me')", (acct,))
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES (?, ?, ?, ?, ?)",
        [
            (acct, "self1", "Me", 1, "unknown"),
            (acct, "m_grp", "群商家", 0, "merchant"),
            (acct, "m_priv", "私聊商家", 0, "merchant"),
        ],
    )
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'g1@chatroom', 'group', '专群')", (acct,))
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, 'g1@chatroom', 'm_grp')", (acct,))
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES (?, 'gm1', 'g1@chatroom', 'm_grp', '2026-12-09T02:00:00Z', 'text', '水单已发财务', 'r1', '{}')",
        (acct,),
    )

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES (?, 'm_priv', 'private', '私聊商家')", (acct,))
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES (?, 'm_priv', 'm_priv')", (acct,))
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES (?, 'pm1', 'm_priv', 'm_priv', '2026-12-09T02:00:00Z', 'text', '德国卡航怎么发？', 'r1', '{}')",
        (acct,),
    )
    conn.commit()

    sigs = batch_merchant_signals(conn, acct, {"m_grp", "m_priv"}, now=datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc))
    assert sigs["m_grp"].awaiting_reply is True
    assert sigs["m_grp"].private_awaiting_reply is False
    assert sigs["m_priv"].awaiting_reply is True
    assert sigs["m_priv"].private_awaiting_reply is True
    conn.close()


def test_five_bucket_follow_up_status_aligns_strictly_with_todo_lifecycle():
    from wechat_agent.v2.follow_up_rules import compute_follow_up_priority, compute_follow_up_status

    today = date(2026, 12, 10)

    # 1. Group-only unconverted merchant spoke last, no todos -> normal (NOT todo!); ordered stage -> ordered
    p_grp, badge_grp, _ = compute_follow_up_priority(
        stage="报价促单",
        awaiting_reply=True,
        private_awaiting_reply=False,
        silent_hours=3.0,
        has_messages=True,
        today=today,
    )
    assert p_grp == 3
    assert "活跃" in badge_grp
    assert compute_follow_up_status(stage="报价促单", priority=p_grp, today=today) == "normal"
    p_ord, _, _ = compute_follow_up_priority(
        stage="已下单",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=3.0,
        has_messages=True,
        today=today,
    )
    assert compute_follow_up_status(stage="已下单", priority=p_ord, today=today) == "ordered"

    # 2. Private chat merchant spoke last -> todo ("私聊待回")
    p_priv, badge_priv, _ = compute_follow_up_priority(
        stage="报价促单",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=2.0,
        has_messages=True,
        today=today,
    )
    assert p_priv == 0
    assert "私聊待回" in badge_priv
    assert compute_follow_up_status(stage="报价促单", priority=p_priv, today=today) == "todo"

    # 3. Direct-open AI immediate todo enters todo bucket with 'AI待办' badge
    p_ai_open, badge_ai_open, _ = compute_follow_up_priority(
        stage="报价促单",
        awaiting_reply=False,
        private_awaiting_reply=False,
        silent_hours=8.0,
        has_messages=True,
        open_todo_count=1,
        has_immediate_todo=True,
        has_manual_immediate_todo=False,
        today=today,
    )
    assert p_ai_open == 0
    assert badge_ai_open == "AI待办 1项"
    assert compute_follow_up_status(stage="报价促单", priority=p_ai_open, today=today) == "todo"

    # Unverified intent without a suggested todo stays normal until 48h patrol creates a suggested todo
    p_intent, _badge_intent, _ = compute_follow_up_priority(
        stage="报价促单",
        awaiting_reply=False,
        private_awaiting_reply=False,
        silent_hours=12.0,
        has_messages=True,
        unverified_intent_count=1,
        today=today,
    )
    assert p_intent == 3
    assert compute_follow_up_status(stage="报价促单", priority=p_intent, today=today) == "normal"

    # 4. Scheduled future open todo with no suggestions -> scheduled
    p_sched, badge_sched, _ = compute_follow_up_priority(
        stage="需求沟通",
        awaiting_reply=False,
        private_awaiting_reply=False,
        silent_hours=10.0,
        has_messages=True,
        next_follow_up_at="2026-12-15",
        open_todo_count=1,
        today=today,
    )
    assert p_sched == 4
    assert badge_sched == "5天后跟进"
    assert compute_follow_up_status(stage="需求沟通", priority=p_sched, next_follow_up_at="2026-12-15", today=today) == "scheduled"

    # 5. Paused ("暂缓") and legacy "无效" both stay silently archived until manual reactivate or new EU-FH order
    p_pause, badge_pause, _ = compute_follow_up_priority(
        stage="暂缓",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=1.0,
        has_messages=True,
        suggested_todo_count=1,
        today=today,
    )
    assert p_pause == 5
    assert badge_pause == "已暂缓"
    assert compute_follow_up_status(stage="暂缓", priority=p_pause, today=today) == "archived"

    p_invalid, _, _ = compute_follow_up_priority(
        stage="无效",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=1.0,
        has_messages=True,
        suggested_todo_count=2,
        open_todo_count=1,
        has_immediate_todo=True,
        today=today,
    )
    assert p_invalid == 5
    assert compute_follow_up_status(stage="无效", priority=p_invalid, today=today) == "archived"
