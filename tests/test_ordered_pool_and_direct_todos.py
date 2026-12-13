"""Tests for Schema 35 migration, independent 'ordered' ('备货中') merchant pool,
repurchase sorting/badges, and direct-open AI todo priority ordering.
"""
from datetime import date

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.identities import is_person_identifier
from wechat_agent.services import Services
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.follow_up_rules import (
    UNCONVERTED_STAGES,
    clear_presales_ai_todos,
    compute_follow_up_priority,
    compute_follow_up_status,
)


def _migrate_to_34(conn):
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_version (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            version INTEGER NOT NULL CHECK(version>0)
        )"""
    )
    for ver, step in _MIGRATIONS:
        if ver > 34:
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


def test_ordered_stage_always_maps_to_ordered_bucket_with_repurchase_badges():
    today = date(2026, 12, 10)
    assert "已下单" not in UNCONVERTED_STAGES
    assert UNCONVERTED_STAGES == ("新建联", "需求沟通", "报价促单")

    # 1) Ordered merchant with new unverified intent floats above plain repeat customers
    p_intent, badge_intent, sk_intent = compute_follow_up_priority(
        stage="已下单",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=2.0,
        has_messages=True,
        today=today,
        unverified_intent_count=2,
        shipment_batch_count=3,
        last_order_date="2026-12-01",
    )
    assert compute_follow_up_status(stage="已下单", priority=p_intent, today=today) == "ordered"
    assert badge_intent == "新意向 2批未见单"

    # 2) Ordered merchant without unverified intent shows days since last order & batch count
    p_old, badge_old, sk_old = compute_follow_up_priority(
        stage="已下单",
        awaiting_reply=False,
        silent_hours=48.0,
        has_messages=True,
        today=today,
        shipment_batch_count=4,
        last_order_date="2026-11-20",
    )
    assert compute_follow_up_status(stage="已下单", priority=p_old, today=today) == "ordered"
    assert badge_old == "上次下单 20天前 · 共4单"
    assert (p_intent, sk_intent) < (p_old, sk_old)

    # Older repeat customer sorts ahead of recently ordered customer for low-freq check-in
    p_recent, badge_recent, sk_recent = compute_follow_up_priority(
        stage="已下单",
        awaiting_reply=False,
        silent_hours=12.0,
        has_messages=True,
        today=today,
        shipment_batch_count=2,
        last_order_date="2026-12-08",
    )
    assert badge_recent == "上次下单 2天前 · 共2单"
    assert (p_old, sk_old) < (p_recent, sk_recent)

    # 3) Ordered merchant with manual open todo stays in 'ordered' pool at top
    p_manual, badge_manual, sk_manual = compute_follow_up_priority(
        stage="已下单",
        awaiting_reply=False,
        silent_hours=10.0,
        has_messages=True,
        today=today,
        open_todo_count=1,
        has_immediate_todo=True,
        has_manual_immediate_todo=True,
        shipment_batch_count=1,
        last_order_date="2026-12-08",
    )
    assert compute_follow_up_status(stage="已下单", priority=p_manual, today=today) == "ordered"
    assert badge_manual == "老客复购"
    assert (p_manual, sk_manual) < (p_intent, sk_intent)


def test_ai_only_immediate_todo_ranks_below_manual_and_private_awaiting():
    today = date(2026, 12, 10)
    p_over, _, sk_over = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=False, silent_hours=12.0, has_messages=True,
        next_follow_up_at="2026-12-08", today=today, open_todo_count=1,
    )
    p_today, _, sk_today = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=False, silent_hours=12.0, has_messages=True,
        next_follow_up_at="2026-12-10", today=today, open_todo_count=1,
    )
    p_man, _, sk_man = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=False, silent_hours=12.0, has_messages=True,
        today=today, open_todo_count=1, has_immediate_todo=True, has_manual_immediate_todo=True,
    )
    p_priv, _, sk_priv = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=True, private_awaiting_reply=True, silent_hours=5.0,
        has_messages=True, today=today,
    )
    p_ai, badge_ai, sk_ai = compute_follow_up_priority(
        stage="报价促单", awaiting_reply=False, silent_hours=5.0, has_messages=True,
        today=today, open_todo_count=1, has_immediate_todo=True, has_manual_immediate_todo=False,
    )
    assert p_over == p_today == p_man == p_priv == p_ai == 0
    assert badge_ai == "AI待办 1项"
    assert sk_over < sk_today < sk_man < sk_priv < sk_ai


def test_schema35_migration_promotes_unconverted_and_cleans_ordered(tmp_path):
    assert SCHEMA_VERSION >= 35
    db_path = tmp_path / "upgrade34.sqlite3"
    conn = open_db(db_path)
    _migrate_to_34(conn)

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'merchant')",
        [
            ("m_ord", "已下单老客"),
            ("m_pau", "已暂缓商家"),
            ("m_unc", "询价未转化商家"),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, analysis_version) VALUES ('acc1', ?, ?, 0, 's', 2)",
        [
            ("m_ord", "备货中"),
            ("m_pau", "暂缓"),
            ("m_unc", "询价中"),
        ],
    )
    conn.executemany(
        """
        INSERT INTO merchant_todos(
            todo_id, account_id, contact_id, title, status, source, dedupe_key, created_at, updated_at
        ) VALUES (?, 'acc1', ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("td_ord_ai_sug", "m_ord", "核实平台未下单", "suggested", "ai", "verify_intent:1", "2026-12-09T01:00:00Z", "2026-12-09T01:00:00Z"),
            ("td_ord_ai_open", "m_ord", "催服务商响应", "open", "ai", "provider_timeout:1", "2026-12-09T02:00:00Z", "2026-12-09T02:00:00Z"),
            ("td_ord_man_open", "m_ord", "下周问复购", "open", "manual", None, "2026-12-09T03:00:00Z", "2026-12-09T03:00:00Z"),
            ("td_ord_ai_done", "m_ord", "已完成历史", "done", "ai", "ai|done1", "2026-12-08T01:00:00Z", "2026-12-08T01:00:00Z"),
            ("td_ord_ai_dis", "m_ord", "已拒绝历史", "dismissed", "ai", "ai|dis1", "2026-12-08T02:00:00Z", "2026-12-08T02:00:00Z"),
            ("td_pau_ai_open", "m_pau", "暂缓残留AI", "open", "ai", "ai|pau1", "2026-12-09T01:00:00Z", "2026-12-09T01:00:00Z"),
            ("td_pau_man_open", "m_pau", "暂缓人工备注待办", "open", "manual", None, "2026-12-09T02:00:00Z", "2026-12-09T02:00:00Z"),
            ("td_unc_vi1", "m_unc", "旧拆分意向1", "suggested", "ai", "verify_intent:u1", "2026-12-09T01:00:00Z", "2026-12-09T01:00:00Z"),
            ("td_unc_vi2", "m_unc", "旧拆分意向2", "suggested", "ai", "verify_intent:u2", "2026-12-09T02:00:00Z", "2026-12-09T02:00:00Z"),
            ("td_unc_ai_old", "m_unc", "旧AI建议1", "suggested", "ai", "ai|old", "2026-12-09T03:00:00Z", "2026-12-09T03:00:00Z"),
            ("td_unc_ai_new", "m_unc", "最新AI建议2", "suggested", "ai", "ai|new", "2026-12-09T05:00:00Z", "2026-12-09T05:00:00Z"),
            ("td_unc_pt", "m_unc", "群询价超时", "suggested", "ai", "provider_timeout:u1", "2026-12-09T04:00:00Z", "2026-12-09T04:00:00Z"),
        ],
    )
    conn.commit()

    migrate(conn)

    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE status='suggested'").fetchone()[0] == 0

    by_id = {
        r["todo_id"]: r["status"]
        for r in conn.execute("SELECT todo_id, status FROM merchant_todos WHERE account_id='acc1'").fetchall()
    }
    assert "td_ord_ai_sug" not in by_id
    assert "td_ord_ai_open" not in by_id
    assert by_id["td_ord_man_open"] == "open"
    assert by_id["td_ord_ai_done"] == "done"
    assert by_id["td_ord_ai_dis"] == "dismissed"

    assert "td_pau_ai_open" not in by_id
    assert by_id["td_pau_man_open"] == "open"

    assert "td_unc_vi1" not in by_id
    assert "td_unc_vi2" not in by_id
    assert "td_unc_ai_old" not in by_id
    assert by_id["td_unc_ai_new"] == "open"
    assert by_id["td_unc_pt"] == "open"
    conn.close()


