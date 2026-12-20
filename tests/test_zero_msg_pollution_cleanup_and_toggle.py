"""Tests for direct-communication discovery (private + buyer-pulled docking groups + @/reply),
Schema 33 zero-message pollution auto-cleanup, and unified Start/Pause auto-pipeline toggle.
"""
import asyncio
import json

from wechat_agent.config import Settings
from wechat_agent.contacts.classifier import classify_unknown_contacts_short_conn
from wechat_agent.services import Services
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.auto_patrol import admit_private_contacts, seed_new_merchant_icebreaks
from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator
from wechat_agent.v2.summarizer import refresh_merchant_card


def test_admit_private_contacts_rejects_metadata_candidate_zero_msg_and_non_merchant_names(tmp_path):
    conn = open_db(tmp_path / "cand.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES ('acc1', 'wxid_self', '头程产品经理', 1, 'unknown')"
    )
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')",
        [
            ("grp_stranger_1", "住着小太阳"),
            ("grp_stranger_2", "别像笑话."),
            ("buyer_colleague", "TEMU女装买手-小王"),
            ("real_friend", "真实新加卖家"),
        ],
    )
    # WXCLIAdapter creates kind='private', provenance='metadata_candidate' with 0 messages for every group member
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
        "VALUES ('acc1', 'grp_stranger_1', 'private', '住着小太阳', 'metadata_candidate')"
    )
    conn.execute(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_stranger_1', 'grp_stranger_1')"
    )
    # Even a 'session' private room with 0 messages must be skipped
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
        "VALUES ('acc1', 'grp_stranger_2', 'private', '别像笑话.', 'session')"
    )
    # Buyer colleague added on private chat -> skipped by 0-token rule so LLM classifies as 'platform'
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
        "VALUES ('acc1', 'buyer_colleague', 'private', 'TEMU女装买手-小王', 'session')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_b_v', 'buyer_colleague', 'buyer_colleague', '2026-12-10T01:00:00Z', 'system', '我通过了你的好友验证请求', 'r1', '{}')"
    )
    # Real friend has provenance='session' AND a friend verification message
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
        "VALUES ('acc1', 'real_friend', 'private', '真实新加卖家', 'session')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_verify', 'real_friend', 'real_friend', '2026-12-10T01:00:00Z', 'system', '我通过了你的好友验证请求', 'r1', '{}')"
    )
    conn.commit()

    res = admit_private_contacts(conn, "acc1")
    assert res["admitted"] == 1
    assert res["contact_ids"] == ["real_friend"]
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='grp_stranger_1'").fetchone()[0] == "unknown"
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='grp_stranger_2'").fetchone()[0] == "unknown"
    assert conn.execute("SELECT role FROM contacts WHERE contact_id='buyer_colleague'").fetchone()[0] == "unknown"
    conn.close()


