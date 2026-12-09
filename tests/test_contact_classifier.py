"""Tests for rule-based and batched LLM contact role classification."""
import asyncio

from wechat_agent.contacts.classifier import (
    classify_by_rules,
    classify_unknown_contacts_short_conn,
    is_bot_name,
)
from wechat_agent.storage.db import migrate, open_db


def test_is_bot_name_and_rules():
    assert is_bot_name("荣达AI客服（发面单）") is True
    assert is_bot_name("荣达机器人001") is True
    assert is_bot_name("义乌收纳王总") is False
    dec = classify_by_rules("荣达AI客服（发面单）")
    assert dec is not None and dec.role == "provider" and dec.exclude_scope is True
    assert classify_by_rules("义乌收纳王总") is None


def test_classifier_respects_locks_overrides_and_handles_dirty_llm_output(tmp_path):
    db_path = tmp_path / "classify.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES('acct-1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked, role_source) "
        "VALUES(?, ?, ?, 0, ?, ?, ?)",
        [
            ("acct-1", "bot-1", "荣达AI客服（发面单）", "unknown", 0, "unknown"),
            ("acct-1", "bot-manual", "荣达机器人001", "unknown", 0, "unknown"),
            ("acct-1", "locked-1", "老王", "unknown", 1, "manual"),
            ("acct-1", "u-merch", "德国备货张总", "unknown", 0, "unknown"),
            ("acct-1", "u-low", "路人甲", "unknown", 0, "unknown"),
            ("acct-1", "u-bad", "异常返回", "unknown", 0, "unknown"),
        ],
    )
    # Manual override on bot-manual must NOT be overwritten
    conn.execute(
        "INSERT INTO business_scope_overrides(account_id, contact_id, included, version) "
        "VALUES('acct-1', 'bot-manual', 1, 1)"
    )
    conn.commit()
    conn.close()

    async def fake_caller(_system_prompt: str, _user_payload: str) -> dict:
        return {
            "items": [
                {
                    "contact_id": "u-merch",
                    "role": "merchant",
                    "confidence": "high",
                    "reason": "询德国海卡报价",
                    "exclude_scope": False,
                },
                {
                    "contact_id": "u-low",
                    "role": "merchant",
                    "confidence": "low",
                    "reason": "信息不足",
                    "exclude_scope": False,
                },
                {
                    "contact_id": "u-bad",
                    "role": "invalid_role",
                    "confidence": "high",
                    "reason": "非法角色",
                    "exclude_scope": False,
                },
                {
                    "contact_id": "locked-1",
                    "role": "provider",
                    "confidence": "high",
                    "reason": "不应被覆盖",
                    "exclude_scope": True,
                },
            ]
        }

    result = asyncio.run(
        classify_unknown_contacts_short_conn(
            db_path, "acct-1", None, limit=50, batch_size=20, caller=fake_caller
        )
    )
    assert result["rule_updated"] == 2
    assert result["ai_updated"] == 1
    assert result["auto_excluded"] == 1  # bot-1 excluded; bot-manual preserved
    assert result["failed_batches"] == 0

    conn = open_db(db_path)
    rows = {
        r["contact_id"]: dict(r)
        for r in conn.execute("SELECT * FROM contacts WHERE account_id='acct-1'")
    }
    assert rows["bot-1"]["role"] == "provider" and rows["bot-1"]["role_source"] == "rule"
    assert rows["u-merch"]["role"] == "merchant" and rows["u-merch"]["role_source"] == "ai"
    assert rows["u-merch"]["role_reason"] == "询德国海卡报价"
    assert rows["u-low"]["role"] == "unknown"
    assert rows["u-bad"]["role"] == "unknown"
    assert rows["locked-1"]["role"] == "unknown" and rows["locked-1"]["role_locked"] == 1

    overrides = {
        r["contact_id"]: r["included"]
        for r in conn.execute("SELECT contact_id, included FROM business_scope_overrides WHERE account_id='acct-1'")
    }
    assert overrides["bot-1"] == 0
    assert overrides["bot-manual"] == 1
    conn.close()


def test_classifier_scans_all_unknowns_across_multiple_batches_without_looping(tmp_path):
    db_path = tmp_path / "fullscan.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES('acct-1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES('acct-1', ?, ?, 0, 'unknown')",
        [(f"u-{i}", f"路人{i}") for i in range(25)],
    )
    conn.commit()
    conn.close()

    seen_batches = 0

    async def fake_caller(_sys: str, payload: str) -> dict:
        nonlocal seen_batches
        import json
        seen_batches += 1
        items = json.loads(payload)
        return {
            "items": [
                {
                    "contact_id": it["contact_id"],
                    "role": "merchant" if it["contact_id"].endswith("0") else "unknown",
                    "confidence": "high" if it["contact_id"].endswith("0") else "low",
                    "reason": "测试",
                    "exclude_scope": False,
                }
                for it in items
            ]
        }

    r1 = asyncio.run(classify_unknown_contacts_short_conn(db_path, "acct-1", None, limit=10, caller=fake_caller))
    assert r1["scanned"] == 10 and r1["remaining"] == 15

    r2 = asyncio.run(classify_unknown_contacts_short_conn(db_path, "acct-1", None, limit=10, caller=fake_caller))
    assert r2["scanned"] == 10 and r2["remaining"] == 5

    r3 = asyncio.run(classify_unknown_contacts_short_conn(db_path, "acct-1", None, limit=10, caller=fake_caller))
    assert r3["scanned"] == 5 and r3["remaining"] == 0

    r4 = asyncio.run(classify_unknown_contacts_short_conn(db_path, "acct-1", None, limit=10, caller=fake_caller))
    assert r4["scanned"] == 0 and r4["remaining"] == 0
    assert seen_batches == 3
