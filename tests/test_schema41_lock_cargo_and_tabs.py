"""TDD regression suite for Schema 41:
- Task 1: SQLite write-lock release across slow LLM calls + metadata_candidate message-backed private chats + hidden_silent_count.
"""
from __future__ import annotations
import json

import asyncio
import sqlite3
import threading

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.effective_comm import collect_effective_communications
from wechat_agent.v2.rolling_engine import scan_incremental_conversations


def test_concurrent_contact_role_update_succeeds_while_rolling_engine_awaits_slow_llm(tmp_path):
    """Reproduces exact user traceback: POST /api/v2/contacts/roles failing with
    sqlite3.OperationalError: database is locked while scan_incremental_conversations awaits LLM.
    """
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', '我方', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_bound', '已建档客户', 0, 'merchant', 1)")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_target', '待改身份联系人', 0, 'unknown')")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_1', '已建档公司', 1, 'c_bound', '需求沟通')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_bound', 'cmp_1')")

    # Conversation 1 (older timestamp -> processed FIRST in loop): fast-path bound private chat that upserts conversation_watermarks
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_bound', 'private', '已建档客户')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_fast_1', 'c_bound', 'c_bound', '2026-12-17T02:00:00Z', 'text', '收到报价了', 'r1', '{}')"
    )

    # Conversation 2 (processed SECOND in loop): group chat that invokes await llm_caller(...)
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_slow', 'group', '欧区询价群')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_slow_1', 'grp_slow', 'c_target', '2026-12-17T01:00:00Z', 'text', '请问德国海运20箱怎么走？', 'r1', '{}')"
    )
    # Note: scan_incremental_conversations orders by last_msg_at DESC, so c_bound (02:00) runs BEFORE grp_slow (01:00)!
    conn.commit()
    conn.close()

    llm_entered = threading.Event()
    allow_llm_finish = threading.Event()
    role_update_result: dict[str, object] = {}

    def _concurrent_writer():
        llm_entered.wait(timeout=5.0)
        # Open a second connection with short busy_timeout (300ms) simulating concurrent POST /api/v2/contacts/roles
        c_write = sqlite3.connect(db_path, timeout=0.3)
        c_write.execute("PRAGMA busy_timeout=300")
        try:
            c_write.execute("BEGIN IMMEDIATE")
            c_write.execute(
                "UPDATE contacts SET role = 'provider', role_locked = 1, role_source = 'manual' WHERE account_id = 'acc1' AND contact_id = 'c_target'"
            )
            c_write.commit()
            role_update_result["ok"] = True
        except Exception as exc:
            role_update_result["ok"] = False
            role_update_result["error"] = repr(exc)
        finally:
            c_write.close()
            allow_llm_finish.set()

    writer_thread = threading.Thread(target=_concurrent_writer, daemon=True)
    writer_thread.start()

    async def slow_llm(_sys: str, _payload: str):
        llm_entered.set()
        while not allow_llm_finish.is_set():
            await asyncio.sleep(0.02)
        return {
            "scene_type": "multi_merchant_group",
            "topic_hint": "海运询价",
            "demand_merchants": [],
            "supply_or_internal_ids": [],
        }

    scan_conn = open_db(db_path)
    try:
        asyncio.run(scan_incremental_conversations(scan_conn, "acc1", llm_caller=slow_llm))
    finally:
        scan_conn.close()
    writer_thread.join(timeout=5.0)

    assert role_update_result.get("ok") is True, f"Concurrent role update failed with DB lock: {role_update_result}"