def test_buyer_pulled_small_docking_group_classifies_roles_and_seeds_merchant_icebreak(tmp_path):
    db_path = tmp_path / "docking.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '头程产品小李')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES ('acc1', 'wxid_self', '头程产品小李', 1, 'unknown')"
    )
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')",
        [
            ("c_buyer", "买手小王"),
            ("c_provider", "顺航物流老赵"),
            ("c_chen", "华南灯具陈总"),
            ("c_lurker", "静音旁听员"),
        ],
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
        "VALUES ('acc1', 'dock1@chatroom', 'group', 'TEMU欧区头程对接-陈总', 'session')"
    )
    for cid in ("wxid_self", "c_buyer", "c_provider", "c_chen", "c_lurker"):
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dock1@chatroom', ?)",
            (cid,),
        )
    # Buyer pulls group and @mentions 陈总; 陈总 hasn't spoken yet (0 own messages!); 服务商 spoke; 旁听员 silent
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'dock1@chatroom', ?, ?, 'text', ?, 'r1', '{}')",
        [
            ("m1", "c_buyer", "2026-12-10T02:00:00Z", "拉群对接欧区半托管头程，@华南灯具陈总 这边近期有德国备货计划，@头程产品小李 帮忙对接下"),
            ("m2", "c_provider", "2026-12-10T02:01:00Z", "陈总好，我们是平台头程服务商顺航物流"),
        ],
    )
    conn.commit()
    conn.close()

    seen_payloads: dict[str, dict] = {}

    async def fake_caller(_sys: str, payload_str: str) -> dict:
        batch = json.loads(payload_str)
        items = []
        for item in batch:
            cid = item["contact_id"]
            seen_payloads[cid] = item
            if cid == "c_buyer":
                role = "platform"
            elif cid == "c_provider":
                role = "provider"
            elif cid == "c_chen":
                role = "merchant"
            else:
                role = "unknown"
            items.append(
                {"contact_id": cid, "role": role, "confidence": "high", "reason": "拉群对接识别", "exclude_scope": False}
            )
        return {"items": items}

    res = asyncio.run(
        classify_unknown_contacts_short_conn(
            db_path,
            "acc1",
            None,
            limit=50,
            require_direct_communication=True,
            caller=fake_caller,
        )
    )
    # Silent lurker excluded; buyer, provider, AND @mentioned merchant (0 own msgs!) included with direct_context!
    assert set(seen_payloads.keys()) == {"c_buyer", "c_provider", "c_chen"}
    assert any("拉群对接欧区半托管头程" in line for line in seen_payloads["c_chen"].get("direct_context", []))
    assert res["new_merchant_ids"] == ["c_chen"]

    conn = open_db(db_path)
    seeded = seed_new_merchant_icebreaks(conn, "acc1", res["new_merchant_ids"])
    assert seeded["seeded"] == 1

    card = conn.execute("SELECT stage, summary FROM merchant_cards WHERE contact_id='c_chen'").fetchone()
    assert card is not None
    assert card["stage"] == "新建联"
    todos = conn.execute("SELECT title, status, dedupe_key FROM merchant_todos WHERE contact_id='c_chen'").fetchall()
    assert len(todos) == 1
    assert todos[0]["status"] == "open"
    assert todos[0]["dedupe_key"] == "icebreak:c_chen"
    # Buyer and provider must NOT get merchant cards or todos
    assert conn.execute("SELECT COUNT(*) FROM merchant_cards WHERE contact_id IN ('c_buyer', 'c_provider')").fetchone()[0] == 0
    conn.close()


def test_large_group_isolates_random_speakers_but_admits_explicit_at_mention_and_quote_reply(tmp_path):
    db_path = tmp_path / "big_group.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '头程产品小李')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES ('acc1', 'wxid_self', '头程产品小李', 1, 'unknown')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
        "VALUES ('acc1', 'big@chatroom', 'group', '欧区半托200人通知大群', 'session')"
    )
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'big@chatroom', 'wxid_self')")
    # Populate 22 members (> 15 threshold) + synthetic 0-msg metadata_candidate private rooms for each
    for idx in range(20):
        cid = f"lurker_{idx}"
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')",
            (cid, f"路人{idx}"),
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'big@chatroom', ?)",
            (cid,),
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, provenance) VALUES ('acc1', ?, 'private', 'metadata_candidate')",
            (cid,),
        )

    for cid, nick in [
        ("big_random", "大群闲聊卖家"),
        ("big_at_me", "大群艾特我卖家"),
        ("big_quoted", "大群被我引用回复卖家"),
        ("short_L", "L"),
    ]:
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', ?, ?, 0, 'unknown')",
            (cid, nick),
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'big@chatroom', ?)",
            (cid,),
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, provenance) VALUES ('acc1', ?, 'private', 'metadata_candidate')",
            (cid,),
        )

    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, reply_to, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'big@chatroom', ?, ?, ?, ?, ?, 'r1', '{}')",
        [
            # Random chat in big group + email address test@L.com that MUST NOT false-match contact 'L'!
            ("bm1", "big_random", "2026-12-10T03:00:00Z", "text", "大家今年黑五单量怎么样？测试邮箱 test@L.com", None),
            # Seller explicitly @mentions is_self in big group
            ("bm2", "big_at_me", "2026-12-10T03:05:00Z", "text", "@头程产品小李\u2005请问德国海运下周还有舱位吗？", None),
            # Seller asks question and is_self quote-replies them
            ("bm3", "big_quoted", "2026-12-10T03:06:00Z", "text", "波兰班列15方怎么走平台头程？", None),
            ("bm4", "wxid_self", "2026-12-10T03:07:00Z", "quote", "波兰班列可以在后台下 EU-FH 单，我拉群对接你", "bm3"),
        ],
    )
    conn.commit()
    conn.close()

    llm_seen: list[str] = []

    async def fake_caller(_sys: str, payload_str: str) -> dict:
        batch = json.loads(payload_str)
        for item in batch:
            llm_seen.append(item["contact_id"])
        return {
            "items": [
                {"contact_id": item["contact_id"], "role": "merchant", "confidence": "high", "reason": "大群直接互动", "exclude_scope": False}
                for item in batch
            ]
        }

    res = asyncio.run(
        classify_unknown_contacts_short_conn(
            db_path,
            "acc1",
            None,
            limit=50,
            require_direct_communication=True,
            caller=fake_caller,
        )
    )
    assert set(llm_seen) == {"big_at_me", "big_quoted"}
    assert "big_random" not in llm_seen
    assert "short_L" not in llm_seen
    assert res["remaining"] == 0