def test_workspace_api_ordered_unconverted_counts_and_patch_ordered_clears_ai_todos(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, role) VALUES ('acc1', ?, ?, 0, 'merchant')",
        [
            ("m_unc", "未转化询价客"),
            ("m_ord", "已下单老客"),
            ("m_pau", "已暂缓客"),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, analysis_version) VALUES ('acc1', ?, ?, 0, 's', 2)",
        [
            ("m_unc", "报价促单"),
            ("m_ord", "已下单"),
            ("m_pau", "暂缓"),
        ],
    )
    conn.execute(
        """
        INSERT INTO merchant_demand_entries(
            entry_id, account_id, contact_id, event_date, category, summary,
            evidence_msg_ids, source, dedupe_key, order_no, channel, order_status, resolution_note
        ) VALUES ('de_ord_1', 'acc1', 'm_ord', '2026-12-01', '发货批次', '英国海运', '[]', 'ai', 'order:EU-FH261201', 'EU-FH261201', '海运', 'ordered', '')
        """
    )
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', 'm_unc', ?, 'open', ?, ?)",
        [
            ("td_ai_1", "AI识别补贴卡点", "ai", "ai|m1"),
            ("td_man_1", "人工跟进合同", "manual", None),
        ],
    )
    conn.commit()
    assert clear_presales_ai_todos(conn, "acc1", "nonexistent") == 0
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        res = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"})
        assert res.status_code == 200
        body = res.json()
        counts = body["status_counts"]
        assert counts["unconverted"] == 1
        assert counts["ordered"] == 1
        assert counts["archived"] == 1
        assert counts["todo"] == 1
        assert counts["pending_confirm"] == 0

        by_id = {x["contact_id"]: x for x in body["items"]}
        assert by_id["m_ord"]["follow_up_status"] == "ordered"
        assert by_id["m_ord"]["last_order_date"] == "2026-12-01"
        assert by_id["m_unc"]["manual_open_todo_count"] == 1
        assert by_id["m_unc"]["ai_open_todo_count"] == 1

        unc_only = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "unconverted"}).json()
        assert [x["contact_id"] for x in unc_only["items"]] == ["m_unc"]

        ord_only = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "ordered"}).json()
        assert [x["contact_id"] for x in ord_only["items"]] == ["m_ord"]

        # Patching m_unc to '已下单' must clear AI open todos while preserving manual open todos
        patched = client.patch("/api/v2/merchants/m_unc", json={"account_id": "acc1", "stage": "已下单"}).json()
        assert patched["follow_up_status"] == "ordered"
        assert patched["ai_open_todo_count"] == 0
        assert patched["manual_open_todo_count"] == 1
        assert patched["open_todo_count"] == 1


