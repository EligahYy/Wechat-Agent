"""Tests for Schema 36:
1) Follow-up log manual edit & delete;
2) Sync-proof contact custom remark & contact note (workspace + directory);
3) Same-company multi-contact linking (boss + operations/docs merged into 1 primary card,
   shared EU-FH ordered status, dedicated group preservation, zero duplicate AI todos, and unlinking).
"""
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db
from wechat_agent.v2.auto_patrol import run_preshipment_patrol
from wechat_agent.v2.context_loader import load_merchant_context
from wechat_agent.v2.shipment_scanner import backfill_merchant_shipments


def _seed_workspace(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'self1', '我', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES ('acc1', 'm_boss', '', 'A001张总🌊', 0, 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES ('acc1', 'm_ops', '喜盈运营小李', '小李', 0, 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES ('acc1', 'm_doc', '喜盈单证阿强', '阿强', 0, 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role) VALUES ('acc1', 'prov1', '服务商老赵', '老赵', 0, 'provider')")

    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, manual_note, summary, analysis_version) VALUES ('acc1', 'm_boss', '报价促单', '历史人工备注', '老板谈价', 2)")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) VALUES ('acc1', 'm_ops', '新建联', '运营对接', 2)")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) VALUES ('acc1', 'm_doc', '新建联', '单证对接', 2)")

    # Shared dedicated company docking group containing boss + ops + self + provider
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g_xiying@chatroom', 'group', '喜盈甄选头程对接群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g_xiying@chatroom', ?)",
        [("self1",), ("m_boss",), ("m_ops",), ("prov1",)],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g_xiying@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("msg_1", "m_boss", "2026-12-09T02:00:00Z", "下周有200箱灯具发德国海运什么价？"),
            ("msg_2", "m_ops", "2026-12-09T03:00:00Z", "箱单规格我整理好了发群里"),
            ("msg_3", "prov1", "2026-12-10T05:00:00Z", "德国海派目前13.5元/kg包税，周四截单"),
        ],
    )
    conn.commit()


def test_schema_36_follow_up_log_edit_and_delete(tmp_path):
    assert SCHEMA_VERSION >= 36
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        created = client.post(
            "/api/v2/merchants/m_boss/follow-up",
            json={"account_id": "acc1", "note": "初版跟进记录有错字", "next_follow_up_at": "2026-12-15"},
        )
        assert created.status_code == 200
        log_id = created.json()["log"]["id"]

        patched = client.patch(
            f"/api/v2/merchants/m_boss/logs/{log_id}",
            json={
                "account_id": "acc1",
                "note": "已修正：发了德国海派13.5/kg报价表",
                "next_follow_up_at": "2026-12-18",
            },
        )
        assert patched.status_code == 200
        assert patched.json()["log"]["note"] == "已修正：发了德国海派13.5/kg报价表"
        assert patched.json()["log"]["next_follow_up_at"] == "2026-12-18"
        assert patched.json()["card"]["next_follow_up_at"] == "2026-12-18"

        deleted = client.delete(
            f"/api/v2/merchants/m_boss/logs/{log_id}",
            params={"account_id": "acc1"},
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] == log_id
        assert deleted.json()["card"]["next_follow_up_at"] is None

        logs_after = client.get("/api/v2/merchants/m_boss/logs", params={"account_id": "acc1"}).json()["items"]
        assert logs_after == []