def test_metadata_candidate_private_chats_with_real_messages_enter_effective_comm_while_zero_msg_stubs_report_hidden_silent_count(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', '我方', 1, 'unknown')")

    # 1. Closed-session private chat (provenance='metadata_candidate') WITH real logistics talk -> MUST enter effective_comm & L1!
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_closed_biz', '滑掉会话老卖家', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'c_closed_biz', 'private', '滑掉会话老卖家', 'metadata_candidate')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_cb_1', 'c_closed_biz', 'c_closed_biz', '2026-11-20T03:00:00Z', 'text', '下个月有一批货发英国仓', 'r1', '{}')"
    )

    # 2. Closed-session private chat (provenance='metadata_candidate') WITH normal personal daily talk -> MUST appear in directory as unknown!
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_closed_friend', '大学同学阿杰', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'c_closed_friend', 'private', '大学同学阿杰', 'metadata_candidate')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_cf_1', 'c_closed_friend', 'c_closed_friend', '2026-11-18T05:00:00Z', 'text', '周六晚上一起出来聚餐吃火锅吗', 'r1', '{}')"
    )

    # 3. True 0-message metadata_candidate stub & greeting-only contact -> hidden by default, counted in hidden_silent_count
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_zero_stub', '零发言群路人', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'c_zero_stub', 'private', '零发言群路人', 'metadata_candidate')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_greet_stub', '仅打招呼号', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'c_greet_stub', 'private', '仅打招呼号', 'session')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_gs_1', 'c_greet_stub', 'c_greet_stub', '2026-11-10T01:00:00Z', 'text', '你好 [表情]', 'r1', '{}')"
    )
    conn.commit()

    profiles = collect_effective_communications(conn, "acc1")
    assert "c_closed_biz" in profiles
    assert "c_closed_friend" in profiles
    assert "c_zero_stub" not in profiles
    assert "c_greet_stub" not in profiles
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        res_default = client.get("/api/v2/contacts/directory", params={"account_id": "acc1"}).json()
        cids_default = {it["contact_id"] for it in res_default["items"]}
        assert cids_default == {"c_closed_biz", "c_closed_friend"}
        assert res_default["hidden_silent_count"] == 2

        res_all = client.get("/api/v2/contacts/directory", params={"account_id": "acc1", "direct_only": "false"}).json()
        cids_all = {it["contact_id"] for it in res_all["items"]}
        assert cids_all == {"c_closed_biz", "c_closed_friend", "c_zero_stub", "c_greet_stub"}


def test_schema41_migration_backfills_structured_5_field_cargo_profile_and_strips_meaningless_filler(tmp_path):
    from wechat_agent.identities import is_person_identifier
    from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration
    from wechat_agent.v2.companies_service import list_companies

    assert SCHEMA_VERSION >= 41
    db_path = tmp_path / "mig_40_to_41.sqlite3"
    conn = open_db(db_path)
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 41:
            break
        if callable(mig):
            mig(conn)
        else:
            _run_sql_migration(conn, mig)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))
    conn.commit()

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_real', '张呈建', 0, 'merchant', 1)")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_empty', '007', 0, 'merchant', 1)")

    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, rolling_memory) "
        "VALUES ('acc1', 'cmp_real', '张呈建', 1, 'c_real', '已下单', '货盘: 除湿器（带磁不带电），每周约200方 航线报价: 深圳发德国eling仓，海运包税6.3+1元/kg')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_real', 'cmp_real')")
    conn.execute(
        "INSERT INTO company_shipments(shipment_id, account_id, company_id, event_date, status, channel, cargo_summary, target_warehouse, quote_note, source, dedupe_key) "
        "VALUES ('sh_1', 'acc1', 'cmp_real', '2026-12-15', 'ordered', '海运', '除湿器（带磁） 5方', '德国eling仓', '6.3+1元/kg', 'ai', 'ai:1')"
    )

    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, rolling_memory) "
        "VALUES ('acc1', 'cmp_empty', '007', 1, 'c_empty', '新建联', '近期无头程相关有效沟通')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_empty', 'cmp_empty')")
    conn.commit()

    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION

    items_by_id = {it["company_id"]: it for it in list_companies(conn, "acc1")["items"]}
    cp_real = items_by_id["cmp_real"]["cargo_profile"]
    assert "德国" in cp_real["target_markets"]
    assert "海运" in cp_real["preferred_channels"]
    assert "除湿器" in cp_real["cargo_category"]
    assert cp_real["typical_volume"] != ""
    assert "6.3+1" in cp_real["latest_quote_summary"]

    empty_co = items_by_id["cmp_empty"]
    assert empty_co["rolling_memory"] == ""
    assert empty_co["cargo_profile_summary"] == ""
    assert all(v == "" for v in empty_co["cargo_profile"].values())
    conn.close()


