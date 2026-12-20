from __future__ import annotations

from datetime import datetime, timezone
import threading
from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.config import Settings
from wechat_agent.contacts.activity import refresh_activity
from wechat_agent.messages.calendar import read_calendar
from wechat_agent.source.contracts import ContactKey, ContactRecord, ConversationRecord, NameEvidence
from wechat_agent.source.repository import archive_metadata
from wechat_agent.storage.db import migrate, open_db


def test_archive_metadata_micro_batches_and_concurrent_unknown_role_updates_succeed_during_sync(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) "
        "VALUES ('acc1', 'acc1', 'Me', 1, 'unknown', 0)"
    )
    for idx in range(60):
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_locked) "
            "VALUES ('acc1', ?, ?, 0, 'unknown', 0)",
            (f"wxid_nonbiz_{idx:03d}", f"非业务测试{idx}"),
        )
    conn.commit()
    conn.close()

    people = [
        ContactRecord(
            key=ContactKey(account_id="acc1", contact_id=f"wxid_nonbiz_{i:03d}"),
            nickname=f"非业务测试{i}",
            remark="",
            is_self=False,
            nickname_state="known",
            remark_state="empty",
        )
        for i in range(60)
    ]
    rooms = [
        ConversationRecord(
            account_id="acc1",
            conversation_id=f"room_{r:03d}@chatroom",
            kind="group",
            title=f"测试大群{r}",
            title_state="known",
            origin="session",
            membership_state="known",
            member_ids=[f"wxid_nonbiz_{m:03d}" for m in range(40)],
            name_evidence=[
                NameEvidence(
                    contact_id=f"wxid_nonbiz_{m:03d}",
                    conversation_id=f"room_{r:03d}@chatroom",
                    origin="group_member",
                    value=f"群昵称{m}",
                    state="known",
                    observed_at=datetime(2026, 12, 18, tzinfo=timezone.utc),
                )
                for m in range(15)
            ],
        )
        for r in range(60)
    ]

    # 1) Verify archive_metadata splits 60 rooms into multiple micro-transactions (instead of 1 giant BEGIN IMMEDIATE)
    sync_conn = open_db(db_path)
    sql_trace: list[str] = []
    sync_conn.set_trace_callback(sql_trace.append)
    archive_metadata(sync_conn, "acc1", people, rooms)
    sync_conn.set_trace_callback(None)
    begins = [s for s in sql_trace if s.strip().upper().startswith("BEGIN IMMEDIATE")]
    assert len(begins) >= 4, f"Expected micro-batched transactions in archive_metadata, got {len(begins)}"

    # 2) Verify refresh_activity can be called without holding an outer write tx and skips redundant DELETE/INSERT on 2nd call
    refresh_activity(sync_conn, "acc1")
    trace_second: list[str] = []
    sync_conn.set_trace_callback(trace_second.append)
    refresh_activity(sync_conn, "acc1")
    sync_conn.set_trace_callback(None)
    assert not any("DELETE FROM contact_activity" in s for s in trace_second)
    sync_conn.close()

    # 3) Concurrent stress: background sync thread continuously runs archive_metadata + refresh_activity while
    #    foreground HTTP requests modify 'unknown' (非业务人员) roles to merchant / provider / platform / unknown(locked)
    stop_evt = threading.Event()
    bg_errors: list[Exception] = []

    def bg_sync_worker() -> None:
        wconn = open_db(db_path)
        try:
            while not stop_evt.is_set():
                archive_metadata(wconn, "acc1", people, rooms)
                refresh_activity(wconn, "acc1")
        except Exception as exc:  # pragma: no cover
            bg_errors.append(exc)
        finally:
            wconn.close()

    t = threading.Thread(target=bg_sync_worker, daemon=True)
    t.start()
    try:
        with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
            roles_cycle = ["provider", "merchant", "platform", "unknown"]
            for idx in range(20):
                target_role = roles_cycle[idx % len(roles_cycle)]
                resp = client.post(
                    "/api/v2/contacts/roles",
                    json={
                        "account_id": "acc1",
                        "contact_ids": [f"wxid_nonbiz_{idx:03d}"],
                        "role": target_role,
                    },
                )
                assert resp.status_code == 200, resp.text
                assert resp.json()["updated_count"] == 1
    finally:
        stop_evt.set()
        t.join(timeout=10)

    assert bg_errors == []


