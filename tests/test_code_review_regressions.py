"""Regression tests pinning all Critical & Important findings from whole-branch Code Review."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator
from wechat_agent.v2.companies_service import (
    create_company,
    create_company_todo,
    create_or_update_shipment,
    get_company_detail,
    list_companies,
    merge_companies,
    update_company_todo,
    upsert_company_shop,
)
from wechat_agent.v2.rolling_engine import refresh_company_rolling_state, run_company_rolling_pipeline_short_conn


def test_completed_ai_todo_does_not_poison_future_same_kind_ai_todos_and_rest_todos_stay_manual(tmp_path):
    """Critical #1: Completing/dismissing an AI todo must allow future AI todos of the same kind; REST POST /todos must set source='manual'."""
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        co = create_company(conn, "acc1", "盈客贸易")
        cid = co["company_id"]

        # Monday AI todo created and completed
        td1 = create_company_todo(
            conn, "acc1", cid,
            title="周一回复卡航报价", kind="reply_inquiry", reason="周一询价", source="ai",
        )
        assert td1["status"] == "open"
        update_company_todo(conn, "acc1", td1["todo_id"], status="done")

        # Tuesday brand-new AI todo of same kind='reply_inquiry' MUST create a fresh open todo!
        td2 = create_company_todo(
            conn, "acc1", cid,
            title="周二回复海运整柜报价", kind="reply_inquiry", reason="周二新询价", source="ai",
        )
        assert td2["todo_id"] != td1["todo_id"]
        assert td2["status"] == "open"
        conn.commit()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # Human-created REST todo with kind='follow_quote' must still have source='manual' so L2 never auto-closes it
        r = client.post(
            f"/api/v2/companies/{cid}/todos",
            json={"account_id": "acc1", "title": "人工创建的报价回访", "kind": "follow_quote"},
        )
        assert r.status_code == 200
        assert r.json()["source"] == "manual"


def test_l2_advances_watermark_by_message_timestamp_not_wall_clock_and_reads_newly_bound_colleague(tmp_path):
    """Critical #2: >60 backlog messages must not drop 61..75, and binding a colleague with slightly older messages must be analyzed."""
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', ?, ?, 0, 'active', 'merchant')",
            [("c_boss", "王总"), ("c_col", "小李")],
        )
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)",
            [("c_boss", "王总"), ("c_col", "小李")],
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            [("c_boss", "c_boss"), ("c_col", "c_col")],
        )
        co = create_company(conn, "acc1", "盈客贸易", primary_contact_id="c_boss")
        cid = co["company_id"]
        # Pretend company was initialized at 08:00Z, then 70 backlog messages arrived between 09:00Z and 10:09Z
        conn.execute("UPDATE companies SET last_analyzed_at = '2026-12-14T08:00:00Z' WHERE company_id = ?", (cid,))
        for i in range(70):
            hh = 9 + (i // 60)
            mm = i % 60
            ts = f"2026-12-14T{hh:02d}:{mm:02d}:00Z"
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, 'c_boss', 'c_boss', ?, 'text', ?, 'r1', '{}')",
                (f"m_{i:03d}", ts, f"货盘消息 #{i}"),
            )
        # Colleague spoke at 09:30Z before being bound
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_col_1', 'c_col', 'c_col', '2026-12-14T09:30:00Z', 'text', '小李补充箱单 50 箱', 'r1', '{}')"
        )
        conn.commit()

        seen_msg_ids: list[str] = []

        async def fake_l2(_sys: str, payload: str) -> dict:
            data = json.loads(payload)
            for m in data["delta_messages"]:
                seen_msg_ids.append(m["msg_id"])
            return {"updated_rolling_memory": "已更新", "recommended_stage": "需求沟通"}

        # Pass 1 consumes first 60 messages (m_000 .. m_059)
        asyncio.run(refresh_company_rolling_state(conn, "acc1", cid, llm_caller=fake_l2))
        assert "m_059" in seen_msg_ids
        assert "m_069" not in seen_msg_ids

        # Pass 2 MUST consume remaining m_060 .. m_069 (not dropped by wall-clock _utc_now()!)
        asyncio.run(refresh_company_rolling_state(conn, "acc1", cid, llm_caller=fake_l2))
        assert "m_069" in seen_msg_ids

        # Now bind colleague c_col -> next refresh MUST pick up m_col_1 even though 09:30Z < 10:09Z!
        from wechat_agent.v2.companies_service import bind_company_contact
        bind_company_contact(conn, "acc1", cid, "c_col")
        seen_msg_ids.clear()
        asyncio.run(refresh_company_rolling_state(conn, "acc1", cid, llm_caller=fake_l2))
        assert "m_col_1" in seen_msg_ids