def test_future_scheduled_merchant_with_immediate_ai_todo_exposes_immediate_counts_and_null_todo_due(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, is_self, role) VALUES ('acc1', 'm1', '排期加AI客', 0, 'merchant')")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, next_follow_up_at, summary, analysis_version) VALUES ('acc1', 'm1', '报价促单', '2099-01-15', 's', 2)")
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, due_date, status, source, dedupe_key) VALUES (?, 'acc1', 'm1', ?, ?, 'open', ?, ?)",
        [
            ("td_fut_man", "下月人工回访", "2099-01-20", "manual", None),
            ("td_imm_ai", "催服务商响应：问价", None, "ai", "provider_timeout:q1"),
        ],
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        body = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        card = body["items"][0]
        assert card["follow_up_status"] == "todo"
        assert card["follow_up_badge"] == "AI待办 2项"
        assert card["manual_immediate_todo_count"] == 0
        assert card["ai_immediate_todo_count"] == 1
        assert card["next_todo_due_date"] is None


def test_manual_stage_advance_past_icebreak_clears_open_icebreak_todo(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, role) VALUES ('acc1', ?, ?, 0, 'merchant')",
        [("m1", "破冰客1"), ("m2", "破冰客2")],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) VALUES ('acc1', ?, '新建联', 's', 2)",
        [("m1",), ("m2",)],
    )
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', ?, ?, 'open', ?, ?)",
        [
            ("td_ice_1", "m1", "新客破冰", "ai", "icebreak:m1"),
            ("td_man_1", "m1", "人工备注待办", "manual", None),
            ("td_ice_2", "m2", "新客破冰", "ai", "icebreak:m2"),
        ],
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        c1 = client.patch("/api/v2/merchants/m1", json={"account_id": "acc1", "stage": "需求沟通"}).json()
        assert c1["open_todo_count"] == 1
        assert c1["manual_open_todo_count"] == 1
        assert c1["ai_open_todo_count"] == 0

        c2 = client.post("/api/v2/merchants/m2/follow-up", json={"account_id": "acc1", "stage": "报价促单", "note": "已报价"}).json()
        assert c2["card"]["open_todo_count"] == 0


