from __future__ import annotations

from datetime import datetime, timezone

from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.auto_patrol import run_preshipment_patrol, wake_returning_paused_merchants


def _seed_base(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', ?, ?, ?, 'active', ?)",
        [
            ("self1", "我方运营", 1, "unknown"),
            ("prov1", "欧洲货代服务商", 0, "provider"),
            ("m_ice", "新破冰卖家", 0, "merchant"),
            ("m_quote", "已报价卖家", 0, "merchant"),
            ("m_paused", "暂缓老卖家", 0, "merchant"),
            ("m_ord", "已下单老卖家", 0, "merchant"),
        ],
    )


def test_secondary_icebreak_fires_once_after_72h_silence_and_never_loops(tmp_path):
    conn = open_db(tmp_path / "ice72.sqlite3")
    migrate(conn)
    _seed_base(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm_ice', 'private', '新破冰卖家')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'm_ice', 'm_ice')")
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, last_followed_at, updated_at) "
        "VALUES ('acc1', 'm_ice', '新建联', 0, '新客待破冰', '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key, created_at, updated_at, completed_at) "
        "VALUES ('td_ice1', 'acc1', 'm_ice', '新客破冰', 'done', 'ai', 'icebreak:m_ice', '2026-12-01T08:00:00Z', '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z')"
    )
    conn.commit()

    # 1) At +48h -> must NOT fire yet
    r48 = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc))
    assert r48["icebreak_followups_created"] == 0

    # 2) At +73h with zero merchant reply -> fires 1 secondary icebreak todo
    r73 = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 4, 11, 0, tzinfo=timezone.utc))
    assert r73["icebreak_followups_created"] == 1
    row = conn.execute(
        "SELECT title, status, dedupe_key FROM merchant_todos WHERE account_id='acc1' AND contact_id='m_ice' AND status='open'"
    ).fetchone()
    assert row is not None
    assert row["dedupe_key"] == "icebreak_followup:m_ice"
    assert "二次破冰" in row["title"]

    # 3) Operator marks secondary icebreak done -> at +180h it MUST NOT re-fire (capped at 1!)
    conn.execute(
        "UPDATE merchant_todos SET status='done', completed_at='2026-12-04T12:00:00Z', updated_at='2026-12-04T12:00:00Z' "
        "WHERE dedupe_key='icebreak_followup:m_ice'"
    )
    conn.commit()
    r180 = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc))
    assert r180["icebreak_followups_created"] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM merchant_todos WHERE account_id='acc1' AND contact_id='m_ice' AND status='open'"
    ).fetchone()[0] == 0
    conn.close()