def test_icebreak_todo_auto_clears_when_merchant_advances_past_icebreak_stage(tmp_path):
    conn = open_db(tmp_path / "ice_clear.sqlite3")
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'm1', '陈总', 0, 'merchant')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'm1', 'private', '陈总', 'session')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'm1', 'm1')")
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, analysis_version) "
        "VALUES ('acc1', 'm1', '新建联', '新建联新建联', 2)"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('td_ice', 'acc1', 'm1', '新客破冰：了解欧区头程货品与目的国需求', 'suggested', 'ai', 'icebreak:m1')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_ask', 'm1', 'm1', '2026-12-10T05:00:00Z', 'text', '我们下周有8方灯具发德国，请问海运价格？', 'r1', '{}')"
    )
    conn.commit()

    async def fake_caller(_conn, _acc, _creds, _sys, _user, **_kw):
        return {
            "has_business_update": True,
            "stage": "报价促单",
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "灯具 8方",
            "route_quote": "询德国海运报价",
            "blocker": "",
            "summary": "商家询问8方灯具发德国海运价格",
            "evidence_msg_ids": ["m_ask"],
            "demand_entries": [],
            "suggested_todos": [
                {"title": "回复8方灯具发德国海运报价", "due_date": "", "evidence_msg_id": "m_ask"}
            ],
        }

    asyncio.run(refresh_merchant_card(conn, ContactKey(account_id="acc1", contact_id="m1"), None, caller=fake_caller))
    todos = conn.execute("SELECT title, dedupe_key FROM merchant_todos WHERE contact_id='m1'").fetchall()
    assert len(todos) == 1
    assert todos[0]["title"] == "回复8方灯具发德国海运报价"
    assert not any((t["dedupe_key"] or "").startswith("icebreak:") for t in todos)
    conn.close()


def test_schema_33_reverts_polluted_zero_message_icebreaks_while_preserving_real_friends_and_manual_notes(tmp_path):
    assert SCHEMA_VERSION >= 33
    conn = open_db(tmp_path / "s33.sqlite3")
    from wechat_agent.identities import is_person_identifier
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 33:
            break
        if callable(mig):
            mig(conn)
        else:
            _run_sql_migration(conn, mig)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    # 1. Polluted group stranger (metadata_candidate private room, 0 private messages)
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_source, role_reason, role_classified_at) "
        "VALUES ('acc1', 'polluted_1', '住着小太阳', 0, 'merchant', 'rule', '私聊新好友待破冰', '2026-12-10T06:30:00Z')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, provenance) VALUES ('acc1', 'polluted_1', 'private', 'metadata_candidate')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, manual_note) "
        "VALUES ('acc1', 'polluted_1', '待破冰', '新添加私聊好友，待破冰了解欧区头程需求', '')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('td_p1', 'acc1', 'polluted_1', '新好友破冰：了解欧区头程货品与目的国需求', 'suggested', 'ai', 'icebreak:polluted_1')"
    )

    # 2. Real friend with a real private message -> MUST BE PRESERVED!
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_source, role_reason, role_classified_at) "
        "VALUES ('acc1', 'real_f', '真好友卖家', 0, 'merchant', 'rule', '私聊新好友待破冰', '2026-12-10T06:30:00Z')"
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, provenance) VALUES ('acc1', 'real_f', 'private', 'session')"
    )
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'mf1', 'real_f', 'real_f', '2026-12-10T05:00:00Z', 'text', '请问本周德国卡航20箱厨具多少钱一公斤？', 'r1', '{}')"
    )
    conn.execute(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, manual_note) "
        "VALUES ('acc1', 'real_f', '待破冰', '新添加私聊好友，待破冰了解欧区头程需求', '')"
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) "
        "VALUES ('td_rf', 'acc1', 'real_f', '新好友破冰：了解欧区头程货品与目的国需求', 'suggested', 'ai', 'icebreak:real_f')"
    )
    conn.commit()

    migrate(conn)

    p1 = conn.execute("SELECT role, role_source, role_reason, role_classified_at FROM contacts WHERE contact_id='polluted_1'").fetchone()
    assert p1["role"] == "unknown"
    assert p1["role_classified_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM merchant_cards WHERE contact_id='polluted_1'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='polluted_1'").fetchone()[0] == 0

    rf = conn.execute("SELECT role FROM contacts WHERE contact_id='real_f'").fetchone()
    assert rf["role"] == "merchant"
    assert conn.execute("SELECT COUNT(*) FROM merchant_cards WHERE contact_id='real_f'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM merchant_todos WHERE contact_id='real_f'").fetchone()[0] == 1
    conn.close()


