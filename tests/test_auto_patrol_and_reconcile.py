"""Tests for 0-token pre-shipment patrol (48h merged intent, 6h group provider timeout, new friend icebreak)
and direct-open todo lifecycle with ordered-stage isolation.
"""
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.auto_patrol import admit_private_contacts, run_preshipment_patrol
from wechat_agent.v2.shipment_scanner import (
    backfill_merchant_shipments,
    withdraw_open_verify_intent_todos_if_clear,
)


def _seed_common(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'self1', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', '德国卖家A', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm2', '英国卖家B', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm_inv', '无效广告号', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'prov1', '服务商小王', 'provider')")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm1', '报价促单', 0)")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm2', '报价促单', 0)")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm_inv', '暂缓', 1)")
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
    # 2) 50h old intent on m1 ('报价促单') -> MUST trigger as direct 'open'
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_50h', 'acc1', 'm1', '2026-12-08', '备货意向', '50h前200箱德国卡航', 'ai', 'dk_50h', '', '卡航', 'unverified_intent', '2026-12-08T10:00:00Z')
        """
    )
    # 3) 10-day cross-week unresolved intent on m2 ('报价促单') -> MUST ALSO trigger (zero cutoff leak!)
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_10d', 'acc1', 'm2', '2026-11-30', '备货意向', '跨周100箱波兰班列', 'ai', 'dk_10d', '', '班列', 'unverified_intent', '2026-11-30T08:00:00Z')
        """
    )
    # 4) Muted merchant m_inv -> MUST NOT trigger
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
    rows = conn.execute("SELECT dedupe_key, status, source FROM merchant_todos WHERE account_id='acc1'").fetchall()
    assert {r["dedupe_key"] for r in rows} == {"verify_intent:dk_50h", "verify_intent:dk_10d"}
    assert all(r["status"] == "open" and r["source"] == "ai" for r in rows)

    # Idempotent on second run
    res2 = run_preshipment_patrol(conn, "acc1", now=now)
    assert res2["intent_todos_created"] == 0
    conn.close()


def test_patrol_skips_ordered_merchants_and_new_order_clears_presales_ai_todos(tmp_path):
    conn = open_db(tmp_path / "p_ord.sqlite3")
    migrate(conn)
    _seed_common(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g_m2@chatroom', 'group', 'B专群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_m2@chatroom', ?)",
        [("self1",), ("m2",), ("prov1",)],
    )

    # m2 ('报价促单') currently has AI open patrol todos AND a manual open todo
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', 'm2', ?, 'open', ?, ?)",
        [
            ("td_ai_pt", "催服务商响应：问价", "ai", "provider_timeout:old_q"),
            ("td_ai_vi", "核实平台未下单：旧批次", "ai", "verify_intent:old_dk"),
            ("td_man_rep", "下周回访二批计划", "manual", None),
        ],
    )
    # m2 places an EU-FH platform order and also has an unanswered group inquiry + aged unverified intent
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g_m2@chatroom', 'm2', ?, 'text', ?, 'r1', '{}')",
        [
            ("msg_ord", "2026-12-08T01:00:00Z", "已下平台单 EU-FH26120899 走海运"),
            ("msg_q_unans", "2026-12-10T01:00:00Z", "下一批德国卡航多少钱？"),
        ],
    )
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_after_ord', 'acc1', 'm2', '2026-12-08', '备货意向', '第二批德国30箱', 'ai', 'dk_after', '', '卡航', 'unverified_intent', '2026-12-08T02:00:00Z')
        """
    )
    conn.commit()

    backfill_merchant_shipments(conn, "acc1")
    stage = conn.execute("SELECT stage FROM merchant_cards WHERE contact_id='m2'").fetchone()[0]
    assert stage == "已下单"

    # Both presales AI todos were cleared on order transition, while manual todo was preserved!
    todos_after_order = conn.execute("SELECT todo_id, source, status FROM merchant_todos WHERE contact_id='m2'").fetchall()
    assert [(r["todo_id"], r["source"], r["status"]) for r in todos_after_order] == [("td_man_rep", "manual", "open")]

    # Subsequent patrol must completely skip '已下单' merchant m2
    patrol_res = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    assert patrol_res["intent_todos_created"] == 0
    assert patrol_res["provider_timeout_todos_created"] == 0
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m2'").fetchone()[0] == 1
    conn.close()


def test_patrol_merges_multiple_48h_intents_and_respects_dismissed_until_newer_batch(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_common(conn)

    # Add an icebreak-stage merchant m_ice ('新建联') whose aged intent MUST be ignored
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm_ice', '刚加新客', 'merchant')")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked) VALUES ('acc1', 'm_ice', '新建联', 0)")
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_ice', 'acc1', 'm_ice', '2026-12-07', '备货意向', '随口提10箱', 'ai', 'dk_ice', '', '海运', 'unverified_intent', '2026-12-07T01:00:00Z')
        """
    )

    # m1 ('报价促单') has 2 aged unverified intents
    conn.executemany(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES (?, 'acc1', 'm1', ?, '备货意向', ?, 'ai', ?, '', '海运', 'unverified_intent', ?)
        """,
        [
            ("e_old", "2026-12-06", "英国59件/2.01CBM", "dk_old", "2026-12-06T08:00:00Z"),
            ("e_new", "2026-12-07", "德国68件/2.31CBM", "dk_new", "2026-12-07T09:00:00Z"),
        ],
    )
    conn.commit()

    now1 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    r1 = run_preshipment_patrol(conn, "acc1", now=now1)
    assert r1["intent_todos_created"] == 1
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m_ice'").fetchone()[0] == 0

    m1_todos = conn.execute("SELECT todo_id, title, status, dedupe_key FROM merchant_todos WHERE contact_id='m1'").fetchall()
    assert len(m1_todos) == 1
    assert m1_todos[0]["status"] == "open"
    assert m1_todos[0]["dedupe_key"] == "verify_intent:dk_new"
    assert m1_todos[0]["title"].startswith("核实平台未下单（共2批）：德国68件/2.31CBM")

    # User rejects (dismisses) this merged todo -> re-running patrol must NOT resurrect it
    conn.execute("UPDATE merchant_todos SET status='dismissed' WHERE todo_id=?", (m1_todos[0]["todo_id"],))
    conn.commit()
    r2 = run_preshipment_patrol(conn, "acc1", now=now1)
    assert r2["intent_todos_created"] == 0
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1' AND status='open'").fetchone()[0] == 0

    # A newer 3rd batch arrives and ages > 48h -> creates 1 fresh open todo anchored to dk_third
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES ('e_third', 'acc1', 'm1', '2026-12-11', '备货意向', '法国40箱卡航', 'ai', 'dk_third', '', '卡航', 'unverified_intent', '2026-12-11T08:00:00Z')
        """
    )
    conn.commit()

    now2 = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    r3 = run_preshipment_patrol(conn, "acc1", now=now2)
    assert r3["intent_todos_created"] == 1
    open_rows = conn.execute("SELECT title, dedupe_key FROM merchant_todos WHERE contact_id='m1' AND status='open'").fetchall()
    assert len(open_rows) == 1
    assert open_rows[0]["dedupe_key"] == "verify_intent:dk_third"
    assert "共3批" in open_rows[0]["title"]
    conn.close()

    # Resolving all remaining unverified intents via API automatically clears the open verify_intent todo
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        for eid in ("e_old", "e_new", "e_third"):
            resp = client.patch(
                f"/api/v2/merchants/m1/demand-entries/{eid}",
                json={"account_id": "acc1", "action": "cancelled", "resolution_note": "客户推迟"},
            )
            assert resp.status_code == 200
        todos_resp = client.get("/api/v2/merchants/m1/todos", params={"account_id": "acc1"}).json()
        assert [t for t in todos_resp["items"] if t["status"] == "open"] == []

    conn2 = open_db(db_path)
    assert withdraw_open_verify_intent_todos_if_clear(conn2, "acc1", "m1") == 0
    conn2.close()