def test_post_quote_72h_followup_fires_once_per_quote_and_withdraws_if_merchant_replies(tmp_path):
    conn = open_db(tmp_path / "quote72.sqlite3")
    migrate(conn)
    _seed_base(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g_q@chatroom', 'group', '欧区头程对接群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_q@chatroom', ?)",
        [("self1",), ("prov1",), ("m_quote",)],
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, route_quote, summary, updated_at) "
        "VALUES ('acc1', 'm_quote', '报价促单', 0, '英国卡航 16元/kg', '服务商已报卡航价', '2026-12-01T09:05:00Z')"
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g_q@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("m_ask1", "m_quote", "2026-12-01T09:00:00Z", "英国卡航什么价格？"),
            ("m_q1", "prov1", "2026-12-01T09:05:00Z", "英国卡航普货 16元/kg 包税"),
        ],
    )
    conn.commit()

    # 1) At +48h -> too early
    assert run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc))["quote_followups_created"] == 0

    # 2) At +73h -> fires quote_followup:m_q1
    r73 = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 4, 10, 5, tzinfo=timezone.utc))
    assert r73["quote_followups_created"] == 1
    q_todo = conn.execute(
        "SELECT title, dedupe_key FROM merchant_todos WHERE contact_id='m_quote' AND status='open'"
    ).fetchone()
    assert q_todo is not None
    assert q_todo["dedupe_key"] == "quote_followup:m_q1"
    assert "报价跟进" in q_todo["title"]

    # 3) Merchant replies before operator touches the todo -> auto-withdraws open quote_followup:m_q1!
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_rep1', 'g_q@chatroom', 'm_quote', '2026-12-04T11:00:00Z', 'text', '下周出货，请问海运价格呢？', 'r1', '{}')"
    )
    conn.commit()
    run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 4, 11, 30, tzinfo=timezone.utc))
    assert conn.execute(
        "SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m_quote' AND dedupe_key='quote_followup:m_q1' AND status='open'"
    ).fetchone()[0] == 0

    # 4) New quote m_q2 arrives -> 73h later creates quote_followup:m_q2; once marked done, never repeats
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_q2', 'g_q@chatroom', 'prov1', '2026-12-04T11:10:00Z', 'text', '英国海运 9.5元/kg', 'r1', '{}')"
    )
    conn.commit()
    r_q2 = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc))
    assert r_q2["quote_followups_created"] == 1
    conn.execute(
        "UPDATE merchant_todos SET status='done', completed_at='2026-12-07T14:00:00Z', updated_at='2026-12-07T14:00:00Z' "
        "WHERE dedupe_key='quote_followup:m_q2'"
    )
    conn.commit()
    r_after_done = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc))
    assert r_after_done["quote_followups_created"] == 0
    conn.close()


def test_paused_merchant_ignores_closing_ack_but_wakes_on_post_pause_freight_inquiry(tmp_path):
    conn = open_db(tmp_path / "paused_wake.sqlite3")
    migrate(conn)
    _seed_base(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm_paused', 'private', '暂缓老卖家')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'm_paused', 'm_paused')")
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, updated_at) "
        "VALUES ('acc1', 'm_paused', '暂缓', 1, '暂不发欧区', '2026-12-05T10:00:00Z')"
    )
    # Polite closing ack 5 minutes after pause -> MUST NOT wake
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_ack', 'm_paused', 'm_paused', '2026-12-05T10:05:00Z', 'text', '好的谢谢', 'r1', '{}')"
    )
    conn.commit()

    w1 = wake_returning_paused_merchants(conn, "acc1", now=datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc))
    assert w1["woken"] == 0
    assert conn.execute("SELECT stage FROM merchant_cards WHERE contact_id='m_paused'").fetchone()[0] == "暂缓"

    # 2 days later merchant proactively asks about German sea freight -> MUST auto-wake to 报价促单 with open todo!
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_ret_q', 'm_paused', 'm_paused', '2026-12-07T09:00:00Z', 'text', '最近德国海运什么价格？准备备货2方', 'r1', '{}')"
    )
    conn.commit()

    p_res = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 7, 9, 10, tzinfo=timezone.utc))
    assert p_res["paused_woken"] == 1
    card = conn.execute("SELECT stage, stage_locked FROM merchant_cards WHERE contact_id='m_paused'").fetchone()
    assert card["stage"] == "报价促单"
    assert card["stage_locked"] == 0
    wake_td = conn.execute("SELECT title, status FROM merchant_todos WHERE contact_id='m_paused' AND status='open'").fetchone()
    assert wake_td is not None
    assert "重新询盘" in wake_td["title"]
    conn.close()


