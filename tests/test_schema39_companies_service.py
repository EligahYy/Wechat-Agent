"""Tests for Schema 39 independent company_id migration and companies_service domain logic."""
from __future__ import annotations

from contextlib import closing
import re

from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.companies_service import (
    bind_company_contact,
    create_company,
    create_company_todo,
    create_or_update_shipment,
    delete_companies,
    delete_company_shipment,
    delete_company_shop,
    ensure_seed_company_for_contact,
    generate_company_id,
    get_company_detail,
    list_companies,
    merge_companies,
    resolve_merge_suggestion,
    unbind_company_contact,
    update_company,
    update_company_todo,
    upsert_company_shop,
)
from wechat_agent.v2.privacy_purge import CONFIRM_PURGE_PHRASE, purge_contacts


def _migrate_up_to_38(conn):
    from wechat_agent.identities import is_person_identifier
    conn.create_function('wechat_person_id_valid', 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_version (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            version INTEGER NOT NULL CHECK(version>0)
        )"""
    )
    for version, migration in _MIGRATIONS:
        if version > 38:
            break
        if callable(migration):
            migration(conn)
        else:
            _run_sql_migration(conn, migration)
        conn.execute(
            "INSERT INTO schema_version(singleton, version) VALUES (1, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET version=excluded.version",
            (version,),
        )
    conn.commit()


def test_schema39_lossless_backfill_creates_independent_cmp_ids_and_consolidates_clusters(tmp_path):
    assert SCHEMA_VERSION >= 39
    cid_sample = generate_company_id()
    assert re.match(r"^cmp_[0-9a-f]{12}$", cid_sample)

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        _migrate_up_to_38(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, custom_remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, ?, 0, 'active', 'merchant', 1)",
            [
                ("wx_boss", "睡个好觉", "王总", "深圳盈客贸易",),
                ("wx_ops", "小李单证", "盈客小李", "",),
                ("wx_solo", "A-幸运星", "", "",),
            ],
        )
        conn.execute(
            "INSERT INTO merchant_company_links(account_id, member_contact_id, primary_contact_id, role_label) "
            "VALUES ('acc1', 'wx_ops', 'wx_boss', '单证')"
        )
        conn.execute(
            "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, goods_summary, route_quote, summary, manual_note) "
            "VALUES ('acc1', 'wx_boss', '报价促单', 1, '餐厨刀具18箱', '德国卡航16.5/kg', '每周稳定出货', '重点大客')"
        )
        conn.executemany(
            "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, source, dedupe_key, order_no, channel, order_status) "
            "VALUES (?, 'acc1', ?, '2026-12-12', '发货批次', ?, 'manual', ?, ?, '卡航', ?)",
            [
                ("de_1", "wx_boss", "18箱刀具发德国", "dk_1", "EU-FH26121201", "ordered"),
                ("de_2", "wx_ops", "下周补货30箱", "dk_2", "", "unverified_intent"),
            ],
        )
        conn.executemany(
            "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, due_date, status, source) "
            "VALUES (?, 'acc1', ?, ?, '2026-12-14', 'open', 'manual')",
            [
                ("td_1", "wx_boss", "确认周五卡航锁舱"),
                ("td_2", "wx_ops", "核对箱单发票"),
            ],
        )
        conn.execute(
            "INSERT INTO follow_up_logs(account_id, contact_id, action_type, note, created_at) "
            "VALUES ('acc1', 'wx_boss', 'note', '已发阶梯报价', '2026-12-12T10:00:00Z')"
        )
        conn.commit()

        # Run upgrade from Schema 38 -> 39
        migrate(conn)
        ver = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0]
        assert ver == SCHEMA_VERSION

        items = list_companies(conn, "acc1")["items"]
        assert len(items) == 2

        yingke = next(c for c in items if c["company_name"] == "深圳盈客贸易")
        assert re.match(r"^cmp_[0-9a-f]{12}$", yingke["company_id"])
        assert "wx_boss" not in yingke["company_id"]
        assert yingke["name_confirmed"] is True
        assert yingke["primary_contact_id"] == "wx_boss"
        assert yingke["contact_count"] == 2
        assert yingke["stage"] == "报价促单"
        assert yingke["stage_locked"] is True

        detail = get_company_detail(conn, "acc1", yingke["company_id"])
        assert {c["contact_id"] for c in detail["contacts"]} == {"wx_boss", "wx_ops"}
        # Zero internal role_label field on company contacts
        assert all("role_label" not in c for c in detail["contacts"])
        assert len(detail["shipments"]) == 2
        statuses = {s["order_no"] or "intent": s["status"] for s in detail["shipments"]}
        assert statuses["EU-FH26121201"] == "ordered"
        assert statuses["intent"] == "intent"
        assert len(detail["todos"]) == 2
        assert len(detail["logs"]) == 1

        solo = next(c for c in items if c["company_name"] == "A-幸运星")
        assert solo["name_confirmed"] is False
        assert solo["primary_contact_id"] == "wx_solo"


def test_contacts_primary_fallback_on_unbind_and_privacy_purge(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', ?, ?, 0, 'active', 'merchant')",
            [("c1", "陈总"), ("c2", "林物流"), ("c3", "赵船务")],
        )
        conn.commit()

        co = create_company(conn, "acc1", "华海家居", primary_contact_id="c1")
        cid = co["company_id"]
        bind_company_contact(conn, "acc1", cid, "c2")
        bind_company_contact(conn, "acc1", cid, "c3")

        # Unbind current primary c1 -> automatically falls back to c2
        after_unbind = unbind_company_contact(conn, "acc1", cid, "c1")
        assert after_unbind["company"]["primary_contact_id"] == "c2"

        # Permanently purge c2 -> automatically falls back to c3 without deleting multi-member company
        purge_contacts(conn, "acc1", ["c2"], confirm_phrase=CONFIRM_PURGE_PHRASE)
        detail = get_company_detail(conn, "acc1", cid)
        assert detail["company"]["primary_contact_id"] == "c3"
        assert [c["contact_id"] for c in detail["contacts"]] == ["c3"]


def test_shops_shipments_todos_collision_safe_merge_and_anti_resurrection_delete(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role) "
            "VALUES ('acc1', ?, ?, 0, 'active', 'merchant')",
            [("c_a", "张总"), ("c_b", "李总"), ("c_fwd", "九方货代小刘")],
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_fwd', 'group', '九方谷仓报价群')"
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_fwd', 'c_fwd')"
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_fwd_1', 'grp_fwd', 'c_fwd', '2026-12-14T08:00:00Z', 'text', '本周海运特价', 'r1', '{}')"
        )
        conn.commit()

        co_a = create_company(conn, "acc1", "慕辰跨境", primary_contact_id="c_a")
        co_b = create_company(conn, "acc1", "慕辰分部", primary_contact_id="c_b")
        upsert_company_shop(conn, "acc1", co_a["company_id"], "SHOP-101", shop_name="Muchen DE", merchant_entity_id="ENT-88")
        upsert_company_shop(conn, "acc1", co_b["company_id"], "SHOP-102", shop_name="Muchen FR")

        # Overlapping dedupe_key & order_no across both companies must merge without UNIQUE error
        create_or_update_shipment(
            conn, "acc1", co_a["company_id"],
            shop_id="SHOP-101", event_date="2026-12-14", status="ordered",
            order_no="EU-FH26121499", channel="卡航", cargo_summary="20箱灯具", dedupe_key="dup_order_99",
        )
        create_or_update_shipment(
            conn, "acc1", co_b["company_id"],
            event_date="2026-12-14", status="ordered",
            order_no="EU-FH26121499", channel="卡航", cargo_summary="20箱灯具重复记录", dedupe_key="dup_order_99",
        )
        sh_b2 = create_or_update_shipment(
            conn, "acc1", co_b["company_id"],
            shop_id="SHOP-102", event_date="2026-12-14", status="intent",
            channel="海运", cargo_summary="50箱户外椅", dedupe_key="chair_50",
        )
        td_a = create_company_todo(conn, "acc1", co_a["company_id"], title="回访法国站备货", due_date="2026-12-15")
        update_company_todo(conn, "acc1", td_a["todo_id"], status="done", completion_note="客户下周一发箱单")

        merged = merge_companies(conn, "acc1", co_a["company_id"], co_b["company_id"])
        assert len(merged["contacts"]) == 2
        assert {s["shop_id"] for s in merged["shops"]} == {"SHOP-101", "SHOP-102"}
        assert len(merged["shipments"]) == 2
        assert any(l["action_type"] == "merge" for l in merged["logs"])

        # Deleting shop clears shop_id on linked shipment without deleting the shipment
        delete_company_shop(conn, "acc1", co_a["company_id"], "SHOP-102")
        detail_after_shop_del = get_company_detail(conn, "acc1", co_a["company_id"])
        kept_sh = next(s for s in detail_after_shop_del["shipments"] if s["shipment_id"] == sh_b2["shipment_id"])
        assert kept_sh["shop_id"] == ""
        delete_company_shipment(conn, "acc1", co_a["company_id"], sh_b2["shipment_id"])

        # Misclassified freight forwarder company -> delete with mark_contacts_role='provider' blocks resurrection
        seed_fwd_id = ensure_seed_company_for_contact(conn, "acc1", "c_fwd")
        assert seed_fwd_id is not None
        # Add merge suggestion resolution test before deleting
        conn.execute(
            "INSERT INTO company_merge_suggestions(account_id, company_id, candidate_contact_id, shared_conversation_id, status, created_at) "
            "VALUES ('acc1', ?, 'c_fwd', 'grp_fwd', 'pending', '2026-12-14T09:00:00Z')",
            (co_a["company_id"],),
        )
        resolve_merge_suggestion(conn, "acc1", co_a["company_id"], "c_fwd", "dismiss")

        del_res = delete_companies(conn, "acc1", [seed_fwd_id], mark_contacts_role="provider", exclude_groups=True)
        assert del_res["deleted_count"] == 1

        # Anti-resurrection check: c_fwd is locked as provider & grp_fwd is excluded
        assert ensure_seed_company_for_contact(conn, "acc1", "c_fwd") is None
        wm = conn.execute(
            "SELECT excluded FROM conversation_watermarks WHERE account_id='acc1' AND conversation_id='grp_fwd'"
        ).fetchone()
        assert wm is not None and wm["excluded"] == 1

        # AI suggested name workflow: never overwrites company_name until accepted
        conn.execute(
            "UPDATE companies SET ai_suggested_name='广东慕辰家居有限公司', name_evidence_msg_id='m_fwd_1' WHERE account_id='acc1' AND company_id=?",
            (co_a["company_id"],),
        )
        accepted = update_company(conn, "acc1", co_a["company_id"], accept_suggested_name=True)
        assert accepted["company_name"] == "广东慕辰家居有限公司"
        assert accepted["name_confirmed"] is True
        assert accepted["ai_suggested_name"] == ""
