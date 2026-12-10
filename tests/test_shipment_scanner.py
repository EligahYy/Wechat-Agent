"""Tests for deterministic EU-FH shipment order scanner and 3-channel normalizer."""
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.shipment_scanner import (
    VALID_CHANNELS,
    backfill_merchant_shipments,
    extract_eu_fh_orders,
    normalize_channel,
)


def test_extract_eu_fh_orders_handles_multiple_orders_and_trailing_dashes():
    text = "订单号eu-fh2611120002013---盐田 订单号EU-FH2611120002017---天津 重复EU-FH2611120002013"
    assert extract_eu_fh_orders(text) == ["EU-FH2611120002013", "EU-FH2611120002017"]


def test_normalize_channel_maps_to_three_platform_channels():
    assert VALID_CHANNELS == ("海运", "班列", "卡航")
    assert normalize_channel("德国海派整柜") == "海运"
    assert normalize_channel("海卡双清") == "海运"
    assert normalize_channel("中欧班列铁路30天") == "班列"
    assert normalize_channel("铁派/火车") == "班列"
    assert normalize_channel("卡航极速") == "卡航"
    assert normalize_channel("卡派") == "卡航"
    assert normalize_channel("空派快递") == ""


def test_backfill_locks_first_seen_date_and_splits_multi_order_message(tmp_path):
    conn = open_db(tmp_path / "scanner.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', 'Azsm', 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm1', 'private', 'Azsm')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm1', 'm1')")

    # Nov 13: single message contains TWO EU-FH orders (Yantian & Tianjin, sea freight)
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','msg1','dm1','m1','2026-11-13T05:52:00Z','text','订单号EU-FH2611120002013---盐田 订单号EU-FH2611120002017---天津 德国整柜海运','r1','{}')"
    )
    # Dec 05: customs inspection follow-up re-mentions one old order
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','msg2','dm1','m1','2026-12-05T09:00:00Z','text','EU-FH2611120002013 海关查验放行了吗？','r1','{}')"
    )
    conn.commit()

    first = backfill_merchant_shipments(conn, "acc1")
    assert first["merchants_scanned"] == 1
    assert first["orders_found"] == 2
    assert first["orders_inserted"] == 2

    rows = conn.execute(
        "SELECT order_no, event_date, category, channel, order_status, evidence_msg_ids "
        "FROM merchant_demand_entries WHERE account_id='acc1' AND contact_id='m1' ORDER BY order_no"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0]["order_no"] == "EU-FH2611120002013"
    assert rows[0]["event_date"] == "2026-11-13"  # locked to first-seen date, NOT Dec 05
    assert rows[0]["category"] == "发货批次"
    assert rows[0]["channel"] == "海运"
    assert rows[0]["order_status"] == "ordered"
    assert "msg1" in rows[0]["evidence_msg_ids"]
    assert rows[1]["order_no"] == "EU-FH2611120002017"
    assert rows[1]["event_date"] == "2026-11-13"

    # Second run is completely idempotent
    second = backfill_merchant_shipments(conn, "acc1")
    assert second["orders_inserted"] == 0
    conn.close()
