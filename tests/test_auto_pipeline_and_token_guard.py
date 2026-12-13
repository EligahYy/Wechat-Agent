"""Tests for zero-message lurker filter, zero-window-leak dirty merchant detection, and AutoPipelineCoordinator."""
import asyncio
import json

from wechat_agent.config import Settings
from wechat_agent.contacts.classifier import classify_unknown_contacts_short_conn
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator, find_dirty_merchants


def test_classifier_skips_zero_message_group_lurkers_and_classifies_all_speakers(tmp_path):
    db_path = tmp_path / "lurk.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')",
        [
            ("c_lurker", "群潜水员（有昵称无发言）"),
            ("c_recent", "昨天问价卖家"),
            ("c_old_25d", "25天前问价卖家"),
            ("c_bot", "自动播报机器人"),
        ],
    )
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g1@chatroom', 'group', '欧区群')")
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'g1@chatroom', ?)",
        [("c_lurker",), ("c_recent",), ("c_old_25d",), ("c_bot",)],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g1@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("m_rec", "c_recent", "2026-12-09T03:00:00Z", "德国海运怎么收费？"),
            ("m_old", "c_old_25d", "2026-11-15T03:00:00Z", "波兰班列时效几天？"),
        ],
    )
    conn.commit()
    conn.close()

    llm_seen_ids: list[str] = []

    async def fake_caller(_sys: str, payload: str) -> dict:
        batch = json.loads(payload)
        for item in batch:
            llm_seen_ids.append(item["contact_id"])
        return {
            "items": [
                {"contact_id": item["contact_id"], "role": "merchant", "confidence": "high", "reason": "询价", "exclude_scope": False}
                for item in batch
            ]
        }

    res = asyncio.run(
        classify_unknown_contacts_short_conn(
            db_path, "acc1", None, limit=50, skip_zero_messages=True, caller=fake_caller
        )
    )
    # Only the 2 actual speakers went to LLM (25d old speaker NOT dropped!); bot handled by rule; lurker untouched!
    assert set(llm_seen_ids) == {"c_recent", "c_old_25d"}
    assert res["rule_updated"] == 1
    assert res["ai_updated"] == 2
    assert res["remaining"] == 0

    conn = open_db(db_path)
    lurker = conn.execute("SELECT role, role_classified_at FROM contacts WHERE contact_id='c_lurker'").fetchone()
    assert lurker["role"] == "unknown"
    assert lurker["role_classified_at"] is None  # left NULL so if lurker speaks next week they get classified!
    conn.close()


def test_find_dirty_merchants_skips_zero_message_and_invalid_and_upgrades_all_old_version_cards(tmp_path):
    conn = open_db(tmp_path / "dirty.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, role) VALUES ('acc1', ?, ?, 0, 'merchant')",
        [
            ("m_zero_msg", "零消息空商家"),
            ("m_old_v1", "25天前有消息但旧版本v1"),
            ("m_clean_v2", "已升级v2且无新消息"),
            ("m_invalid", "已标无效永久静音"),
        ],
    )
    for cid in ("m_old_v1", "m_clean_v2", "m_invalid"):
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, cid))
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid, cid))
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, ?, ?, ?, 'text', '询价德国卡航', 'r1', '{}')",
        [
            ("msg_old", "m_old_v1", "m_old_v1", "2026-11-15T05:00:00Z"),
            ("msg_clean", "m_clean_v2", "m_clean_v2", "2026-12-08T05:00:00Z"),
            ("msg_inv", "m_invalid", "m_invalid", "2026-12-10T05:00:00Z"),
        ],
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, last_analyzed_msg_id, last_analyzed_at, analysis_version) "
        "VALUES ('acc1', 'm_old_v1', '报价促单', 'msg_old', '2026-11-15T06:00:00Z', 1)"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, last_analyzed_msg_id, last_analyzed_at, analysis_version) "
        "VALUES ('acc1', 'm_clean_v2', '报价促单', 'msg_clean', '2026-12-08T06:00:00Z', 2)"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, stage_locked, analysis_version) "
        "VALUES ('acc1', 'm_invalid', '暂缓', 1, 1)"
    )
    conn.commit()

    dirty = find_dirty_merchants(conn, "acc1")
    assert dirty == ["m_old_v1"]
    conn.close()


def test_auto_pipeline_coordinator_runs_cycle_offline_tolerantly(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_friend', '新加跨境卖家', 0, 'unknown')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_friend', 'private', '新加跨境卖家')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'sys1', 'c_friend', 'c_friend', '2026-12-10T01:00:00Z', 'system', '我通过了你的好友验证请求', 'r1', '{}')"
    )
    conn.commit()
    conn.close()

    coord = AutoPipelineCoordinator(
        database_path=db_path,
        settings=Settings(data_dir=tmp_path),
        services=Services(auto_run=False),
        worker_getter=lambda: None,
    )
    snap = asyncio.run(coord.run_cycle("acc1"))
    assert snap["running"] is False
    assert snap["completed_seq"] == 1
    assert snap["last_summary"]["private_admitted"] == 1

    conn = open_db(db_path)
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='c_friend'").fetchone()[0] == "merchant"
    conn.close()
