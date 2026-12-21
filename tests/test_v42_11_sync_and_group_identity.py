"""v42.11 TDD suite:
1) Normal sync must invoke Business Agent for `price_card_pool` companies whenever docking-group activity
   (provider quotes, platform updates, or our group follow-ups) or post-campaign messages occur, while
   preserving 0-token auto-close strictly for 1:1 private outbound campaign/icebreak touches.
2) `agent_no_commit` during background sync must NOT advance `companies.last_analyzed_at` past unanalyzed
   messages, and stranded `active` companies (`0` open todos + `next_review_at IS NULL`) self-heal on sync.
3) L1 0-token bound private fast-paths must not starve `max_conversations` group-scan LLM budget, and SQL
   conversation candidate selection must only pick conversations whose latest message differs from watermark.
4) 0-token platform/buyer & logistics-provider rules (`aoe.yu`, `胡曜阳 (hry.hu)`, `涨鲁贝。半模式+站点咨询`,
   `叁查 邀请码：mhaxcw`, `九方国际物流-李经理`), large-group (`>8` members) `merge_suggestions` noise filtering,
   locked `unknown` (`非业务`) exclusion, and startup repair of AI-misclassified solo buyer companies.
5) In-company contact identity endpoints: `merge-suggestions/{cid}/resolve` with `mark_platform` /
   `mark_provider` / `mark_unknown`, `merge-suggestions/dismiss-all`, and `contact-candidates?scope=shared_groups`.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.contacts.classifier import classify_by_rules
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.time_utils import beijing_today
from wechat_agent.v2.companies_service import (
    create_company,
    ensure_seed_company_for_contact,
    get_company_detail,
    list_contact_candidates,
    push_price_card_to_unconverted,
    repair_ungrounded_company_cargo_and_shipments,
    upsert_single_ai_todo,
)
from wechat_agent.v2.rolling_engine import (
    expire_agent_failure_cooldowns_for_test,
    reset_agent_failure_cooldowns,
    run_company_rolling_pipeline_short_conn,
    scan_incremental_conversations,
)


def test_sync_refreshes_price_card_pool_company_on_group_quote_and_followup(tmp_path):
    """Issue #2 root cause: companies placed in `price_card_pool` (by Schema 42 migration or batch price-card push)
    must still run Business Agent on normal sync when group messages (provider quote / platform docking / self quote)
    arrive, rather than short-circuiting to `price_card_outbound_only` and advancing `last_analyzed_at`.
    """
    reset_agent_failure_cooldowns()
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_yt", "kola🍀", 0, "merchant", 1),
                ("c_prov", "九方通逊-报价", 0, "provider", 1),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_yt', 'private', 'kola🍀')")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_yt', 'group', '欧区-云拓头程对接群')")
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            [
                ("c_yt", "c_yt"),
                ("grp_yt", "c_yt"),
                ("grp_yt", "c_prov"),
                ("grp_yt", "self1"),
            ],
        )
        co = create_company(conn, "acc1", "云拓", primary_contact_id="c_yt", stage="新建联")
        co_id = co["company_id"]
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_init', 'grp_yt', 'c_yt', '2026-12-15T08:00:00Z', 'text', '我们后面有工业工具发英国海运', 'r1', '{}')"
        )
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'grp_yt', 'dedicated_group', 'm_init', '2026-12-15T08:00:00Z', '2026-12-15T08:00:00Z')"
        )
        conn.execute(
            "UPDATE companies SET last_message_at = '2026-12-15T08:00:00Z', last_analyzed_at = '2026-12-15T08:00:00Z' WHERE company_id = ?",
            (co_id,),
        )
        # Batch price-card push sets followup_mode = 'price_card_pool' and creates an open campaign todo
        push_price_card_to_unconverted(conn, "acc1", note="12月下旬海运新价卡")
        conn.execute(
            "UPDATE company_todos SET created_at = '2026-12-18T01:00:00Z', updated_at = '2026-12-18T01:00:00Z' WHERE company_id = ?",
            (co_id,),
        )

        # Now in the docking group, provider posts a concrete quote and we follow up (merchant hasn't replied yet!)
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_yt', ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_grp_q1", "c_prov", "2026-12-21T03:00:00Z", "英国海运拼柜自税递延 1030元/cbm，东莞企石提货"),
                ("m_grp_s1", "self1", "2026-12-21T03:05:00Z", "@kola🍀 九方已出英国海运1030/cbm报价，20箱割线钳本周发吗？"),
            ],
        )
        conn.commit()

    agent_calls = 0

    async def fake_llm(_sys: str, user_str: str) -> dict:
        nonlocal agent_calls
        p = json.loads(user_str)
        if p.get("conversation_id"):
            return {
                "scene_type": "dedicated_group",
                "topic_hint": "云拓英国海运报价",
                "demand_merchants": [],
                "supply_or_internal_ids": ["c_prov"],
            }
        agent_calls += 1
        return {
            "action": "commit",
            "updated_rolling_memory": "【最新动态】服务商已报英国海运拼柜自税递延1030元/cbm\n【跟进重点】确认20箱割线钳本周出货及后台建单",
            "target_markets": "英国",
            "preferred_channels": "海运自税递延",
            "cargo_category": "割线钳等工业工具",
            "latest_quote_summary": "英国海运 1030元/cbm",
            "recommended_stage": "报价促单",
            "shipments": [
                {
                    "event_date": "2026-12-21",
                    "status": "intent",
                    "channel": "海运",
                    "cargo_summary": "20箱割线钳发英国海运",
                    "target_warehouse": "英国仓",
                    "quote_note": "1030元/cbm",
                    "evidence_msg_ids": ["m_grp_q1", "m_grp_s1"],
                }
            ],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "follow_quote",
                "title": "跟进云拓确认英国海运1030元/cbm报价及20箱割线钳排舱",
                "reason": "群内九方已报1030元/cbm，待商家拍板建单",
                "due_date": beijing_today().isoformat(),
                "evidence_msg_id": "m_grp_q1",
            },
        }

    res = asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=fake_llm))
    assert agent_calls == 1
    assert res["companies_refreshed"] == 1

    with closing(open_db(db_path)) as conn:
        det = get_company_detail(conn, "acc1", co_id)
        assert "1030元/cbm" in det["company"]["rolling_memory"]
        open_tds = [t for t in det["todos"] if t["status"] == "open"]
        assert len(open_tds) == 1
        assert open_tds[0]["kind"] == "follow_quote"
        assert "1030元/cbm" in open_tds[0]["title"]


def test_agent_no_commit_preserves_watermark_and_stranded_active_company_self_heals(tmp_path):
    """1) Transient `agent_no_commit` on background sync must NOT advance `last_analyzed_at` to swallow delta.
    2) A legacy stranded `active` company (`0` open todos, `next_review_at IS NULL`, `last_analyzed_at >= last_message_at`)
       must self-heal automatically during normal sync without manual page-by-page refresh.
    """
    reset_agent_failure_cooldowns()
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_lh", "商家-A+A@huanggg", 0, "merchant", 1),
                ("c_stranded", "老客户林总", 0, "merchant", 1),
            ],
        )
        for cid, nm in [("c_lh", "商家-A+A@huanggg"), ("c_stranded", "老客户林总")]:
            conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, nm))
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid, cid))

        co_lh = create_company(conn, "acc1", "蓝禾电子", primary_contact_id="c_lh", stage="需求沟通")
        co_lh_id = co_lh["company_id"]
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_lh_new', 'c_lh', 'c_lh', '2026-12-21T04:44:00Z', 'text', '波兰仓 300kg 手持风扇带电有资质，海运铁路卡航报个价', 'r1', '{}')"
        )
        conn.execute(
            "UPDATE companies SET followup_mode = 'active', last_message_at = '2026-12-21T04:44:00Z', last_analyzed_at = '2026-12-14T00:00:00Z' WHERE company_id = ?",
            (co_lh_id,),
        )

        # Legacy v42.8 victim: last_analyzed_at was already pushed to last_message_at, followup_mode='active', 0 todos, next_review_at=NULL
        co_st = create_company(conn, "acc1", "悬空待修复公司", primary_contact_id="c_stranded", stage="需求沟通")
        co_st_id = co_st["company_id"]
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_st_1', 'c_stranded', 'c_stranded', '2026-12-19T06:00:00Z', 'text', '德国仓50箱灯具下周出货，卡航怎么算', 'r1', '{}')"
        )
        conn.execute(
            "INSERT INTO conversation_watermarks(account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at, updated_at) "
            "VALUES ('acc1', 'c_stranded', 'merchant_chat', 'm_st_1', '2026-12-19T06:00:00Z', '2026-12-19T06:00:00Z')"
        )
        conn.execute(
            "UPDATE companies SET followup_mode = 'active', next_review_at = NULL, rolling_memory = '', "
            "last_message_at = '2026-12-19T06:00:00Z', last_analyzed_at = '2026-12-19T06:05:00Z' WHERE company_id = ?",
            (co_st_id,),
        )
        conn.commit()

    should_fail_first = True

    async def flaky_then_good_llm(_sys: str, user_str: str) -> dict:
        p = json.loads(user_str)
        if p.get("conversation_id"):
            return {"scene_type": "merchant_chat", "demand_merchants": [], "supply_or_internal_ids": []}
        if p["company_name"] == "蓝禾电子" and should_fail_first:
            # Simulate model returning garbage without commit payload across all steps -> agent_no_commit
            return {"hello": "not_a_valid_commit"}
        return {
            "action": "commit",
            "updated_rolling_memory": f"【最新动态】{p['company_name']}已提炼最新询盘",
            "recommended_stage": "需求沟通",
            "shipments": [],
            "resolve_todo_ids": [],
            "followup_plan": {
                "mode": "todo",
                "kind": "reply_inquiry",
                "title": f"回复{p['company_name']}最新头程询价",
                "reason": "客户发出明确询价待跟进",
                "due_date": beijing_today().isoformat(),
            },
        }

    # Cycle 1: 蓝禾电子 hits agent_no_commit; 悬空待修复公司 self-heals!
    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=flaky_then_good_llm))

    with closing(open_db(db_path)) as conn:
        lh_row = conn.execute("SELECT last_analyzed_at FROM companies WHERE company_id = ?", (co_lh_id,)).fetchone()
        # CRITICAL: last_analyzed_at MUST NOT have jumped to 2026-12-21T04:44:00Z!
        assert lh_row["last_analyzed_at"] == "2026-12-14T00:00:00Z"

        st_det = get_company_detail(conn, "acc1", co_st_id)
        assert "悬空待修复公司已提炼最新询盘" in st_det["company"]["rolling_memory"]
        assert any(t["status"] == "open" and "回复悬空待修复公司" in t["title"] for t in st_det["todos"])

    # Cycle 2: expire failure cooldown and re-run normal sync -> 蓝禾电子 now refreshes automatically!
    should_fail_first = False
    expire_agent_failure_cooldowns_for_test()
    asyncio.run(run_company_rolling_pipeline_short_conn(db_path, "acc1", None, llm_caller=flaky_then_good_llm))

    with closing(open_db(db_path)) as conn:
        lh_det = get_company_detail(conn, "acc1", co_lh_id)
        assert "蓝禾电子已提炼最新询盘" in lh_det["company"]["rolling_memory"]
        assert any(t["status"] == "open" and "回复蓝禾电子" in t["title"] for t in lh_det["todos"])


def test_l1_zero_token_private_fast_paths_do_not_exhaust_group_scan_budget(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'self1', '胡迪尼', 1, 'active', 'unknown', 0)")

        # 5 bound 1:1 private chats with new messages (alphabetically before 'z_grp_1')
        for idx in range(5):
            cid = f"a_priv_{idx}"
            conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', ?, ?, 0, 'active', 'merchant', 1)", (cid, f"私聊客{idx}"))
            conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)", (cid, f"私聊客{idx}"))
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)", (cid, cid))
            create_company(conn, "acc1", f"私聊公司{idx}", primary_contact_id=cid)
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
                "VALUES ('acc1', ?, ?, ?, '2026-12-21T01:00:00Z', 'text', '收到，明天看下箱单', 'r1', '{}')",
                (f"mp_{idx}", cid, cid),
            )

        # 1 docking group alphabetically AFTER the 5 private chats
        conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) VALUES ('acc1', 'c_grp_m', '群商家赵总', 0, 'active', 'merchant', 1)")
        co_grp = create_company(conn, "acc1", "赵总照明", primary_contact_id="c_grp_m")
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'z_grp_1@chatroom', 'group', '赵总照明欧区头程群')")
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'z_grp_1@chatroom', 'c_grp_m')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'mg_1', 'z_grp_1@chatroom', 'c_grp_m', '2026-12-21T02:00:00Z', 'text', '40箱吸顶灯发德国海运求报价', 'r1', '{}')"
        )
        conn.commit()

        l1_called_convs: list[str] = []

        async def fake_l1(_sys: str, payload_str: str) -> dict:
            p = json.loads(payload_str)
            l1_called_convs.append(p["conversation_id"])
            return {
                "scene_type": "dedicated_group",
                "topic_hint": "赵总德国海运询价",
                "demand_merchants": [{"sender_id": "c_grp_m", "evidence_msg_id": "mg_1", "reason": "询德国海运"}],
                "supply_or_internal_ids": [],
            }

        # With max_conversations=2, the 5 zero-LLM private fast-paths MUST NOT consume the 2 LLM slots!
        res = asyncio.run(scan_incremental_conversations(conn, "acc1", llm_caller=fake_l1, max_conversations=2))
        assert "z_grp_1@chatroom" in l1_called_convs
        assert co_grp["company_id"] in res["dirty_company_ids"]


def test_platform_buyer_rule_detection_large_group_filtering_and_startup_repair(tmp_path):
    """Issue #3: Buyer-pulled group `工业-云拓634418223212106` (12 members) must NOT flood `云拓` with
    8 false `发现同群对接人` banners for Temu buyers (`aoe.yu`, `胡曜阳 (hry.hu)`, `涨鲁贝。半模式+站点咨询`,
    `叁查 邀请码：mhaxcw`) or random silent group members (`夏洛(lx)`, `马亚青 26 27日出差 信息稍晚回`),
    while recommending genuine same-company stem member `云拓-张经理`.
    """
    # 1. Verify zero-false-positive deterministic rules
    for buyer_name in [
        "aoe.yu",
        "胡曜阳 (hry.hu)",
        "涨鲁贝。半模式+站点咨询",
        "叁查 邀请码：mhaxcw",
        "temuMelody-头程",
        "TEMU-Micheal J",
    ]:
        dec = classify_by_rules(buyer_name)
        assert dec is not None and dec.role == "platform", f"Expected platform for {buyer_name}, got {dec}"

    prov_dec = classify_by_rules("九方国际物流-李经理")
    assert prov_dec is not None and prov_dec.role == "provider"

    # Normal seller names / domains must NOT be misclassified as platform/provider
    for seller_name in ["kola🍀", "云拓-张经理", "正好电气-杨齐锋", "商家-lin zelz", "primefinda.de", "abc.com"]:
        assert classify_by_rules(seller_name) is None, f"Unexpected rule match for {seller_name}"

    # 2. Verify large buyer-pulled group filtering + startup cleanup of AI-misclassified buyer solo companies
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        members_spec = [
            ("self1", "胡迪尼", 1, "unknown", 0, ""),
            ("c_kola", "kola🍀", 0, "merchant", 1, ""),
            # AI previously misclassified these 2 buyers as role='merchant' (unlocked!) and even seeded a solo company for aoe.yu
            ("c_aoe", "aoe.yu", 0, "merchant", 0, "ai"),
            ("c_zlb", "涨鲁贝。半模式+站点咨询", 0, "merchant", 0, "ai"),
            ("c_hyy", "胡曜阳 (hry.hu)", 0, "unknown", 0, ""),
            ("c_xl", "夏洛(lx)", 0, "unknown", 0, ""),
            ("c_myq", "马亚青 26 27日出差 信息稍晚回", 0, "unknown", 0, ""),
            ("c_wnx", "王南希", 0, "unknown", 0, ""),
            ("c_lta", "鲁图安", 0, "unknown", 0, ""),
            ("c_yyy", "🦖YYY", 0, "unknown", 0, ""),
            # User explicitly locked someone as 非业务 (role='unknown', role_locked=1)
            ("c_locked_unk", "老同学闲聊号", 0, "unknown", 1, "manual"),
            # Real colleague sharing company name stem '云拓'
            ("c_yt_zhang", "云拓-张经理", 0, "unknown", 0, ""),
        ]
        for cid, nick, is_self, role, locked, src in members_spec:
            conn.execute(
                "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked, role_source) "
                "VALUES ('acc1', ?, ?, ?, 'active', ?, ?, ?)",
                (cid, nick, is_self, role, locked, src or "unknown"),
            )

        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_ind@chatroom', 'group', '工业-云拓634418223212106')")
        for cid, *_ in members_spec:
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_ind@chatroom', ?)", (cid,))

        # Give aoe.yu a message & bogus AI-created solo company (unprotected) + persisted merge suggestion on 云拓
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, 'grp_ind@chatroom', ?, '2026-12-18T08:00:00Z', 'text', ?, 'r1', '{}')",
            [
                ("m1", "c_kola", "欧洲站点帮忙加一下，我们做割线钳的"),
                ("m2", "c_aoe", "@胡迪尼 帮忙对接下这个商家欧洲头程"),
            ],
        )
        co_yt = create_company(conn, "acc1", "云拓", primary_contact_id="c_kola", stage="新建联")
        co_yt_id = co_yt["company_id"]

        # Simulate pre-existing AI-seeded bogus solo company for buyer aoe.yu
        conn.execute(
            "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage, stage_locked, created_at, updated_at) "
            "VALUES ('acc1', 'cmp_bogus_aoe', 'aoe.yu', 0, 'c_aoe', '新建联', 0, '2026-12-18T08:00:00Z', '2026-12-18T08:00:00Z')"
        )
        conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id, created_at) VALUES ('acc1', 'c_aoe', 'cmp_bogus_aoe', '2026-12-18T08:00:00Z')")
        upsert_single_ai_todo(conn, "acc1", "cmp_bogus_aoe", title="破冰了解欧区头程备货计划", kind="icebreak")
        conn.execute(
            "INSERT INTO company_merge_suggestions(account_id, company_id, candidate_contact_id, shared_conversation_id, status, created_at) "
            "VALUES ('acc1', ?, 'c_zlb', 'grp_ind@chatroom', 'pending', '2026-12-18T08:00:00Z')",
            (co_yt_id,),
        )

        # Run startup repair
        repair_ungrounded_company_cargo_and_shipments(conn)
        conn.commit()

        # Bogus solo company for `aoe.yu` MUST be cleaned up and buyers reclassified to `platform`!
        assert conn.execute("SELECT 1 FROM companies WHERE company_id = 'cmp_bogus_aoe'").fetchone() is None
        for b_cid in ("c_aoe", "c_zlb", "c_hyy"):
            r_role = conn.execute("SELECT role FROM contacts WHERE contact_id = ?", (b_cid,)).fetchone()[0]
            assert r_role == "platform", f"{b_cid} should be repaired to platform, got {r_role}"

        # Check `get_company_detail` on `云拓`: out of 11 non-self group members, ONLY `云拓-张经理` is proactively suggested!
        det = get_company_detail(conn, "acc1", co_yt_id)
        sug_cids = [s["contact_id"] for s in det["merge_suggestions"]]
        assert sug_cids == ["c_yt_zhang"]

        # Locked unknown ('非业务') must NOT be flagged as `is_same_group_recommend` in candidates
        cands = list_contact_candidates(conn, "acc1", co_yt_id, limit=30)
        by_id = {c["contact_id"]: c for c in cands}
        assert by_id["c_locked_unk"]["is_same_group_recommend"] is False


def test_in_company_merge_suggestion_mark_role_dismiss_all_and_shared_group_roster_api(tmp_path):
    """Issue #3 UX backend: directly mark a merge suggestion as `mark_platform` / `mark_provider` / `mark_unknown`
    (locking role & deleting any bogus solo company/todos), batch `dismiss-all`, and query `scope=shared_groups`.
    """
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings=settings, services=Services(auto_run=False))
    db_path = app.state.database_path
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_main", "云拓-主号", 0, "merchant", 1),
                ("c_buyer_x", "马亚青 26 27日出差 信息稍晚回", 0, "merchant", 0),
                ("c_prov_x", "迅航供应链-小王", 0, "unknown", 0),
                ("c_other_x", "鲁图安", 0, "unknown", 0),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_small@chatroom', 'group', '云拓5人小群')")
        for cid in ("self1", "c_main", "c_buyer_x", "c_prov_x", "c_other_x"):
            conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_small@chatroom', ?)", (cid,))
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_b1', 'grp_small@chatroom', 'c_buyer_x', '2026-12-20T01:00:00Z', 'text', '出差信息稍晚回', 'r1', '{}')"
        )
        co_main = create_company(conn, "acc1", "云拓", primary_contact_id="c_main")
        co_main_id = co_main["company_id"]

        # Buyer was mistakenly given a solo company + open AI todo
        bogus_co_id = ensure_seed_company_for_contact(conn, "acc1", "c_buyer_x", require_messages=True)
        assert bogus_co_id is not None
        upsert_single_ai_todo(conn, "acc1", bogus_co_id, title="误建买手待办", kind="icebreak")
        conn.commit()

    with TestClient(app) as client:
        # 1) Small 5-person group initially recommends c_buyer_x, c_prov_x, c_other_x
        r0 = client.get(f"/api/v2/companies/{co_main_id}?account_id=acc1")
        assert r0.status_code == 200
        init_sugs = {s["contact_id"] for s in r0.json()["merge_suggestions"]}
        assert {"c_buyer_x", "c_prov_x", "c_other_x"} <= init_sugs

        # 2) One-click mark `c_buyer_x` as `mark_platform` right from CompanyBentoRoom banner!
        r_mark = client.post(
            f"/api/v2/companies/{co_main_id}/merge-suggestions/c_buyer_x/resolve",
            json={"account_id": "acc1", "action": "mark_platform"},
        )
        assert r_mark.status_code == 200
        after_sugs = {s["contact_id"] for s in r_mark.json()["merge_suggestions"]}
        assert "c_buyer_x" not in after_sugs

        with closing(open_db(db_path)) as conn:
            c_row = conn.execute("SELECT role, role_locked, role_source FROM contacts WHERE contact_id = 'c_buyer_x'").fetchone()
            assert (c_row["role"], c_row["role_locked"], c_row["role_source"]) == ("platform", 1, "manual")
            # Bogus solo company and its todo MUST be deleted!
            assert conn.execute("SELECT 1 FROM companies WHERE company_id = ?", (bogus_co_id,)).fetchone() is None
            assert conn.execute("SELECT COUNT(*) FROM company_todos WHERE company_id = ?", (bogus_co_id,)).fetchone()[0] == 0

        # 3) Query `scope=shared_groups` on contact-candidates to inspect ALL group members (including platform!)
        r_grp = client.get(f"/api/v2/companies/{co_main_id}/contact-candidates?account_id=acc1&scope=shared_groups")
        assert r_grp.status_code == 200
        grp_items = {it["contact_id"]: it for it in r_grp.json()["items"]}
        assert "c_buyer_x" in grp_items
        assert grp_items["c_buyer_x"]["role"] == "platform"
        assert grp_items["c_buyer_x"]["role_locked"] is True

        # 4) Dismiss all remaining suggestions in 1 click
        r_dis = client.post(
            f"/api/v2/companies/{co_main_id}/merge-suggestions/dismiss-all",
            json={"account_id": "acc1"},
        )
        assert r_dis.status_code == 200
        assert r_dis.json()["merge_suggestions"] == []
