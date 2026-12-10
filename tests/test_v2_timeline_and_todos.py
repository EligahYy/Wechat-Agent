"""Tests for EU-FH batch dossier, Plan-A unverified intent closure, and pre-shipment todos."""
import asyncio
from datetime import date, datetime, timedelta, timezone

from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.summarizer import SUMMARIZE_PROMPT, refresh_merchant_card


def _seed(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'self1', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', '安新', 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm1', 'private', '安新')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm1', 'm1')")
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','m10','dm1','m1','2026-11-15T05:00:00Z','text','订单号EU-FH2611120002013---盐田 德国海运整柜','r1','{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','m20','dm1','m1','2026-12-01T05:00:00Z','text','准备再备300箱蜡烛发德国班列，还没下单','r1','{}')"
    )
    conn.commit()


def test_preshipment_prompt_contains_three_channels_and_postshipment_blacklist():
    for token in ("海运", "班列", "卡航", "EU-FH", "清关", "查验", "付款", "尾程", "面单"):
        assert token in SUMMARIZE_PROMPT


def test_ai_refresh_locks_eu_fh_first_date_and_auto_links_unverified_intent_todo(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed(conn)

    async def caller_round1(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "方案对接",
            "goods_summary": "蜡烛300箱",
            "route_quote": "德国班列与海运比价",
            "blocker": "班列报价待确认",
            "summary": "已发盐田整柜，计划再备300箱走德国班列",
            "evidence_msg_ids": ["m10", "m20"],
            "demand_entries": [
                {
                    "event_date": "2026-12-01",
                    "category": "发货批次",
                    "order_no": "EU-FH2611120002013",
                    "channel": "海运",
                    "summary": "盐田发德国海运整柜",
                    "evidence_msg_ids": ["m10"],
                },
                {
                    "event_date": "2026-12-01",
                    "category": "备货意向",
                    "order_no": "",
                    "channel": "班列",
                    "summary": "300箱蜡烛发德国班列",
                    "evidence_msg_ids": ["m20"],
                },
            ],
            "suggested_todos": [
                {
                    "title": "回复德国班列最新报价与截单时间",
                    "due_date": "2026-12-09",
                    "evidence_msg_id": "m20",
                }
            ],
        }

    key = ContactKey(account_id="acc1", contact_id="m1")
    asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=caller_round1))

    # EU-FH batch keeps first-seen date 2026-11-15 (not overwritten by 2026-12-01) and enriches summary
    batch = conn.execute(
        "SELECT event_date, category, order_no, channel, order_status, summary "
        "FROM merchant_demand_entries WHERE contact_id='m1' AND order_no='EU-FH2611120002013'"
    ).fetchone()
    assert batch["event_date"] == "2026-11-15"
    assert batch["category"] == "发货批次"
    assert batch["channel"] == "海运"
    assert batch["order_status"] == "ordered"
    assert batch["summary"] == "盐田发德国海运整柜"

    # Unverified intent recorded with Plan-A auto-linked verification todo
    intent = conn.execute(
        "SELECT category, channel, order_status FROM merchant_demand_entries WHERE contact_id='m1' AND order_no=''"
    ).fetchone()
    assert intent["category"] == "备货意向"
    assert intent["channel"] == "班列"
    assert intent["order_status"] == "unverified_intent"

    todos = conn.execute("SELECT todo_id, status, title FROM merchant_todos WHERE contact_id='m1'").fetchall()
    titles = [r["title"] for r in todos]
    assert not any("核实平台未下单" in t for t in titles)
    assert any("回复德国班列最新报价" in t for t in titles)

    # Dismiss all suggested todos and re-run refresh: none should be resurrected
    conn.execute("UPDATE merchant_todos SET status='dismissed' WHERE contact_id='m1'")
    conn.commit()
    asyncio.run(refresh_merchant_card(conn, key, None, force=True, caller=caller_round1))
    statuses = {r["status"] for r in conn.execute("SELECT status FROM merchant_todos WHERE contact_id='m1'")}
    assert statuses == {"dismissed"}
    conn.close()


