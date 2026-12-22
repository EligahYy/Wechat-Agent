"""TDD tests for Cloud M1 Task 4: bidirectional blacklist sync, pre-first-sync local registration,
contact-scoped physical purge (preserving shared merchant docking groups + scrubbing CompanyMemoryDoc),
and un-blacklist cursor resync handshake (`pending_resync_targets` -> `/resync-ack`).
"""
from __future__ import annotations

from contextlib import closing
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import open_existing_db
from wechat_agent.v2.memory_ledger import (
    ActiveThreadEntry,
    CompanyMemoryDoc,
    ContactRoleEntry,
    MemoryProfileSection,
    ThreadTodoSpec,
    load_company_memory_doc,
)


def test_bidirectional_blacklist_pre_register_scoped_purge_and_resync_handshake(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminInitPass!2026",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as client:
        assert client.post(
            "/api/cloud/auth/login",
            json={"username": "admin", "password": "AdminInitPass!2026"},
        ).status_code == 200

        col_res = client.post(
            "/api/cloud/admin/collectors",
            json={"collector_wxid": "wxid_op_eu", "display_name": "欧区小张", "default_region": "eu"},
        )
        tok = col_res.json()["raw_token"]
        auth_headers = {"Authorization": f"Bearer {tok}"}

        # 1. Collector registers local_blacklist.txt BEFORE first message push
        reg_res = client.post(
            "/api/collector/v1/blacklist/register",
            json={
                "items": [
                    {"target_type": "contact", "target_id": "wxid_family_1", "match_name": "家人老妈"},
                    {"target_type": "group", "target_id": "family_99@chatroom", "match_name": "相亲相爱一家人"},
                ]
            },
            headers=auth_headers,
        )
        assert reg_res.status_code == 200
        v_after_reg = reg_res.json()["policy_version"]
        assert v_after_reg >= 2

        # Attempt to push blacklisted private contact & group + legitimate merchant group & contact
        push_res = client.post(
            "/api/collector/v1/push",
            json={
                "active_wechat_wxid": "wxid_op_eu",
                "contacts": [
                    {"contact_id": "wxid_family_1", "remark": "家人老妈", "nickname": "Mom"},
                    {"contact_id": "wxid_real_boss", "remark": "商家-极光周总", "nickname": "Zhou"},
                    {"contact_id": "wxid_wrong_person", "remark": "误入闲人", "nickname": "Idle"},
                ],
                "conversations": [
                    {"conversation_id": "family_99@chatroom", "kind": "group", "title": "相亲相爱一家人"},
                    {"conversation_id": "2002@chatroom", "kind": "group", "title": "极光头程对接群", "members": ["wxid_real_boss", "wxid_wrong_person", "wxid_op_eu"]},
                    {"conversation_id": "wxid_wrong_person", "kind": "private", "title": "误入闲人"},
                ],
                "messages": [
                    {
                        "conversation_id": "wxid_family_1",
                        "conversation_kind": "private",
                        "server_id": "10",
                        "sender_id": "wxid_family_1",
                        "sent_at": "2026-12-21T10:00:00.000Z",
                        "kind": "text",
                        "body": "绝不能上云的私人消息",
                    },
                    {
                        "conversation_id": "family_99@chatroom",
                        "conversation_kind": "group",
                        "server_id": "11",
                        "sender_id": "wxid_family_1",
                        "sent_at": "2026-12-21T10:01:00.000Z",
                        "kind": "text",
                        "body": "绝不能上云的家庭群消息",
                    },
                    {
                        "conversation_id": "2002@chatroom",
                        "conversation_kind": "group",
                        "server_id": "20",
                        "sender_id": "wxid_real_boss",
                        "sent_at": "2026-12-21T11:00:00.000Z",
                        "kind": "text",
                        "body": "周总：50箱灯具走德国卡航怎么报价",
                    },
                    {
                        "conversation_id": "wxid_wrong_person",
                        "conversation_kind": "private",
                        "server_id": "21",
                        "sender_id": "wxid_wrong_person",
                        "sent_at": "2026-12-21T11:05:00.000Z",
                        "kind": "text",
                        "body": "私人闲聊发错号了",
                    },
                ],
            },
            headers=auth_headers,
        )
        assert push_res.status_code == 200
        assert push_res.json()["inserted_messages"] == 2
        assert push_res.json()["dropped_blacklisted"] >= 2

        # Seed a multi-contact company binding both wxid_real_boss and wxid_wrong_person with distinct threads in memory_doc_json
        with closing(open_existing_db(tmp_path / "archive.sqlite3")) as conn:
            doc = CompanyMemoryDoc(
                profile=MemoryProfileSection(
                    contact_roles=[
                        ContactRoleEntry(contact_id="wxid_real_boss", name="周总", role_note="老板拍板"),
                        ContactRoleEntry(contact_id="wxid_wrong_person", name="闲人", role_note="误绑人员"),
                    ]
                ),
                active_threads=[
                    ActiveThreadEntry(
                        topic_key="batch:DE:truck",
                        contact_id="wxid_real_boss",
                        context="50箱灯具走德国卡航",
                        todo=ThreadTodoSpec(needed=True, kind="reply_inquiry", title="回复周总50箱灯具卡航价"),
                    ),
                    ActiveThreadEntry(
                        topic_key="noise:wrong",
                        contact_id="wxid_wrong_person",
                        context="闲人无关话题",
                        todo=ThreadTodoSpec(needed=True, kind="icebreak", title="误生成闲人待办"),
                    ),
                ],
            )
            conn.execute(
                """
                INSERT INTO companies (account_id, company_id, company_name, name_confirmed, region, primary_contact_id, stage, memory_doc_json)
                VALUES ('cloud_shared', 'cmp_jiguang', '极光照明', 1, 'eu', 'wxid_wrong_person', '需求沟通', ?)
                """,
                (json.dumps(doc.model_dump(), ensure_ascii=False),),
            )
            conn.execute(
                """
                INSERT INTO company_contacts (account_id, region, contact_id, company_id)
                VALUES
                  ('cloud_shared', 'eu', 'wxid_real_boss', 'cmp_jiguang'),
                  ('cloud_shared', 'eu', 'wxid_wrong_person', 'cmp_jiguang')
                """
            )
            conn.commit()

        # 2. Blacklist wxid_wrong_person via admin blacklist API:
        # MUST purge priv:wxid_op_eu:wxid_wrong_person + detach their thread from cmp_jiguang.memory_doc_json,
        # while PRESERVING shared docking group 2002@chatroom and wxid_real_boss's messages & thread!
        add_bl = client.post(
            "/api/cloud/admin/blacklist",
            json={"target_type": "contact", "target_id": "wxid_wrong_person", "reason": "非业务私人号"},
        )
        assert add_bl.status_code == 201
        wrong_entry_id = add_bl.json()["entry"]["entry_id"]
        assert add_bl.json()["policy_version"] > v_after_reg

        with closing(open_existing_db(tmp_path / "archive.sqlite3", readonly=True)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM messages WHERE account_id='cloud_shared' AND conversation_id='priv:wxid_op_eu:wxid_wrong_person'"
            ).fetchone()[0] == 0
            # Shared merchant group 2002@chatroom and Zhou's message MUST survive intact!
            assert conn.execute(
                "SELECT COUNT(*) FROM messages WHERE account_id='cloud_shared' AND conversation_id='2002@chatroom'"
            ).fetchone()[0] == 1
            surviving_doc = load_company_memory_doc(conn, "cloud_shared", "cmp_jiguang")
            assert [r.contact_id for r in surviving_doc.profile.contact_roles] == ["wxid_real_boss"]
            assert [t.topic_key for t in surviving_doc.active_threads] == ["batch:de:truck"]

        # 3. Un-blacklist wxid_wrong_person -> generates pending_resync_targets -> collector backfills -> resync-ack clears queue
        del_bl = client.delete(f"/api/cloud/admin/blacklist/{wrong_entry_id}")
        assert del_bl.status_code == 200

        hb = client.post(
            "/api/collector/v1/heartbeat",
            json={"active_wechat_wxid": "wxid_op_eu"},
            headers=auth_headers,
        ).json()
        pending = hb["pending_resync_targets"]
        assert any(t["target_id"] == "wxid_wrong_person" for t in pending)
        task_ids = [t["task_id"] for t in pending if t["target_id"] == "wxid_wrong_person"]

        # Backfill push now succeeds because active=0
        backfill = client.post(
            "/api/collector/v1/push",
            json={
                "active_wechat_wxid": "wxid_op_eu",
                "messages": [
                    {
                        "conversation_id": "wxid_wrong_person",
                        "conversation_kind": "private",
                        "server_id": "21",
                        "sender_id": "wxid_wrong_person",
                        "sent_at": "2026-12-21T11:05:00.000Z",
                        "kind": "text",
                        "body": "移出黑名单后重新回补的历史消息",
                    }
                ],
            },
            headers=auth_headers,
        )
        assert backfill.status_code == 200
        assert backfill.json()["inserted_messages"] == 1

        ack = client.post(
            "/api/collector/v1/resync-ack",
            json={"task_ids": task_ids},
            headers=auth_headers,
        )
        assert ack.status_code == 200

        hb_after = client.post(
            "/api/collector/v1/heartbeat",
            json={"active_wechat_wxid": "wxid_op_eu"},
            headers=auth_headers,
        ).json()
        assert not any(t["target_id"] == "wxid_wrong_person" for t in hb_after["pending_resync_targets"])
