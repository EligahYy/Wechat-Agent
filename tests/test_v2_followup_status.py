"""Tests for Beijing timezone utilities, 4-bucket follow_up_status, and full single-card responses."""
from datetime import date, datetime, timezone

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.api.v2_workspace import (
    build_merchant_card_response,
    compute_follow_up_priority,
    compute_follow_up_status,
)
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.time_utils import beijing_day_str, beijing_today


def _seed_workspace(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES ('acc1', 'wxid_self', '我', 1, 'unknown')"
    )
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) "
        "VALUES ('acc1', 'wxid_m1', '欧洲灯具张总', 'merchant')"
    )
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) "
        "VALUES ('acc1', 'wxid_m2', '德国五金李总', 'merchant')"
    )
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role) "
        "VALUES ('acc1', 'wxid_m3', '法国暂缓王总', 'merchant')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title) "
        "VALUES ('acc1', 'priv_m1', 'private', '欧洲灯具张总')"
    )
    conn.execute(
        "INSERT INTO members(account_id, conversation_id, contact_id) "
        "VALUES ('acc1', 'priv_m1', 'wxid_m1')"
    )
    conn.execute(
        "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
        "VALUES ('acc1','m101','priv_m1','wxid_m1','2026-12-08T18:30:00Z','text','德国海派10方报价单发我','r1','{}')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,evidence_msg_ids,next_follow_up_at) "
        "VALUES ('acc1','wxid_m1','报价促单','[\"m101\"]','2026-12-09')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,next_follow_up_at) "
        "VALUES ('acc1','wxid_m2','需求沟通','2026-12-20')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,next_follow_up_at) "
        "VALUES ('acc1','wxid_m3','暂缓','2026-12-01')"
    )
    conn.commit()


def test_beijing_today_and_day_str_across_utc_midnight():
    utc_late = datetime(2026, 12, 8, 18, 30, tzinfo=timezone.utc)
    assert beijing_today(utc_late) == date(2026, 12, 9)
    assert beijing_day_str("2026-12-08T18:30:00Z") == "2026-12-09"
    assert beijing_day_str("2026-12-09T02:00:00+08:00") == "2026-12-09"
    assert beijing_day_str("not-a-date") is None
    assert beijing_day_str(None) is None


def test_compute_follow_up_status_four_buckets():
    today = date(2026, 12, 9)

    p_due, _, _ = compute_follow_up_priority(
        stage="需求沟通", awaiting_reply=False, silent_hours=10.0,
        has_messages=True, next_follow_up_at="2026-12-09", today=today,
    )
    assert compute_follow_up_status(stage="需求沟通", priority=p_due, next_follow_up_at="2026-12-09", today=today) == "todo"

    p_await, _, _ = compute_follow_up_priority(
        stage="需求沟通", awaiting_reply=True, silent_hours=5.0,
        has_messages=True, next_follow_up_at=None, today=today,
    )
    assert compute_follow_up_status(stage="需求沟通", priority=p_await, next_follow_up_at=None, today=today) == "todo"

    p_ord, _, _ = compute_follow_up_priority(
        stage="已下单", awaiting_reply=False, silent_hours=72.0,
        has_messages=True, next_follow_up_at=None, shipment_batch_count=2, last_order_date="2026-12-01", today=today,
    )
    assert compute_follow_up_status(stage="已下单", priority=p_ord, next_follow_up_at=None, today=today) == "ordered"

    p_sched, _, _ = compute_follow_up_priority(
        stage="需求沟通", awaiting_reply=False, silent_hours=10.0,
        has_messages=True, next_follow_up_at="2026-12-12", today=today,
    )
    assert compute_follow_up_status(stage="需求沟通", priority=p_sched, next_follow_up_at="2026-12-12", today=today) == "scheduled"

    p_normal, _, _ = compute_follow_up_priority(
        stage="新建联", awaiting_reply=False, silent_hours=12.0,
        has_messages=True, next_follow_up_at=None, today=today,
    )
    assert compute_follow_up_status(stage="新建联", priority=p_normal, next_follow_up_at=None, today=today) == "normal"

    p_arch, _, _ = compute_follow_up_priority(
        stage="暂缓", awaiting_reply=True, silent_hours=2.0,
        has_messages=True, next_follow_up_at="2026-12-01", today=today,
    )
    assert compute_follow_up_status(stage="暂缓", priority=p_arch, next_follow_up_at="2026-12-01", today=today) == "archived"
    assert compute_follow_up_status(stage="无效", priority=6, next_follow_up_at="2026-12-01", today=today) == "archived"


def test_workspace_api_returns_status_counts_and_full_single_cards(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)

    card = build_merchant_card_response(conn, "acc1", "wxid_m1", today=date(2026, 12, 9))
    assert card["display_name"] == "欧洲灯具张总"
    assert card["follow_up_status"] == "todo"
    assert len(card["evidence_snippets"]) == 1
    assert card["evidence_snippets"][0]["message_id"] == "m101"
    conn.close()

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    with TestClient(app) as client:
        res = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"})
        assert res.status_code == 200
        body = res.json()
        assert "status_counts" in body
        assert body["status_counts"]["archived"] == 1
        assert body["status_counts"]["active"] == 2
        by_id = {item["contact_id"]: item for item in body["items"]}
        assert by_id["wxid_m1"]["follow_up_status"] == "todo"
        assert by_id["wxid_m3"]["follow_up_status"] == "archived"

        patch_res = client.patch(
            "/api/v2/merchants/wxid_m1",
            json={"account_id": "acc1", "stage": "报价促单", "next_follow_up_at": "2099-01-01"},
        )
        assert patch_res.status_code == 200
        patched = patch_res.json()
        assert patched["display_name"] == "欧洲灯具张总"
        assert patched["stage"] == "报价促单"
        assert "follow_up_status" in patched
        assert "follow_up_badge" in patched
        assert len(patched["evidence_snippets"]) == 1

        checkin_res = client.post(
            "/api/v2/merchants/wxid_m1/follow-up",
            json={"account_id": "acc1", "note": "已发方案", "next_follow_up_at": "2099-01-02"},
        )
        assert checkin_res.status_code == 200
        checkin = checkin_res.json()
        assert checkin["card"]["display_name"] == "欧洲灯具张总"
        assert checkin["card"]["follow_up_status"] == "scheduled"
        assert checkin["log"]["note"] == "已发方案"