def test_provider_timeout_creates_open_todo_and_withdraws_only_ai_todo_when_answered(tmp_path):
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
    # Add a manual open todo and a done AI todo on m2 -> neither may be touched by auto-withdraw
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', 'm2', ?, ?, ?, ?)",
        [
            ("td_m2_man", "人工跟进账期", "open", "manual", None),
            ("td_m2_done", "历史已完结催办", "done", "ai", "provider_timeout:old_done"),
        ],
    )
    conn.commit()

    # At 4 hours: not yet 6h -> 0 todos
    r_4h = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert r_4h["provider_timeout_todos_created"] == 0

    # At 6.5 hours: both unanswered -> 2 direct 'open' AI todos
    r_6h = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc))
    assert r_6h["provider_timeout_todos_created"] == 2
    created_ai = conn.execute(
        "SELECT contact_id, status FROM merchant_todos WHERE account_id='acc1' AND dedupe_key IN ('provider_timeout:q1', 'provider_timeout:q2')"
    ).fetchall()
    assert {(r["contact_id"], r["status"]) for r in created_ai} == {("m1", "open"), ("m2", "open")}

    # At 8 hours: provider replies in both groups -> both open AI timeout todos auto-withdraw, manual & done stay!
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, ?, 'prov1', '2026-12-10T10:00:00Z', 'text', '已发最新报价与周四截单表', 'r1', '{}')",
        [("ans1", "g1@chatroom"), ("ans2", "g2@chatroom")],
    )
    conn.commit()

    r_8h = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 10, 5, tzinfo=timezone.utc))
    assert r_8h["provider_timeout_todos_withdrawn"] == 2
    remaining = conn.execute("SELECT todo_id, status, source FROM merchant_todos WHERE account_id='acc1' ORDER BY todo_id").fetchall()
    assert [(r["todo_id"], r["status"], r["source"]) for r in remaining] == [
        ("td_m2_done", "done", "ai"),
        ("td_m2_man", "open", "manual"),
    ]
    conn.close()