def test_manual_cargo_profile_patch_locks_fields_against_l2_ai_overwrite_and_searches_structured_fields(tmp_path):
    from wechat_agent.v2.rolling_engine import refresh_company_rolling_state

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', '我方', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c1', '王总', 0, 'merchant', 1)")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_1', '深圳盈客', 1, 'c1', '报价促单')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c1', 'cmp_1')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c1', 'private', '王总')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm1', 'c1', 'c1', '2026-12-17T03:00:00Z', 'text', '最新卡航多少钱一公斤？', 'r1', '{}')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        r_patch = client.patch(
            "/api/v2/companies/cmp_1",
            json={
                "account_id": "acc1",
                "target_markets": "德国 DTM2 / 法国",
                "preferred_channels": "卡航包税",
                "cargo_category": "不锈钢餐厨具",
                "typical_volume": "每周30箱",
            },
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["cargo_profile"]["cargo_category"] == "不锈钢餐厨具"

        # Search matches structured cargo_category!
        r_search = client.get("/api/v2/companies", params={"account_id": "acc1", "q": "不锈钢餐厨具"}).json()
        assert [it["company_id"] for it in r_search["items"]] == ["cmp_1"]

    # Now run L2 AI refresh returning a conflicting target_markets ('波兰') + unlocked latest_quote_summary ('卡航 15.8/kg')
    c2 = open_db(db_path)

    async def fake_l2(_sys: str, _payload: str):
        return {
            "updated_rolling_memory": "近期无头程相关有效沟通",
            "recommended_stage": "报价促单",
            "target_markets": "波兰",
            "preferred_channels": "空派",
            "cargo_category": "杂货",
            "typical_volume": "1箱",
            "latest_quote_summary": "卡航 15.8/kg",
            "shipments": [],
            "upsert_todos": [],
            "resolve_todo_ids": [],
        }

    asyncio.run(refresh_company_rolling_state(c2, "acc1", "cmp_1", llm_caller=fake_l2))
    c2.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        detail = client.get("/api/v2/companies/cmp_1", params={"account_id": "acc1"}).json()
        cp = detail["company"]["cargo_profile"]
        # Locked fields stay untouched; unlocked latest_quote_summary updates; filler rolling_memory stripped!
        assert cp["target_markets"] == "德国 DTM2 / 法国"
        assert cp["preferred_channels"] == "卡航包税"
        assert cp["cargo_category"] == "不锈钢餐厨具"
        assert cp["typical_volume"] == "每周30箱"
        assert cp["latest_quote_summary"] == "卡航 15.8/kg"
        assert detail["company"]["rolling_memory"] == ""


