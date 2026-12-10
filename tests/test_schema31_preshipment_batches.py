"""Tests for Schema 31 migration: EU-FH order_no, channel, and Plan-A closure status."""
import sqlite3

import pytest

from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db


def test_schema_31_adds_order_no_and_enforces_unique_batch_per_merchant(tmp_path):
    assert SCHEMA_VERSION >= 31
    conn = open_db(tmp_path / "schema31.sqlite3")
    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] >= 31

    cols = {r[1] for r in conn.execute("PRAGMA table_info(merchant_demand_entries)")}
    assert {"order_no", "channel", "order_status", "resolution_note"} <= cols

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', 'Azsm', 'merchant')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries("
        "entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key"
        ") VALUES ('e1', 'acc1', 'm1', '2026-11-13', '发货批次', '盐田发德国', 'EU-FH2611120002013', '海运', 'ordered', 'order:EU-FH2611120002013')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO merchant_demand_entries("
            "entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key"
            ") VALUES ('e2', 'acc1', 'm1', '2026-12-05', '发货批次', '查验重提', 'EU-FH2611120002013', '海运', 'ordered', 'other-key')"
        )

    # Multiple unverified intents with empty order_no are allowed
    conn.execute(
        "INSERT INTO merchant_demand_entries("
        "entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key"
        ") VALUES ('i1', 'acc1', 'm1', '2026-12-01', '备货意向', '300箱德国海运', '', '海运', 'unverified_intent', 'intent-1')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries("
        "entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key"
        ") VALUES ('i2', 'acc1', 'm1', '2026-12-08', '备货意向', '100箱波兰班列', '', '班列', 'unverified_intent', 'intent-2')"
    )
    conn.close()