def test_read_calendar_returns_cross_month_active_days_and_prioritizes_primary_contact_latest_focus(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'me', 'Me', 1, 'unknown')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_pri', '商家主号', 0, 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_sec', '商家单证', 0, 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_prov', '货代客服', 0, 'provider')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_ice', '未回复新客', 0, 'merchant')")

    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) "
        "VALUES ('acc1', 'cmp_multi', '盈客贸易', 1, 'c_pri', '已下单')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_pri', 'cmp_multi')")
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_sec', 'cmp_multi')")

    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'grp_yk', 'group', '深圳盈客--顺易TEMU头程')")
    for cid in ("c_pri", "c_sec", "c_prov"):
        conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_yk', ?)", (cid,))

    # Cross-month messages:
    # - 2026-11-28: c_pri spoke (m_nov)
    # - 2026-12-15: c_pri spoke latest (m_pri_1215)
    # - 2026-12-18: c_sec spoke at 10:42 (m_sec_1218) AND c_prov spoke later at 14:14 (m_prov_1218)
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) VALUES "
        "('acc1', 'm_nov', 'grp_yk', 'c_pri', '2026-11-28T03:00:00Z', 'text', '11月箱单已发', 'r1', '{}'),"
        "('acc1', 'm_pri_1215', 'grp_yk', 'c_pri', '2026-12-15T06:00:00Z', 'text', '这批剃须刀走德国卡航', 'r1', '{}'),"
        "('acc1', 'm_sec_1218', 'grp_yk', 'c_sec', '2026-12-18T02:42:00Z', 'text', '还在查UPS开查结果', 'r1', '{}'),"
        "('acc1', 'm_prov_1218', 'grp_yk', 'c_prov', '2026-12-18T06:14:00Z', 'text', '好的晚点仓库处理', 'r1', '{}')"
    )

    # Company where primary contact has 0 own speech (outbound private icebreak only)
    conn.execute(
        "INSERT INTO companies(account_id, company_id, company_name, name_confirmed, primary_contact_id, stage) "
        "VALUES ('acc1', 'cmp_ice', 'Calm.', 1, 'c_ice', '新建联')"
    )
    conn.execute("INSERT INTO company_contacts(account_id, contact_id, company_id) VALUES ('acc1', 'c_ice', 'cmp_ice')")
    conn.execute("INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', 'dm_ice', 'private', 'Calm.')")
    conn.execute("INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'dm_ice', 'c_ice')")
    conn.execute(
        "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
        "VALUES ('acc1', 'm_outbound_ice', 'dm_ice', 'me', '2026-12-10T04:00:00Z', 'text', '老板您好，近期有发欧洲仓计划吗？', 'r1', '{}')"
    )
    conn.commit()

    # 1) Multi-contact company: latest_focus MUST target primary_contact_id's latest message ('m_pri_1215'), NOT provider or secondary!
    cal_co = read_calendar(conn, "acc1", "company:cmp_multi", "2026-12")
    assert cal_co["active_days"] == ["2026-11-28", "2026-12-15", "2026-12-18"]
    assert cal_co["latest_focus"] == {"day": "2026-12-15", "message_id": "m_pri_1215"}

    # 2) Single contact 'c_sec': latest_focus targets c_sec's own latest message ('m_sec_1218'), NOT c_prov's later message ('m_prov_1218')!
    cal_sec = read_calendar(conn, "acc1", "c_sec", "2026-12")
    assert cal_sec["active_days"] == ["2026-12-18"]
    assert cal_sec["latest_focus"] == {"day": "2026-12-18", "message_id": "m_sec_1218"}

    # 3) Outbound-only icebreak company: falls back cleanly to private chat message ('m_outbound_ice')
    cal_ice = read_calendar(conn, "acc1", "company:cmp_ice", "2026-12")
    assert cal_ice["active_days"] == ["2026-12-10"]
    assert cal_ice["latest_focus"] == {"day": "2026-12-10", "message_id": "m_outbound_ice"}
    conn.close()