def test_todos_feed_keeps_overdue_icebreak_out_of_immediate_and_supports_batch_dismiss_and_snooze(tmp_path):
    from wechat_agent.v2.companies_service import create_company_todo

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c1', 'Calm.', 0, 'merchant', 1)")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_1', 'Calm.', 1, 'c1', '新建联')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c1', 'cmp_1')")

    td_ice = create_company_todo(conn, "acc1", "cmp_1", title="回访Calm.摸底货品", kind="icebreak", due_date="2020-01-01", source="ai")
    td_quote = create_company_todo(conn, "acc1", "cmp_1", title="跟进德国卡航报价", kind="follow_quote", due_date="2020-01-02", source="ai")
    td_verify = create_company_todo(conn, "acc1", "cmp_1", title="核实周五5方除湿器是否出单", kind="verify_intent", due_date="2020-01-03", source="ai")
    td_reply = create_company_todo(conn, "acc1", "cmp_1", title="回复客户英国仓换单疑问", kind="reply_inquiry", due_date="2026-12-17", source="ai")
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        feed = client.get("/api/v2/todos/feed", params={"account_id": "acc1"}).json()
        buckets = {it["todo_id"]: it["bucket"] for it in feed["items"]}
        assert buckets[td_reply["todo_id"]] == "immediate"
        assert buckets[td_quote["todo_id"]] == "quoting"
        assert buckets[td_verify["todo_id"]] == "verify"
        # Overdue icebreak MUST stay in 'planned' (新客破冰), NEVER polluting 'immediate'!
        assert buckets[td_ice["todo_id"]] == "planned"

        # Batch dismiss icebreak todo
        r_dismiss = client.post(
            "/api/v2/company-todos/batch",
            json={"account_id": "acc1", "todo_ids": [td_ice["todo_id"]], "action": "dismiss"},
        )
        assert r_dismiss.status_code == 200
        assert r_dismiss.json()["updated_count"] == 1

        # Batch snooze quote & verify todos to a future date (Schema 42 hides future scheduled by default)
        r_snooze = client.post(
            "/api/v2/company-todos/batch",
            json={
                "account_id": "acc1",
                "todo_ids": [td_quote["todo_id"], td_verify["todo_id"]],
                "action": "snooze",
                "due_date": "2099-12-25",
            },
        )
        assert r_snooze.status_code == 200
        assert r_snooze.json()["updated_count"] == 2

        # v42.3 shows future-scheduled todos inline by default (sorted below today/overdue); explicit include_scheduled=false still filters
        feed_after = client.get("/api/v2/todos/feed", params={"account_id": "acc1"}).json()
        assert feed_after["scheduled_count"] == 2
        feed_hidden = client.get("/api/v2/todos/feed", params={"account_id": "acc1", "include_scheduled": "false"}).json()
        assert td_quote["todo_id"] not in {it["todo_id"] for it in feed_hidden["items"]}
        rem_by_id = {it["todo_id"]: it for it in feed_after["items"]}
        assert td_ice["todo_id"] not in rem_by_id
        assert rem_by_id[td_quote["todo_id"]]["due_date"] == "2099-12-25"
        assert rem_by_id[td_verify["todo_id"]]["due_date"] == "2099-12-25"


