from __future__ import annotations

from datetime import timedelta
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.config import Settings
from wechat_agent.identities import is_person_identifier
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.time_utils import beijing_today
from wechat_agent.v2.companies_service import (
    create_company,
    create_company_todo,
    list_todos_feed,
    preview_price_card_push,
    push_price_card_to_unconverted,
    update_company,
    update_company_todo,
    upsert_single_ai_todo,
)


def test_schema42_migration_backfills_followup_modes_and_columns(tmp_path):
    assert SCHEMA_VERSION >= 42
    db_path = tmp_path / "s41_to_s42.sqlite3"
    conn = open_db(db_path)
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")

    # Apply all migrations up to Schema 41
    for ver, target in _MIGRATIONS:
        if ver > 41:
            break
        if isinstance(target, str):
            _run_sql_migration(conn, target)
        else:
            target(conn)
    conn.execute(
        "INSERT INTO schema_version(singleton, version) VALUES (1, 41) "
        "ON CONFLICT(singleton) DO UPDATE SET version = 41"
    )
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    # 1) Silent unconverted company (0 open todos) -> price_card_pool
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, stage) "
        "VALUES ('acc1', 'cmp_silent', '静默未转化', '新建联')"
    )
    # 2) Unconverted company with open follow_quote todo -> active
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, stage) "
        "VALUES ('acc1', 'cmp_quoting', '报价推进中', '报价促单')"
    )
    conn.execute(
        "INSERT INTO company_todos(todo_id, account_id, company_id, kind, title, status, source) "
        "VALUES ('td_q1', 'acc1', 'cmp_quoting', 'follow_quote', '跟进报价', 'open', 'ai')"
    )
    # 3) Ordered company with 0 open todos -> dormant
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, stage) "
        "VALUES ('acc1', 'cmp_ord_quiet', '已下单安静老客', '已下单')"
    )
    # 4) Ordered company with an open follow_quote repurchase todo -> active
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, stage) "
        "VALUES ('acc1', 'cmp_ord_re', '已下单复购洽谈', '已下单')"
    )
    conn.execute(
        "INSERT INTO company_todos(todo_id, account_id, company_id, kind, title, status, source) "
        "VALUES ('td_re1', 'acc1', 'cmp_ord_re', 'follow_quote', '跟进第二批新货报价', 'open', 'ai')"
    )
    # 5) Paused company -> dormant
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, stage) "
        "VALUES ('acc1', 'cmp_paused', '已暂缓商家', '暂缓')"
    )
    conn.commit()

    # Now migrate to Schema 42
    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION

    modes = {
        r["company_id"]: r["followup_mode"]
        for r in conn.execute("SELECT company_id, followup_mode FROM companies WHERE account_id='acc1'").fetchall()
    }
    assert modes == {
        "cmp_silent": "price_card_pool",
        "cmp_quoting": "active",
        "cmp_ord_quiet": "dormant",
        "cmp_ord_re": "active",
        "cmp_paused": "dormant",
    }

    td_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_todos)").fetchall()}
    assert "due_snoozed_by_user" in td_cols
    conn.close()


