"""TDD tests for Schema 40 effective-communication admission, ghost/rule company cleanup,
unconditional last-contact company deletion, L1/L2 short-reply context preservation, and cargo_profile_summary.
"""
from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.config import Settings
from wechat_agent.identities import is_person_identifier
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.companies_service import (
    create_company_todo,
    create_or_update_shipment,
    list_companies,
    update_company_todo,
    upsert_company_shop,
)
from wechat_agent.v2.effective_comm import (
    collect_effective_communications,
    is_trivial_noise_message,
)
from wechat_agent.v2.rolling_engine import scan_incremental_conversations


def test_is_trivial_noise_and_effective_comm_removes_15_member_and_mention_limits(tmp_path):
    # 1. Pure greetings, emojis, stickers, friend-verify boilerplate, punctuation -> noise
    assert is_trivial_noise_message("", "text") is True
    assert is_trivial_noise_message("   ", "text") is True
    assert is_trivial_noise_message("、", "text") is True
    assert is_trivial_noise_message("😀🙏👍", "text") is True
    assert is_trivial_noise_message("[动画表情]", "text") is True
    assert is_trivial_noise_message("你好", "text") is True
    assert is_trivial_noise_message("您好！", "text") is True
    assert is_trivial_noise_message("在吗？", "text") is True
    assert is_trivial_noise_message("收到，谢谢", "text") is True
    assert is_trivial_noise_message("我通过了你的朋友验证请求，现在我们可以开始聊天了", "text") is True
    assert is_trivial_noise_message("有18箱德国卡航要走", "system") is True

    # 2. Substantive messages (cargo, pricing, routes, warehouse, normal inquiries) -> NOT noise
    assert is_trivial_noise_message("请问德国卡航最近多少钱一公斤？", "text") is False
    assert is_trivial_noise_message("这一个箱子周五能入义乌仓吗", "text") is False
    assert is_trivial_noise_message("12月上旬欧洲头程特惠价卡final.pdf", "file") is False

    # 3. Effective communication across a 35-member group WITHOUT @mention or reply_to
    conn = open_db(tmp_path / "eff.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '我方运营')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', '我方运营', 1, 'unknown')")

    # Add 35 group members: 1 substantive merchant speaker, 1 greeting-only speaker, 33 silent lurkers
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'big_grp', 'group', '华南半托35人对接大群')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_big_merchant', '大群正常提问卖家', 0, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_greet_only', '打招呼路人', 0, 'unknown')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'big_grp', 'c_big_merchant')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'big_grp', 'c_greet_only')")
    for i in range(33):
        lid = f"c_lurker_{i}"
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')", (lid, f"潜水员{i}"))
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'big_grp', ?)", (lid,))

    # Private friend-verify + greeting-only contact
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_priv_hi', '私聊仅打招呼', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_priv_hi', 'private', '私聊仅打招呼')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_hi_1', 'c_priv_hi', 'c_priv_hi', '2026-12-15T01:00:00Z', 'text', '你好 [表情]', 'r1', '{}')"
    )

    # Group messages (NO @mention of '我方运营'!)
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_grp_1', 'big_grp', 'c_greet_only', '2026-12-15T02:00:00Z', 'text', '大家好 [表情]', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_grp_2', 'big_grp', 'c_big_merchant', '2026-12-15T03:00:00Z', 'text', '请问本周英国海运包税22箱灯具怎么报价？', 'r1', '{}')"
    )
    conn.commit()

    profiles = collect_effective_communications(conn, "acc1")
    assert "c_big_merchant" in profiles
    assert "22箱灯具" in profiles["c_big_merchant"].preview_snippet
    assert "c_greet_only" not in profiles
    assert "c_priv_hi" not in profiles
    assert "c_lurker_0" not in profiles
    conn.close()


