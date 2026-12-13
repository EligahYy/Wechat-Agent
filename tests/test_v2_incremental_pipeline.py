"""Tests for 0-token last_analyzed_msg_id short-circuit and /api/v2/pipeline/sync-digest."""
import asyncio
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.summarizer import refresh_merchant_card


def _seed_pipeline_db(conn):
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) "
        "VALUES ('acc1', 'wxid_self', '我', 1, 'unknown', 0)"
    )
    # 1. Clean merchant: already analyzed up to msg_clean
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role, role_locked) "
        "VALUES ('acc1', 'm_clean', '老客无新消息', 'merchant', 1)"
    )
    # 2. Dirty merchant: has a new message newer than last_analyzed_msg_id
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, role, role_locked) "
        "VALUES ('acc1', 'm_dirty', '老客有新询价', 'merchant', 1)"
    )
    # 3. Unknown contact with merchant inquiry
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, role, role_locked) "
        "VALUES ('acc1', 'u1', '德国灯具新客', 'unknown', 0)"
    )
    for conv_id, cid in [("p_clean", "m_clean"), ("p_dirty", "m_dirty"), ("p_u1", "u1")]:
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)",
            (conv_id, cid),
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            (conv_id, cid),
        )
    msgs = [
        ("msg_clean", "p_clean", "m_clean", "2026-12-08T10:00:00Z", "英国海派10方报价单发一下"),
        ("msg_old", "p_dirty", "m_dirty", "2026-12-07T10:00:00Z", "德国海卡怎么走？"),
        ("msg_new", "p_dirty", "m_dirty", "2026-12-09T09:00:00Z", "下周出20方去德国海外仓，麻烦更新海派报价"),
        ("msg_u1", "p_u1", "u1", "2026-12-09T10:00:00Z", "你好，我们做欧区半托灯具，咨询德国海派头程"),
    ]
    for mid, conv_id, sender, ts, body in msgs:
        conn.execute(
            "INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,source_revision,raw_json) "
            "VALUES ('acc1',?,?,?,?,'text',?,'r1','{}')",
            (mid, conv_id, sender, ts, body),
        )
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,summary,evidence_msg_ids,last_analyzed_msg_id,last_analyzed_at) "
        "VALUES ('acc1','m_clean','报价促单','已有摘要','[\"msg_clean\"]','msg_clean','2026-12-08T11:00:00Z')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id,contact_id,stage,summary,evidence_msg_ids,last_analyzed_msg_id,last_analyzed_at) "
        "VALUES ('acc1','m_dirty','需求沟通','旧摘要','[\"msg_old\"]','msg_old','2026-12-07T11:00:00Z')"
    )
    conn.commit()


def test_refresh_merchant_card_short_circuits_when_unchanged_and_penetrates_on_force(tmp_path):
    conn = open_db(tmp_path / "test_short_circuit.sqlite3")
    migrate(conn)
    _seed_pipeline_db(conn)

    calls = 0

    async def fake_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        nonlocal calls
        calls += 1
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "灯具 10方",
            "route_quote": "英国海派",
            "blocker": "",
            "summary": "强制刷新后的摘要",
            "evidence_msg_ids": ["msg_clean"],
        }

    # 1. force=False on unchanged merchant -> 0-token short-circuit
    card_skipped = asyncio.run(
        refresh_merchant_card(
            conn, ContactKey(account_id="acc1", contact_id="m_clean"), None, force=False, caller=fake_caller
        )
    )
    assert calls == 0
    assert card_skipped["summary"] == "已有摘要"
    ev = card_skipped["evidence_msg_ids"]
    assert (json.loads(ev) if isinstance(ev, str) else ev) == ["msg_clean"]

    # 2. force=True -> penetrates and calls LLM once
    card_forced = asyncio.run(
        refresh_merchant_card(
            conn, ContactKey(account_id="acc1", contact_id="m_clean"), None, force=True, caller=fake_caller
        )
    )
    assert calls == 1
    assert card_forced["summary"] == "强制刷新后的摘要"

    # 3. force=False on dirty merchant -> calls LLM and advances last_analyzed_msg_id
    card_dirty = asyncio.run(
        refresh_merchant_card(
            conn, ContactKey(account_id="acc1", contact_id="m_dirty"), None, force=False, caller=fake_caller
        )
    )
    assert calls == 2
    assert card_dirty["last_analyzed_msg_id"] == "msg_new"
    conn.close()


def test_sync_digest_pipeline_classifies_and_refreshes_only_dirty_merchants(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    _seed_pipeline_db(conn)
    conn.close()

    summarized_ids: list[str] = []

    async def fake_classify(db_path_arg, account_id, creds, *, limit=100, **kw):
        c = open_db(db_path_arg)
        c.execute(
            "UPDATE contacts SET role='merchant', role_source='ai', role_classified_at='2026-12-09T10:01:00Z' "
            "WHERE account_id=? AND contact_id='u1'",
            (account_id,),
        )
        c.commit()
        c.close()
        return {
            "scanned": 1,
            "rule_updated": 0,
            "ai_updated": 1,
            "auto_excluded": 0,
            "skipped": 0,
            "failed_batches": 0,
            "remaining": 0,
        }

    async def fake_refresh_short(db_path_arg, key, creds, *, force=False):
        summarized_ids.append(key.contact_id)
        return {"contact_id": key.contact_id, "skipped": False}

    import wechat_agent.api.v2_workspace as v2_mod
    monkeypatch.setattr(v2_mod, "classify_unknown_contacts_short_conn", fake_classify)
    monkeypatch.setattr(v2_mod, "refresh_merchant_card_short_conn", fake_refresh_short)

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    with TestClient(app) as client:
        res = client.post(
            "/api/v2/pipeline/sync-digest",
            json={"account_id": "acc1", "classify_limit": 120, "refresh_limit": 15},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["role_scan"]["ai_updated"] == 1
        assert set(body["updated_contact_ids"]) == {"u1", "m_dirty"}
        assert "m_clean" not in summarized_ids
        assert body["cards_refreshed"] == 2
        assert body["cards_remaining"] == 0