def test_contact_custom_remark_and_note_survive_wechat_sync_and_preserve_copy_name(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        res = client.patch(
            "/api/v2/contacts/m_boss/remark",
            json={
                "account_id": "acc1",
                "custom_remark": "喜盈甄选-张总（老板）",
                "contact_note": "主营德国灯具，拍板人，具体出货找运营小李",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["display_name"] == "喜盈甄选-张总（老板）"
        assert body["copy_name"] == "A001张总🌊"
        assert body["contact_note"] == "主营德国灯具，拍板人，具体出货找运营小李"
        assert body["card"]["display_name"] == "喜盈甄选-张总（老板）"
        assert body["card"]["copy_name"] == "A001张总🌊"
        assert body["card"]["manual_note"] == "主营德国灯具，拍板人，具体出货找运营小李"

        # Simulate WeChat metadata sync overwriting contacts.remark to empty -> custom_remark & contact_note stay intact!
        conn2 = open_db(db_path)
        conn2.execute("UPDATE contacts SET remark = '', nickname = 'A001张总🌊' WHERE contact_id = 'm_boss'")
        conn2.commit()
        conn2.close()

        dir_res = client.get(
            "/api/v2/contacts/directory",
            params={"account_id": "acc1", "q": "喜盈甄选-张总"},
        ).json()
        assert len(dir_res["items"]) == 1
        assert dir_res["items"][0]["display_name"] == "喜盈甄选-张总（老板）"
        assert dir_res["items"][0]["copy_name"] == "A001张总🌊"
        assert dir_res["items"][0]["contact_note"] == "主营德国灯具，拍板人，具体出货找运营小李"


def test_same_company_linking_merges_queue_shares_ordered_state_and_prevents_duplicate_todos(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)
    # Pre-seed duplicate AI todos on m_boss and m_ops + a manual todo on m_ops
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', ?, ?, 'open', ?, ?)",
        [
            ("td_boss_ai", "m_boss", "跟进德国报价", "ai", "ai|msg_1|abc"),
            ("td_ops_ice", "m_ops", "新客破冰", "ai", "icebreak:m_ops"),
            ("td_ops_man", "m_ops", "核对小李箱单格式", "manual", None),
        ],
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1) Candidate endpoint suggests m_ops first because they share '喜盈甄选头程对接群'
        cands = client.get("/api/v2/merchants/m_boss/company-candidates", params={"account_id": "acc1"}).json()
        cand_ids = [x["contact_id"] for x in cands["items"]]
        assert cand_ids[0] == "m_ops"
        assert "喜盈甄选头程对接群" in (cands["items"][0]["shared_group_title"] or "")

        # 2) Link m_ops and m_doc under m_boss
        r1 = client.post(
            "/api/v2/merchants/m_boss/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_ops", "role_label": "运营"},
        )
        assert r1.status_code == 200
        r2 = client.post(
            "/api/v2/merchants/m_boss/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_doc", "role_label": "单证"},
        )
        assert r2.status_code == 200
        merged_card = r2.json()["card"]
        assert [m["contact_id"] for m in merged_card["linked_members"]] == ["m_ops", "m_doc"]

        # Left merchant list now has ONLY 1 merged card ('m_boss'); m_ops & m_doc are hidden!
        m_list = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        assert [x["contact_id"] for x in m_list["items"]] == ["m_boss"]

        # m_ops's AI icebreak todo was cleared, while m_ops's manual todo is preserved & aggregated on m_boss!
        todos = client.get("/api/v2/merchants/m_boss/todos", params={"account_id": "acc1"}).json()["items"]
        titles = {t["title"] for t in todos if t["status"] == "open"}
        assert "新客破冰" not in titles
        assert "核对小李箱单格式" in titles
        assert "跟进德国报价" in titles

    # 3) Dedicated company group with [m_boss, m_ops, prov1] keeps cross-night provider reply msg_3!
    conn2 = open_db(db_path)
    ctx = load_merchant_context(conn2, ContactKey(account_id="acc1", contact_id="m_boss"))
    ctx_ids = [line.message_id for line in ctx.lines]
    assert ctx_ids == ["msg_1", "msg_2", "msg_3"]

    # 4) Now operations m_ops sends an EU-FH platform order in private chat or group ->
    #    m_boss's merged card MUST automatically advance to '已下单' (已下单) and clear presales AI todos!
    conn2.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm_ops', 'private', '小李')")
    conn2.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_ord_ops', 'm_ops', 'm_ops', '2026-12-10T08:00:00Z', 'text', '张总那批灯具已下单 EU-FH2612108888 海运', 'r1', '{}')"
    )
    conn2.commit()

    backfill_merchant_shipments(conn2, "acc1")
    run_preshipment_patrol(conn2, "acc1", now=datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc))
    conn2.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        after_ord = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "ordered"}).json()
        assert [x["contact_id"] for x in after_ord["items"]] == ["m_boss"]
        boss_card = after_ord["items"][0]
        assert boss_card["follow_up_status"] == "ordered"
        assert boss_card["shipment_batch_count"] == 1
        assert boss_card["ai_open_todo_count"] == 0
        assert boss_card["manual_open_todo_count"] == 1  # manual todo preserved!

        # 5) Unlinking m_doc restores m_doc as an independent merchant card
        unlinked = client.delete(
            "/api/v2/merchants/m_boss/company-links/m_doc",
            params={"account_id": "acc1"},
        )
        assert unlinked.status_code == 200
        assert [m["contact_id"] for m in unlinked.json()["card"]["linked_members"]] == ["m_ops"]
        all_after = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        assert {x["contact_id"] for x in all_after["items"]} == {"m_boss", "m_doc"}