def test_auto_pipeline_start_pause_toggle_persists_and_blocks_when_paused(tmp_path):
    db_path = tmp_path / "toggle.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.commit()
    conn.close()

    coord = AutoPipelineCoordinator(
        database_path=db_path,
        settings=Settings(data_dir=tmp_path),
        services=Services(auto_run=False),
        worker_getter=lambda: None,
    )
    snap_paused = asyncio.run(coord.set_enabled("acc1", False))
    assert snap_paused["enabled"] is False

    snap_blocked = coord.trigger_tick("acc1", force=False)
    assert snap_blocked["enabled"] is False
    assert snap_blocked["running"] is False
    assert snap_blocked["completed_seq"] == 0

    coord2 = AutoPipelineCoordinator(
        database_path=db_path,
        settings=Settings(data_dir=tmp_path),
        services=Services(auto_run=False),
        worker_getter=lambda: None,
    )
    assert coord2.status_snapshot("acc1")["enabled"] is False


def test_auto_toggle_and_status_http_endpoints(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import create_app

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        r_pause = client.post("/api/v2/pipeline/auto-toggle", json={"account_id": "acc1", "enabled": False})
        assert r_pause.status_code == 200
        assert r_pause.json()["enabled"] is False
        assert r_pause.json()["progress_text"] == "已暂停"

        r_status = client.get("/api/v2/pipeline/auto-status", params={"account_id": "acc1"})
        assert r_status.status_code == 200
        assert r_status.json()["enabled"] is False

        r_resume = client.post("/api/v2/pipeline/auto-toggle", json={"account_id": "acc1", "enabled": True})
        assert r_resume.status_code == 200
        assert r_resume.json()["enabled"] is True


def test_schema_33_migration_is_subsecond_on_2000_contacts_and_migrate_skips_write_lock_when_up_to_date(tmp_path):
    import time
    from wechat_agent.identities import is_person_identifier

    db_path = tmp_path / "perf_lock.sqlite3"
    conn = open_db(db_path)
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 33:
            break
        if callable(mig):
            mig(conn)
        else:
            _run_sql_migration(conn, mig)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_source, role_reason, role_classified_at) "
        "VALUES ('acc1', ?, ?, 0, 'merchant', 'rule', '私聊新好友待破冰', '2026-12-10T06:00:00Z')",
        [(f"wxid_p_{i}", f"群成员{i}") for i in range(2000)],
    )
    conn.executemany(
        "INSERT INTO conversations(account_id, conversation_id, kind, provenance) VALUES ('acc1', ?, 'private', 'metadata_candidate')",
        [(f"wxid_p_{i}",) for i in range(2000)],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, summary) VALUES ('acc1', ?, '待破冰', '新添加私聊好友，待破冰了解欧区头程需求')",
        [(f"wxid_p_{i}",) for i in range(2000)],
    )
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key) VALUES (?, 'acc1', ?, '破冰', 'suggested', 'ai', ?)",
        [(f"td_{i}", f"wxid_p_{i}", f"icebreak:wxid_p_{i}") for i in range(2000)],
    )
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'g@chatroom', 'group', '大群')")
    conn.executemany(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', ?, 'g@chatroom', ?, '2026-12-10T01:00:00Z', 'text', '测试消息', 'r1', '{}')",
        [(f"m_{i}", f"wxid_p_{i % 100}") for i in range(20000)],
    )
    conn.commit()

    t0 = time.perf_counter()
    migrate(conn)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 1000.0, f"Schema 33 migration took {elapsed_ms:.1f} ms"
    assert conn.execute("SELECT COUNT(*) FROM merchant_cards").fetchone()[0] == 0

    # Hold a write transaction on conn, and verify a 2nd connection's migrate() returns immediately without locking!
    conn.execute("BEGIN IMMEDIATE")
    conn2 = open_db(db_path)
    t1 = time.perf_counter()
    migrate(conn2)
    fast_ms = (time.perf_counter() - t1) * 1000
    assert fast_ms < 200.0
    conn2.close()
    conn.rollback()
    conn.close()
