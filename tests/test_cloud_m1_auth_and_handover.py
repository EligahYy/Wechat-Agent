"""TDD tests for Cloud M1 Task 2: cloud user auth, session cookies, admin/rep RBAC,
password rotation session invalidation, and 1-click customer handover.
"""
from __future__ import annotations

from contextlib import closing
from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import open_existing_db


def test_cloud_bootstrap_login_rbac_password_rotation_and_customer_handover(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminInitPass!2026",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon_client:
        # Health remains public for Docker/Caddy probes
        assert anon_client.get("/api/health").status_code == 200
        # All workspace & auth-me routes require authentication in cloud mode
        assert anon_client.get("/api/settings").status_code == 401
        assert anon_client.get("/api/cloud/auth/me").status_code == 401

        # Wrong password rejected
        bad_login = anon_client.post(
            "/api/cloud/auth/login",
            json={"username": "admin", "password": "wrong-password"},
        )
        assert bad_login.status_code == 401

    with TestClient(app) as admin_client:
        login_res = admin_client.post(
            "/api/cloud/auth/login",
            json={"username": "admin", "password": "AdminInitPass!2026"},
        )
        assert login_res.status_code == 200
        me = login_res.json()["user"]
        assert me["username"] == "admin"
        assert me["role"] == "admin"
        assert set(me["allowed_regions"]) == {"eu", "us"}
        assert "set-cookie" in {k.lower() for k in login_res.headers.keys()}

        # /api/settings in cloud mode automatically resolves cloud_shared and embeds run_mode + cloud_user
        st_res = admin_client.get("/api/settings")
        assert st_res.status_code == 200
        st_body = st_res.json()
        assert st_body["run_mode"] == "cloud"
        assert st_body["account_id"] == "cloud_shared"
        assert st_body["cloud_user"]["username"] == "admin"

        # Admin creates two EU reps
        r1 = admin_client.post(
            "/api/cloud/admin/users",
            json={
                "username": "zhang_eu",
                "display_name": "欧区小张",
                "password": "Rep1Pass!123",
                "role": "rep",
                "allowed_regions": ["eu"],
            },
        )
        assert r1.status_code == 201
        u_zhang = r1.json()["user"]

        r2 = admin_client.post(
            "/api/cloud/admin/users",
            json={
                "username": "li_eu",
                "display_name": "欧区小李",
                "password": "Rep2Pass!123",
                "role": "rep",
                "allowed_regions": ["eu"],
            },
        )
        assert r2.status_code == 201
        u_li = r2.json()["user"]

        # Update EU default cross-region receiver
        reg_res = admin_client.patch(
            "/api/cloud/admin/regions/eu",
            json={"default_receiver_user_id": u_li["user_id"]},
        )
        assert reg_res.status_code == 200
        assert reg_res.json()["default_receiver_user_id"] == u_li["user_id"]

        # Seed two EU companies owned by zhang_eu
        with closing(open_existing_db(tmp_path / "archive.sqlite3")) as conn:
            conn.execute(
                """
                INSERT INTO companies (account_id, company_id, company_name, name_confirmed, region, owner_user_id, stage)
                VALUES
                  ('cloud_shared', 'cmp_h1', '蓝禾电子', 1, 'eu', ?, '需求沟通'),
                  ('cloud_shared', 'cmp_h2', '极光家居', 1, 'eu', ?, '报价促单')
                """,
                (u_zhang["user_id"], u_zhang["user_id"]),
            )
            conn.commit()

        # Rep login: cannot access admin endpoints
        with TestClient(app) as rep_client_a, TestClient(app) as rep_client_b:
            assert rep_client_a.post(
                "/api/cloud/auth/login",
                json={"username": "zhang_eu", "password": "Rep1Pass!123"},
            ).status_code == 200
            assert rep_client_b.post(
                "/api/cloud/auth/login",
                json={"username": "zhang_eu", "password": "Rep1Pass!123"},
            ).status_code == 200

            assert rep_client_a.get("/api/cloud/admin/users").status_code == 403

            # Password change on client A invalidates client B's older session
            pw_res = rep_client_a.post(
                "/api/cloud/auth/password",
                json={"old_password": "Rep1Pass!123", "new_password": "Rep1NewPass!456"},
            )
            assert pw_res.status_code == 200
            assert rep_client_a.get("/api/cloud/auth/me").status_code == 200
            assert rep_client_b.get("/api/cloud/auth/me").status_code == 401

        # 1-click handover from zhang_eu to li_eu
        ho_res = admin_client.post(
            f"/api/cloud/admin/users/{u_zhang['user_id']}/handover",
            json={"to_user_id": u_li["user_id"], "region": "eu"},
        )
        assert ho_res.status_code == 200
        assert ho_res.json()["transferred_count"] == 2

        with closing(open_existing_db(tmp_path / "archive.sqlite3", readonly=True)) as conn:
            owners = [
                r["owner_user_id"]
                for r in conn.execute(
                    "SELECT owner_user_id FROM companies WHERE account_id='cloud_shared' ORDER BY company_id"
                ).fetchall()
            ]
            assert owners == [u_li["user_id"], u_li["user_id"]]
            logs = conn.execute(
                "SELECT action_type, note FROM company_logs WHERE account_id='cloud_shared' ORDER BY id"
            ).fetchall()
            assert len(logs) == 2
            assert all(lg["action_type"] == "handover" and "欧区小李" in lg["note"] for lg in logs)
