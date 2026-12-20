from __future__ import annotations

from wechat_agent.identities import is_person_identifier
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.follow_up_rules import STAGES, UNCONVERTED_STAGES, normalize_stage
from wechat_agent.v2.summarizer import CardUpdate


def test_schema_38_migrates_legacy_seven_stages_and_creates_campaign_waves(tmp_path):
    assert SCHEMA_VERSION >= 38
    assert STAGES == ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")
    assert UNCONVERTED_STAGES == ("新建联", "需求沟通", "报价促单")

    db_file = tmp_path / "legacy37.sqlite3"
    conn = open_db(db_file)
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 38:
            break
        if isinstance(mig, str):
            _run_sql_migration(conn, mig)
        else:
            mig(conn)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))
    conn.commit()

    conn.execute("INSERT INTO accounts(account_id) VALUES ('acc1')")
    for cid, old_stage in [
        ("c_ice", "待破冰"),
        ("c_need", "需求沟通"),
        ("c_quote", "询价中"),
        ("c_plan", "方案对接"),
        ("c_ord", "备货中"),
        ("c_inv", "无效"),
    ]:
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, is_self, identity_state, role) VALUES ('acc1', ?, 0, 'active', 'merchant')",
            (cid,),
        )
        conn.execute(
            "INSERT INTO merchant_cards(account_id, contact_id, stage, goods_summary, route_quote) VALUES ('acc1', ?, ?, '灯具', '海运12/kg')",
            (cid, old_stage),
        )
    conn.execute(
        """
        INSERT INTO follow_up_logs(account_id, contact_id, action_type, stage_before, stage_after, note, created_at)
        VALUES ('acc1', 'c_plan', 'stage_change', '待破冰', '方案对接', '报完卡航价', '2026-12-10T08:00:00Z')
        """
    )
    conn.commit()

    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == SCHEMA_VERSION

    mapped = dict(conn.execute("SELECT contact_id, stage FROM merchant_cards WHERE account_id='acc1'").fetchall())
    assert mapped == {
        "c_ice": "新建联",
        "c_need": "需求沟通",
        "c_quote": "报价促单",
        "c_plan": "报价促单",
        "c_ord": "已下单",
        "c_inv": "暂缓",
    }

    log_row = conn.execute("SELECT stage_before, stage_after FROM follow_up_logs WHERE account_id='acc1'").fetchone()
    assert (log_row[0], log_row[1]) == ("新建联", "报价促单")

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "campaign_waves" in tables
    conn.close()


def test_normalize_stage_maps_legacy_llm_and_api_aliases():
    assert normalize_stage("待破冰") == "新建联"
    assert normalize_stage("新建联") == "新建联"
    assert normalize_stage("需求沟通") == "需求沟通"
    assert normalize_stage("询价中") == "报价促单"
    assert normalize_stage("方案对接") == "报价促单"
    assert normalize_stage("报价促单") == "报价促单"
    assert normalize_stage("备货中") == "已下单"
    assert normalize_stage("已下单") == "已下单"
    assert normalize_stage("无效") == "暂缓"
    assert normalize_stage("已暂缓") == "暂缓"
    assert normalize_stage("暂缓") == "暂缓"
    assert normalize_stage("未知乱写阶段", default="需求沟通") == "需求沟通"
    draft = CardUpdate.model_validate({"has_business_update": True, "stage": "方案对接"})
    assert normalize_stage(draft.stage) == "报价促单"


def test_ordered_merchant_surfaces_in_todo_inbox_only_when_due_while_keeping_ordered_pool_count(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings
    from wechat_agent.time_utils import beijing_today

    today_str = beijing_today().isoformat()
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', ?, ?, 0, 'active', 'merchant')",
        [
            ("m_ord_future", "远期回访老客"),
            ("m_ord_due", "今日回访老客"),
            ("m_unc_wave", "纯价卡触达客"),
            ("m_unc_both", "价卡加急件客"),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, next_follow_up_at, summary, analysis_version) VALUES ('acc1', ?, ?, ?, 's', 2)",
        [
            ("m_ord_future", "已下单", "2099-06-01"),
            ("m_ord_due", "已下单", today_str),
            ("m_unc_wave", "报价促单", None),
            ("m_unc_both", "报价促单", None),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, due_date, status, source, dedupe_key) VALUES (?, 'acc1', ?, ?, ?, 'open', ?, ?)",
        [
            ("td_fut", "m_ord_future", "半月后问复购", "2099-06-01", "manual", None),
            ("td_due", "m_ord_due", "今日确认新批次", today_str, "manual", None),
            ("td_w1", "m_unc_wave", "价卡触达：12月下新价卡", None, "ai", "campaign:w1:m_unc_wave"),
            ("td_w2", "m_unc_both", "价卡触达：12月下新价卡", None, "ai", "campaign:w1:m_unc_both"),
            ("td_urg", "m_unc_both", "催服务商响应：德国卡航报价", None, "ai", "provider_timeout:msg9"),
        ],
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        body = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        counts = body["status_counts"]
        assert counts["ordered"] == 2
        assert counts["unconverted"] == 2
        assert counts["archived"] == 0
        # 3 immediate items in todo inbox: m_ord_due + m_unc_wave + m_unc_both (m_ord_future stays out!)
        assert counts["todo"] == 3
        assert body["due_count"] == 3

        by_id = {x["contact_id"]: x for x in body["items"]}
        assert by_id["m_ord_future"]["in_todo_inbox"] is False
        assert by_id["m_ord_due"]["in_todo_inbox"] is True
        assert by_id["m_ord_due"]["follow_up_badge"] == "老客复购"
        assert by_id["m_unc_wave"]["in_todo_inbox"] is True
        assert by_id["m_unc_wave"]["campaign_only_todo"] is True
        assert by_id["m_unc_both"]["in_todo_inbox"] is True
        assert by_id["m_unc_both"]["campaign_only_todo"] is False

        due_items = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "due"}).json()["items"]
        assert {x["contact_id"] for x in due_items} == {"m_ord_due", "m_unc_wave", "m_unc_both"}


def test_manual_set_role_merchant_creates_new_connect_card_and_icebreak_todo(tmp_path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', 'wxid_manual_m1', '手动指定新卖家', 0, 'active', 'unknown')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        res = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["wxid_manual_m1"], "role": "merchant"},
        )
        assert res.status_code == 200
        card = res.json()["card"]
        assert card["stage"] == "新建联"
        assert card["open_todo_count"] == 1
        assert card["in_todo_inbox"] is True
        assert "破冰" in card["next_todo_title"]
