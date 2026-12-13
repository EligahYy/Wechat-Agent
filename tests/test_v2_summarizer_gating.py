"""Tests for v2 summarizer 0-token short-circuit and has_business_update gating."""
import asyncio

from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.summarizer import refresh_merchant_card


def _seed_merchant_with_messages(conn, messages: list[tuple[str, str, str]]):
    acct = "acct-1"
    conn.execute("INSERT OR IGNORE INTO accounts(account_id, display_name) VALUES(?, 'Me')", (acct,))
    conn.executemany(
        "INSERT OR IGNORE INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES(?, ?, ?, ?, ?)",
        [(acct, "self-1", "Me", 1, "unknown"), (acct, "m-1", "德国卖家王总", 0, "merchant")],
    )
    conn.execute(
        "INSERT OR IGNORE INTO conversations(account_id, conversation_id, kind, title) VALUES(?, 'dm-1', 'private', 'DM')",
        (acct,),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO members(account_id, conversation_id, contact_id) VALUES(?, 'dm-1', ?)",
        [(acct, "self-1"), (acct, "m-1")],
    )
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES(?, ?, 'dm-1', ?, ?, 'text', ?, '1', '{}')",
        [(acct, mid, sender, ts, body) for mid, sender, ts, body in messages],
    )
    conn.commit()


def test_closing_ack_only_short_circuits_without_calling_llm(tmp_path):
    conn = open_db(tmp_path / "gating1.db")
    migrate(conn)
    _seed_merchant_with_messages(
        conn,
        [
            ("m1", "self-1", "2026-12-09T01:00:00Z", "好的"),
            ("m2", "m-1", "2026-12-09T01:01:00Z", "收到谢谢🙏"),
        ],
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, goods_summary, blocker, summary, updated_at) "
        "VALUES('acct-1', 'm-1', '报价促单', '收纳盒 3CBM', '等德国海派报价', '待报价确认', '2026-12-08T00:00:00Z')"
    )
    conn.commit()

    calls = 0

    async def should_not_be_called(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {}

    card = asyncio.run(
        refresh_merchant_card(
            conn,
            ContactKey(account_id="acct-1", contact_id="m-1"),
            None,
            caller=should_not_be_called,
        )
    )
    assert calls == 0
    assert card["stage"] == "报价促单"
    assert card["blocker"] == "等德国海派报价"
    conn.close()


def test_has_business_update_false_preserves_existing_card_fields(tmp_path):
    conn = open_db(tmp_path / "gating2.db")
    migrate(conn)
    _seed_merchant_with_messages(
        conn,
        [
            ("m1", "m-1", "2026-12-09T01:00:00Z", "今天天气不错，周末去爬山了"),
        ],
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, goods_summary, route_quote, blocker, summary, updated_at) "
        "VALUES('acct-1', 'm-1', '报价促单', '收纳盒 3CBM', '德国海派 18元/kg', '等工厂确认箱规', '已发报价待确认', '2026-12-08T00:00:00Z')"
    )
    conn.commit()

    async def fake_caller(*_args, **_kwargs):
        return {
            "has_business_update": False,
            "stage": "新建联",
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "闲聊",
            "route_quote": "",
            "blocker": "聊天无关无进展",
            "summary": "双方聊了周末爬山",
            "evidence_msg_ids": ["m1"],
        }

    card = asyncio.run(
        refresh_merchant_card(
            conn,
            ContactKey(account_id="acct-1", contact_id="m-1"),
            None,
            caller=fake_caller,
        )
    )
    assert card["stage"] == "报价促单"
    assert card["goods_summary"] == "收纳盒 3CBM"
    assert card["route_quote"] == "德国海派 18元/kg"
    assert card["blocker"] == "等工厂确认箱规"
    assert card["summary"] == "已发报价待确认"
    assert card["last_analyzed_msg_id"] == "m1"
    conn.close()


def test_has_business_update_true_updates_card(tmp_path):
    conn = open_db(tmp_path / "gating3.db")
    migrate(conn)
    _seed_merchant_with_messages(
        conn,
        [
            ("m1", "m-1", "2026-12-09T01:00:00Z", "这周四前准备发5方厨房收纳到德国海外仓，麻烦按海卡报个价"),
        ],
    )

    async def fake_caller(*_args, **_kwargs):
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "厨房收纳 5CBM",
            "route_quote": "德国海外仓海卡，周四截单前待报价",
            "blocker": "等待我方给出海卡报价",
            "summary": "商家计划本周四前发 5 方厨房收纳至德国海外仓，正在等海卡报价。",
            "evidence_msg_ids": ["m1"],
        }

    card = asyncio.run(
        refresh_merchant_card(
            conn,
            ContactKey(account_id="acct-1", contact_id="m-1"),
            None,
            caller=fake_caller,
        )
    )
    assert card["stage"] == "报价促单"
    assert card["goods_summary"] == "厨房收纳 5CBM"
    assert card["blocker"] == "等待我方给出海卡报价"
    conn.close()