def test_ordered_merchant_new_batch_intent_after_48h_creates_verify_todo(tmp_path):
    conn = open_db(tmp_path / "ord_intent.sqlite3")
    migrate(conn)
    _seed_base(conn)

    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, updated_at) "
        "VALUES ('acc1', 'm_ord', '已下单', 0, '老客已下首单', '2026-12-01T10:00:00Z')"
    )
    conn.executemany(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES (?, 'acc1', 'm_ord', ?, ?, ?, 'ai', ?, ?, '海运', ?, ?)
        """,
        [
            ("e_ord1", "2026-12-01", "发货批次", "首单德国海运", "order:EU-FH261201", "EU-FH261201", "ordered", "2026-12-01T08:00:00Z"),
            ("e_int2", "2026-12-06", "备货意向", "第二批法国50箱海运", "2026-12-06|备货意向|2", "", "unverified_intent", "2026-12-06T08:00:00Z"),
        ],
    )
    conn.commit()

    res = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc))
    assert res["intent_todos_created"] == 1
    td = conn.execute("SELECT title, dedupe_key FROM merchant_todos WHERE contact_id='m_ord' AND status='open'").fetchone()
    assert td is not None
    assert td["dedupe_key"] == "verify_intent:2026-12-06|备货意向|2"
    conn.close()


def test_open_campaign_todo_does_not_block_72h_quote_followup_and_brand_new_icebreak_card_is_skipped_by_10d_wave(tmp_path):
    from wechat_agent.v2.campaigns import preview_or_launch_campaign_wave

    conn = open_db(tmp_path / "wave_vs_hot.sqlite3")
    migrate(conn)
    _seed_base(conn)

    # 1) Brand-new manually created '新建联' card (updated 1h ago, 0 messages, open icebreak todo)
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', 'm_brand_new', '刚标的新卖家', 0, 'active', 'merchant')")
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, updated_at) "
        "VALUES ('acc1', 'm_brand_new', '新建联', '新建联', '2026-12-10T09:00:00.000000Z')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key, created_at, updated_at) "
        "VALUES ('td_ib_new', 'acc1', 'm_brand_new', '新客破冰', 'open', 'ai', 'icebreak:m_brand_new', '2026-12-10T09:00:00.000000Z', '2026-12-10T09:00:00.000000Z')"
    )

    # 2) Quoted merchant m_quote already received an open campaign:* todo, then hits 73h post-quote silence
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g_wh@chatroom', 'group', '对接群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_wh@chatroom', ?)",
        [("self1",), ("prov1",), ("m_quote",)],
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, route_quote, summary, updated_at) "
        "VALUES ('acc1', 'm_quote', '报价促单', '海运10/kg', '已报价', '2026-12-07T08:00:00.000000Z')"
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g_wh@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("mq_ask", "m_quote", "2026-12-07T07:55:00Z", "海运多少钱？"),
            ("mq_ans", "prov1", "2026-12-07T08:00:00Z", "英国海运 10元/kg 包税"),
        ],
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key, created_at, updated_at) "
        "VALUES ('td_camp', 'acc1', 'm_quote', '价卡触达：12月价卡', 'open', 'ai', 'campaign:w0:m_quote', '2026-12-08T08:00:00Z', '2026-12-08T08:00:00Z')"
    )
    conn.commit()

    # A 10-day silent wave at 2026-12-10T10:00Z MUST NOT target brand-new m_brand_new (created 1h ago with open icebreak)!
    prev = preview_or_launch_campaign_wave(
        conn,
        "acc1",
        title="12月价卡",
        stages=["新建联", "报价促单"],
        min_silent_days=10,
        preview_only=True,
        now=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
    )
    assert "m_brand_new" not in prev["contact_ids"]

    # An existing open campaign:* todo on m_quote MUST NOT block 72h quote_followup creation!
    p_res = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert p_res["quote_followups_created"] == 1
    conn.close()


def test_paused_wakeup_and_quote_followup_handle_plus0800_timestamps_and_multi_merchant_crosstalk(tmp_path):
    conn = open_db(tmp_path / "tz_crosstalk.sqlite3")
    migrate(conn)
    _seed_base(conn)

    # 1) Mixed timezone test: m_paused was paused at 10:00Z (= 18:00+08:00).
    # An imported pre-pause message at '2026-12-07T16:00:00+08:00' (= 08:00Z, 2h BEFORE pause!) has string > '2026-12-07T10:00:00.000000Z'
    # but instant < paused_dt -> MUST NOT falsely wake m_paused!
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm_paused', 'private', '暂缓卖家')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'm_paused', 'm_paused')")
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, updated_at) "
        "VALUES ('acc1', 'm_paused', '暂缓', 1, '已暂缓', '2026-12-07T10:00:00.000000Z')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_pre_plus8', 'm_paused', 'm_paused', '2026-12-07T16:00:00+08:00', 'text', '德国海运什么价格？', 'r1', '{}')"
    )

    # 2) Multi-merchant shared group crosstalk test:
    # Both m_quote (spoke 20 days ago) and m_other_m (asks price on Dec 7) are in big shared group 'g_shared@chatroom'.
    # Provider quotes m_other_m ('英国卡航 16元/kg'), m_other_m replies '收到', while m_quote stays silent.
    # Patrol MUST NOT falsely attach quote_followup to bystander m_quote!
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', 'm_other_m', '同群另一卖家', 0, 'active', 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g_shared@chatroom', 'group', '欧洲商家大群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_shared@chatroom', ?)",
        [("self1",), ("prov1",), ("m_quote",), ("m_other_m",)],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, updated_at) VALUES ('acc1', ?, '报价促单', 's', '2026-12-07T08:00:00.000000Z')",
        [("m_quote",), ("m_other_m",)],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g_shared@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("ms_old", "m_quote", "2026-11-15T08:00:00Z", "大家好"),
            ("ms_b_ask", "m_other_m", "2026-12-07T08:00:00Z", "请问英国卡航什么价？"),
            ("ms_b_ans", "prov1", "2026-12-07T08:05:00Z", "英国卡航 16元/kg"),
            ("ms_b_ack", "m_other_m", "2026-12-07T08:10:00Z", "好的我看看"),
        ],
    )
    conn.commit()

    p_res = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    assert p_res["paused_woken"] == 0
    assert conn.execute("SELECT stage FROM merchant_cards WHERE contact_id='m_paused'").fetchone()[0] == "暂缓"
    assert p_res["quote_followups_created"] == 0
    conn.close()


def test_ordered_merchant_verify_intent_todo_survives_note_and_checkin_until_order_logged_and_done_todo_clears_stale_card_due(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_base(conn)

    # 1) Ordered merchant with existing historical order + unresolved 48h verify_intent:* AI todo
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, updated_at) "
        "VALUES ('acc1', 'm_ord', '已下单', '老客有新意向', '2026-12-10T08:00:00.000000Z')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key, created_at) "
        "VALUES ('e_old', 'acc1', 'm_ord', '2026-11-20', '发货批次', '老单', 'EU-FH261120001', '海运', 'ordered', 'EU-FH261120001', '2026-11-20T08:00:00Z')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key, created_at) "
        "VALUES ('e_int', 'acc1', 'm_ord', '2026-12-08', '备货意向', '新一批30箱去德国', '', '卡航', 'unverified_intent', '2026-12-08|备货意向|1', '2026-12-08T08:00:00Z')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key, created_at, updated_at) "
        "VALUES ('td_vi_ord', 'acc1', 'm_ord', '核实平台未下单：新一批30箱去德国', 'open', 'ai', 'verify_intent:2026-12-08|备货意向|1', '2026-12-10T08:00:00Z', '2026-12-10T08:00:00Z')"
    )

    # 2) Unconverted merchant with both stale merchant_cards.next_follow_up_at (overdue) and an open todo
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, next_follow_up_at, summary, updated_at) "
        "VALUES ('acc1', 'm_quote', '报价促单', '2026-12-10', '待回访', '2026-12-10T08:00:00.000000Z')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, due_date, status, source, created_at, updated_at) "
        "VALUES ('td_due_1', 'acc1', 'm_quote', '周四电话回访报价', '2026-12-10', 'open', 'manual', '2026-12-09T08:00:00Z', '2026-12-09T08:00:00Z')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # Saving archive manual_note on 已下单 merchant MUST NOT wipe active verify_intent:* todo!
        r_note = client.patch("/api/v2/merchants/m_ord", json={"account_id": "acc1", "manual_note": "主力走德国卡航"})
        assert r_note.status_code == 200
        assert r_note.json()["open_todo_count"] == 1
        assert r_note.json()["in_todo_inbox"] is True

        # Logging a follow-up check-in without resolving the intent MUST NOT wipe active verify_intent:* todo!
        r_log = client.post("/api/v2/merchants/m_ord/follow-up", json={"account_id": "acc1", "note": "已微信询问单号"})
        assert r_log.status_code == 200
        assert r_log.json()["card"]["open_todo_count"] == 1
        assert r_log.json()["card"]["in_todo_inbox"] is True

        # Manually logging the new EU-FH order reconciles the unverified intent and withdraws verify_intent:*!
        r_ord = client.post(
            "/api/v2/merchants/m_ord/demand-entries",
            json={
                "account_id": "acc1",
                "event_date": "2026-12-13",
                "category": "发货批次",
                "order_no": "EU-FH261213888",
                "channel": "卡航",
                "summary": "新一批30箱去德国已下单",
            },
        )
        assert r_ord.status_code in {200, 201}
        assert r_ord.json()["card"]["open_todo_count"] == 0
        assert r_ord.json()["card"]["unverified_intent_count"] == 0

        # Completing the last open todo without a new due_date MUST clear stale due/overdue merchant_cards.next_follow_up_at!
        r_done = client.patch(
            "/api/v2/merchants/m_quote/todos/td_due_1",
            json={"account_id": "acc1", "status": "done", "completion_note": "已电话沟通完毕"},
        )
        assert r_done.status_code == 200
        assert r_done.json()["card"]["next_follow_up_at"] is None
        assert r_done.json()["card"]["in_todo_inbox"] is False


def test_campaign_wave_skips_log_scheduled_merchant_and_shipment_scanner_handles_plus0800_paused_cutoff(tmp_path):
    from wechat_agent.v2.campaigns import preview_or_launch_campaign_wave
    from wechat_agent.v2.shipment_scanner import advance_card_on_new_order

    conn = open_db(tmp_path / "wave_sched_tz.sqlite3")
    migrate(conn)
    _seed_base(conn)

    # 1) Unconverted merchant scheduled via follow-up log (next_follow_up_at in future, 0 todo rows)
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', 'm_log_sched', '已排期下周客', 0, 'active', 'merchant')")
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, next_follow_up_at, last_followed_at, summary, updated_at) "
        "VALUES ('acc1', 'm_log_sched', '需求沟通', '2026-12-25', '2026-11-25T08:00:00Z', '月底再联系', '2026-11-25T08:00:00Z')"
    )

    # 2) Paused merchant at 10:00Z (= 18:00+08:00)
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, updated_at) "
        "VALUES ('acc1', 'm_paused', '暂缓', 1, '已暂缓', '2026-12-07T10:00:00.000000Z')"
    )
    conn.commit()

    prev = preview_or_launch_campaign_wave(
        conn,
        "acc1",
        title="12月下新价卡",
        stages=["需求沟通"],
        min_silent_days=0,
        preview_only=True,
        now=datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc),
    )
    assert "m_log_sched" not in prev["contact_ids"]

    # Imported pre-pause EU-FH order at 16:00+08:00 (= 08:00Z < 10:00Z) MUST NOT wake paused card!
    woken_pre = advance_card_on_new_order(conn, "acc1", "m_paused", "2026-12-07T16:00:00+08:00")
    assert woken_pre is False
    assert conn.execute("SELECT stage FROM merchant_cards WHERE contact_id='m_paused'").fetchone()[0] == "暂缓"

    # Post-pause EU-FH order at 19:00+08:00 (= 11:00Z > 10:00Z) MUST wake paused card to 已下单!
    woken_post = advance_card_on_new_order(conn, "acc1", "m_paused", "2026-12-07T19:00:00+08:00")
    assert woken_post is True
    assert conn.execute("SELECT stage FROM merchant_cards WHERE contact_id='m_paused'").fetchone()[0] == "已下单"
    conn.close()