def test_single_ai_todo_replacement_snooze_lock_scheduled_hiding_and_price_card_push(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.commit()

    today = beijing_today()
    today_iso = today.isoformat()
    next_week_iso = (today + timedelta(days=7)).isoformat()

    co_a = create_company(conn, "acc1", "德航厨具", stage="报价促单")
    co_b = create_company(conn, "acc1", "客套家居", stage="新建联")
    co_c = create_company(conn, "acc1", "排期灯饰", stage="需求沟通")
    co_d = create_company(conn, "acc1", "已下单老客", stage="已下单")

    # Lock a structured blocker + cargo profile on co_b
    updated_b = update_company(
        conn,
        "acc1",
        co_b["company_id"],
        target_markets="德国 DTM2",
        preferred_channels="卡航包税",
        blocker_type="price",
        blocker_note="嫌德国卡航16.5/kg偏高，期望14.5",
        followup_mode="price_card_pool",
    )
    assert updated_b["blocker_type"] == "price"
    assert updated_b["blocker_note"] == "嫌德国卡航16.5/kg偏高，期望14.5"
    assert updated_b["blocker_locked"] is True
    assert updated_b["followup_mode"] == "price_card_pool"

    # 1) Single-open-AI-todo invariant: switching kind from icebreak -> follow_quote replaces in place (keeps manual todo intact!)
    manual_td = create_company_todo(
        conn, "acc1", co_a["company_id"], title="人工核对合同", kind="manual", due_date=today_iso, source="manual"
    )
    ai_td_1 = upsert_single_ai_todo(
        conn, "acc1", co_a["company_id"], title="初次破冰", kind="icebreak", due_date=today_iso
    )
    ai_td_2 = upsert_single_ai_todo(
        conn, "acc1", co_a["company_id"], title="跟进德国卡航16.5报价", kind="follow_quote", reason="已报价待确认", due_date=today_iso
    )
    assert ai_td_2["todo_id"] == ai_td_1["todo_id"]
    open_rows_a = conn.execute(
        "SELECT todo_id, kind, source FROM company_todos WHERE account_id='acc1' AND company_id=? AND status='open'",
        (co_a["company_id"],),
    ).fetchall()
    assert len(open_rows_a) == 2
    assert {r["source"] for r in open_rows_a} == {"manual", "ai"}
    assert manual_td["todo_id"] in {r["todo_id"] for r in open_rows_a}

    # 2) User snoozing co_c's todo to next week sets due_snoozed_by_user=1, hides from default feed, and resists non-inbound Agent overwrite
    td_c = upsert_single_ai_todo(
        conn, "acc1", co_c["company_id"], title="等下周工厂出箱单", kind="follow_quote", due_date=today_iso
    )
    snoozed_c = update_company_todo(conn, "acc1", td_c["todo_id"], due_date=next_week_iso)
    assert snoozed_c["due_date"] == next_week_iso

    # Non-inbound Agent update must NOT reset snoozed due_date back to today!
    after_agent_c = upsert_single_ai_todo(
        conn,
        "acc1",
        co_c["company_id"],
        title="等下周工厂出箱单（货代补充说明）",
        kind="follow_quote",
        due_date=today_iso,
        inbound_merchant_msg=False,
    )
    assert after_agent_c["due_date"] == next_week_iso

    # Default feed hides next_week_iso todo and reports scheduled_count == 1
    feed_default = list_todos_feed(conn, "acc1", include_scheduled=False)
    assert feed_default["scheduled_count"] == 1
    assert feed_default["price_card_pool_count"] == 1
    assert all(it["company_id"] != co_c["company_id"] for it in feed_default["items"])

    # include_scheduled=True reveals it with is_scheduled=True
    feed_with_sched = list_todos_feed(conn, "acc1", include_scheduled=True)
    sched_items = [it for it in feed_with_sched["items"] if it["company_id"] == co_c["company_id"]]
    assert len(sched_items) == 1
    assert sched_items[0]["is_scheduled"] is True

    # Inbound merchant message overrides snooze back to today!
    woken_c = upsert_single_ai_todo(
        conn,
        "acc1",
        co_c["company_id"],
        title="回复客户最新箱单询价",
        kind="reply_inquiry",
        due_date=today_iso,
        inbound_merchant_msg=True,
    )
    assert woken_c["due_date"] == today_iso

    # Re-snooze co_c to next week so we test price-card push skipping snoozed business todos!
    update_company_todo(conn, "acc1", woken_c["todo_id"], due_date=next_week_iso)

    # 3) Price-card preview & push across unconverted companies:
    # - co_a has open today follow_quote + manual -> SKIPPED
    # - co_c has snoozed next_week follow_quote -> SKIPPED
    # - co_d is 已下单 -> SKIPPED
    # - co_b is in price_card_pool with 0 open todos -> ELIGIBLE (1 company), embeds blocker + cargo in reason, keeps followup_mode='price_card_pool'
    preview = preview_price_card_push(conn, "acc1")
    assert preview["unconverted_total"] == 3
    assert preview["eligible_count"] == 1
    assert preview["skipped_active_count"] == 2

    push_res = push_price_card_to_unconverted(conn, "acc1", note="12月下旬德国卡航特惠14.2/kg")
    assert push_res["pushed_count"] == 1

    feed_after_push = list_todos_feed(conn, "acc1", include_scheduled=False)
    b_todos = [it for it in feed_after_push["items"] if it["company_id"] == co_b["company_id"]]
    assert len(b_todos) == 1
    assert b_todos[0]["kind"] == "campaign"
    assert "12月下旬德国卡航特惠14.2/kg" in b_todos[0]["title"]
    assert "嫌德国卡航16.5/kg偏高" in b_todos[0]["reason"]
    assert "德国 DTM2" in b_todos[0]["reason"]
    assert conn.execute("SELECT followup_mode FROM companies WHERE company_id=?", (co_b["company_id"],)).fetchone()[0] == "price_card_pool"

    # Immediately after push, price_card_pool_count drops to 0 and default preview/re-push skips already-queued campaign todos!
    assert list_todos_feed(conn, "acc1")["price_card_pool_count"] == 0
    prev_after = preview_price_card_push(conn, "acc1")
    assert prev_after["eligible_count"] == 0
    assert prev_after["already_pushed_count"] == 1
    assert push_price_card_to_unconverted(conn, "acc1", note="误点重复发起")["pushed_count"] == 0

    # Explicit refresh_in_progress=True refreshes co_b's open campaign todo IN PLACE when a newer price card arrives!
    push_res_2 = push_price_card_to_unconverted(conn, "acc1", note="1月初新年价卡", refresh_in_progress=True)
    assert push_res_2["pushed_count"] == 1
    b_open_cnt = conn.execute(
        "SELECT COUNT(*) FROM company_todos WHERE company_id=? AND status='open'",
        (co_b["company_id"],),
    ).fetchone()[0]
    assert b_open_cnt == 1

    # 4) FastAPI HTTP route integration for park_price_card ('等价卡') & campaigns endpoints
    conn.close()
    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    with TestClient(app) as client:
        r_prev = client.get("/api/v2/campaigns/price-card-preview", params={"account_id": "acc1"})
        assert r_prev.status_code == 200
        assert r_prev.json()["eligible_count"] == 0
        assert r_prev.json()["already_pushed_count"] == 1

        # Park co_a's AI todo via park_price_card=True
        r_park = client.patch(
            f"/api/v2/company-todos/{ai_td_2['todo_id']}",
            json={"account_id": "acc1", "park_price_card": True},
        )
        assert r_park.status_code == 200
        assert r_park.json()["status"] == "done"

        r_co_a = client.get(f"/api/v2/companies/{co_a['company_id']}", params={"account_id": "acc1"})
        assert r_co_a.status_code == 200
        assert r_co_a.json()["company"]["followup_mode"] == "price_card_pool"


def test_review_fixes_multi_field_patch_locks_batch_done_agent_notify_and_campaign_payload_schema(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    co = create_company(conn, "acc1", "联测家居", stage="报价促单")
    td = upsert_single_ai_todo(conn, "acc1", co["company_id"], title="跟进报价", kind="follow_quote")
    conn.commit()

    # Critical #3: simultaneously patching stage='暂缓' + followup_mode + cargo + blocker must NOT raise IndexError or misalign vals!
    updated = update_company(
        conn,
        "acc1",
        co["company_id"],
        stage="暂缓",
        target_markets="德国 DTM2",
        blocker_type="price",
        blocker_note="嫌单价偏高暂缓",
        followup_mode="dormant",
    )
    assert updated["stage"] == "暂缓"
    assert updated["cargo_profile"]["target_markets"] == "德国 DTM2"
    assert updated["blocker_type"] == "price"
    assert updated["blocker_note"] == "嫌单价偏高暂缓"
    assert updated["blocker_locked"] is True
    assert updated["followup_mode"] == "dormant"

    # Re-activate company for campaign schema & batch done notify check
    update_company(conn, "acc1", co["company_id"], stage="报价促单", followup_mode="active")
    co_pool = create_company(conn, "acc1", "待价卡卖家", stage="新建联")
    update_company(conn, "acc1", co_pool["company_id"], followup_mode="price_card_pool")
    conn.commit()
    conn.close()

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=True))
    notified_accounts: list[str] = []

    class DummyCoord:
        def notify_pending_agent(self, acc_id: str) -> None:
            notified_accounts.append(acc_id)

        def status_snapshot(self, _acc_id: str | None = None) -> dict:
            return {"running": False, "phase": "idle", "completed_seq": 0, "last_completed_at": None, "last_note": "", "last_summary": {}}

        async def close(self) -> None:
            pass

    with TestClient(app) as client:
        app.state.auto_pipeline = DummyCoord()
        # Critical #4: batch done MUST wake pending agent coordinator
        r_batch = client.post(
            "/api/v2/company-todos/batch",
            json={"account_id": "acc1", "todo_ids": [td["todo_id"]], "action": "done"},
        )
        assert r_batch.status_code == 200
        assert notified_accounts == ["acc1"]

        # Important #6: exact symmetric keys on price-card-preview and price-card-push
        prev_json = client.get("/api/v2/campaigns/price-card-preview", params={"account_id": "acc1"}).json()
        assert "price_card_pool_count" in prev_json
        push_json = client.post(
            "/api/v2/campaigns/price-card-push",
            json={"account_id": "acc1", "note": "新年特惠"},
        ).json()
        assert "created_count" in push_json
        assert "refreshed_count" in push_json