def test_editing_ai_todo_promotes_to_manual_and_completing_todo_chains_next_follow_up(tmp_path):
    import asyncio
    from wechat_agent.source.contracts import ContactKey
    from wechat_agent.v2.summarizer import refresh_merchant_card

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'self1', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, is_self, role) VALUES ('acc1', 'm1', '美区商家', 0, 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm1', 'private', '美区商家')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm10', 'm1', 'm1', '2026-12-10T01:00:00Z', 'text', '整柜海运怎么收费？', 'r1', '{}')"
    )
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) VALUES ('acc1', 'm1', '报价促单', 's', 2)")
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, due_date, status, source, evidence_msg_id, dedupe_key) "
        "VALUES ('td_ai_1', 'acc1', 'm1', '跟进商家整柜询价决策', '2026-08-25', 'open', 'ai', 'm10', 'ai|m10|oldhash')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1) Edit AI todo title and clear stale due_date -> promotes source to 'manual'
        edited = client.patch(
            "/api/v2/merchants/m1/todos/td_ai_1",
            json={"account_id": "acc1", "title": "跟进整柜最新船期报价", "due_date": None},
        )
        assert edited.status_code == 200
        eb = edited.json()
        assert eb["todo"]["title"] == "跟进整柜最新船期报价"
        assert eb["todo"]["due_date"] is None
        assert eb["todo"]["source"] == "manual"
        assert eb["card"]["manual_open_todo_count"] == 1
        assert eb["card"]["ai_open_todo_count"] == 0

    # Refreshing via LLM must NOT sweep the user-edited todo and must NOT duplicate message m10
    conn2 = open_db(db_path)

    async def fake_llm(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "summary": "整柜询价",
            "evidence_msg_ids": ["m10"],
            "suggested_todos": [{"title": "跟进商家整柜询价", "due_date": "", "evidence_msg_id": "m10"}],
        }

    asyncio.run(refresh_merchant_card(conn2, ContactKey(account_id="acc1", contact_id="m1"), None, force=True, caller=fake_llm))
    open_rows = conn2.execute("SELECT todo_id, title, source FROM merchant_todos WHERE contact_id='m1' AND status='open'").fetchall()
    assert [(r["todo_id"], r["title"], r["source"]) for r in open_rows] == [
        ("td_ai_1", "跟进整柜最新船期报价", "manual")
    ]
    conn2.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 2) Complete todo with ONLY next_due_date -> atomically creates '跟进回访' open todo & records log next_follow_up_at
        done1 = client.patch(
            "/api/v2/merchants/m1/todos/td_ai_1",
            json={
                "account_id": "acc1",
                "status": "done",
                "completion_note": "已发船期报价表",
                "next_due_date": "2099-12-15",
            },
        )
        assert done1.status_code == 200
        d1 = done1.json()
        assert d1["todo"]["status"] == "done"
        assert d1["next_todo"]["title"] == "跟进回访"
        assert d1["next_todo"]["due_date"] == "2099-12-15"
        assert d1["next_todo"]["status"] == "open"
        assert d1["next_todo"]["source"] == "manual"
        assert d1["card"]["open_todo_count"] == 1
        assert d1["card"]["next_todo_due_date"] == "2099-12-15"

        logs = client.get("/api/v2/merchants/m1/logs", params={"account_id": "acc1"}).json()["items"]
        assert logs[0]["next_follow_up_at"] == "2099-12-15"
        assert "已发船期报价表" in logs[0]["note"]

        # 3) Complete chained todo with BOTH next_todo_title and next_due_date
        next_id = d1["next_todo"]["todo_id"]
        done2 = client.patch(
            f"/api/v2/merchants/m1/todos/{next_id}",
            json={
                "account_id": "acc1",
                "status": "done",
                "completion_note": "客户确认下周出货",
                "next_todo_title": "核对订舱箱单与SO",
                "next_due_date": "2099-12-18",
            },
        )
        assert done2.status_code == 200
        d2 = done2.json()
        assert d2["next_todo"]["title"] == "核对订舱箱单与SO"
        assert d2["next_todo"]["due_date"] == "2099-12-18"
        assert d2["card"]["open_todo_count"] == 1
        assert d2["card"]["next_todo_title"] == "核对订舱箱单与SO"