def test_schema40_migration_cleans_non_merchant_ghosts_and_rule_greeting_shells_preserving_real_merchants(tmp_path):
    assert SCHEMA_VERSION >= 41
    db_path = tmp_path / "upgrade_39_to_40.sqlite3"
    conn = open_db(db_path)
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 40:
            break
        if callable(mig):
            mig(conn)
        else:
            _run_sql_migration(conn, mig)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))
    conn.commit()

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    # Case 1: Leaked provider company (from 038 'OR mc.contact_id IS NOT NULL' where contact role is 'provider') -> MUST DELETE company!
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_provider', '顺易货代小张', 0, 'provider', 1)")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_ghost_prov', '顺易货代小张', 1, 'c_provider', '新建联')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_provider', 'cmp_ghost_prov')")

    # Case 2: 0-contact orphan ghost company (had primary_contact_id before, now 0 rows in company_contacts, even with name_confirmed=1) -> MUST DELETE!
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, manual_note, stage) VALUES ('acc1', 'cmp_orphan0', '历史残留空壳', 1, 'c_gone', '旧备注', '新建联')")

    # Case 3: Historical role_source='rule' (unlocked) contact '、' with ONLY friend-verify / greeting noise -> MUST downgrade to unknown & DELETE company!
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked, role_source, role_reason) "
        "VALUES ('acc1', 'c_rule_punct', '、', 0, 'merchant', 0, 'rule', '私聊新好友待破冰')"
    )
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_rule_punct', 'private', '、')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_sys', 'c_rule_punct', 'c_rule_punct', '2026-12-10T01:00:00Z', 'system', '我通过了你的朋友验证', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_hi', 'c_rule_punct', 'c_rule_punct', '2026-12-10T01:01:00Z', 'text', '你好', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, rolling_memory) "
        "VALUES ('acc1', 'cmp_rule_shell', '、', 0, 'c_rule_punct', '新建联', '新加好友仅打招呼，暂未透露欧区头程货品与目的国需求')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_rule_punct', 'cmp_rule_shell')")
    conn.execute(
        "INSERT INTO company_todos(todo_id, account_id, company_id, contact_id, kind, title, status, source) "
        "VALUES ('td_ai_shell', 'acc1', 'cmp_rule_shell', 'c_rule_punct', 'icebreak', '再次触达商家，摸底欧区头程货品', 'open', 'ai')"
    )

    # Case 4: Manual-locked merchant with 0 messages so far -> MUST PRESERVE!
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked, role_source) "
        "VALUES ('acc1', 'c_manual_m', '人工确认新卖家', 0, 'merchant', 1, 'manual')"
    )
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_manual_ok', '人工确认新卖家', 1, 'c_manual_m', '新建联')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_manual_m', 'cmp_manual_ok')")

    # Case 5: Rule-seeded merchant who ACTUALLY sent substantive inquiry -> MUST PRESERVE!
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked, role_source) "
        "VALUES ('acc1', 'c_real_talk', '真询价卖家', 0, 'merchant', 0, 'rule')"
    )
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_real_talk', 'private', '真询价卖家')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_real', 'c_real_talk', 'c_real_talk', '2026-12-11T02:00:00Z', 'text', '下周有30箱小家电发德国仓，卡航多少钱？', 'r1', '{}')"
    )
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_real_ok', '真询价卖家', 0, 'c_real_talk', '需求沟通')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_real_talk', 'cmp_real_ok')")
    conn.commit()

    migrate(conn)

    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION
    remaining_companies = {
        r[0] for r in conn.execute("SELECT company_id FROM companies WHERE account_id='acc1'").fetchall()
    }
    assert remaining_companies == {"cmp_manual_ok", "cmp_real_ok"}
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='c_rule_punct'").fetchone()[0] == "unknown"

    merchant_cnt = conn.execute("SELECT COUNT(*) FROM contacts WHERE account_id='acc1' AND role='merchant'").fetchone()[0]
    company_cnt = conn.execute("SELECT COUNT(*) FROM companies WHERE account_id='acc1'").fetchone()[0]
    assert company_cnt == merchant_cnt == 2
    conn.close()


