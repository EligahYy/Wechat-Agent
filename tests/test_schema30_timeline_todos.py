"""Tests for Schema 30 migration: merchant_demand_entries & merchant_todos."""
import sqlite3

from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db


def test_schema_30_creates_timeline_and_todo_tables_and_enforces_dedupe(tmp_path):
    assert SCHEMA_VERSION >= 30
    conn = open_db(tmp_path / "schema30.sqlite3")
    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] >= 30

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', '安新', 'merchant')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, dedupe_key) "
        "VALUES ('e1', 'acc1', 'm1', '2026-12-01', '备货计划', '发5件蜡烛走卡航', '2026-12-01|备货计划|m10')"
    )
    # Duplicate dedupe_key must be ignored with INSERT OR IGNORE
    conn.execute(
        "INSERT OR IGNORE INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, dedupe_key) "
        "VALUES ('e2', 'acc1', 'm1', '2026-12-01', '备货计划', '重复条目', '2026-12-01|备货计划|m10')"
    )
    assert conn.execute("SELECT COUNT(*) FROM merchant_demand_entries").fetchone()[0] == 1

    # AI todo dedupe_key prevents re-inserting dismissed suggestion
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('t1', 'acc1', 'm1', '回复报价', 'dismissed', 'ai', 'ai|m10|回复报价')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('t2', 'acc1', 'm1', '回复报价', 'suggested', 'ai', 'ai|m10|回复报价')"
    )
    rows = conn.execute("SELECT todo_id, status FROM merchant_todos WHERE contact_id='m1'").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("t1", "dismissed")]

    # Manual todos with NULL dedupe_key allow multiple distinct entries
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source) "
        "VALUES ('t3', 'acc1', 'm1', '催装箱单', 'open', 'manual')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source) "
        "VALUES ('t4', 'acc1', 'm1', '确认VAT', 'open', 'manual')"
    )
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE status='open'").fetchone()[0] == 2
    conn.close()
