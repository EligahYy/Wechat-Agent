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

    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, manual_note, summary, analysis_version) VALUES ('acc1', 'm_boss', '询价中', '历史人工备注', '老板谈价', 2)")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) VALUES ('acc1', 'm_ops', '待破冰', '运营对接', 2)")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) VALUES ('acc1', 'm_doc', '待破冰', '单证对接', 2)")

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

        deleted = client.delete(
            f"/api/v2/merchants/m_boss/logs/{log_id}",
            params={"account_id": "acc1"},
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] == log_id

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
    #    m_boss's merged card MUST automatically advance to '备货中' (已下单) and clear presales AI todos!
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