def test_last_contact_cleaned_to_non_merchant_or_unbound_unconditionally_deletes_company(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, custom_remark, is_self, role, role_locked) VALUES ('acc1', 'c1', '老刘', '备注刘总', 0, 'merchant', 1)")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c2', '小陈', 0, 'merchant', 1)")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, manual_note, stage) VALUES ('acc1', 'cmp_1', '备注刘总公司', 1, 'c1', '曾有人工备注和店铺', '报价促单')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c1', 'cmp_1')")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_2', '小陈公司', 1, 'c2', '新建联')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c2', 'cmp_2')")
    upsert_company_shop(conn, "acc1", "cmp_1", "SHOP-99", shop_name="TestShop")
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1. Reclassifying c1 (even with name_confirmed=1, manual_note, and shop!) to 'provider' MUST delete cmp_1!
        r_role = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["c1"], "role": "provider"},
        )
        assert r_role.status_code == 200
        co_list = client.get("/api/v2/companies", params={"account_id": "acc1"}).json()
        assert [c["company_id"] for c in co_list["items"]] == ["cmp_2"]

        # 2. Unbinding the last contact c2 from cmp_2 MUST delete cmp_2 and return company_deleted=True
        r_unbind = client.delete("/api/v2/companies/cmp_2/contacts/c2", params={"account_id": "acc1"})
        assert r_unbind.status_code == 200
        assert r_unbind.json().get("company_deleted") is True
        co_list_after = client.get("/api/v2/companies", params={"account_id": "acc1"}).json()
        assert co_list_after["items"] == []


def test_l1_skips_pure_greeting_conversations_but_preserves_short_confirmations_in_business_context(tmp_path):
    conn = open_db(tmp_path / "l1.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', '我方', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_hi', '寒暄号', 0, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_mu', 'Mu', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_hi', 'private', '寒暄号')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_mu', 'group', '泰商贸&顺易TEMU头程')")

    # Pure greeting conversation -> 0 LLM calls
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm1', 'c_hi', 'c_hi', '2026-12-15T01:00:00Z', 'text', '你好！', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm2', 'c_hi', 'c_hi', '2026-12-15T01:00:10Z', 'text', '[表情]', 'r1', '{}')"
    )

    # Business group conversation with short replies ("好", "对吧 可以") -> LLM called AND short replies preserved!
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'g1', 'grp_mu', 'me', '2026-12-15T02:00:00Z', 'text', '@Mu 本周五义乌到仓的话，就走义乌的海运了哦', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'g2', 'grp_mu', 'c_mu', '2026-12-15T02:01:00Z', 'text', '这一个箱子', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'g3', 'grp_mu', 'c_mu', '2026-12-15T02:02:00Z', 'text', '好', 'r1', '{}')"
    )
    conn.commit()

    seen_payloads: list[dict] = []

    async def fake_llm(_sys: str, user_payload: str):
        data = json.loads(user_payload)
        seen_payloads.append(data)
        return {
            "scene_type": "dedicated_group",
            "topic_hint": "义乌海运确认",
            "demand_merchants": [{"sender_id": "c_mu", "evidence_msg_id": "g2", "reason": "确认箱子发义乌海运"}],
            "supply_or_internal_ids": [],
        }

    asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=fake_llm))
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["conversation_id"] == "grp_mu"
    texts = [m["text"] for m in seen_payloads[0]["messages"]]
    assert "好" in texts
    assert "这一个箱子" in texts
    conn.close()


def test_cargo_profile_summary_and_todo_completion_writes_followup_log(tmp_path):
    conn = open_db(tmp_path / "cargo.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c1', '武汉大麦佳', 0, 'merchant', 1)")
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, rolling_memory) "
        "VALUES ('acc1', 'cmp_dmj', '商家-武汉大麦佳', 1, 'c1', '报价促单', '货盘: 手链、手镯等首饰，德国卡航包税17/kg，时效15-18天')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c1', 'cmp_dmj')")
    upsert_company_shop(conn, "acc1", "cmp_dmj", "S-101", shop_name="Damai DE", route_note="常走德国/英国卡航")
    create_or_update_shipment(
        conn,
        "acc1",
        "cmp_dmj",
        status="intent",
        channel="卡航",
        target_warehouse="德国DTM2",
        cargo_summary="18箱首饰 320KG",
        quote_note="17/KG包税",
    )
    td = create_company_todo(conn, "acc1", "cmp_dmj", title="确认周五锁舱", reason="已报17/KG")
    conn.commit()

    listed = list_companies(conn, "acc1")
    item = listed["items"][0]
    assert "cargo_profile_summary" in item
    assert "卡航" in item["cargo_profile_summary"]
    assert "德国DTM2" in item["cargo_profile_summary"]
    assert "18箱首饰 320KG" in item["cargo_profile_summary"]
    assert "确认周五锁舱" not in item["cargo_profile_summary"]

    # Completing todo with completion_note also writes a follow-up timeline log
    update_company_todo(conn, "acc1", td["todo_id"], status="done", completion_note="客户确认周五发义乌仓")
    logs = conn.execute("SELECT action_type, note FROM company_logs WHERE account_id='acc1' AND company_id='cmp_dmj'").fetchall()
    assert any("客户确认周五发义乌仓" in r["note"] for r in logs)
    conn.close()