def test_cargo_profile_only_locks_changed_fields_and_clearing_locked_field_does_not_resurrect_inferred_value(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c1', '大麦佳', 0, 'merchant', 1)")
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, rolling_memory) "
        "VALUES ('acc1', 'cmp_1', '大麦佳', 1, 'c1', '报价促单', '货盘: 手链首饰，目的国英国，走海运，每周20箱')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c1', 'cmp_1')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c1', 'private', '大麦佳')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c1', 'c1')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm1', 'c1', 'c1', '2026-12-17T04:00:00Z', 'text', '德国卡航现在多少钱？', 'r1', '{}')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # Before edit, target_markets is inferred as '英国' from rolling_memory, and latest_quote_summary is ''
        pre = client.get("/api/v2/companies/cmp_1", params={"account_id": "acc1"}).json()["company"]
        assert "英国" in pre["cargo_profile"]["target_markets"]
        assert pre["cargo_profile"]["latest_quote_summary"] == ""

        # Operator clears target_markets ('英国' -> ''), edits cargo_category -> '铜银首饰', and passes untouched blank latest_quote_summary: ''
        r_patch = client.patch(
            "/api/v2/companies/cmp_1",
            json={
                "account_id": "acc1",
                "target_markets": "",
                "cargo_category": "铜银首饰",
                "latest_quote_summary": "",
            },
        )
        assert r_patch.status_code == 200
        cp_after = r_patch.json()["cargo_profile"]
        # Cleared field MUST stay empty (not resurrected from rolling_memory!)
        assert cp_after["target_markets"] == ""
        assert cp_after["cargo_category"] == "铜银首饰"

    c_chk = open_db(db_path)
    locks = json.loads(c_chk.execute("SELECT cargo_locks_json FROM companies WHERE company_id='cmp_1'").fetchone()[0] or "{}")
    assert locks.get("target_markets") is True
    assert locks.get("cargo_category") is True
    # Untouched blank field MUST NOT be over-locked!
    assert not locks.get("latest_quote_summary")

    seen_payloads: list[dict] = []

    async def fake_l2(sys_prompt: str, payload_str: str):
        # Verify L2 prompt JSON schema explicitly includes the 5 top-level cargo keys
        json_tail = sys_prompt.split("严格输出 JSON 对象：", 1)[1]
        for k in ("target_markets", "preferred_channels", "cargo_category", "typical_volume", "latest_quote_summary"):
            assert f'"{k}"' in json_tail
        seen_payloads.append(json.loads(payload_str))
        return {
            "updated_rolling_memory": "客户改询德国卡航报价",
            "recommended_stage": "报价促单",
            "target_markets": "英国",
            "cargo_category": "杂货",
            "latest_quote_summary": "德国卡航 16.8/kg",
            "shipments": [],
            "upsert_todos": [],
            "resolve_todo_ids": [],
        }

    from wechat_agent.v2.rolling_engine import refresh_company_rolling_state

    asyncio.run(refresh_company_rolling_state(c_chk, "acc1", "cmp_1", llm_caller=fake_l2))
    c_chk.close()

    assert "cargo_profile" in seen_payloads[0]
    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        final_cp = client.get("/api/v2/companies/cmp_1", params={"account_id": "acc1"}).json()["company"]["cargo_profile"]
        assert final_cp["target_markets"] == ""
        assert final_cp["cargo_category"] == "铜银首饰"
        assert final_cp["latest_quote_summary"] == "德国卡航 16.8/kg"


def test_seed_offline_commits_per_company_with_atomic_tx_and_deal_todos_sort_overdue_verify_before_future_quote(tmp_path):
    from wechat_agent.v2.companies_service import create_company_todo, list_todos_feed
    from wechat_agent.v2.rolling_engine import seed_offline_company_signals

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    for idx in (1, 2):
        cid = f"c{idx}"
        coid = f"cmp_{idx}"
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', ?, ?, 0, 'merchant', 1)", (cid, f"M{idx}"))
        conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', ?, ?, 1, ?, '报价促单')", (coid, f"Co{idx}", cid))
        conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', ?, ?)", (cid, coid))
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, f"M{idx}"))
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid, cid))
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES ('acc1', ?, ?, ?, '2026-12-17T05:00:00Z', 'text', '发德国10箱报价多少？', 'r1', '{}')",
            (f"m{idx}", cid, cid),
        )
    conn.commit()

    sql_trace: list[str] = []
    conn.set_trace_callback(sql_trace.append)
    seed_offline_company_signals(conn, "acc1")
    conn.set_trace_callback(None)
    # Each company's write section must run inside atomic_transaction (BEGIN IMMEDIATE ... COMMIT per company)
    begin_immediates = [s for s in sql_trace if s.strip().upper().startswith("BEGIN IMMEDIATE")]
    assert len(begin_immediates) >= 2
    assert conn.in_transaction is False

    # Check combined 报价与核单 ordering: overdue verify_intent MUST sort ahead of future snoozed follow_quote
    td_future_quote = create_company_todo(conn, "acc1", "cmp_1", title="下月报价回访", kind="follow_quote", due_date="2099-01-15", source="ai")
    td_overdue_verify = create_company_todo(conn, "acc1", "cmp_2", title="逾期核实平台单", kind="verify_intent", due_date="2020-01-03", source="ai")
    feed = list_todos_feed(conn, "acc1")
    assert feed["scheduled_count"] >= 1
    deal_ids = [it["todo_id"] for it in feed["items"] if it["bucket"] in ("quoting", "verify")]
    assert deal_ids.index(td_overdue_verify["todo_id"]) < deal_ids.index(td_future_quote["todo_id"])
    conn.close()