def test_new_eu_fh_order_auto_converts_single_unverified_intent_and_advances_locked_stage_but_skips_when_multiple(tmp_path):
    conn = open_db(tmp_path / "p3.sqlite3")
    migrate(conn)
    _seed_common(conn)

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm1', 'private', 'A')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm1', 'm1')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm2', 'private', 'B')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm2', 'm2')")

    # m1 has stage manually locked at 报价促单, 1 unverified intent + its open verify todo
    conn.execute("UPDATE merchant_cards SET stage='报价促单', stage_locked=1 WHERE account_id='acc1' AND contact_id='m1'")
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
        VALUES ('t_m1', 'acc1', 'm1', '核实平台未下单：100箱德国海运', 'open', 'ai', 'verify_intent:dk_m1')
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

    # m1: single intent converted, open verify todo withdrawn, locked stage advanced to 已下单!
    m1_intent = conn.execute("SELECT order_status, resolution_note FROM merchant_demand_entries WHERE entry_id='i_m1'").fetchone()
    assert m1_intent["order_status"] == "converted"
    assert "EU-FH2612100001" in m1_intent["resolution_note"]
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m1'").fetchone()[0] == 0
    m1_card = conn.execute("SELECT stage, stage_locked FROM merchant_cards WHERE contact_id='m1'").fetchone()
    assert m1_card["stage"] == "已下单"
    assert m1_card["stage_locked"] == 0

    # m2: 2 intents left untouched as unverified_intent in dossier for low-freq review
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
    assert stage == "新建联"
    todo = conn.execute("SELECT title, status, dedupe_key FROM merchant_todos WHERE contact_id='c_new_friend'").fetchone()
    assert todo["status"] == "open"
    assert todo["dedupe_key"] == "icebreak:c_new_friend"

    assert conn.execute("SELECT role FROM contacts WHERE contact_id='c_forwarder'").fetchone()[0] == "unknown"
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='c_bot'").fetchone()[0] == "unknown"
    conn.close()


def test_resolving_latest_intent_with_older_dismissed_intent_or_leaving_quote_stage_clears_verify_todo(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_common(conn)

    conn.executemany(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            source, dedupe_key, order_no, channel, order_status, created_at
        ) VALUES (?, 'acc1', 'm1', ?, '备货意向', ?, 'ai', ?, '', '海运', 'unverified_intent', ?)
        """,
        [
            ("e_old", "2026-12-05", "旧意向50箱", "dk_old", "2026-12-05T08:00:00Z"),
            ("e_new", "2026-12-07", "新意向80箱", "dk_new", "2026-12-07T08:00:00Z"),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', ?, ?, ?, 'ai', ?)",
        [
            ("td_old_dis", "m1", "核实平台未下单：旧意向50箱", "dismissed", "verify_intent:dk_old"),
            ("td_new_open", "m1", "核实平台未下单（共2批）：新意向80箱", "open", "verify_intent:dk_new"),
            ("td_m2_vi", "m2", "核实平台未下单：英国100箱", "open", "verify_intent:dk_m2"),
        ],
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1) Resolve ONLY e_new while e_old remains unverified_intent (but its verify_intent was dismissed)
        r = client.patch(
            "/api/v2/merchants/m1/demand-entries/e_new",
            json={"account_id": "acc1", "action": "external", "resolution_note": "走线下"},
        )
        assert r.status_code == 200
        assert r.json()["card"]["open_todo_count"] == 0

        # 2) Move m2 from '报价促单' back to '需求沟通' -> verify_intent todo must clear
        r2 = client.patch("/api/v2/merchants/m2", json={"account_id": "acc1", "stage": "需求沟通"})
        assert r2.status_code == 200
        assert r2.json()["open_todo_count"] == 0

    conn2 = open_db(db_path)
    run_preshipment_patrol(conn2, "acc1", now=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    assert conn2.execute("SELECT COUNT(*) FROM merchant_todos WHERE status='open'").fetchone()[0] == 0
    conn2.close()


def test_new_eu_fh_order_creates_ordered_card_when_merchant_has_no_card_row_yet(tmp_path):
    conn = open_db(tmp_path / "nocard.sqlite3")
    migrate(conn)
    _seed_common(conn)
    from wechat_agent.v2.auto_patrol import seed_new_merchant_icebreaks

    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm_nocard', '群新客老王', 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g_nc@chatroom', 'group', '老王专群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_nc@chatroom', ?)",
        [("self1",), ("m_nocard",), ("prov1",)],
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_nc_1', 'g_nc@chatroom', 'm_nocard', '2026-12-10T01:00:00Z', 'text', '已下单 EU-FH2612105555 卡航多少钱', 'r1', '{}')"
    )
    conn.commit()

    backfill_merchant_shipments(conn, "acc1")
    card = conn.execute("SELECT stage, stage_locked FROM merchant_cards WHERE contact_id='m_nocard'").fetchone()
    assert card is not None
    assert card["stage"] == "已下单"
    assert card["stage_locked"] == 0

    seed_new_merchant_icebreaks(conn, "acc1", ["m_nocard"])
    run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m_nocard'").fetchone()[0] == 0
    conn.close()