def test_review_fixes_effective_comm_friend_verify_with_business_and_image_kind():
    # Critical #3: Friend-verify intro that ALSO contains a real logistics inquiry must NOT be dropped as noise
    assert is_trivial_noise_message("我是群聊“TEMU欧区物流群”的王总，想问下德国卡航报价", "text") is False
    assert is_trivial_noise_message("我是群聊“日常闲聊群”的小李", "text") is True

    # Important #5: Real image messages (kind='image', e.g., screenshot inquiries) are substantive, whereas literal '[图片]' text is noise
    assert is_trivial_noise_message("[图片]", "image") is False
    assert is_trivial_noise_message("", "image") is False
    assert is_trivial_noise_message("[图片]", "text") is True


def test_review_fixes_bind_company_contact_preserves_shops_shipments_and_todos_on_single_contact_move(tmp_path):
    from wechat_agent.v2.companies_service import bind_company_contact, get_company_detail

    conn = open_db(tmp_path / "bind_merge.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_dst', '主公司王总', 0, 'merchant', 1)")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_src', '分店李经理', 0, 'merchant', 1)")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_dst', '深圳鹰科主公司', 1, 'c_dst', '报价促单')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_dst', 'cmp_dst')")
    conn.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_src', '鹰科二店档案', 1, 'c_src', '已下单')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_src', 'cmp_src')")

    upsert_company_shop(conn, "acc1", "cmp_src", "SHOP-SRC-1", shop_name="Yingke Sub DE")
    create_or_update_shipment(
        conn,
        "acc1",
        "cmp_src",
        shop_id="SHOP-SRC-1",
        status="ordered",
        order_no="EU-FH2612160001",
        cargo_summary="25箱厨具 500KG",
    )
    create_company_todo(conn, "acc1", "cmp_src", title="核对源公司箱单")
    conn.commit()

    # Critical #1: Moving the sole contact of cmp_src (which owns shops/shipments/todos) into cmp_dst MUST merge assets, never cascade-delete!
    bind_company_contact(conn, "acc1", "cmp_dst", "c_src")
    detail = get_company_detail(conn, "acc1", "cmp_dst")
    assert {s["shop_id"] for s in detail["shops"]} == {"SHOP-SRC-1"}
    assert any(sh["order_no"] == "EU-FH2612160001" for sh in detail["shipments"])
    assert any(td["title"] == "核对源公司箱单" for td in detail["todos"])
    assert conn.execute("SELECT 1 FROM companies WHERE company_id='cmp_src'").fetchone() is None
    conn.close()