def test_plan_a_closure_backfill_cleanup_and_todos_rest_api(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import create_app
    from wechat_agent.config import Settings
    from wechat_agent.services import Services

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed(conn)
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, last_followed_at) "
        "VALUES ('acc1', 'm1', '需求沟通', ?)",
        (datetime.now(timezone.utc).isoformat(),),
    )
    # Seed a legacy AI noise row and a manual row to test cleanup-legacy
    conn.execute(
        "INSERT INTO merchant_demand_entries("
        "entry_id, account_id, contact_id, event_date, category, summary, source, dedupe_key, order_no, channel, order_status"
        ") VALUES ('leg1', 'acc1', 'm1', '2026-11-20', '异常卡点', '海关查验延迟', 'ai', 'leg-1', '', '', 'unverified_intent')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries("
        "entry_id, account_id, contact_id, event_date, category, summary, source, dedupe_key, order_no, channel, order_status"
        ") VALUES ('man1', 'acc1', 'm1', '2026-11-21', '合规资质', '人工录入保留', 'manual', 'man-1', '', '', 'unverified_intent')"
    )
    conn.commit()
    conn.close()

    client = TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False)))

    # 1. Zero-LLM backfill scans EU-FH2611120002013 from messages
    r = client.post("/api/v2/pipeline/backfill-shipments", json={"account_id": "acc1"})
    assert r.status_code == 200
    assert r.json()["orders_inserted"] == 1

    # 2. Cleanup legacy AI noise preserves manual entry and EU-FH batch
    r = client.post("/api/v2/merchants/m1/demand-entries/cleanup-legacy", params={"account_id": "acc1"})
    assert r.status_code == 200
    assert r.json()["deleted_count"] == 1
    assert r.json()["card"]["shipment_batch_count"] == 1

    # 3. Create unverified intent and upgrade in-place with a brand-new EU-FH order
    r = client.post(
        "/api/v2/merchants/m1/demand-entries",
        json={"account_id": "acc1", "event_date": "2026-12-08", "category": "备货意向", "channel": "卡航", "summary": "200箱发波兰卡航"},
    )
    assert r.status_code == 200
    intent1_id = r.json()["entry"]["entry_id"]
    assert r.json()["entry"]["order_status"] == "unverified_intent"

    r = client.patch(
        f"/api/v2/merchants/m1/demand-entries/{intent1_id}",
        json={"account_id": "acc1", "action": "convert", "order_no": "EU-FH2612090001"},
    )
    assert r.status_code == 200
    assert r.json()["entry"]["order_status"] == "ordered"
    assert r.json()["entry"]["order_no"] == "EU-FH2612090001"
    assert r.json()["card"]["shipment_batch_count"] == 2

    # 4. Create second intent and convert to ALREADY-EXISTING order -> graceful merge as 'converted' (no 500!)
    r = client.post(
        "/api/v2/merchants/m1/demand-entries",
        json={"account_id": "acc1", "event_date": "2026-12-08", "category": "备货意向", "channel": "海运", "summary": "重复意向"},
    )
    intent2_id = r.json()["entry"]["entry_id"]
    r = client.patch(
        f"/api/v2/merchants/m1/demand-entries/{intent2_id}",
        json={"account_id": "acc1", "action": "convert", "order_no": "EU-FH2611120002013"},
    )
    assert r.status_code == 200
    assert r.json()["entry"]["order_status"] == "converted"
    assert "EU-FH2611120002013" in r.json()["entry"]["resolution_note"]

    # 5. Create third intent and close as external loss with reason
    r = client.post(
        "/api/v2/merchants/m1/demand-entries",
        json={"account_id": "acc1", "event_date": "2026-12-09", "category": "备货意向", "channel": "海运", "summary": "500箱德国海运"},
    )
    intent3_id = r.json()["entry"]["entry_id"]
    r = client.patch(
        f"/api/v2/merchants/m1/demand-entries/{intent3_id}",
        json={"account_id": "acc1", "action": "external", "resolution_note": "客户反馈外部海运便宜200/方"},
    )
    assert r.status_code == 200
    assert r.json()["entry"]["order_status"] == "external"
    assert "200/方" in r.json()["entry"]["resolution_note"]

    # 6. Create & complete pre-shipment todo
    r = client.post(
        "/api/v2/merchants/m1/todos",
        json={"account_id": "acc1", "title": "回复德国海运最新报价", "due_date": (date.today() + timedelta(days=10)).isoformat()},
    )
    assert r.status_code == 200
    todo_id = r.json()["todo"]["todo_id"]
    assert r.json()["card"]["follow_up_status"] == "scheduled"

    r = client.patch(
        f"/api/v2/merchants/m1/todos/{todo_id}",
        json={"account_id": "acc1", "status": "done", "completion_note": "已发海运和班列对比报价"},
    )
    assert r.status_code == 200
    assert r.json()["todo"]["status"] == "done"
    assert r.json()["card"]["open_todo_count"] == 0


def test_prepare_refresh_works_on_readonly_connection(tmp_path):
    from wechat_agent.storage.db import open_existing_db
    from wechat_agent.v2.summarizer import _prepare_refresh

    db_path = tmp_path / "ro.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed(conn)
    conn.close()

    ro = open_existing_db(db_path, readonly=True)
    try:
        empty, prepared = _prepare_refresh(ro, ContactKey(account_id="acc1", contact_id="m1"), force=True)
        assert empty is None
        assert prepared is not None
    finally:
        ro.close()