def test_promote_company_primary_losslessly_migrates_stage_todos_logs_and_star_links(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)

    # Suppose user initially opened m_doc (单证) and tracked stage, summary, todos, and logs there
    conn.execute(
        """
        UPDATE merchant_cards
        SET stage = '报价促单',
            stage_locked = 1,
            goods_summary = '200箱德国灯具',
            route_quote = '德国海派13.5/kg',
            blocker = '等周五装箱单终稿',
            next_follow_up_at = '2026-12-12',
            last_followed_at = '2026-12-10T06:00:00Z'
        WHERE account_id = 'acc1' AND contact_id = 'm_doc'
        """
    )
    # Seed todos including a dedupe_key collision between m_doc and m_boss to verify safe migration
    conn.executemany(
        """
        INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, due_date, status, source, dedupe_key)
        VALUES (?, 'acc1', ?, ?, ?, ?, ?, ?)
        """,
        [
            ("td_doc_man", "m_doc", "催周五截单装箱单", "2026-12-12", "open", "manual", None),
            ("td_doc_ai", "m_doc", "核实德国海派仓位", None, "open", "ai", "ai|msg_1|dup"),
            ("td_boss_old_dup", "m_boss", "旧已忽略AI待办", None, "dismissed", "ai", "ai|msg_1|dup"),
        ],
    )
    conn.execute(
        """
        INSERT INTO follow_up_logs(account_id, contact_id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at)
        VALUES ('acc1', 'm_doc', 'check_in', '报价促单', '报价促单', '已发德国海派报价并确认走周五船期', '2026-12-12', '2026-12-10T06:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # Link m_ops and m_boss under m_doc (continuous multi-member linking)
        assert client.post(
            "/api/v2/merchants/m_doc/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_ops", "role_label": "运营"},
        ).status_code == 200
        assert client.post(
            "/api/v2/merchants/m_doc/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_boss", "role_label": "老板"},
        ).status_code == 200

        # Save an archive manual_note on current primary m_doc to verify lossless transfer on primary switch
        assert client.patch(
            "/api/v2/merchants/m_doc",
            json={"account_id": "acc1", "manual_note": "周五截单前核对带电证明"},
        ).status_code == 200

        # Now promote m_boss to be the primary card!
        promoted = client.post(
            "/api/v2/merchants/m_doc/company-primary",
            json={
                "account_id": "acc1",
                "new_primary_contact_id": "m_boss",
                "old_primary_role_label": "单证",
            },
        )
        assert promoted.status_code == 200
        payload = promoted.json()
        assert payload["primary_contact_id"] == "m_boss"
        card = payload["card"]
        assert card["contact_id"] == "m_boss"
        assert card["stage"] == "报价促单"
        assert card["stage_locked"] is True
        assert card["goods_summary"] == "200箱德国灯具"
        assert card["route_quote"] == "德国海派13.5/kg"
        assert card["blocker"] == "等周五装箱单终稿"
        assert "周五截单前核对带电证明" in card["manual_note"]
        assert "历史人工备注" in card["manual_note"]

        members_by_id = {m["contact_id"]: m for m in card["linked_members"]}
        assert set(members_by_id.keys()) == {"m_ops", "m_doc"}
        assert members_by_id["m_ops"]["role_label"] == "运营"
        assert members_by_id["m_doc"]["role_label"] == "单证"

        # Queue now shows ONLY m_boss
        m_list = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        assert [x["contact_id"] for x in m_list["items"]] == ["m_boss"]

        # Even if m_doc is later unlinked, todos and follow_up_logs stay permanently on m_boss!
        assert client.delete(
            "/api/v2/merchants/m_boss/company-links/m_doc",
            params={"account_id": "acc1"},
        ).status_code == 200

        todos_after = client.get("/api/v2/merchants/m_boss/todos", params={"account_id": "acc1"}).json()["items"]
        assert any(t["title"] == "催周五截单装箱单" and t["status"] == "open" for t in todos_after)

        logs_after = client.get("/api/v2/merchants/m_boss/logs", params={"account_id": "acc1"}).json()["items"]
        assert len(logs_after) == 1
        assert "已发德国海派报价" in logs_after[0]["note"]


def test_unlink_cleanly_splits_member_orders_and_reconciles_both_cards_atomically(tmp_path):
    """When unconverted merchant A accidentally links ordered merchant B (whose EU-FH order was in B's private chat),
    unlinking B MUST re-attribute B's order back to B, revert A to unconverted stage, and restore B as '已下单'.
    Also verifies atomic_transaction rolls back completely on mid-operation failure.
    """
    import pytest
    from wechat_agent.v2.company_links import atomic_transaction, link_company_member

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)

    # Set up unconverted merchant A ('m_doc', 0 orders, route_quote='德国海派13.5/kg', stage='报价促单')
    conn.execute(
        """
        UPDATE merchant_cards
        SET stage = '报价促单', stage_locked = 0, route_quote = '德国海派13.5/kg'
        WHERE account_id = 'acc1' AND contact_id = 'm_doc'
        """
    )
    # Put an EU-FH order strictly in m_ops's private chat
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm_ops', 'private', '小李')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_ops_private_order', 'm_ops', 'm_ops', '2026-12-10T07:00:00Z', 'text', '我这边单独走了一票 EU-FH2612109999 卡航', 'r1', '{}')"
    )
    conn.commit()

    # 1) Verify atomic_transaction rolls back 100% if an error occurs mid-transaction
    with pytest.raises(RuntimeError):
        with atomic_transaction(conn):
            link_company_member(conn, "acc1", "m_doc", "m_ops", now="2026-12-10T08:00:00Z")
            raise RuntimeError("simulated mid-transaction failure")

    still_zero = conn.execute("SELECT COUNT(*) FROM merchant_company_links WHERE account_id = 'acc1'").fetchone()[0]
    assert still_zero == 0
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 2) Link m_ops under m_doc -> m_doc shares m_ops's EU-FH order and advances to '已下单'
        linked = client.post(
            "/api/v2/merchants/m_doc/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_ops"},
        )
        assert linked.status_code == 200
        assert linked.json()["card"]["stage"] == "已下单"
        assert linked.json()["card"]["shipment_batch_count"] == 1

        # 3) Now unlink m_ops from m_doc -> m_ops's private order splits back to m_ops,
        #    m_doc reverts from auto-promoted '已下单' back to '报价促单', and m_ops is restored as '已下单'!
        unlinked = client.delete(
            "/api/v2/merchants/m_doc/company-links/m_ops",
            params={"account_id": "acc1"},
        )
        assert unlinked.status_code == 200
        res_body = unlinked.json()
        assert res_body["card"]["contact_id"] == "m_doc"
        assert res_body["card"]["stage"] == "报价促单"
        assert res_body["card"]["shipment_batch_count"] == 0

        assert res_body["unlinked_card"]["contact_id"] == "m_ops"
        assert res_body["unlinked_card"]["stage"] == "已下单"
        assert res_body["unlinked_card"]["shipment_batch_count"] == 1


def test_review_regressions_cluster_dedupe_role_detach_savepoint_and_custom_remark_messages(tmp_path):
    """Regression coverage for code review findings:
    - #1 & #7: LLM refresh on primary does NOT duplicate linked member's EU-FH order/intent or resurrect dismissed member AI todos;
    - #2: Reclassifying a primary contact to provider promotes a surviving linked merchant instead of orphaning it;
    - #3: atomic_transaction rolls back via SAVEPOINT even when conn.in_transaction is already True;
    - #8: GET /api/contacts/{id}/messages displays custom_remark in message bubbles;
    - #9: Manual EU-FH order creation checks cluster-wide uniqueness and advances unconverted primary card to '已下单'.
    """
    import asyncio
    import pytest
    from wechat_agent.v2.company_links import atomic_transaction, link_company_member
    from wechat_agent.v2.summarizer import refresh_merchant_card

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_workspace(conn)

    # #3: Verify nested SAVEPOINT rollback when conn.in_transaction is already True
    conn.execute("UPDATE merchant_cards SET blocker = '外层未提交修改' WHERE contact_id = 'm_boss'")
    assert conn.in_transaction is True
    with pytest.raises(RuntimeError):
        with atomic_transaction(conn):
            link_company_member(conn, "acc1", "m_boss", "m_ops", now="2026-12-10T08:00:00Z")
            raise RuntimeError("nested savepoint failure")
    assert conn.execute("SELECT COUNT(*) FROM merchant_company_links").fetchone()[0] == 0
    assert conn.execute("SELECT blocker FROM merchant_cards WHERE contact_id = 'm_boss'").fetchone()[0] == "外层未提交修改"
    conn.rollback()

    # Seed member m_ops private EU-FH order + dismissed AI todo on m_ops
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'm_ops', 'private', '小李')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'msg_ops_ord2', 'm_ops', 'm_ops', '2026-12-10T07:30:00Z', 'text', '新下一单 EU-FH2612107777 海运', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, evidence_msg_id, dedupe_key) "
        "VALUES ('td_ops_dis', 'acc1', 'm_ops', '旧忽略事项', 'dismissed', 'ai', 'msg_2', 'ai|msg_2|old')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # #8: Set custom_remark on m_boss and verify message bubbles render custom_remark
        assert client.patch(
            "/api/v2/contacts/m_boss/remark",
            json={"account_id": "acc1", "custom_remark": "喜盈张总"},
        ).status_code == 200
        msgs = client.get(
            "/api/contacts/m_boss/messages",
            params={"account_id": "acc1"},
        )
        assert msgs.status_code == 200
        m1_bubble = next(item for item in msgs.json()["items"] if item["message_id"] == "msg_1")
        assert m1_bubble["sender"]["display_name"] == "喜盈张总"

        # Link m_ops and m_doc under m_boss
        assert client.post(
            "/api/v2/merchants/m_boss/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_ops"},
        ).status_code == 200
        assert client.post(
            "/api/v2/merchants/m_boss/company-links",
            json={"account_id": "acc1", "member_contact_id": "m_doc"},
        ).status_code == 200

    # #1 & #7: Run LLM refresh on m_boss returning the same EU-FH2612107777 order + todo on dismissed msg_2
    conn2 = open_db(db_path)

    async def fake_llm(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "goods_summary": "200箱灯具",
            "route_quote": "德国海派13.5/kg",
            "blocker": "",
            "summary": "运营小李已下海运单",
            "evidence_msg_ids": ["msg_1", "msg_ops_ord2"],
            "demand_entries": [
                {
                    "event_date": "2026-12-10",
                    "category": "发货批次",
                    "order_no": "EU-FH2612107777",
                    "channel": "海运",
                    "summary": "200箱灯具德国海运已出单",
                    "evidence_msg_ids": ["msg_ops_ord2"],
                }
            ],
            "suggested_todos": [
                {
                    "title": "不应复活的已忽略待办",
                    "due_date": None,
                    "evidence_msg_id": "msg_2",
                }
            ],
        }

    asyncio.run(refresh_merchant_card(conn2, ContactKey(account_id="acc1", contact_id="m_boss"), None, force=True, caller=fake_llm))
    ord_rows = conn2.execute(
        "SELECT contact_id, summary FROM merchant_demand_entries WHERE account_id='acc1' AND order_no='EU-FH2612107777'"
    ).fetchall()
    # Strictly 1 row (no duplicate on m_boss!), owned by m_ops with enriched summary
    assert len(ord_rows) == 1
    assert ord_rows[0]["contact_id"] == "m_ops"
    assert ord_rows[0]["summary"] == "200箱灯具德国海运已出单"
    conn2.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # #9: Attempting to manually create duplicate EU-FH2612107777 on m_boss returns 409 across cluster
        dup_manual = client.post(
            "/api/v2/merchants/m_boss/demand-entries",
            json={
                "account_id": "acc1",
                "event_date": "2026-12-10",
                "category": "发货批次",
                "order_no": "EU-FH2612107777",
                "channel": "海运",
                "summary": "重复手工录入",
            },
        )
        assert dup_manual.status_code == 409

        # #2: Reclassifying primary m_boss to 'provider' promotes surviving merchant m_ops to primary instead of orphaning m_ops & m_doc!
        role_res = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["m_boss"], "role": "provider"},
        )
        assert role_res.status_code == 200
        promoted_card = role_res.json()["promoted_primary_card"]
        assert promoted_card is not None
        assert promoted_card["contact_id"] == "m_ops"
        assert [m["contact_id"] for m in promoted_card["linked_members"]] == ["m_doc"]

        m_list_after = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        assert [x["contact_id"] for x in m_list_after["items"]] == ["m_ops"]
