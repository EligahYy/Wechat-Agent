"""Tests for 0-token pre-shipment patrol (48h intent, 6h group provider timeout, new friend icebreak) and single-intent auto-conversion."""
from datetime import datetime, timezone

from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.auto_patrol import admit_private_contacts, run_preshipment_patrol
from wechat_agent.v2.shipment_scanner import backfill_merchant_shipments


def _seed_common(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'self1', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', '德国卖家A', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm2', '英国卖家B', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm_inv', '无效广告号', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'prov1', '服务商小王', 'provider')")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm_inv', '无效', 1)")
    conn.commit()


def test_patrol_creates_verify_todo_after_48h_without_dropping_cross_week_intents_and_skips_invalid(tmp_path):
    conn = open_db(tmp_path / "p1.sqlite3")
    migrate(conn)
    _seed_common(conn)

    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    # 1) 12h old intent -> should NOT trigger yet
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_12h', 'acc1', 'm1', '2026-12-10', '备货意向', '12h前刚提50箱海运', 'ai', 'dk_12h', '', '海运', 'unverified_intent', '2026-12-10T00:00:00Z')
        """
    )
    # 2) 50h old intent -> MUST trigger
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_50h', 'acc1', 'm1', '2026-12-08', '备货意向', '50h前200箱德国卡航', 'ai', 'dk_50h', '', '卡航', 'unverified_intent', '2026-12-08T10:00:00Z')
        """
    )
    # 3) 10-day cross-week unresolved intent on m2 -> MUST ALSO trigger (zero cutoff leak!)
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_10d', 'acc1', 'm2', '2026-11-30', '备货意向', '跨周100箱波兰班列', 'ai', 'dk_10d', '', '班列', 'unverified_intent', '2026-11-30T08:00:00Z')
        """
    )
    # 4) Invalid muted merchant m_inv -> MUST NOT trigger
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_inv', 'acc1', 'm_inv', '2026-12-05', '备货意向', '无效商家意向', 'ai', 'dk_inv', '', '海运', 'unverified_intent', '2026-12-05T08:00:00Z')
        """
    )
    conn.commit()

    res = run_preshipment_patrol(conn, "acc1", now=now)
    assert res["intent_todos_created"] == 2
    dks = {r["dedupe_key"] for r in conn.execute("SELECT dedupe_key FROM merchant_todos WHERE account_id='acc1'").fetchall()}
    assert dks == {"verify_intent:dk_50h", "verify_intent:dk_10d"}

    # Idempotent on second run
    res2 = run_preshipment_patrol(conn, "acc1", now=now)
    assert res2["intent_todos_created"] == 0
    conn.close()


def test_patrol_flags_6h_unanswered_group_freight_inquiry_and_withdraws_on_late_provider_reply(tmp_path):
    conn = open_db(tmp_path / "p2.sqlite3")
    migrate(conn)
    _seed_common(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g1@chatroom', 'group', 'A专群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g1@chatroom', ?)",
        [("self1",), ("m1",), ("prov1",)],
    )
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g2@chatroom', 'group', 'B专群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g2@chatroom', ?)",
        [("self1",), ("m2",), ("prov1",)],
    )

    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, ?, ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("q1", "g1@chatroom", "m1", "2026-12-10T02:00:00Z", "德国卡航最新价格多少？"),
            ("q2", "g2@chatroom", "m2", "2026-12-10T02:00:00Z", "英国海运本周截单时间？"),
        ],
    )
    conn.commit()

    # At 4 hours: not yet 6h -> 0 todos
    r_4h = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert r_4h["provider_timeout_todos_created"] == 0

    # At 6.5 hours: both unanswered -> 2 suggested todos
    r_6h = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc))
    assert r_6h["provider_timeout_todos_created"] == 2

    # User confirms m2's todo as 'open'
    conn.execute("UPDATE merchant_todos SET status='open' WHERE account_id='acc1' AND contact_id='m2'")

    # At 8 hours: provider replies in both groups!
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, ?, 'prov1', '2026-12-10T10:00:00Z', 'text', '已发最新报价与周四截单表', 'r1', '{}')",
        [("ans1", "g1@chatroom"), ("ans2", "g2@chatroom")],
    )
    conn.commit()

    r_8h = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 10, 5, tzinfo=timezone.utc))
    assert r_8h["provider_timeout_todos_withdrawn"] == 1
    remaining = conn.execute("SELECT contact_id, status FROM merchant_todos WHERE account_id='acc1'").fetchall()
    assert [(r["contact_id"], r["status"]) for r in remaining] == [("m2", "open")]
    conn.close()


