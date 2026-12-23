"""Regression tests for v2.1.9:
1. Eliminate false-positive US (`GLO`) `cross_region` leads on pure EU chats (e.g. generic freight terms like
   `海卡`/`快船`/`正班船`, lowercase `ord123` substring collisions, or shorthand `FH...` without US geography),
   and automatically clean up previously polluted unedited `cross_region` companies on Cloud startup.
2. Searchable personal blacklist candidates API (`GET /api/cloud/me/blacklist/candidates`) matching contacts
   and WeChat groups by remark, custom_remark, nickname, group title, or wxid, strictly scoped per user.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID, detect_cross_region_signals
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db


def _make_cloud_settings(cloud_dir: Path) -> Settings:
    cloud_dir.mkdir(parents=True, exist_ok=True)
    with closing(open_db(cloud_dir / "archive.sqlite3")) as conn:
        migrate(conn)
    return Settings(
        data_dir=cloud_dir,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v219-cross-bl-secret-32chr",
    )


def _login(app, username: str = "admin", password: str = "admin_password_123") -> TestClient:
    c = TestClient(app)
    r = c.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_cross_region_signal_precision_and_startup_cleanup_of_polluted_glo_leads(tmp_path: Path):
    # 1. Pure EU freight messages with "海卡", "快船", "正班船", "以星", "ord2026...", or shorthand "FH2612..."
    #    MUST NOT trigger false-positive `"us"` cross-region signals!
    assert detect_cross_region_signals(
        "12/21 EU-FH2612080000016及-1两单到德国仓，走欧线海卡快船正班船，打托费16欧/托"
    ) == {"eu"}
    assert detect_cross_region_signals(
        "商家询德国/英国头程卡航包税报价，简写单号 FH2612080000016，参考号 ord20261208"
    ) == {"eu"}
    assert detect_cross_region_signals("请问这周有没有海卡或者快船正班船船期？") == set()

    # Genuine US / dual-region inquiries MUST still be detected accurately
    assert detect_cross_region_signals("下周有30箱货想发美国美西 ONT8 走美森限时达") == {"us"}
    assert detect_cross_region_signals("德国 DTM2 卡航正常走，另外想问美国洛杉矶 LAX9 普船价格") == {"eu", "us"}

    # 2. Existing false-positive `lead_source='cross_region'` GLO companies (with 0 US chat signals & 0 manual edits)
    #    are automatically purged on Cloud startup, while preserving real EU companies and genuine US cross-region leads!
    cloud_dir = tmp_path / "cloud_data"
    settings = _make_cloud_settings(cloud_dir)
    db_path = cloud_dir / "archive.sqlite3"
    now = "2026-12-22T15:00:00.000000Z"

    with closing(open_db(db_path)) as conn:
        conn.execute(
            "INSERT INTO accounts (account_id, display_name, created_at) VALUES (?, 'Cloud Shared', ?) ON CONFLICT DO NOTHING",
            (CLOUD_SHARED_ACCOUNT_ID, now),
        )
        conn.execute(
            """
            INSERT INTO contacts (account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state)
            VALUES
              (?, 'wxid_damaijia', '商家-武汉大麦佳 1', '大麦佳', 0, 'merchant', 1, 'active'),
              (?, 'wxid_real_us_lead', '跨境老林', 'Lin', 0, 'merchant', 1, 'active')
            """,
            (CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID),
        )
        conn.execute(
            """
            INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
            VALUES
              (?, 'priv:col1:wxid_damaijia', 'private', '武汉大麦佳', 'col1', 'wxid_damaijia'),
              (?, 'priv:col1:wxid_real_us_lead', 'private', '跨境老林', 'col1', 'wxid_real_us_lead')
            """,
            (CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID),
        )
        conn.execute(
            """
            INSERT INTO messages (account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, revision, raw_json)
            VALUES
              (?, 'm_eu_only_1', 'priv:col1:wxid_damaijia', 'wxid_damaijia', ?, 'text', '德国和英国首饰卡航包税怎么报价？走海卡也可以看下', '1', 1, '{}'),
              (?, 'm_real_us_1', 'priv:col1:wxid_real_us_lead', 'wxid_real_us_lead', ?, 'text', '我们除了德国仓，下个月还有批货发美国美西 ONT8 美森', '1', 1, '{}')
            """,
            (CLOUD_SHARED_ACCOUNT_ID, now, CLOUD_SHARED_ACCOUNT_ID, now),
        )
        # Real EU company for 武汉大麦佳 + Polluted US cross_region duplicate + Legitimate US cross_region lead
        conn.execute(
            """
            INSERT INTO companies (
                account_id, company_id, company_name, name_confirmed, primary_contact_id,
                stage, stage_locked, target_markets, rolling_memory, manual_note,
                region, lead_source, created_at, updated_at
            ) VALUES
              (?, 'co_eu_damaijia', '武汉大麦佳', 1, 'wxid_damaijia', '报价促单', 0, '德国、英国', '询德国/英国头程卡航', '', 'eu', 'native', ?, ?),
              (?, 'co_us_polluted_damaijia', '武汉大麦佳', 0, 'wxid_damaijia', '报价促单', 0, '德国、英国', '询德国/英国头程卡航', '', 'us', 'cross_region', ?, ?),
              (?, 'co_us_legit_lin', '跨境老林', 0, 'wxid_real_us_lead', '需求沟通', 0, '美国', '询问美西ONT8美森报价', '', 'us', 'cross_region', ?, ?)
            """,
            (
                CLOUD_SHARED_ACCOUNT_ID, now, now,
                CLOUD_SHARED_ACCOUNT_ID, now, now,
                CLOUD_SHARED_ACCOUNT_ID, now, now,
            ),
        )
        conn.execute(
            """
            INSERT INTO company_contacts (account_id, region, contact_id, company_id, created_at)
            VALUES
              (?, 'eu', 'wxid_damaijia', 'co_eu_damaijia', ?),
              (?, 'us', 'wxid_damaijia', 'co_us_polluted_damaijia', ?),
              (?, 'us', 'wxid_real_us_lead', 'co_us_legit_lin', ?)
            """,
            (
                CLOUD_SHARED_ACCOUNT_ID, now,
                CLOUD_SHARED_ACCOUNT_ID, now,
                CLOUD_SHARED_ACCOUNT_ID, now,
            ),
        )
        conn.commit()

    app = create_app(settings, Services(auto_run=False))
    with TestClient(app):
        with closing(open_db(db_path)) as conn:
            remaining = {
                r["company_id"]
                for r in conn.execute(
                    "SELECT company_id FROM companies WHERE account_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID,),
                ).fetchall()
            }
            assert "co_eu_damaijia" in remaining
            assert "co_us_legit_lin" in remaining
            assert "co_us_polluted_damaijia" not in remaining


def test_personal_blacklist_candidate_search_by_remark_nickname_and_group_title(tmp_path: Path):
    cloud_dir = tmp_path / "cloud_bl_search"
    settings = _make_cloud_settings(cloud_dir)
    db_path = cloud_dir / "archive.sqlite3"
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon:
        admin_c = _login(app)
        # Create a second rep user to verify strict personal-WeChat isolation
        admin_c.post(
            "/api/cloud/admin/users",
            json={"username": "rep_wang", "display_name": "小王", "password": "password_123", "role": "rep", "allowed_regions": ["eu"]},
        )
        wang_c = _login(app, "rep_wang", "password_123")

        admin_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        wang_tok = wang_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        anon.post("/api/collector/v1/bind", json={"bind_token": admin_tok, "collector_wxid": "wxid_col_admin", "wechat_nickname": "Danil77"})
        anon.post("/api/collector/v1/bind", json={"bind_token": wang_tok, "collector_wxid": "wxid_col_wang", "wechat_nickname": "WangWX"})

        now = "2026-12-23T03:00:00.000000Z"
        with closing(open_db(db_path)) as conn:
            conn.execute(
                """
                INSERT INTO contacts (account_id, contact_id, remark, custom_remark, nickname, is_self, role, role_locked, identity_state)
                VALUES
                  (?, 'wxid_uncle_li', '二舅', '', 'Li_Uncle_88', 0, 'unknown', 0, 'active'),
                  (?, 'wxid_wang_cousin', '小王表哥', '', 'WangCousin', 0, 'unknown', 0, 'active')
                """,
                (CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID),
            )
            conn.execute(
                """
                INSERT INTO contact_collector_remarks (collector_wxid, contact_id, remark, nickname, updated_at)
                VALUES
                  ('wxid_col_admin', 'wxid_uncle_li', '二舅', 'Li_Uncle_88', ?),
                  ('wxid_col_wang', 'wxid_wang_cousin', '小王表哥', 'WangCousin', ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
                VALUES
                  (?, 'priv:wxid_col_admin:wxid_uncle_li', 'private', '二舅', 'wxid_col_admin', 'wxid_uncle_li'),
                  (?, '88990011@chatroom', 'group', '周末羽毛球约球群', '', NULL)
                """,
                (CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID),
            )
            conn.execute(
                """
                INSERT INTO conversation_collectors (account_id, conversation_id, collector_wxid, first_seen_at, last_seen_at)
                VALUES (?, '88990011@chatroom', 'wxid_col_admin', ?, ?)
                """,
                (CLOUD_SHARED_ACCOUNT_ID, now, now),
            )
            conn.commit()

        # Search contact by remark
        r_rem = admin_c.get("/api/cloud/me/blacklist/candidates?target_type=contact&q=二舅")
        assert r_rem.status_code == 200, r_rem.text
        items_rem = r_rem.json()["items"]
        assert len(items_rem) == 1
        assert items_rem[0]["target_id"] == "wxid_uncle_li"
        assert items_rem[0]["display_name"] == "二舅"

        # Search contact by nickname substring (case-insensitive)
        r_nick = admin_c.get("/api/cloud/me/blacklist/candidates?target_type=contact&q=li_uncle")
        assert r_nick.status_code == 200
        assert any(it["target_id"] == "wxid_uncle_li" for it in r_nick.json()["items"])

        # Rep Wang's private contact MUST NOT leak into Admin's personal WeChat candidate search (and vice versa)
        r_wang_check = wang_c.get("/api/cloud/me/blacklist/candidates?target_type=contact&q=二舅")
        assert r_wang_check.status_code == 200
        assert r_wang_check.json()["items"] == []

        # Search group by title
        r_grp = admin_c.get("/api/cloud/me/blacklist/candidates?target_type=group&q=羽毛球")
        assert r_grp.status_code == 200
        grp_items = r_grp.json()["items"]
        assert len(grp_items) == 1
        assert grp_items[0]["target_id"] == "88990011@chatroom"
        assert grp_items[0]["display_name"] == "周末羽毛球约球群"

        # Same-nickname safety: blacklisting private friend `wxid_private_kevin` (nickname "Kevin")
        # MUST NOT collateral-purge or hide merchant `wxid_seller_kevin` (also nickname "Kevin")!
        with closing(open_db(db_path)) as conn:
            conn.execute(
                """
                INSERT INTO contacts (account_id, contact_id, remark, custom_remark, nickname, is_self, role, role_locked, identity_state)
                VALUES
                  (?, 'wxid_private_kevin', '', '', 'Kevin', 0, 'unknown', 0, 'active'),
                  (?, 'wxid_seller_kevin', '', '', 'Kevin', 0, 'merchant', 1, 'active')
                """,
                (CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID),
            )
            conn.execute(
                """
                INSERT INTO contact_collector_remarks (collector_wxid, contact_id, remark, nickname, updated_at)
                VALUES
                  ('wxid_col_admin', 'wxid_private_kevin', '', 'Kevin', ?),
                  ('wxid_col_admin', 'wxid_seller_kevin', '', 'Kevin', ?)
                """,
                (now, now),
            )
            conn.commit()

        r_add_kevin = admin_c.post(
            "/api/cloud/me/blacklist",
            json={"target_type": "contact", "target_id": "wxid_private_kevin", "match_name": "Kevin"},
        )
        assert r_add_kevin.status_code == 200, r_add_kevin.text

        r_kevin_after = admin_c.get("/api/cloud/me/blacklist/candidates?target_type=contact&q=Kevin")
        assert r_kevin_after.status_code == 200
        rem_kevins = [it["target_id"] for it in r_kevin_after.json()["items"]]
        assert "wxid_private_kevin" not in rem_kevins
        assert "wxid_seller_kevin" in rem_kevins


        # Embedded `(wxid_...)` in conversation titles or remarks MUST be stripped so `secondary_name`
        # never repeats `"Aaron (wxid_27z2c9ik9izw11)"` alongside `display_name="Aaron"`.
        with closing(open_db(db_path)) as conn:
            conn.execute(
                """
                INSERT INTO contacts (account_id, contact_id, remark, custom_remark, nickname, is_self, role, role_locked, identity_state)
                VALUES (?, 'wxid_27z2c9ik9izw11', 'Aaron', '', 'Aaron (wxid_27z2c9ik9izw11)', 0, 'unknown', 0, 'active')
                """,
                (CLOUD_SHARED_ACCOUNT_ID,),
            )
            conn.execute(
                """
                INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
                VALUES (?, 'priv:wxid_col_admin:wxid_27z2c9ik9izw11', 'private', 'Aaron (wxid_27z2c9ik9izw11)', 'wxid_col_admin', 'wxid_27z2c9ik9izw11')
                """,
                (CLOUD_SHARED_ACCOUNT_ID,),
            )
            conn.commit()

        r_aaron = admin_c.get("/api/cloud/me/blacklist/candidates?target_type=contact&q=Aaron")
        assert r_aaron.status_code == 200
        aaron_items = [it for it in r_aaron.json()["items"] if it["target_id"] == "wxid_27z2c9ik9izw11"]
        assert len(aaron_items) == 1
        assert aaron_items[0]["display_name"] == "Aaron"
        assert aaron_items[0]["secondary_name"] == ""


def test_personal_blacklist_candidate_search_scales_fast_on_3000_contacts(tmp_path: Path):
    import time
    from wechat_agent.cloud.blacklist import search_personal_blacklist_candidates

    db_path = tmp_path / "perf_bl.sqlite3"
    now = "2026-12-23T06:00:00.000000Z"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute(
            "INSERT INTO accounts (account_id, display_name, created_at) VALUES (?, 'Cloud Shared', ?) ON CONFLICT DO NOTHING",
            (CLOUD_SHARED_ACCOUNT_ID, now),
        )
        conn.execute(
            """
            INSERT INTO cloud_users (user_id, username, password_hash, display_name, role, allowed_regions_json, active, created_at, updated_at)
            VALUES ('u_perf', 'perf_admin', 'x', 'Perf', 'admin', '["eu","us"]', 1, ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO collector_accounts (collector_wxid, display_name, owner_user_id, default_region, enabled, created_at, updated_at)
            VALUES ('wxid_col_perf', 'PerfWX', 'u_perf', 'eu', 1, ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            "INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid) VALUES (?, 'grp_big@chatroom', 'group', '三千人大群', '')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            "INSERT INTO conversation_collectors (account_id, conversation_id, collector_wxid, first_seen_at, last_seen_at) VALUES (?, 'grp_big@chatroom', 'wxid_col_perf', ?, ?)",
            (CLOUD_SHARED_ACCOUNT_ID, now, now),
        )
        contact_rows = [
            (
                CLOUD_SHARED_ACCOUNT_ID,
                f"wxid_bulk_{i}",
                f"商家备注_{i} (wxid_bulk_{i})",
                "",
                f"Nick_{i} (wxid_bulk_{i})",
                0,
                "merchant",
                0,
                "active",
            )
            for i in range(3000)
        ]
        contact_rows.append(
            (CLOUD_SHARED_ACCOUNT_ID, "wxid_target_zhao", "gbase 赵景喜", "", "Zhao_JX", 0, "unknown", 0, "active")
        )
        conn.executemany(
            """
            INSERT INTO contacts (account_id, contact_id, remark, custom_remark, nickname, is_self, role, role_locked, identity_state)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            contact_rows,
        )
        conn.executemany(
            "INSERT INTO contact_collector_remarks (collector_wxid, contact_id, remark, nickname, updated_at) VALUES ('wxid_col_perf', ?, ?, ?, ?)",
            [(r[1], r[2], r[4], now) for r in contact_rows],
        )
        conn.executemany(
            "INSERT INTO members (account_id, conversation_id, contact_id) VALUES (?, 'grp_big@chatroom', ?)",
            [(CLOUD_SHARED_ACCOUNT_ID, r[1]) for r in contact_rows],
        )
        conn.commit()

        t0 = time.perf_counter()
        res = search_personal_blacklist_candidates(conn, "u_perf", target_type="contact", q="赵景喜", limit=25)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert len(res["items"]) == 1
        assert res["items"][0]["target_id"] == "wxid_target_zhao"
        assert res["items"][0]["display_name"] == "gbase 赵景喜"
        assert res["items"][0]["secondary_name"] == "Zhao_JX"
        assert elapsed_ms < 50.0, f"Expected <50ms SQL-pushed-down search on 3000 contacts, took {elapsed_ms:.1f}ms"
