"""Tests for Schema 34 (merging '无效' into silent '暂缓'), EU-FH-only auto-wake,
legacy '无效' PATCH normalization, and strict suggested_todo_count pending_confirm gating.
"""
from datetime import date, datetime, timezone
from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.identities import is_person_identifier
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.auto_patrol import run_preshipment_patrol
from wechat_agent.v2.auto_pipeline import find_dirty_merchants
from wechat_agent.v2.follow_up_rules import compute_follow_up_priority, compute_follow_up_status
from wechat_agent.v2.shipment_scanner import backfill_merchant_shipments


def _migrate_to_33(conn):
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("""CREATE TABLE IF NOT EXISTS schema_version (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        version INTEGER NOT NULL CHECK(version>0))""")
    for ver, step in _MIGRATIONS:
        if ver > 33:
            break
        if callable(step):
            step(conn)
        else:
            _run_sql_migration(conn, step)
        conn.execute(
            "INSERT INTO schema_version(singleton, version) VALUES (1, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET version=excluded.version",
            (ver,),
        )
    conn.commit()


def test_schema_34_merges_invalid_into_paused_and_clears_suggested_todos(tmp_path):
    assert SCHEMA_VERSION >= 34

    db_path = tmp_path / "upgrade33.sqlite3"
    conn = open_db(db_path)
    _migrate_to_33(conn)

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'merchant')",
        [
            ("m_inv", "旧无效商家"),
            ("m_pau", "旧暂缓商家"),
            ("m_act", "活跃商家"),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, analysis_version) VALUES ('acc1', ?, ?, ?, 'summary', 2)",
        [
            ("m_inv", "无效", 0),
            ("m_pau", "暂缓", 1),
            ("m_act", "询价中", 0),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', ?, ?, ?, ?, ?)",
        [
            ("td_inv_sug", "m_inv", "待确认建议1", "suggested", "ai", "ai|1"),
            ("td_pau_sug", "m_pau", "待确认建议2", "suggested", "ai", "ai|2"),
            ("td_pau_open", "m_pau", "人工保留待办", "open", "manual", "manual|1"),
            ("td_act_sug", "m_act", "活跃商家建议", "suggested", "ai", "ai|3"),
        ],
    )
    conn.commit()

    migrate(conn)

    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION
    inv_card = conn.execute(
        "SELECT stage, stage_locked FROM merchant_cards WHERE account_id='acc1' AND contact_id='m_inv'"
    ).fetchone()
    assert inv_card["stage"] == "暂缓"
    assert inv_card["stage_locked"] == 1

    remaining_todos = {
        r["todo_id"]
        for r in conn.execute("SELECT todo_id FROM merchant_todos WHERE account_id='acc1'").fetchall()
    }
    assert "td_inv_sug" not in remaining_todos
    assert "td_pau_sug" not in remaining_todos
    assert "td_pau_open" in remaining_todos
    assert "td_act_sug" in remaining_todos
    conn.close()


def test_paused_merchant_stays_silent_on_chat_and_patrol_but_wakes_on_new_eu_fh_order(tmp_path):
    db_path = tmp_path / "paused_silence.sqlite3"
    conn = open_db(db_path)
    migrate(conn)

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'wxid_self', 'PM', 1, 'unknown')"
    )
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'm_paused', '德国暂缓卖家', 0, 'merchant')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'm_paused', 'private', '德国暂缓卖家', 'session')"
    )
    conn.execute(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'm_paused', 'm_paused')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'g_dock@chatroom', 'group', '德国头程对接群', 'session')"
    )
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_dock@chatroom', ?)",
        [("wxid_self",), ("m_paused",)],
    )
    # Paused at 2026-12-09T10:00:00Z
    conn.execute(
        """
        INSERT INTO merchant_cards(
            account_id, contact_id, stage, stage_locked, summary,
            last_analyzed_msg_id, last_analyzed_at, analysis_version, updated_at
        ) VALUES ('acc1', 'm_paused', '暂缓', 1, '暂时不发', 'msg_old', '2026-12-09T10:00:00Z', 2, '2026-12-09T10:00:00Z')
        """
    )
    # 1) Normal new private message + 8h unanswered group inquiry + 50h unverified intent
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_priv_new', 'm_paused', 'm_paused', '2026-12-10T01:00:00Z', 'text', '在吗，随便问一下最近海运价格', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_grp_q', 'g_dock@chatroom', 'm_paused', '2026-12-10T00:00:00Z', 'text', '海运到德国报价多少？', 'r1', '{}')"
    )
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            evidence_msg_ids, source, dedupe_key, order_no, channel, order_status, resolution_note, created_at
        ) VALUES ('de_old', 'acc1', 'm_paused', '2026-12-07', '备货意向', '10方海运到德国', '[]', 'ai', '2026-12-07|备货意向|1', '', '海运', 'unverified_intent', '', '2026-12-07T08:00:00Z')
        """
    )
    conn.commit()

    # Paused merchant must be skipped by find_dirty_merchants and run_preshipment_patrol
    assert "m_paused" not in find_dirty_merchants(conn, "acc1")
    patrol = run_preshipment_patrol(conn, "acc1", now=datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc))
    assert patrol["intent_todos_created"] == 0
    assert patrol["provider_timeout_todos_created"] == 0

    # Priority & status stay silent archived even with recent private message or unverified intent
    prio, badge, _ = compute_follow_up_priority(
        stage="暂缓",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=2.0,
        has_messages=True,
        unverified_intent_count=1,
        today=date(2026, 12, 10),
    )
    assert prio == 5
    assert badge == "已暂缓"
    assert compute_follow_up_status(stage="暂缓", priority=prio, today=date(2026, 12, 10)) == "archived"

    # 2) New EU-FH platform shipment order arrives -> auto-wakes to 备货中
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_order_new', 'm_paused', 'm_paused', '2026-12-10T10:00:00Z', 'text', '单号 EU-FH261210999 已创建走海运', 'r1', '{}')"
    )
    conn.commit()

    res = backfill_merchant_shipments(conn, "acc1")
    assert res["orders_inserted"] == 1
    assert res["merchants_woken"] == 1

    card = conn.execute(
        "SELECT stage, stage_locked FROM merchant_cards WHERE account_id='acc1' AND contact_id='m_paused'"
    ).fetchone()
    assert card["stage"] == "备货中"
    assert card["stage_locked"] == 0
    conn.close()


def test_patch_merchant_normalizes_legacy_invalid_to_paused_and_clears_suggested_todos(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'm1', '英国卖家', 0, 'merchant')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, analysis_version) VALUES ('acc1', 'm1', '询价中', 0, '报价沟通', 2)"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES ('td1', 'acc1', 'm1', 'AI建议待办', 'suggested', 'ai', 'ai|1')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        resp = client.patch(
            "/api/v2/merchants/m1",
            json={"account_id": "acc1", "stage": "无效"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["stage"] == "暂缓"
        assert body["stage_locked"] is True
        assert body["follow_up_status"] == "archived"
        assert body["suggested_todo_count"] == 0


def test_unverified_intent_under_48h_without_suggested_todo_does_not_enter_pending_confirm():
    prio, _badge, _ = compute_follow_up_priority(
        stage="需求沟通",
        awaiting_reply=False,
        private_awaiting_reply=False,
        silent_hours=12.0,
        has_messages=True,
        suggested_todo_count=0,
        unverified_intent_count=1,
        today=date(2026, 12, 10),
    )
    status = compute_follow_up_status(stage="需求沟通", priority=prio, today=date(2026, 12, 10))
    assert prio != 1
    assert status == "normal"
