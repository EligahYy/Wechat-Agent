"""v42.12 Pre-Merge Code Review TDD regression suite:
1) `AutoPipelineCoordinator.run_cycle` must drain `_queued_manual_account` when a manual sync was queued
   during an in-flight automatic cycle, and pausing/closing must clear `_queued_manual_account`.
2) `resolve_merge_suggestion`:
   - `action='split'` explicitly promotes a contact (even previously `role_locked=1` non-merchant or rule-tagged)
     to `role='merchant'` and seeds a standalone company + initial icebreak todo.
   - `action in ('mark_platform', 'mark_provider', 'mark_unknown')` returns `{"company_deleted": True, ...}` (200)
     instead of raising `404 company_not_found` if the contact was already the sole bound member of `company_id`.
3) `merge_companies` and `seed_offline_company_signals` compare mixed-offset ISO timestamps chronologically in UTC
   rather than lexicographically (`2026-12-21T05:00:00Z` > `2026-12-21T12:00:00+08:00`).
4) `POST /api/v2/contacts/roles` (`role='merchant'`) returns `company_by_contact` (`company_id`, `company_name`),
   and `PATCH /api/v2/contacts/{cid}/remark` syncs `companies.company_name` for unconfirmed 1-person companies
   without overwriting `name_confirmed=1` or multi-member companies.
"""
from __future__ import annotations

import asyncio
from contextlib import closing

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator
from wechat_agent.v2.business_agent import _parse_iso_dt
from wechat_agent.v2.companies_service import (
    create_company,
    merge_companies,
    push_price_card_to_unconverted,
)
from wechat_agent.v2.rolling_engine import seed_offline_company_signals


def test_auto_pipeline_run_cycle_drains_queued_manual_sync_and_pause_clears_queue(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.commit()

    coord = AutoPipelineCoordinator(
        database_path=db_path,
        settings=Settings(data_dir=tmp_path),
        services=Services(auto_run=False),
        worker_getter=lambda: None,
        min_manual_gap_seconds=30.0,
    )

    entered_first = asyncio.Event()
    allow_first_finish = asyncio.Event()
    cycle_calls: list[tuple[str, bool]] = []

    async def fake_sync(account_id: str, *, manual: bool = False) -> str:
        cycle_calls.append((account_id, manual))
        if len(cycle_calls) == 1:
            entered_first.set()
            await allow_first_finish.wait()
        return "sync_completed"

    monkeypatch.setattr(coord, "_try_local_wechat_sync", fake_sync)

    async def _scenario() -> None:
        task = asyncio.create_task(coord.run_cycle("acc1", manual=False))
        await entered_first.wait()

        # Operator clicks "立即同步" while automatic cycle is in flight -> queued
        snap = coord.trigger_tick("acc1", force=True, manual=True)
        assert snap["running"] is True
        assert snap["throttled"] is False
        assert coord._queued_manual_account == "acc1"

        allow_first_finish.set()
        await task

        # Queued manual sync MUST have been drained automatically right after first cycle released lock!
        assert cycle_calls == [("acc1", False), ("acc1", True)]
        assert coord._queued_manual_account is None

        # Also verify set_config(enabled=False) clears any pending _queued_manual_account
        coord._queued_manual_account = "acc1"
        await coord.set_config("acc1", enabled=False)
        assert coord._queued_manual_account is None

    asyncio.run(_scenario())


def test_resolve_merge_suggestion_split_promotes_locked_contact_and_mark_sole_bound_avoids_404(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_host", "盛途灯具-张总", 0, "merchant", 1),
                # Previously locked as unknown, now operator clicks "独立建档" (split)
                ("c_split", "独立新卖家-李总", 0, "unknown", 1),
                # Sole member of another active solo company (with recorded message) where UI calls mark_platform
                ("c_sole_stale", "小王", 0, "merchant", 0),
            ],
        )
        conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'c_sole_stale', 'private', '小王')")
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_sw_1', 'c_sole_stale', 'c_sole_stale', '2026-12-21T01:00:00Z', 'text', '我拉个群帮忙对接下这个商家', 'r1', '{}')"
        )
        co_host = create_company(conn, "acc1", "盛途灯具", primary_contact_id="c_host")
        co_sole = create_company(conn, "acc1", "小王", primary_contact_id="c_sole_stale", name_confirmed=False)
        conn.commit()

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    with TestClient(app) as client:
        # (a) Explicit `split` promotes locked unknown contact to merchant + creates standalone company + open todo
        r_split = client.post(
            f"/api/v2/companies/{co_host['company_id']}/merge-suggestions/c_split/resolve",
            json={"account_id": "acc1", "action": "split"},
        )
        assert r_split.status_code == 200

        with closing(open_db(db_path)) as conn:
            c_row = conn.execute(
                "SELECT role, role_locked FROM contacts WHERE account_id='acc1' AND contact_id='c_split'"
            ).fetchone()
            assert (c_row["role"], int(c_row["role_locked"])) == ("merchant", 1)
            split_co = conn.execute(
                "SELECT company_id FROM company_contacts WHERE account_id='acc1' AND contact_id='c_split'"
            ).fetchone()
            assert split_co is not None
            open_td = conn.execute(
                "SELECT kind FROM company_todos WHERE account_id='acc1' AND company_id=? AND status='open'",
                (split_co["company_id"],),
            ).fetchone()
            assert open_td is not None

        # (b) Stale `mark_platform` on sole bound contact of `co_sole` returns 200 `{company_deleted: True}` (not 404)
        r_stale = client.post(
            f"/api/v2/companies/{co_sole['company_id']}/merge-suggestions/c_sole_stale/resolve",
            json={"account_id": "acc1", "action": "mark_platform"},
        )
        assert r_stale.status_code == 200
        assert r_stale.json().get("company_deleted") is True


