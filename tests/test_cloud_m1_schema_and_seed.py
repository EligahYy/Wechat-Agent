"""TDD tests for Cloud M1 Task 1: Schema 43 dual-region tables, ingest_seq trigger,
EU-FH vs FH order extractors, CompanyMemoryDoc 0-Token bootstrap, and local->cloud seed tool.
"""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3

import pytest

from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db


def test_regional_order_extraction_isolates_eu_fh_from_us_fh():
    from wechat_agent.cloud.regions import (
        CLOUD_SHARED_ACCOUNT_ID,
        detect_cross_region_signals,
        extract_regional_orders,
        normalize_regional_channel,
    )

    assert CLOUD_SHARED_ACCOUNT_ID == "cloud_shared"
    msg = "欧区已建单 EU-FH261218000023，美区新单号 FH261219000088 请核对"
    assert extract_regional_orders(msg, "eu") == ["EU-FH261218000023"]
    assert extract_regional_orders(msg, "us") == ["FH261219000088"]
    assert extract_regional_orders("只有欧区单 EU-FH261218000023 和单号 EU-FH261218000099", "us") == []
    assert extract_regional_orders("美区单：FH261220001122，已交美森正班", "eu") == []

    # Cross-region signal detector must NOT misread EU-FH as US signal
    assert detect_cross_region_signals("这票单号 EU-FH261218000023 走德国卡航") == {"eu"}
    assert detect_cross_region_signals("美区30箱发美西 ONT8 走美森限时达，单号 FH261220001122") == {"us"}
    assert detect_cross_region_signals("德国DTM2走卡航，另外下周有批货想问美国美森海卡价格") == {"eu", "us"}

    assert normalize_regional_channel("美森正班船", "us") == "美森"
    assert normalize_regional_channel("以星快船", "us") == "以星"
    assert normalize_regional_channel("中欧卡航", "eu") == "卡航"


def test_schema43_ingest_seq_and_dual_region_company_isolation(tmp_path):
    db_path = tmp_path / "cloud.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        assert SCHEMA_VERSION >= 43
        ver = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0]
        assert ver == SCHEMA_VERSION

        conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('cloud_shared', 'Cloud Shared')")
        conn.execute(
            """
            INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role)
            VALUES ('cloud_shared', 'wxid_dual_seller', '蓝禾王总', '王总', 0, 'merchant')
            """
        )
        conn.execute(
            """
            INSERT INTO conversations(account_id, conversation_id, kind, title)
            VALUES ('cloud_shared', 'grp_1@chatroom', 'group', '欧美头程对接群')
            """
        )

        # Insert a newer message first, then a delayed backfilled message with an OLDER sent_at:
        # ingest_seq MUST increase monotonically in arrival order!
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('cloud_shared', 'm_1600', 'grp_1@chatroom', 'wxid_dual_seller', '2026-12-21T16:00:00.000Z', 'text', '下午四点的群消息', 'r1', '{}')
            """
        )
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('cloud_shared', 'm_1420', 'grp_1@chatroom', 'wxid_dual_seller', '2026-12-21T14:20:00.000Z', 'text', '两点二十合盖迟到补推的消息', 'r1', '{}')
            """
        )
        rows = conn.execute(
            "SELECT message_id, sent_at, ingest_seq FROM messages WHERE account_id='cloud_shared' ORDER BY ingest_seq ASC"
        ).fetchall()
        assert [r["message_id"] for r in rows] == ["m_1600", "m_1420"]
        assert rows[0]["ingest_seq"] is not None and rows[1]["ingest_seq"] > rows[0]["ingest_seq"]

        # Same contact_id & shop_id can bind to ONE EU company and ONE US company simultaneously
        conn.execute(
            """
            INSERT INTO companies(account_id, company_id, company_name, region, primary_contact_id, stage)
            VALUES
              ('cloud_shared', 'cmp_eu_000001', '蓝禾电子(欧区)', 'eu', 'wxid_dual_seller', '报价促单'),
              ('cloud_shared', 'cmp_us_000001', '蓝禾电子(美区)', 'us', 'wxid_dual_seller', '需求沟通')
            """
        )
        conn.execute(
            """
            INSERT INTO company_contacts(account_id, region, contact_id, company_id)
            VALUES
              ('cloud_shared', 'eu', 'wxid_dual_seller', 'cmp_eu_000001'),
              ('cloud_shared', 'us', 'wxid_dual_seller', 'cmp_us_000001')
            """
        )
        # Same region duplicate binding MUST still be rejected by PK
        conn.execute(
            "INSERT INTO companies(account_id, company_id, company_name, region) VALUES ('cloud_shared', 'cmp_eu_000002', '重复欧区', 'eu')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO company_contacts(account_id, region, contact_id, company_id) VALUES ('cloud_shared', 'eu', 'wxid_dual_seller', 'cmp_eu_000002')"
            )

        # Same shop_id allowed across EU and US, and US channels ('美森') allowed in company_shipments
        conn.execute(
            """
            INSERT INTO company_shops(account_id, region, shop_id, company_id, shop_name)
            VALUES
              ('cloud_shared', 'eu', 'SHOP888', 'cmp_eu_000001', '蓝禾欧区店'),
              ('cloud_shared', 'us', 'SHOP888', 'cmp_us_000001', '蓝禾美区店')
            """
        )
        conn.execute(
            """
            INSERT INTO company_shipments(shipment_id, account_id, company_id, event_date, status, order_no, channel, cargo_summary, dedupe_key)
            VALUES ('shp_us_1', 'cloud_shared', 'cmp_us_000001', '2026-12-21', 'ordered', 'FH261221000888', '美森', '40箱小家电', 'order:FH261221000888')
            """
        )
        conn.commit()


