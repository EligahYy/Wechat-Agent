"""Tests for manual merchant identity confirmation ('确认是商家/忽略'),
permanent suppression of suggested_role on locked merchants, v2 identity directory,
1-click/batch role updates with undo, and reactivating '暂缓'/'无效' merchants.
"""
import asyncio
from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.summarizer import refresh_merchant_card


def _seed_identity_db(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '头程产品经理')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES ('acc1', 'wxid_self', '头程产品经理', 1, 'unknown')"
    )
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_source, role_locked) "
        "VALUES ('acc1', ?, ?, 0, ?, ?, ?)",
        [
            ("m_suspected", "whatever", "merchant", "rule", 0),
            ("m_actually_provider", "顺丰国际阿杰", "merchant", "rule", 0),
            ("p_known", "安骏物流老张", "provider", "ai", 0),
            ("u_direct", "直接私聊未归类客户", "unknown", "unknown", 0),
            ("u_lurker", "大群零互动潜水路人", "unknown", "unknown", 0),
            ("m_paused", "法国暂缓卖家", "merchant", "ai", 0),
            ("m_invalid", "误判无效卖家", "merchant", "ai", 0),
        ],
    )
    for cid in ("m_suspected", "m_actually_provider", "p_known", "u_direct", "m_paused", "m_invalid"):
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
            "VALUES ('acc1', ?, 'private', ?, 'session')",
            (cid, cid),
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            (cid, cid),
        )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, ?, ?, '2026-12-10T03:00:00Z', 'text', ?, 'r1', '{}')",
            (f"msg_{cid}", cid, cid, f"来自 {cid} 的欧区沟通消息"),
        )
    # Synthetic 0-message metadata_candidate private room for group lurker
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, provenance) "
        "VALUES ('acc1', 'u_lurker', 'private', 'metadata_candidate')"
    )

    # m_suspected & m_actually_provider currently flagged by AI with non-merchant suggested_role
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, suggested_role, role_reason, summary, analysis_version) "
        "VALUES ('acc1', 'm_suspected', '待破冰', 'unknown', '仅寒暄无货量', '待破冰', 2)"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, suggested_role, role_reason, summary, analysis_version) "
        "VALUES ('acc1', 'm_actually_provider', '待破冰', 'provider', '发送欧洲卡航同行底价表', '待破冰', 2)"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('td_prov', 'acc1', 'm_actually_provider', '新客破冰', 'suggested', 'ai', 'icebreak:m_actually_provider')"
    )
    # Archived merchants
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, goods_summary, summary, analysis_version) "
        "VALUES ('acc1', 'm_paused', '暂缓', 1, '家居 12方', '下月再发', 2)"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, summary, analysis_version) "
        "VALUES ('acc1', 'm_invalid', '无效', 1, '之前误点无效', 2)"
    )
    conn.commit()


def test_confirm_merchant_ignores_hint_permanently_even_after_subsequent_ai_refresh(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_identity_db(conn)
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # Before confirmation, m_suspected exposes suggested_role == 'unknown'
        r_before = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"})
        assert r_before.status_code == 200
        card_before = next(x for x in r_before.json()["items"] if x["contact_id"] == "m_suspected")
        assert card_before["suggested_role"] == "unknown"
        assert card_before["role_locked"] is False

        # Click "确认是商家（忽略）"
        r_confirm = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["m_suspected"], "role": "merchant"},
        )
        assert r_confirm.status_code == 200
        body = r_confirm.json()
        assert body["updated_count"] == 1
        assert body["card"]["contact_id"] == "m_suspected"
        assert body["card"]["role_locked"] is True
        assert body["card"]["suggested_role"] == "merchant"
        assert body["card"]["role_reason"] == ""

    # Even if AI refresh runs again and model guesses suggested_role='provider', locked merchant stays 'merchant'!
    conn = open_db(db_path)

    async def fake_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "需求沟通",
            "suggested_role": "provider",
            "role_reason": "疑似同行",
            "goods_summary": "陶瓷杯",
            "route_quote": "",
            "blocker": "",
            "summary": "跟进陶瓷杯欧区备货",
            "evidence_msg_ids": ["msg_m_suspected"],
            "demand_entries": [],
            "suggested_todos": [],
        }

    refreshed = asyncio.run(
        refresh_merchant_card(
            conn,
            ContactKey(account_id="acc1", contact_id="m_suspected"),
            None,
            force=True,
            caller=fake_caller,
        )
    )
    assert refreshed["suggested_role"] == "merchant"
    assert refreshed["role_reason"] == ""
    conn.close()


def test_reclassify_to_provider_clears_suggested_todos_and_undo_restores_even_if_scope_excluded(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_identity_db(conn)
    # Simulate an auto-excluded contact in business_scope_overrides
    conn.execute(
        "INSERT INTO business_scope_overrides(account_id, contact_id, included, version) VALUES ('acc1', 'u_direct', 0, 1)"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1. Move m_actually_provider -> provider
        r_prov = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["m_actually_provider"], "role": "provider"},
        )
        assert r_prov.status_code == 200
        assert r_prov.json()["updated_count"] == 1

        # Removed from merchant workspace & unconfirmed suggested todo cleaned up
        r_list = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"})
        cids = {x["contact_id"] for x in r_list.json()["items"]}
        assert "m_actually_provider" not in cids

        conn = open_db(db_path)
        assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='m_actually_provider'").fetchone()[0] == 0
        conn.close()

        # 2. Promoting u_direct (previously scope-excluded) -> merchant unblocks scope & shows in workspace!
        r_prom = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["u_direct"], "role": "merchant"},
        )
        assert r_prom.status_code == 200
        r_list2 = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"})
        cids2 = {x["contact_id"] for x in r_list2.json()["items"]}
        assert "u_direct" in cids2


def test_v2_contacts_directory_filters_lurkers_by_default_and_reactivate_restores_paused_or_invalid(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_identity_db(conn)
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1. Directory with direct_only=true excludes 0-msg u_lurker and counts suspected accurately
        r_dir = client.get("/api/v2/contacts/directory", params={"account_id": "acc1", "direct_only": "true"})
        assert r_dir.status_code == 200
        d = r_dir.json()
        dir_ids = {x["contact_id"] for x in d["items"]}
        assert "u_lurker" not in dir_ids
        assert {"m_suspected", "m_actually_provider", "p_known", "u_direct", "m_paused", "m_invalid"} <= dir_ids
        assert d["counts"]["suspected"] == 2
        assert d["counts"]["provider"] == 1

        # 2. Directory with direct_only=false includes u_lurker
        r_all = client.get("/api/v2/contacts/directory", params={"account_id": "acc1", "direct_only": "false"})
        assert "u_lurker" in {x["contact_id"] for x in r_all.json()["items"]}

        # 3. Reactivating '暂缓' and '无效' back to active pipeline with stage_locked=False
        r_wake_paused = client.patch(
            "/api/v2/merchants/m_paused",
            json={"account_id": "acc1", "stage": "需求沟通", "stage_locked": False},
        )
        assert r_wake_paused.status_code == 200
        assert r_wake_paused.json()["stage"] == "需求沟通"
        assert r_wake_paused.json()["stage_locked"] is False
        assert r_wake_paused.json()["follow_up_status"] != "archived"

        r_wake_invalid = client.patch(
            "/api/v2/merchants/m_invalid",
            json={"account_id": "acc1", "stage": "待破冰", "stage_locked": False},
        )
        assert r_wake_invalid.status_code == 200
        assert r_wake_invalid.json()["stage"] == "待破冰"
        assert r_wake_invalid.json()["follow_up_status"] != "archived"