def test_merge_companies_and_price_card_autoclose_normalize_mixed_timezone_timestamps(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c1", "商家A", 0, "merchant", 1),
                ("c2", "商家B", 0, "merchant", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, 'private', ?)",
            [("c1", "商家A"), ("c2", "商家B")],
        )
        co1 = create_company(conn, "acc1", "主档案", primary_contact_id="c1")
        co2 = create_company(conn, "acc1", "副档案", primary_contact_id="c2")
        # 2026-12-21T12:00:00+08:00 == 04:00:00Z (OLDER than 05:30:00Z, even though '12' > '05' as raw strings!)
        conn.execute(
            "UPDATE companies SET last_message_at = '2026-12-21T12:00:00+08:00' WHERE company_id = ?",
            (co1["company_id"],),
        )
        conn.execute(
            "UPDATE companies SET last_message_at = '2026-12-21T05:30:00Z' WHERE company_id = ?",
            (co2["company_id"],),
        )
        merged = merge_companies(conn, "acc1", co1["company_id"], co2["company_id"])
        merged_dt = _parse_iso_dt(merged["company"]["last_message_at"])
        expected_dt = _parse_iso_dt("2026-12-21T05:30:00Z")
        assert merged_dt == expected_dt

        # Also check price_card_pool 1:1 outbound auto-close when existing last_analyzed_at is +08:00 and new msg is Z
        push_price_card_to_unconverted(conn, "acc1", note="本周新价卡")
        conn.execute(
            "UPDATE companies SET last_message_at = '2026-12-21T14:00:00+08:00', last_analyzed_at = '2026-12-21T14:00:00+08:00' WHERE company_id = ?",
            (co1["company_id"],),
        )
        conn.execute(
            "UPDATE company_todos SET updated_at = '2026-12-21T06:00:00Z' WHERE company_id = ? AND status = 'open'",
            (co1["company_id"],),
        )
        # Outbound 1:1 message at 07:00:00Z (15:00+08:00, newer than 14:00+08:00, though '07' < '14' lexicographically!)
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', 'm_out_card', 'c1', 'self1', '2026-12-21T07:00:00Z', 'text', '老板这是本周最新欧区卡航价卡请查收', 'r1', '{}')"
        )
        seed_offline_company_signals(conn, "acc1")
        an_after = conn.execute(
            "SELECT last_analyzed_at FROM companies WHERE company_id = ?",
            (co1["company_id"],),
        ).fetchone()[0]
        assert _parse_iso_dt(an_after) == _parse_iso_dt("2026-12-21T07:00:00Z")


def test_roles_endpoint_returns_seeded_company_and_remark_syncs_unconfirmed_solo_company_name(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 'active', ?, ?)",
            [
                ("self1", "胡迪尼", 1, "unknown", 0),
                ("c_emoji", "a🐷", 0, "unknown", 0),
                ("c_confirmed", "旧昵称", 0, "merchant", 1),
            ],
        )
        co_confirmed = create_company(
            conn, "acc1", "深圳蓝禾电子有限公司", primary_contact_id="c_confirmed", name_confirmed=True
        )
        conn.commit()

    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    with TestClient(app) as client:
        # 1) Mark `c_emoji` as merchant -> response includes `company_by_contact["c_emoji"]["company_id"]`
        r_role = client.post(
            "/api/v2/contacts/roles",
            json={"account_id": "acc1", "contact_ids": ["c_emoji"], "role": "merchant"},
        )
        assert r_role.status_code == 200
        body = r_role.json()
        co_map = body.get("company_by_contact") or {}
        assert "c_emoji" in co_map
        seeded_company_id = co_map["c_emoji"]["company_id"]
        assert seeded_company_id.startswith("cmp_")
        assert co_map["c_emoji"]["company_name"] == "a🐷"

        # 2) Update remark on `c_emoji` (whose 1-person company has name_confirmed=0) -> syncs company_name!
        r_rem = client.patch(
            "/api/v2/contacts/c_emoji/remark",
            json={"account_id": "acc1", "custom_remark": "蓝禾采购-王工"},
        )
        assert r_rem.status_code == 200
        assert r_rem.json()["company_name"] == "蓝禾采购-王工"
        with closing(open_db(db_path)) as conn:
            row_co = conn.execute(
                "SELECT company_name, name_confirmed FROM companies WHERE company_id = ?",
                (seeded_company_id,),
            ).fetchone()
            assert row_co["company_name"] == "蓝禾采购-王工"

        # 3) Update remark on `c_confirmed` (whose company has name_confirmed=1) -> NEVER overwrites confirmed corporate name!
        r_rem2 = client.patch(
            "/api/v2/contacts/c_confirmed/remark",
            json={"account_id": "acc1", "custom_remark": "蓝禾物流负责人"},
        )
        assert r_rem2.status_code == 200
        with closing(open_db(db_path)) as conn:
            row_conf = conn.execute(
                "SELECT company_name FROM companies WHERE company_id = ?",
                (co_confirmed["company_id"],),
            ).fetchone()
            assert row_conf["company_name"] == "深圳蓝禾电子有限公司"