def test_new_eu_fh_order_auto_converts_single_unverified_intent_and_advances_locked_stage_but_skips_when_multiple(tmp_path):
    conn = open_db(tmp_path / "p3.sqlite3")
    migrate(conn)
    _seed_common(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm1', 'private', 'A')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm1', 'm1')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm2', 'private', 'B')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm2', 'm2')")

    # m1 has stage manually locked at 询价中, 1 unverified intent + its suggested verify todo
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm1', '询价中', 1)")
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status
        ) VALUES ('i_m1', 'acc1', 'm1', '2026-12-08', '备货意向', '100箱德国海运', 'ai', 'dk_m1', '', '海运', 'unverified_intent')
        """
    )
    conn.execute(
        """
        INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key)
        VALUES ('t_m1', 'acc1', 'm1', '核实平台未下单：100箱德国海运', 'suggested', 'ai', 'verify_intent:dk_m1')
        """
    )

    # m2 has 2 unverified intents (UK + DE)
    for idx, summary in enumerate(["50箱英国卡航", "60箱德国海运"], start=1):
        conn.execute(
            """
            INSERT INTO merchant_demand_entries(
                entry_id, account_id, contact_id, event_date, category, summary,
                source, dedupe_key, order_no, channel, order_status
            ) VALUES (?, 'acc1', 'm2', '2026-12-08', '备货意向', ?, 'ai', ?, '', '海运', 'unverified_intent')
            """,
            (f"i_m2_{idx}", summary, f"dk_m2_{idx}"),
        )

    # Both receive a new EU-FH order on 2026-12-10
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, ?, ?, '2026-12-10T03:00:00Z', 'text', ?, 'r1', '{}')",
        [
            ("ord1", "dm1", "m1", "已下单 EU-FH2612100001 海运"),
            ("ord2", "dm2", "m2", "已下单 EU-FH2612100002 海运"),
        ],
    )
    conn.commit()

    backfill_merchant_shipments(conn, "acc1")

    # m1: single intent converted, suggested verify todo withdrawn, locked stage advanced to 备货中!
    m1_intent = conn.execute("SELECT order_status, resolution_note FROM merchant_demand_entries WHERE entry_id='i_m1'").fetchone()
    assert m1_intent["order_status"] == "converted"
    assert "EU-FH2612100001" in m1_intent["resolution_note"]
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1'").fetchone()[0] == 0
    m1_card = conn.execute("SELECT stage, stage_locked FROM merchant_cards WHERE contact_id='m1'").fetchone()
    assert m1_card["stage"] == "备货中"
    assert m1_card["stage_locked"] == 0

    # m2: 2 intents left untouched as unverified_intent
    m2_statuses = [
        r[0]
        for r in conn.execute(
            "SELECT order_status FROM merchant_demand_entries WHERE contact_id='m2' AND entry_id LIKE 'i_m2_%'"
        ).fetchall()
    ]
    assert m2_statuses == ["unverified_intent", "unverified_intent"]
    conn.close()


def test_admit_private_contacts_zero_token_icebreak(tmp_path):
    conn = open_db(tmp_path / "p4.sqlite3")
    migrate(conn)
    _seed_common(conn)

    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')",
        [
            ("c_new_friend", "跨境家居陈总"),
            ("c_forwarder", "深圳顺达国际物流货代"),
            ("c_bot", "打单小助手机器人"),
        ],
    )
    for cid in ("c_new_friend", "c_forwarder", "c_bot"):
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)",
            (cid, cid),
        )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'sys1', 'c_new_friend', 'c_new_friend', '2026-12-10T01:00:00Z', 'system', '我通过了你的好友验证请求，现在我们可以开始聊天了', 'r1', '{}')"
    )
    conn.commit()

    res = admit_private_contacts(conn, "acc1", now=datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc))
    assert res["admitted"] == 1
    assert res["contact_ids"] == ["c_new_friend"]

    role = conn.execute("SELECT role FROM contacts WHERE contact_id='c_new_friend'").fetchone()[0]
    assert role == "merchant"
    stage = conn.execute("SELECT stage FROM merchant_cards WHERE contact_id='c_new_friend'").fetchone()[0]
    assert stage == "待破冰"
    todo = conn.execute("SELECT title, status, dedupe_key FROM merchant_todos WHERE contact_id='c_new_friend'").fetchone()
    assert todo["status"] == "suggested"
    assert todo["dedupe_key"] == "icebreak:c_new_friend"

    assert conn.execute("SELECT role FROM contacts WHERE contact_id='c_forwarder'").fetchone()[0] == "unknown"
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='c_bot'").fetchone()[0] == "unknown"
    conn.close()