def test_review_fixes_cross_cycle_short_confirmation_marks_dirty_in_l1_and_updates_l2(tmp_path):
    from wechat_agent.v2.rolling_engine import refresh_company_rolling_state

    conn = open_db(tmp_path / "cross_cycle.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', '我方', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c_m1', '周总', 0, 'merchant', 1)")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_quote', 'group', '周总TEMU头程对接群')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_quote', 'me')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_quote', 'c_m1')")

    # Cycle 1 already analyzed up to 02:00:00Z with an active quote & open AI todo
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, rolling_memory, last_analyzed_at, last_message_at) "
        "VALUES ('acc1', 'cmp_m1', '周总卫浴', 1, 'c_m1', '报价促单', '已报德国卡航包税17/KG，待客户确认锁舱', '2026-12-16T02:00:00Z', '2026-12-16T02:00:00Z')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_m1', 'cmp_m1')")
    conn.execute(
        "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at) "
        "VALUES ('acc1', 'grp_quote', 'dedicated_group', 'm_c1', '2026-12-16T02:00:00Z')"
    )
    conn.execute(
        "INSERT INTO company_todos(todo_id, account_id, company_id, contact_id, kind, title, reason, due_date, status, source) "
        "VALUES ('ctd_ai_1', 'acc1', 'cmp_m1', 'c_m1', 'follow_quote', '跟进周总确认17/KG报价', '已发报价待回复', '2026-12-16', 'open', 'ai')"
    )

    # Cycle 2 arrives with ONLY a short confirmation '好的'
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_c2_ok', 'grp_quote', 'c_m1', '2026-12-16T02:05:00Z', 'text', '好的', 'r2', '{}')"
    )
    conn.commit()

    async def fake_l1_llm(_sys: str, _payload: str):
        return {
            "scene_type": "dedicated_group",
            "topic_hint": "确认锁舱",
            "demand_merchants": [],
            "supply_or_internal_ids": [],
        }

    l1_res = asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=fake_l1_llm))
    assert "cmp_m1" in l1_res["dirty_company_ids"]

    l2_seen: list[dict] = []

    async def fake_l2_llm(_sys: str, user_payload: str):
        l2_seen.append(json.loads(user_payload))
        return {
            "updated_rolling_memory": "客户已回复好的确认德国卡航17/KG锁舱",
            "recommended_stage": "报价促单",
            "resolve_todo_ids": ["ctd_ai_1"],
            "upsert_todos": [],
            "shipments": [],
        }

    l2_res = asyncio.run(refresh_company_rolling_state(conn, "acc1", "cmp_m1", llm_caller=fake_l2_llm))
    assert l2_res["updated"] is True
    assert len(l2_seen) == 1
    assert any(m["text"] == "好的" for m in l2_seen[0]["delta_messages"])
    assert conn.execute("SELECT status FROM company_todos WHERE todo_id='ctd_ai_1'").fetchone()[0] == "done"
    conn.close()


def test_review_fixes_legacy_endpoints_and_schema40_manual_company_protections(tmp_path):
    # Part A: Schema 39 -> 40 preserves rule contacts whose company has name_confirmed=1 or stage_locked=1, and manual 0-contact companies with name_confirmed=1
    mig_path = tmp_path / "mig_protect.sqlite3"
    conn = open_db(mig_path)
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 40:
            break
        if callable(mig):
            mig(conn)
        else:
            _run_sql_migration(conn, mig)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))
    conn.commit()

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked, role_source) "
        "VALUES ('acc1', 'c_rule_named', '老张微信昵称', 0, 'merchant', 0, 'rule')"
    )
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) "
        "VALUES ('acc1', 'cmp_rule_named', '义乌宏达工艺品有限公司', 1, 'c_rule_named', '新建联')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_rule_named', 'cmp_rule_named')")

    # Pre-created manual company (primary_contact_id IS NULL, name_confirmed=1, 0 shops yet) -> MUST PRESERVE!
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) "
        "VALUES ('acc1', 'cmp_precreated_manual', '待绑定新大客公司', 1, NULL, '新建联')"
    )
    conn.commit()

    migrate(conn)
    rem = {r[0] for r in conn.execute("SELECT company_id FROM companies WHERE account_id='acc1'").fetchall()}
    assert "cmp_rule_named" in rem
    assert "cmp_precreated_manual" in rem
    conn.close()

    # Part B: Legacy /api/v2/pipeline/sync-digest & PATCH /api/contacts/roles
    api_dir = tmp_path / "api_legacy"
    api_dir.mkdir()
    c2 = open_db(api_dir / "archive.sqlite3")
    migrate(c2)
    c2.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    c2.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_greet_only', '打招呼新好友', 0, 'unknown')")
    c2.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_greet_only', 'private', '打招呼新好友')")
    c2.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_g1', 'c_greet_only', 'c_greet_only', '2026-12-16T01:00:00Z', 'text', '你好', 'r1', '{}')"
    )
    c2.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_version, role_locked) VALUES ('acc1', 'c_leg_m', '旧接口商家', 0, 'merchant', 1, 1)")
    c2.execute("INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) VALUES ('acc1', 'cmp_leg_m', '旧接口商家公司', 1, 'c_leg_m', '新建联')")
    c2.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_leg_m', 'cmp_leg_m')")
    c2.commit()
    c2.close()

    with TestClient(create_app(Settings(data_dir=api_dir), Services(auto_run=False))) as client:
        r_dig = client.post(
            "/api/v2/pipeline/sync-digest",
            json={"account_id": "acc1", "classify_limit": 0, "refresh_limit": 0},
        )
        assert r_dig.status_code == 200
        # c_greet_only must NOT be auto-promoted to merchant by legacy admit_private_contacts!
        c_check = open_db(api_dir / "archive.sqlite3")
        assert c_check.execute("SELECT role FROM contacts WHERE contact_id='c_greet_only'").fetchone()[0] == "unknown"
        c_check.close()

        # Legacy PATCH /api/contacts/roles demoting c_leg_m to 'provider' must delete cmp_leg_m!
        r_patch = client.patch(
            "/api/contacts/roles",
            json={
                "account_id": "acc1",
                "role": "provider",
                "items": [{"key": {"account_id": "acc1", "contact_id": "c_leg_m"}, "expected_version": 1}],
            },
        )
        assert r_patch.status_code == 200
        co_after = client.get("/api/v2/companies", params={"account_id": "acc1"}).json()
        assert [c["company_id"] for c in co_after["items"]] == []