def test_seed_cloud_from_local_sqlite_and_zero_token_memory_doc_bootstrap(tmp_path):
    from wechat_agent.cloud.seed_from_local import seed_cloud_from_local_sqlite
    from wechat_agent.v2.memory_ledger import load_company_memory_doc

    local_db = tmp_path / "local_archive.sqlite3"
    cloud_db = tmp_path / "cloud_archive.sqlite3"

    with closing(open_db(local_db)) as lconn:
        migrate(lconn)
        lconn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('wxid_op_eu', '欧区小张')")
        lconn.execute(
            """
            INSERT INTO contacts(account_id, contact_id, remark, custom_remark, nickname, is_self, role, role_locked)
            VALUES
              ('wxid_op_eu', 'wxid_op_eu', '', '', '欧区小张', 1, 'unknown', 0),
              ('wxid_op_eu', 'wxid_seller_ok', '商家-盈客陈总', '盈客陈总', 'Chen', 0, 'merchant', 1),
              ('wxid_op_eu', 'wxid_purged_friend', '私人朋友', '', 'Friend', 0, 'unknown', 0)
            """
        )
        lconn.execute(
            "INSERT INTO purged_contacts(account_id, contact_id, purged_at) VALUES ('wxid_op_eu', 'wxid_purged_friend', '2026-12-20T00:00:00.000Z')"
        )
        lconn.execute(
            """
            INSERT INTO conversations(account_id, conversation_id, kind, title)
            VALUES
              ('wxid_op_eu', 'wxid_seller_ok', 'private', '盈客陈总'),
              ('wxid_op_eu', '9001@chatroom', 'group', '欧区-盈客头程对接群'),
              ('wxid_op_eu', 'wxid_purged_friend', 'private', '私人朋友')
            """
        )
        lconn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES
              ('wxid_op_eu', 'wx-cli:wxid_seller_ok:101', 'wxid_seller_ok', 'wxid_seller_ok', '2026-12-20T10:00:00.000Z', 'text', '35箱除湿器走德国DTM2卡航多少钱', 'r1', '{}'),
              ('wxid_op_eu', 'wx-cli:9001%40chatroom:202', '9001@chatroom', 'wxid_seller_ok', '2026-12-20T11:00:00.000Z', 'text', '已下单 EU-FH261220000777', 'r1', '{}')
            """
        )
        lconn.execute(
            """
            INSERT INTO companies(
                account_id, company_id, company_name, name_confirmed, primary_contact_id,
                stage, rolling_memory, target_markets, preferred_channels, cargo_category,
                typical_volume, latest_quote_summary, blocker_type, blocker_note
            ) VALUES (
                'wxid_op_eu', 'cmp_local_01', '深圳盈客贸易', 1, 'wxid_seller_ok',
                '报价促单', '【最新动态】德国35箱卡航跟进中', '德国 DTM2', '卡航包税', '除湿器(带磁)',
                '35箱/680kg', '德国卡航 16.2/kg含税', 'waiting_cargo', '等周五发终版箱单'
            )
            """
        )
        lconn.execute(
            "INSERT INTO company_contacts(account_id, region, contact_id, company_id) VALUES ('wxid_op_eu', 'eu', 'wxid_seller_ok', 'cmp_local_01')"
        )
        lconn.execute(
            """
            INSERT INTO company_shipments(
                shipment_id, account_id, company_id, event_date, status, order_no,
                channel, cargo_summary, target_warehouse, quote_note, dedupe_key
            ) VALUES (
                'shp_loc_1', 'wxid_op_eu', 'cmp_local_01', '2026-12-20', 'intent', '',
                '卡航', '35箱除湿器 680kg', '德国 DTM2', '16.2/kg含税', 'ai_intent:2026-12-20:卡航'
            )
            """
        )
        lconn.execute(
            """
            INSERT INTO company_todos(
                todo_id, account_id, company_id, contact_id, kind, title, reason, due_date, status, source
            ) VALUES (
                'ctd_loc_1', 'wxid_op_eu', 'cmp_local_01', 'wxid_seller_ok', 'verify_intent',
                '盯盈客陈总周五发35箱德国卡航箱单', '已报16.2/kg', '2026-12-25', 'open', 'ai'
            )
            """
        )
        lconn.commit()

    stats = seed_cloud_from_local_sqlite(
        local_db,
        cloud_db,
        source_account_id="wxid_op_eu",
        owner_user_id="usr_eu_lead",
        region="eu",
    )
    assert stats["companies_imported"] == 1
    assert stats["blacklist_imported"] == 1

    with closing(open_db(cloud_db)) as cconn:
        # Purged contact must NEVER be imported into contacts, and MUST be in sync_blacklist
        purged_c = cconn.execute(
            "SELECT 1 FROM contacts WHERE account_id='cloud_shared' AND contact_id='wxid_purged_friend'"
        ).fetchone()
        assert purged_c is None
        bl_row = cconn.execute(
            "SELECT * FROM sync_blacklist WHERE target_type='contact' AND target_id='wxid_purged_friend' AND active=1"
        ).fetchone()
        assert bl_row is not None

        # 1:1 private conversation normalized to priv:<collector_wxid>:<peer_wxid>, group kept native
        priv_conv = cconn.execute(
            "SELECT * FROM conversations WHERE account_id='cloud_shared' AND conversation_id='priv:wxid_op_eu:wxid_seller_ok'"
        ).fetchone()
        assert priv_conv is not None
        grp_conv = cconn.execute(
            "SELECT * FROM conversations WHERE account_id='cloud_shared' AND conversation_id='9001@chatroom'"
        ).fetchone()
        assert grp_conv is not None

        # Company imported into region='eu' with owner_user_id='usr_eu_lead' and valid bootstrapped CompanyMemoryDoc
        co = cconn.execute(
            "SELECT * FROM companies WHERE account_id='cloud_shared' AND company_id='cmp_local_01'"
        ).fetchone()
        assert co is not None
        assert co["region"] == "eu"
        assert co["owner_user_id"] == "usr_eu_lead"
        doc = load_company_memory_doc(cconn, "cloud_shared", "cmp_local_01")
        assert any("16.2" in q.quote_text for q in doc.quote_matrix)
        assert len(doc.active_threads) == 1
        assert doc.active_threads[0].todo.title == "盯盈客陈总周五发35箱德国卡航箱单"
        assert any("除湿器" in t for t in doc.profile.cargo_traits)
