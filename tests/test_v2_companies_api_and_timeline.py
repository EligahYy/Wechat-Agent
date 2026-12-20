"""Tests for Scheme-A /api/v2/companies* REST endpoints, /api/v2/todos/feed, and company:<company_id> timeline scope."""
from __future__ import annotations

from contextlib import closing

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db


def test_companies_bento_crud_merge_delete_and_todos_feed(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '胡迪尼')")
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role) "
            "VALUES ('acc1', ?, ?, ?, ?, 'active', ?)",
            [
                ("self1", "胡迪尼", "", 1, "unknown"),
                ("c1", "王总", "wang_yk", 0, "merchant"),
                ("c2", "小李", "li_yk", 0, "merchant"),
                ("c3", "误判货代", "fwd_liu", 0, "merchant"),
            ],
        )
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acc1', ?, ?, ?)",
            [
                ("c1", "private", "王总"),
                ("c2", "private", "小李"),
                ("grp_yk", "group", "盈客欧洲对接群"),
            ],
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            [
                ("c1", "c1"),
                ("c2", "c2"),
                ("grp_yk", "c1"),
                ("grp_yk", "c2"),
            ],
        )
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json) "
            "VALUES ('acc1', ?, ?, ?, ?, 'text', ?, 'r1', '{}')",
            [
                ("m_c1_priv", "c1", "c1", "2026-12-14T08:00:00Z", "胡经理，德国卡航18箱刀具能给特价吗？"),
                ("m_c2_grp", "grp_yk", "c2", "2026-12-14T09:30:00Z", "单号 EU-FH2612140188 已经提交了"),
            ],
        )
        conn.commit()

    with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
        # 1. Create two companies & bind contacts
        r_co1 = client.post(
            "/api/v2/companies",
            json={"account_id": "acc1", "company_name": "盈客初创", "primary_contact_id": "c1"},
        )
        assert r_co1.status_code == 200
        co1_id = r_co1.json()["company_id"]
        assert co1_id.startswith("cmp_")

        r_co2 = client.post(
            "/api/v2/companies",
            json={"account_id": "acc1", "company_name": "小李种子卡", "primary_contact_id": "c2"},
        )
        co2_id = r_co2.json()["company_id"]

        r_fwd = client.post(
            "/api/v2/companies",
            json={"account_id": "acc1", "company_name": "误建货代公司", "primary_contact_id": "c3"},
        )
        fwd_co_id = r_fwd.json()["company_id"]

        # 2. Shops CRUD with flat merchant_entity_id
        r_shop = client.post(
            f"/api/v2/companies/{co1_id}/shops",
            json={
                "account_id": "acc1",
                "shop_id": "SHOP-8801",
                "shop_name": "Yingke Kitchen DE",
                "merchant_entity_id": "ENT-52088",
                "route_note": "常走德国DTM2卡航",
            },
        )
        assert r_shop.status_code == 200
        assert r_shop.json()["merchant_entity_id"] == "ENT-52088"

        # 3. Shipments CRUD
        r_sh = client.post(
            f"/api/v2/companies/{co1_id}/shipments",
            json={
                "account_id": "acc1",
                "shop_id": "SHOP-8801",
                "event_date": "2026-12-14",
                "status": "ordered",
                "order_no": "EU-FH2612140188",
                "channel": "卡航",
                "cargo_summary": "18箱餐厨刀具 340KG",
                "target_warehouse": "德国DTM2",
                "quote_note": "16.5/KG",
                "evidence_msg_ids": ["m_c2_grp"],
            },
        )
        assert r_sh.status_code == 200
        sh_id = r_sh.json()["shipment_id"]

        r_sh_patch = client.patch(
            f"/api/v2/companies/{co1_id}/shipments/{sh_id}",
            json={"account_id": "acc1", "quote_note": "16.2/KG特批"},
        )
        assert r_sh_patch.status_code == 200
        assert r_sh_patch.json()["quote_note"] == "16.2/KG特批"

        # 4. Todos create + global todos feed with evidence_snippet + complete todo
        r_td = client.post(
            f"/api/v2/companies/{co1_id}/todos",
            json={
                "account_id": "acc1",
                "title": "确认18箱刀具周五锁舱",
                "kind": "reply_inquiry",
                "reason": "客户私聊询问德国卡航特价",
                "due_date": "2026-12-14",
                "contact_id": "c1",
                "evidence_msg_id": "m_c1_priv",
            },
        )
        assert r_td.status_code == 200
        td_id = r_td.json()["todo_id"]

        feed = client.get("/api/v2/todos/feed", params={"account_id": "acc1"}).json()
        assert feed["total"] >= 1
        top_td = next(t for t in feed["items"] if t["todo_id"] == td_id)
        assert top_td["bucket"] == "immediate"
        assert top_td["evidence_snippet"]["message_id"] == "m_c1_priv"
        assert "18箱刀具" in top_td["evidence_snippet"]["text"]

        # 5. Merge co2 into co1 and switch primary contact to c2
        r_merge = client.post(
            f"/api/v2/companies/{co1_id}/merge",
            json={"account_id": "acc1", "source_company_id": co2_id},
        )
        assert r_merge.status_code == 200
        assert len(r_merge.json()["contacts"]) == 2

        r_patch_co = client.patch(
            f"/api/v2/companies/{co1_id}",
            json={
                "account_id": "acc1",
                "company_name": "深圳盈客贸易有限公司",
                "primary_contact_id": "c2",
                "manual_note": "核心大卖，周五固定发车",
            },
        )
        assert r_patch_co.status_code == 200
        assert r_patch_co.json()["primary_contact_id"] == "c2"

        # Complete todo writes log entry visible in full Bento detail
        r_done = client.patch(
            f"/api/v2/company-todos/{td_id}",
            json={"account_id": "acc1", "status": "done", "completion_note": "已锁周五义乌仓位"},
        )
        assert r_done.status_code == 200
        assert r_done.json()["status"] == "done"

        bento = client.get(f"/api/v2/companies/{co1_id}", params={"account_id": "acc1"}).json()
        assert bento["company"]["company_name"] == "深圳盈客贸易有限公司"
        assert len(bento["shops"]) == 1
        assert len(bento["shipments"]) == 1
        assert any("已锁周五义乌仓位" in l["note"] for l in bento["logs"])

        # 6. Batch delete misclassified forwarder company locks contact c3 as provider
        r_bdel = client.post(
            "/api/v2/companies/batch-delete",
            json={"account_id": "acc1", "company_ids": [fwd_co_id], "mark_contacts_role": "provider"},
        )
        assert r_bdel.status_code == 200
        assert r_bdel.json()["deleted_count"] == 1

        dir_res = client.get("/api/v2/contacts/directory", params={"account_id": "acc1", "direct_only": "false"}).json()
        c3_dir = next(x for x in dir_res["items"] if x["contact_id"] == "c3")
        assert c3_dir["role"] == "provider"
        assert c3_dir["role_locked"] is True
        c1_dir = next(x for x in dir_res["items"] if x["contact_id"] == "c1")
        assert c1_dir["company_id"] == co1_id
        assert c1_dir["company_name"] == "深圳盈客贸易有限公司"

        # 7. Multi-contact virtual timeline `company:<co1_id>` aggregates BOTH c1 private chat AND c2 group chat!
        cal = client.get(
            f"/api/contacts/company:{co1_id}/message-calendar",
            params={"account_id": "acc1", "month": "2026-12"},
        )
        assert cal.status_code == 200
        cal_json = cal.json()
        assert "2026-12-14" in cal_json["days"]
        source_ids = {s["conversation_id"] for s in cal_json["sources"]}
        assert {"c1", "grp_yk"}.issubset(source_ids)

        tl = client.get(
            f"/api/contacts/company:{co1_id}/messages",
            params={"account_id": "acc1", "day": "2026-12-14", "focus_id": "m_c2_grp"},
        )
        assert tl.status_code == 200
        msg_ids = {m["message_id"] for m in tl.json()["items"]}
        assert {"m_c1_priv", "m_c2_grp"}.issubset(msg_ids)

        # 8. 0-contact manually created company returns graceful 200 empty timeline (Review Focus #4)
        empty_co = client.post(
            "/api/v2/companies",
            json={"account_id": "acc1", "company_name": "尚无微信的新登记公司"},
        ).json()
        empty_cal = client.get(
            f"/api/contacts/company:{empty_co['company_id']}/message-calendar",
            params={"account_id": "acc1", "month": "2026-12"},
        )
        assert empty_cal.status_code == 200
        assert empty_cal.json()["days"] == {}
        empty_tl = client.get(
            f"/api/contacts/company:{empty_co['company_id']}/messages",
            params={"account_id": "acc1", "day": "2026-12-14"},
        )
        assert empty_tl.status_code == 200
        assert empty_tl.json()["items"] == []