def test_merge_companies_suppresses_already_completed_duplicate_todo_ranks_priority_and_wakes_agent(tmp_path):
    """Reproduces user screenshot ('秒选电子'):
    - Target company ('秒选电子' / '商家-一路向北') completed '跟进提货费用问题' 3 minutes ago (status='done').
    - Source company ('秒选电子' / '黄飞') still has an older open AI todo '跟进提货费用问题' (status='open').
    - Merging Source into Target MUST NOT leave '跟进提货费用问题' open, MUST keep higher-priority open AI todo when two different open AI todos collide, and MUST set pending_agent_trigger='company_merge' + notify coordinator!
    """
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
        "VALUES ('acc1', ?, ?, 0, 'active', 'merchant', 1)",
        [
            ("c_north", "商家-一路向北"),
            ("c_hf", "黄飞"),
            ("c_urg", "催报价同事"),
        ],
    )

    co_target = create_company(conn, "acc1", "秒选电子", primary_contact_id="c_north", stage="报价促单")
    co_source = create_company(conn, "acc1", "秒选电子", primary_contact_id="c_hf", stage="需求沟通")

    # Source ('黄飞') had an older open AI todo '跟进提货费用问题' created earlier
    td_src_stale = create_company_todo(
        conn,
        "acc1",
        co_source["company_id"],
        title="跟进提货费用问题",
        kind="chase_provider",
        reason="客户对提货费用有顾虑，需进一步沟通",
        due_date="2026-12-18",
        contact_id="c_hf",
        source="ai",
    )
    conn.execute(
        "UPDATE company_todos SET created_at = '2026-12-18T08:00:00Z', updated_at = '2026-12-18T08:00:00Z' WHERE todo_id = ?",
        (td_src_stale["todo_id"],),
    )

    # Target ('商家-一路向北') had '跟进提货费用问题' AND already completed it at 20:42!
    td_tgt_done = create_company_todo(
        conn,
        "acc1",
        co_target["company_id"],
        title="跟进提货费用问题",
        kind="chase_provider",
        due_date="2026-12-20",
        contact_id="c_north",
        source="ai",
    )
    update_company_todo(
        conn,
        "acc1",
        td_tgt_done["todo_id"],
        status="done",
        completion_note="私聊说了平台都是不包提货，基础运费报价给足了优惠，商家反馈自己对比下",
    )
    conn.commit()
    conn.close()

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=True))
    notified: list[str] = []

    class DummyCoord:
        def notify_pending_agent(self, acc_id: str) -> None:
            notified.append(acc_id)

        def status_snapshot(self, _acc_id: str | None = None) -> dict:
            return {"running": False, "phase": "idle", "completed_seq": 0, "last_completed_at": None, "last_note": "", "last_summary": {}}

        async def close(self) -> None:
            pass

    with TestClient(app) as client:
        app.state.auto_pipeline = DummyCoord()
        r_merge = client.post(
            f"/api/v2/companies/{co_target['company_id']}/merge",
            json={"account_id": "acc1", "source_company_id": co_source["company_id"]},
        )
        assert r_merge.status_code == 200
        merged_detail = r_merge.json()
        open_todos = [t for t in merged_detail["todos"] if t["status"] == "open"]
        # Stale '跟进提货费用问题' from 黄飞 MUST be auto-reconciled to 'done', leaving 0 stale open todos!
        assert open_todos == []
        assert merged_detail["company"]["pending_agent_trigger"] == "company_merge"
        assert notified == ["acc1"]

    # Case 2: Target has low-priority open 'icebreak' AI todo, Source has urgent 'reply_inquiry' AI todo -> merge MUST keep 'reply_inquiry'!
    conn2 = open_db(db_path)
    co_a = create_company(conn2, "acc1", "主档案A", stage="新建联")
    co_b = create_company(conn2, "acc1", "副档案B", primary_contact_id="c_urg", stage="需求沟通")
    upsert_single_ai_todo(conn2, "acc1", co_a["company_id"], title="初次破冰摸底", kind="icebreak")
    upsert_single_ai_todo(conn2, "acc1", co_b["company_id"], title="回复客户紧急西班牙卡航询价", kind="reply_inquiry", reason="客户刚发箱单")
    from wechat_agent.v2.companies_service import merge_companies

    res_ab = merge_companies(conn2, "acc1", co_a["company_id"], co_b["company_id"])
    open_ab = [t for t in res_ab["todos"] if t["status"] == "open"]
    assert len(open_ab) == 1
    assert open_ab[0]["kind"] == "reply_inquiry"
    assert "西班牙卡航询价" in open_ab[0]["title"]
    conn2.close()