def test_l1_runs_before_offline_seeder_and_get_endpoints_do_not_resurrect_deleted_shipments(tmp_path):
    """Critical #3 & Important #1: L1 must route dedicated_group colleagues to merge_suggestions before offline seeding; GET /companies must be pure read-only and never resurrect deleted shipments."""
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', ?, ?, 0, 'active', ?)",
            [
                ("c_boss", "王总", "merchant"),
                ("c_col", "小李船务", "merchant"),  # Even if already marked merchant, dedicated_group L1 must suggest merge, not duplicate!
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_ded', 'group', '盈客对接群')")
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_ded', ?)",
            [("c_boss",), ("c_col",)],
        )
        co = create_company(conn, "acc1", "深圳盈客", primary_contact_id="c_boss")
        cid = co["company_id"]
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_ord_1', 'grp_ded', 'c_col', '2026-12-14T10:00:00Z', 'text', '单号 EU-FH2612147777 已建好', 'r1', '{}')"
        )
        conn.commit()

    async def fake_llm(sys_prompt: str, payload: str) -> dict:
        if "全量会话路由器" in sys_prompt:
            return {
                "scene_type": "dedicated_group",
                "topic_hint": "盈客专群",
                "demand_merchants": [{"sender_id": "c_col", "evidence_msg_id": "m_ord_1", "reason": "发单号"}],
                "supply_or_internal_ids": [],
            }
        return {"updated_rolling_memory": "已建单", "recommended_stage": "已下单"}

    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=fake_llm))

    with closing(open_db(db_path)) as conn:
        cos = list_companies(conn, "acc1")["items"]
        # c_col routed to merge_suggestions on 深圳盈客, NOT exploded into a 2nd company!
        assert [c["company_name"] for c in cos] == ["深圳盈客"]
        det = get_company_detail(conn, "acc1", cid)
        assert [m["contact_id"] for m in det["merge_suggestions"]] == ["c_col"]

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # Delete the shipment, then hit GET /api/v2/companies & GET /api/v2/todos/feed -> deleted shipment must NOT resurrect!
        det_before = client.get(f"/api/v2/companies/{cid}", params={"account_id": "acc1"}).json()
        for sh in det_before["shipments"]:
            client.delete(f"/api/v2/companies/{cid}/shipments/{sh['shipment_id']}", params={"account_id": "acc1"})

        client.get("/api/v2/companies", params={"account_id": "acc1"})
        client.get("/api/v2/todos/feed", params={"account_id": "acc1"})
        det_after = client.get(f"/api/v2/companies/{cid}", params={"account_id": "acc1"}).json()
        assert det_after["shipments"] == []


def test_shipment_duplicate_order_returns_422_shop_steal_blocked_evidence_day_accurate_and_merge_preserves_ordered(tmp_path):
    """Critical #4, Important #3, Important #4, Focus #5: No 500 on duplicate order_no, no silent shop steal, accurate evidence_snippet.day, and merge preserves ordered shipment fields."""
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', 'c1', '王总', 0, 'active', 'merchant')"
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c1', 'private', '王总')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c1', 'c1')")
        # Message sent on 2026-12-10 about a future shipment event_date 2026-12-20
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_dec10', 'c1', 'c1', '2026-12-10T06:00:00Z', 'text', '20号发20箱灯具', 'r1', '{}')"
        )
        co_a = create_company(conn, "acc1", "公司A", primary_contact_id="c1")
        co_b = create_company(conn, "acc1", "公司B")
        upsert_company_shop(conn, "acc1", co_a["company_id"], "SHOP-A1", shop_name="Shop A1")

        # Merge data-loss test: target has 'intent' with dedupe_key='batch1', source has 'ordered' with order_no='EU-FH9001' & same dedupe_key='batch1'
        create_or_update_shipment(
            conn, "acc1", co_a["company_id"],
            event_date="2026-12-20", status="intent", cargo_summary="20箱灯具",
            evidence_msg_ids=["m_dec10"], dedupe_key="batch1",
        )
        create_or_update_shipment(
            conn, "acc1", co_b["company_id"],
            event_date="2026-12-20", status="ordered", order_no="EU-FH9001",
            cargo_summary="20箱灯具", dedupe_key="batch1",
        )
        merged = merge_companies(conn, "acc1", co_a["company_id"], co_b["company_id"])
        sh_merged = merged["shipments"][0]
        assert sh_merged["status"] == "ordered"
        assert sh_merged["order_no"] == "EU-FH9001"
        # Important #3: shipment carries evidence_snippet with actual message day 2026-12-10 (not event_date 2026-12-20!)
        assert sh_merged["evidence_snippet"]["day"] == "2026-12-10"
        conn.commit()

    co_c_id = None
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        co_c = client.post("/api/v2/companies", json={"account_id": "acc1", "company_name": "公司C"}).json()
        co_c_id = co_c["company_id"]

        # Important #4: Attempting to bind SHOP-A1 (owned by 公司A) onto 公司C must return 422, not silently steal it!
        steal_res = client.post(
            f"/api/v2/companies/{co_c_id}/shops",
            json={"account_id": "acc1", "shop_id": "SHOP-A1", "shop_name": "Steal"},
        )
        assert steal_res.status_code == 422

        # Critical #4: Creating a second shipment and PATCHing it to collide with existing order_no 'EU-FH9001' returns 422, not 500!
        sh2 = client.post(
            f"/api/v2/companies/{co_a['company_id']}/shipments",
            json={"account_id": "acc1", "status": "intent", "cargo_summary": "另一批货"},
        ).json()
        dup_patch = client.patch(
            f"/api/v2/companies/{co_a['company_id']}/shipments/{sh2['shipment_id']}",
            json={"account_id": "acc1", "order_no": "EU-FH9001"},
        )
        assert dup_patch.status_code == 422

        # Critical #4b: PATCHing quote_note with blank order_no="" must NOT lock order_no from future AI updates!
        ok_patch = client.patch(
            f"/api/v2/companies/{co_a['company_id']}/shipments/{sh2['shipment_id']}",
            json={"account_id": "acc1", "order_no": "", "quote_note": "15.5/KG"},
        )
        assert ok_patch.status_code == 200

    with closing(open_db(db_path)) as conn:
        row = conn.execute("SELECT field_locks_json FROM company_shipments WHERE shipment_id = ?", (sh2["shipment_id"],)).fetchone()
        locks = json.loads(row["field_locks_json"])
        assert "order_no" not in locks
        assert locks.get("quote_note") is True
