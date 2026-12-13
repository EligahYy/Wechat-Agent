from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db


def test_campaign_wave_filters_by_stage_and_silent_days_replaces_old_wave_and_tracks_15d_due(tmp_path):
    now = datetime.now(timezone.utc)
    ts_12d_ago = (now - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_2d_ago = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_20d_ago = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'PM')")
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state, role) VALUES ('acc1', ?, ?, 0, 'active', 'merchant')",
        [
            ("m_silent_12d", "报价沉默12天客"),
            ("m_need_15d", "需求沟通15天客"),
            ("m_recent_2d", "前天刚跟进客"),
            ("m_ordered", "已下单老客"),
            ("m_paused", "已暂缓客户"),
        ],
    )
    conn.executemany(
        "INSERT INTO merchant_cards(account_id, contact_id, stage, last_followed_at, summary, analysis_version) VALUES ('acc1', ?, ?, ?, 's', 2)",
        [
            ("m_silent_12d", "报价促单", ts_12d_ago),
            ("m_need_15d", "需求沟通", ts_20d_ago),
            ("m_recent_2d", "报价促单", ts_2d_ago),
            ("m_ordered", "已下单", ts_20d_ago),
            ("m_paused", "暂缓", ts_20d_ago),
        ],
    )
    # Seed a 16-day-old previous wave to verify 15-day cycle_due indicator
    conn.execute(
        "INSERT INTO campaign_waves(wave_id, account_id, title, stages_json, min_silent_days, target_count, created_at) "
        "VALUES ('wv_old', 'acc1', '12月上旧价卡', '[\"报价促单\"]', 10, 1, ?)",
        ((now - timedelta(days=16)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )
    conn.execute(
        "INSERT INTO merchant_todos(todo_id, account_id, contact_id, title, status, source, dedupe_key, created_at, updated_at) "
        "VALUES ('td_old_wv', 'acc1', 'm_recent_2d', '价卡触达：12月上旧价卡', 'open', 'ai', 'campaign:wv_old:m_recent_2d', ?, ?)",
        (ts_20d_ago, ts_20d_ago),
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1) Initial status reflects 16d-old wave -> cycle_due is True, default_eligible_count == 2
        st0 = client.get("/api/v2/campaigns/status", params={"account_id": "acc1"})
        assert st0.status_code == 200
        s0 = st0.json()
        assert s0["cycle_due"] is True
        assert s0["days_since_last_wave"] >= 15
        assert s0["default_eligible_count"] == 2

        # 2) Preview scoped only to ['报价促单'] with min_silent_days=10 -> hits ONLY m_silent_12d (1)
        prev = client.post(
            "/api/v2/campaigns/waves",
            json={
                "account_id": "acc1",
                "title": "12月下半月欧区新价卡",
                "stages": ["报价促单"],
                "min_silent_days": 10,
                "preview_only": True,
            },
        )
        assert prev.status_code == 200
        assert prev.json()["target_count"] == 1
        assert prev.json()["contact_ids"] == ["m_silent_12d"]

        # 3) Launch wave across ['需求沟通', '报价促单'] -> replaces old wave open todo & seeds 2 new todos
        launch = client.post(
            "/api/v2/campaigns/waves",
            json={
                "account_id": "acc1",
                "title": "12月下半月欧区新价卡",
                "stages": ["需求沟通", "报价促单", "已下单", "暂缓"],
                "min_silent_days": 10,
                "preview_only": False,
            },
        )
        assert launch.status_code == 200
        lbody = launch.json()
        assert lbody["target_count"] == 2
        assert set(lbody["contact_ids"]) == {"m_silent_12d", "m_need_15d"}
        assert lbody["summary"]["cycle_due"] is False
        assert lbody["summary"]["open_count"] == 2

        # 4) Verify old wave open todo on m_recent_2d was replaced (not stacked) and m_silent_12d has campaign_only_todo=True
        m_res = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        assert m_res["campaign_summary"]["title"] == "12月下半月欧区新价卡"
        by_id = {x["contact_id"]: x for x in m_res["items"]}
        assert by_id["m_recent_2d"]["open_todo_count"] == 0
        assert by_id["m_ordered"]["open_todo_count"] == 0
        assert by_id["m_paused"]["open_todo_count"] == 0
        assert by_id["m_silent_12d"]["in_todo_inbox"] is True
        assert by_id["m_silent_12d"]["campaign_only_todo"] is True
        assert by_id["m_silent_12d"]["next_todo_title"] == "价卡触达：12月下半月欧区新价卡"

        # 5) Adding an urgent manual todo onto m_silent_12d flips campaign_only_todo to False so urgent item stays in 今日与尽快!
        add_td = client.post(
            "/api/v2/merchants/m_silent_12d/todos",
            json={"account_id": "acc1", "title": "客户刚问德国卡航特批补贴"},
        )
        assert add_td.status_code in {200, 201}
        m_after = client.get("/api/v2/merchants", params={"account_id": "acc1", "stage": "everything"}).json()
        card_after = next(x for x in m_after["items"] if x["contact_id"] == "m_silent_12d")
        assert card_after["campaign_only_todo"] is False
        assert card_after["next_todo_title"] == "客户刚问德国卡航特批补贴"