def test_todos_feed_exposes_primary_contact_copy_preferring_wechat_remark_or_nickname(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, remark, custom_remark, is_self, identity_state, role, role_locked) "
        "VALUES ('acc1', 'wxid_ysxf01', '壹生幸福', '微信备注-壹生幸福胡总', 'CRM内部简称', 0, 'active', 'merchant', 1)"
    )
    co = create_company(conn, "acc1", "壹生幸福", primary_contact_id="wxid_ysxf01", stage="新建联")
    create_company_todo(conn, "acc1", co["company_id"], title="跟进回访", kind="manual", due_date="2026-12-20", source="manual")
    conn.commit()

    feed = list_todos_feed(conn, "acc1")
    assert len(feed["items"]) == 1
    item = feed["items"][0]
    assert item["primary_contact_name"] == "CRM内部简称"
    # WeChat client search needs the actual WeChat remark/nickname, NOT the CRM-only custom_remark!
    assert item["primary_contact_copy"] == "微信备注-壹生幸福胡总"
    conn.close()


def test_v42_3_four_bucket_stage_aware_routing_and_inline_future_sink_sorting(tmp_path):
    from datetime import timedelta
    from wechat_agent.time_utils import beijing_today

    today_iso = beijing_today().isoformat()
    yesterday_iso = (beijing_today() - timedelta(days=1)).isoformat()
    next_week_iso = (beijing_today() + timedelta(days=7)).isoformat()

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")

    # 1) Stage='报价促单' with legacy kind='icebreak' MUST route to 'quoting' (报价攻坚), NEVER 'planned' (破冰与触达)!
    co_quo_legacy_ice = create_company(conn, "acc1", "AAA张嘉嘉", stage="报价促单")
    td_quo_ice = create_company_todo(
        conn, "acc1", co_quo_legacy_ice["company_id"], title="历史遗留破冰标签", kind="icebreak", due_date=yesterday_iso, source="ai"
    )

    # 2) Today's manual todo on '新建联' or '报价促单' MUST route to 'quoting', NEVER diluting 'immediate' (待响应)!
    co_new_manual = create_company(conn, "acc1", "壹生幸福", stage="新建联")
    td_manual_today = create_company_todo(
        conn, "acc1", co_new_manual["company_id"], title="今天手动回访", kind="manual", due_date=today_iso, source="manual"
    )

    # 3) Stage='已下单' repeat-customer follow_quote / manual MUST route to 'verify' (核单与老客)!
    co_ordered = create_company(conn, "acc1", "复购老客A", stage="已下单")
    td_ordered_quote = create_company_todo(
        conn, "acc1", co_ordered["company_id"], title="老客第二批50箱海运询价跟进", kind="follow_quote", due_date=today_iso, source="ai"
    )

    # 4) reply_inquiry due today -> 'immediate', while reply_inquiry snoozed to next_week -> moves out of 'immediate' into 'quoting' & sinks below today!
    co_imm = create_company(conn, "acc1", "急问商家", stage="需求沟通")
    td_imm_today = create_company_todo(
        conn, "acc1", co_imm["company_id"], title="回复德国仓派送时效", kind="reply_inquiry", due_date=today_iso, source="ai"
    )
    co_imm_future = create_company(conn, "acc1", "推迟回复商家", stage="报价促单")
    td_imm_future = create_company_todo(
        conn, "acc1", co_imm_future["company_id"], title="下周再回特批价", kind="reply_inquiry", due_date=next_week_iso, source="ai"
    )

    # 5) Mass 'campaign' todos ALWAYS stay in 'planned' (破冰与触达), with higher-stage ('报价促单') sorting ahead of '新建联'!
    co_camp_cold = create_company(conn, "acc1", "白板新客", stage="新建联")
    td_camp_cold = create_company_todo(
        conn, "acc1", co_camp_cold["company_id"], title="存量破冰-新客", kind="icebreak", due_date="2020-01-01", source="ai"
    )
    co_camp_warm = create_company(conn, "acc1", "曾报价未成客户", stage="报价促单")
    td_camp_warm = create_company_todo(
        conn, "acc1", co_camp_warm["company_id"], title="新价卡触达-老潜客", kind="campaign", due_date=today_iso, source="ai"
    )
    conn.commit()

    # Default list_todos_feed() MUST include future-dated todos directly (no hidden scheduled toggle required!)
    feed = list_todos_feed(conn, "acc1")
    by_id = {it["todo_id"]: it for it in feed["items"]}
    assert td_imm_future["todo_id"] in by_id

    assert by_id[td_imm_today["todo_id"]]["bucket"] == "immediate"
    assert by_id[td_quo_ice["todo_id"]]["bucket"] == "quoting"
    assert by_id[td_manual_today["todo_id"]]["bucket"] == "quoting"
    assert by_id[td_imm_future["todo_id"]]["bucket"] == "quoting"
    assert by_id[td_ordered_quote["todo_id"]]["bucket"] == "verify"
    assert by_id[td_camp_warm["todo_id"]]["bucket"] == "planned"
    assert by_id[td_camp_cold["todo_id"]]["bucket"] == "planned"

    # Intra-bucket sorting: in 'quoting', overdue/today items MUST precede future next_week item!
    quoting_ids = [it["todo_id"] for it in feed["items"] if it["bucket"] == "quoting"]
    assert quoting_ids.index(td_quo_ice["todo_id"]) < quoting_ids.index(td_manual_today["todo_id"])
    assert quoting_ids.index(td_manual_today["todo_id"]) < quoting_ids.index(td_imm_future["todo_id"])

    # In 'planned', '报价促单' campaign MUST sort ahead of '新建联' campaign on the same date!
    planned_ids = [it["todo_id"] for it in feed["items"] if it["bucket"] == "planned"]
    assert planned_ids.index(td_camp_warm["todo_id"]) < planned_ids.index(td_camp_cold["todo_id"])
    conn.close()
