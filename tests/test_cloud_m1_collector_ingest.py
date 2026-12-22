"""TDD tests for Cloud M1 Task 3: collector token auth, gzip push, group deduplication,
private `priv:<collector>:<peer>` isolation, remark protection, account-mismatch circuit breaker,
pure-text file metadata normalization, and `dirty_since` stamping on delayed pushes.
"""
from __future__ import annotations

from contextlib import closing
import gzip
import json

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import open_existing_db


def test_collector_ingest_group_dedup_private_isolation_remark_guard_and_mismatch_breaker(tmp_path):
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

        u_eu = client.post(
            "/api/cloud/admin/users",
            json={"username": "zhang_eu", "display_name": "欧区小张", "password": "Password!123", "role": "rep", "allowed_regions": ["eu"]},
        ).json()["user"]
        u_us = client.post(
            "/api/cloud/admin/users",
            json={"username": "li_us", "display_name": "美区小李", "password": "Password!123", "role": "rep", "allowed_regions": ["us"]},
        ).json()["user"]

        c_eu_res = client.post(
            "/api/cloud/admin/collectors",
            json={
                "collector_wxid": "wxid_op_eu",
                "display_name": "欧区小张工作号",
                "default_region": "eu",
                "owner_user_id": u_eu["user_id"],
            },
        )
        assert c_eu_res.status_code == 201
        tok_eu = c_eu_res.json()["raw_token"]
        assert tok_eu.startswith("col_live_")

        c_us_res = client.post(
            "/api/cloud/admin/collectors",
            json={
                "collector_wxid": "wxid_op_us",
                "display_name": "美区小李工作号",
                "default_region": "us",
                "owner_user_id": u_us["user_id"],
            },
        )
        assert c_us_res.status_code == 201
        tok_us = c_us_res.json()["raw_token"]

        # Unauthenticated or bad token collector call rejected with 401
        assert client.post("/api/collector/v1/heartbeat", json={"active_wechat_wxid": "wxid_op_eu"}).status_code == 401

        # 1. Both collectors push the SAME group message (1001@chatroom, server_id=9001) + 1:1 private chats + remarks
        payload_eu = {
            "active_wechat_wxid": "wxid_op_eu",
            "wechat_version": "4.2.1.12",
            "collector_version": "2.0.0",
            "contacts": [
                {"contact_id": "wxid_seller_1", "remark": "商家-蓝禾王总", "nickname": "Wang"}
            ],
            "conversations": [
                {"conversation_id": "1001@chatroom", "kind": "group", "title": "蓝禾头程对接群", "members": ["wxid_seller_1", "wxid_op_eu", "wxid_op_us"]},
                {"conversation_id": "wxid_seller_1", "kind": "private", "title": "商家-蓝禾王总"},
            ],
            "messages": [
                {
                    "conversation_id": "1001@chatroom",
                    "conversation_kind": "group",
                    "server_id": "9001",
                    "sender_id": "wxid_seller_1",
                    "sent_at": "2026-12-21T16:00:00.000Z",
                    "kind": "text",
                    "body": "35箱除湿器走德国DTM2卡航多少钱",
                },
                {
                    "conversation_id": "wxid_seller_1",
                    "conversation_kind": "private",
                    "server_id": "7001",
                    "sender_id": "wxid_seller_1",
                    "sent_at": "2026-12-21T16:01:00.000Z",
                    "kind": "file",
                    "file_name": "德国FBA箱单.xlsx",
                    "body": "/Users/zhang/Library/Containers/com.tencent.xinWeChat/secret/德国FBA箱单.xlsx",
                },
            ],
        }
        gz_body = gzip.compress(json.dumps(payload_eu, ensure_ascii=False).encode("utf-8"))
        push_eu = client.post(
            "/api/collector/v1/push",
            content=gz_body,
            headers={
                "Authorization": f"Bearer {tok_eu}",
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
            },
        )
        assert push_eu.status_code == 200
        assert push_eu.json()["inserted_messages"] == 2

        # Bind wxid_seller_1 to an EU company with dirty_since = NULL so we can test delayed-push dirty_since stamping
        with closing(open_existing_db(tmp_path / "archive.sqlite3")) as conn:
            conn.execute(
                """
                INSERT INTO companies (account_id, company_id, company_name, name_confirmed, region, owner_user_id, primary_contact_id, stage, dirty_since)
                VALUES ('cloud_shared', 'cmp_lanhe_eu', '蓝禾电子', 1, 'eu', ?, 'wxid_seller_1', '需求沟通', NULL)
                """,
                (u_eu["user_id"],),
            )
            conn.execute(
                "INSERT INTO company_contacts (account_id, region, contact_id, company_id) VALUES ('cloud_shared', 'eu', 'wxid_seller_1', 'cmp_lanhe_eu')"
            )
            conn.commit()

        # Colleague B (US) pushes same group message 9001, empty remark="", and an OLDER 14:20 private message
        payload_us = {
            "active_wechat_wxid": "wxid_op_us",
            "wechat_version": "4.2.1.12",
            "collector_version": "2.0.0",
            "contacts": [
                {"contact_id": "wxid_seller_1", "remark": "", "nickname": "Wang"}
            ],
            "conversations": [
                {"conversation_id": "1001@chatroom", "kind": "group", "title": "蓝禾头程对接群"},
                {"conversation_id": "wxid_seller_1", "kind": "private", "title": "Wang"},
            ],
            "messages": [
                {
                    "conversation_id": "1001@chatroom",
                    "conversation_kind": "group",
                    "server_id": "9001",
                    "sender_id": "wxid_seller_1",
                    "sent_at": "2026-12-21T16:00:00.000Z",
                    "kind": "text",
                    "body": "35箱除湿器走德国DTM2卡航多少钱",
                },
                {
                    "conversation_id": "wxid_seller_1",
                    "conversation_kind": "private",
                    "server_id": "8001",
                    "sender_id": "wxid_seller_1",
                    "sent_at": "2026-12-21T14:20:00.000Z",
                    "kind": "text",
                    "body": "两点二十迟到补推的箱数变更",
                },
            ],
        }
        push_us = client.post(
            "/api/collector/v1/push",
            json=payload_us,
            headers={"Authorization": f"Bearer {tok_us}"},
        )
        assert push_us.status_code == 200
        # Group msg 9001 deduplicated (0), private msg 8001 inserted (1)
        assert push_us.json()["inserted_messages"] == 1
        assert push_us.json()["deduplicated_messages"] == 1

        with closing(open_existing_db(tmp_path / "archive.sqlite3", readonly=True)) as conn:
            # 1) Group message stored ONCE, with 2 conversation_collectors rows
            grp_msgs = conn.execute(
                "SELECT * FROM messages WHERE account_id='cloud_shared' AND conversation_id='1001@chatroom'"
            ).fetchall()
            assert len(grp_msgs) == 1
            vis_cols = conn.execute(
                "SELECT collector_wxid FROM conversation_collectors WHERE account_id='cloud_shared' AND conversation_id='1001@chatroom' ORDER BY collector_wxid"
            ).fetchall()
            assert [r["collector_wxid"] for r in vis_cols] == ["wxid_op_eu", "wxid_op_us"]

            # 2) Private conversations isolated by collector seat
            priv_convs = conn.execute(
                "SELECT conversation_id, collector_wxid, peer_contact_id FROM conversations WHERE account_id='cloud_shared' AND kind='private' ORDER BY conversation_id"
            ).fetchall()
            assert [(r["conversation_id"], r["collector_wxid"], r["peer_contact_id"]) for r in priv_convs] == [
                ("priv:wxid_op_eu:wxid_seller_1", "wxid_op_eu", "wxid_seller_1"),
                ("priv:wxid_op_us:wxid_seller_1", "wxid_op_us", "wxid_seller_1"),
            ]

            # 3) File message normalized to pure-text filename metadata (no local path leak)
            f_msg = conn.execute(
                "SELECT body FROM messages WHERE account_id='cloud_shared' AND conversation_id='priv:wxid_op_eu:wxid_seller_1'"
            ).fetchone()
            assert f_msg["body"] == "[文件: 德国FBA箱单.xlsx]"

            # 4) Empty remark="" from US colleague did NOT overwrite EU colleague's remark
            seller_c = conn.execute(
                "SELECT remark FROM contacts WHERE account_id='cloud_shared' AND contact_id='wxid_seller_1'"
            ).fetchone()
            assert seller_c["remark"] == "商家-蓝禾王总"

            # 5) Both collector wxids locked as internal role='platform'
            op_roles = conn.execute(
                "SELECT contact_id, role, role_locked FROM contacts WHERE account_id='cloud_shared' AND contact_id IN ('wxid_op_eu', 'wxid_op_us')"
            ).fetchall()
            assert len(op_roles) == 2
            assert all(r["role"] == "platform" and r["role_locked"] == 1 for r in op_roles)

            # 6) Delayed older-timestamp push stamped dirty_since on bound company
            co_dirty = conn.execute(
                "SELECT dirty_since FROM companies WHERE account_id='cloud_shared' AND company_id='cmp_lanhe_eu'"
            ).fetchone()
            assert co_dirty["dirty_since"] is not None

        # 7) Personal WeChat switch triggers 409 account_mismatch circuit breaker
        mismatch_res = client.post(
            "/api/collector/v1/push",
            json={
                "active_wechat_wxid": "wxid_personal_private_99",
                "messages": [
                    {
                        "conversation_id": "wxid_mom",
                        "conversation_kind": "private",
                        "server_id": "9999",
                        "sender_id": "wxid_mom",
                        "sent_at": "2026-12-21T17:00:00.000Z",
                        "kind": "text",
                        "body": "晚上回家吃饭",
                    }
                ],
            },
            headers={"Authorization": f"Bearer {tok_eu}"},
        )
        assert mismatch_res.status_code == 409
        assert mismatch_res.json()["code"] == "collector_account_mismatch"

        cols_list = client.get("/api/cloud/admin/collectors").json()["items"]
        eu_row = next(c for c in cols_list if c["collector_wxid"] == "wxid_op_eu")
        assert eu_row["status"] == "account_mismatch"
        assert eu_row["active_wechat_wxid"] == "wxid_personal_private_99"