def test_archive_metadata_mid_sync_cancellation_preserves_unvisited_room_name_current_and_refresh_activity_fk_safe(tmp_path):
    from wechat_agent.operations.contracts import CancellationToken
    from wechat_agent.source.adapter import SourceError

    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c1', '老客户', 0, 'merchant')")
    conn.commit()

    room25 = [
        ConversationRecord(
            account_id="acc1",
            conversation_id=f"grp_{i:02d}@chatroom",
            kind="group",
            title=f"群{i}",
            title_state="known",
            origin="session",
            membership_state="known",
            member_ids=["c1"],
            name_evidence=[
                NameEvidence(
                    contact_id="c1",
                    conversation_id=f"grp_{i:02d}@chatroom",
                    origin="group_member",
                    value=f"群名片{i}",
                    state="known",
                    observed_at=datetime(2026, 12, 18, tzinfo=timezone.utc),
                )
            ],
        )
        for i in range(25)
    ]
    people = [
        ContactRecord(
            key=ContactKey(account_id="acc1", contact_id="c1"),
            nickname="老客户",
            remark="",
            is_self=False,
            nickname_state="known",
            remark_state="empty",
        )
    ]
    archive_metadata(conn, "acc1", people, room25)
    assert conn.execute("SELECT COUNT(*) FROM contact_names WHERE account_id='acc1' AND current=1").fetchone()[0] == 25

    # Simulate an operation that transitions to 'stop_requested' right after Micro-batch 1 commits!
    conn.execute(
        "INSERT INTO operations(account_id, id, action, idempotency_key, state, generation) "
        "VALUES ('acc1', 'op_stop', 'sync', 'k_stop', 'running', 1)"
    )
    conn.commit()

    orig_start_meta = None
    import wechat_agent.source.repository as repo_mod

    orig_start_meta = repo_mod.start_metadata

    def stop_after_batch1(c, acc):
        res = orig_start_meta(c, acc)
        # Flip operation state inside batch 1 so batch 2 sees cancellation_requested == True!
        c.execute("UPDATE operations SET state='stop_requested' WHERE id='op_stop'")
        return res

    repo_mod.start_metadata = stop_after_batch1
    try:
        try:
            archive_metadata(
                conn,
                "acc1",
                people,
                room25,
                cancellation=CancellationToken(operation_id="op_stop", generation=1),
            )
            assert False, "Expected SourceError('source_sync_stopped')"
        except SourceError as exc:
            assert str(exc) == "source_sync_stopped"
    finally:
        repo_mod.start_metadata = orig_start_meta

    # Unvisited rooms MUST retain current=1 so scoped group names never degrade on cancelled sync!
    still_current = conn.execute(
        "SELECT COUNT(*) FROM contact_names WHERE account_id='acc1' AND current=1"
    ).fetchone()[0]
    assert still_current == 25

    # Also verify concurrent contact purge between derive_activity and refresh_activity write tx does NOT raise FK IntegrityError
    import wechat_agent.contacts.activity as act_mod
    conn.execute("INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) VALUES ('acc1', 'c_purged', '待清理', 0, 'unknown')")
    conn.commit()
    orig_derive = act_mod.derive_activity

    def derive_then_purge(c, acc):
        res = orig_derive(c, acc)
        c.execute("DELETE FROM contacts WHERE account_id='acc1' AND contact_id='c_purged'")
        c.commit()
        return res

    act_mod.derive_activity = derive_then_purge
    try:
        act_mod.refresh_activity(conn, "acc1")
    finally:
        act_mod.derive_activity = orig_derive
    conn.close()