def test_review_fixes_list_companies_search_cargo_profile_and_skip_cancelled_shipments(tmp_path):
    conn = open_db(tmp_path / "search_cargo.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) VALUES ('acc1', 'c1', '林总', 0, 'merchant', 1)")
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) "
        "VALUES ('acc1', 'cmp_s1', '泉州户外用品', 1, 'c1', '报价促单')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c1', 'cmp_s1')")
    upsert_company_shop(conn, "acc1", "cmp_s1", "S-202", shop_name="Quanzhou Outdoor", route_note="常走法国CDG9海卡")
    create_or_update_shipment(
        conn,
        "acc1",
        "cmp_s1",
        event_date="2026-12-10",
        status="intent",
        channel="卡航",
        target_warehouse="德国DTM2",
        cargo_summary="40箱帐篷",
        quote_note="16.2/KG包税",
    )
    create_or_update_shipment(
        conn,
        "acc1",
        "cmp_s1",
        event_date="2026-12-16",
        status="cancelled",
        channel="空派",
        target_warehouse="波兰WAW1",
        cargo_summary="已作废样品单",
        quote_note="45/KG",
    )
    conn.commit()

    all_res = list_companies(conn, "acc1")
    summary = all_res["items"][0]["cargo_profile_summary"]
    assert "已作废样品单" not in summary
    assert "德国DTM2" in summary
    assert len(list_companies(conn, "acc1", q="德国DTM2")["items"]) == 1
    assert len(list_companies(conn, "acc1", q="16.2/KG")["items"]) == 1
    assert len(list_companies(conn, "acc1", q="法国CDG9")["items"]) == 1
    conn.close()


def test_start_local_script_and_html_nocache_prevent_stale_ui_after_patch(tmp_path):
    from pathlib import Path as P

    fe_dist = tmp_path / "dist"
    fe_dist.mkdir()
    (fe_dist / "index.html").write_text("<!doctype html><html><body>v40</body></html>", encoding="utf-8")

    with TestClient(create_app(Settings(data_dir=tmp_path, frontend_dir=fe_dist), Services(auto_run=False))) as client:
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert "no-cache" in r_html.headers.get("cache-control", "").lower()

    script_txt = P("scripts/start-local.sh").read_text(encoding="utf-8")
    assert 'export PYTHONPATH="$PROJECT_ROOT/src' in script_txt
    assert ".eu-desk-fe.sha256" in script_txt
    assert "lsof -tiTCP" in script_txt
