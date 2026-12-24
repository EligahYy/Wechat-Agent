from __future__ import annotations

import asyncio
from contextlib import closing
import json
import struct

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.auth import authenticate_credentials, create_cloud_user, ensure_cloud_bootstrap
from wechat_agent.cloud.ingest import get_or_create_user_bind_token
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.business_agent import run_company_business_agent
from wechat_agent.v2.companies_service import (
    create_or_update_shipment,
    ensure_seed_company_for_contact,
    get_company_detail,
)


def _seed_base_account(conn, account_id: str = "acc1") -> None:
    conn.execute(
        "INSERT OR IGNORE INTO accounts(account_id, display_name) VALUES (?, 'Operator')",
        (account_id,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
        "VALUES (?, 'self_op', 'Danil77', '', 1, 'active', 'unknown', 0)",
        (account_id,),
    )


def test_issue1_ai_suggested_name_saved_in_patch_and_extracted_from_group_title_and_early_onboarding(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        _seed_base_account(conn)
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, ?, 0, 'active', 'merchant', 0)",
            [
                ("c_cici", "陈小姐CICI", ""),
                ("c_seven", "Seven", ""),
            ],
        )
        conn.executemany(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', ?, 'group', ?, 'session')",
            [
                ("grp_junkun", "Temu半托-深圳钧坤科技头程群"),
                ("grp_damai", "欧区-武汉大麦佳头程对接群"),
            ],
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', ?, ?)",
            [
                ("grp_junkun", "self_op"),
                ("grp_junkun", "c_cici"),
                ("grp_damai", "self_op"),
                ("grp_damai", "c_seven"),
            ],
        )
        # Early onboarding message #1 (outside the 55-message tail window!)
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
            "VALUES ('acc1', 'm_early_intro', 'grp_junkun', 'c_cici', '2026-10-01T02:00:00Z', 'text', '您好，我们是深圳钧坤科技有限公司，主发德国地垫', 'r1', '{}', 1)"
        )
        for idx in range(2, 70):
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
                "VALUES ('acc1', ?, 'grp_junkun', 'c_cici', ?, 'text', ?, 'r1', '{}', ?)",
                (
                    f"m_jk_{idx}",
                    f"2026-12-01T03:{idx // 60:02d}:{idx % 60:02d}Z",
                    f"这批德国卡航大概什么时候提取？批次跟进 {idx}",
                    idx,
                ),
            )
        conn.execute(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
            "VALUES ('acc1', 'm_dm_1', 'grp_damai', 'c_seven', '2026-12-20T05:00:00Z', 'text', '波兰仓20箱普货卡航报个价', 'r1', '{}', 80)"
        )
        cid_jk = ensure_seed_company_for_contact(conn, "acc1", "c_cici")
        cid_dm = ensure_seed_company_for_contact(conn, "acc1", "c_seven")
        conn.commit()

    captured_payloads: list[dict] = []

    async def patch_llm_with_name(_sys: str, usr: str) -> dict:
        payload = json.loads(usr)
        captured_payloads.append(payload)
        return {
            "action": "patch",
            "recommended_stage": "需求沟通",
            "detected_company_name": "深圳钧坤科技有限公司",
            "name_evidence_msg_id": "m_early_intro",
            "ui_digest": "【最新动态】德国卡航提取跟进中",
            "upsert_threads": [
                {
                    "topic_key": "de:kahang",
                    "contact_id": "c_cici",
                    "status": "active",
                    "context": "德国卡航提取时效确认",
                    "todo": {
                        "needed": True,
                        "kind": "reply_inquiry",
                        "title": "回复德国卡航提取时间",
                        "reason": "客户询问提取进度",
                        "due_date": "2026-12-23",
                        "evidence_msg_id": "m_jk_69",
                    },
                }
            ],
        }

    res_jk = asyncio.run(
        run_company_business_agent(
            db_path, "acc1", cid_jk, llm_caller=patch_llm_with_name, trigger="manual_refresh"
        )
    )
    assert res_jk["updated"] is True
    assert captured_payloads, "LLM must be invoked"
    assert "Temu半托-深圳钧坤科技头程群" in (captured_payloads[0].get("dedicated_group_titles") or [])
    visible_ids = [
        m["msg_id"]
        for m in (captured_payloads[0].get("delta_messages") or [])
        + (captured_payloads[0].get("historical_clue_messages") or [])
    ]
    assert "m_early_intro" in visible_ids

    async def patch_llm_blank_name(_sys: str, _usr: str) -> dict:
        return {
            "action": "patch",
            "recommended_stage": "需求沟通",
            "ui_digest": "【最新动态】波兰仓20箱普货询卡航价",
            "upsert_threads": [],
        }

    res_dm = asyncio.run(
        run_company_business_agent(
            db_path, "acc1", cid_dm, llm_caller=patch_llm_blank_name, trigger="manual_refresh"
        )
    )
    assert res_dm["updated"] is True

    with closing(open_db(db_path)) as conn:
        det_jk = get_company_detail(conn, "acc1", cid_jk)
        assert det_jk["company"]["ai_suggested_name"] == "深圳钧坤科技有限公司"
        assert det_jk["company"]["name_evidence_msg_id"] == "m_early_intro"

        det_dm = get_company_detail(conn, "acc1", cid_dm)
        assert det_dm["company"]["ai_suggested_name"] == "武汉大麦佳"


def test_issue2_habitual_plus_latest_cargo_tags_preserved_across_new_inquiries_and_manual_refresh(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        _seed_base_account(conn)
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', 'c_chen', '陈志鹏', '', 0, 'active', 'merchant', 1)"
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'c_chen', 'private', '陈志鹏', 'session')"
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'c_chen', 'c_chen')"
        )
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
            "VALUES ('acc1', ?, 'c_chen', 'c_chen', ?, 'text', ?, 'r1', '{}', ?)",
            [
                ("m_hist_1", "2026-10-10T02:00:00Z", "德国仓海运550KG家居地垫已建单 EU-FH2610100001111", 1),
                ("m_hist_2", "2026-11-05T02:00:00Z", "德国仓海运600KG家居地垫已建单 EU-FH2611050002222", 2),
                ("m_new_pl", "2026-12-23T02:00:00Z", "新增一票26箱400KG竹木制品发波兰HiPark仓，走卡航报个价", 3),
            ],
        )
        cid = ensure_seed_company_for_contact(conn, "acc1", "c_chen")
        conn.execute(
            "UPDATE companies SET target_markets = '德国', preferred_channels = '海运', "
            "cargo_category = '家居地垫', typical_volume = '500KG+' WHERE account_id = 'acc1' AND company_id = ?",
            (cid,),
        )
        create_or_update_shipment(
            conn,
            "acc1",
            cid,
            event_date="2026-10-10",
            status="ordered",
            order_no="EU-FH2610100001111",
            channel="海运",
            cargo_summary="550KG 家居地垫",
            target_warehouse="德国仓",
            quote_note="8.5/kg",
            source="ai",
            dedupe_key="order:EU-FH2610100001111",
        )
        create_or_update_shipment(
            conn,
            "acc1",
            cid,
            event_date="2026-11-05",
            status="ordered",
            order_no="EU-FH2611050002222",
            channel="海运",
            cargo_summary="600KG 家居地垫",
            target_warehouse="德国仓",
            quote_note="8.6/kg",
            source="ai",
            dedupe_key="order:EU-FH2611050002222",
        )
        conn.commit()

    async def latest_only_refresh_llm(_sys: str, _usr: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "【最新动态】12-23询26箱400KG竹木制品发波兰HiPark仓卡航报价\n【报价基准】卡航14.5/kg包税",
            "target_markets": "波兰",
            "preferred_channels": "卡航",
            "cargo_category": "竹木制品",
            "typical_volume": "26箱400KG",
            "latest_quote_summary": "波兰卡航 14.5/kg包税",
            "recommended_stage": "已下单",
            "shipments": [
                {
                    "event_date": "2026-12-23",
                    "status": "intent",
                    "channel": "卡航",
                    "cargo_summary": "26箱400KG 竹木制品",
                    "target_warehouse": "波兰HiPark仓",
                    "quote_note": "14.5/kg包税",
                    "evidence_msg_ids": ["m_new_pl"],
                }
            ],
            "followup_plan": {
                "mode": "todo",
                "kind": "follow_quote",
                "title": "跟进波兰卡航14.5/kg报价确认",
                "reason": "已报14.5/kg待确认",
                "due_date": "2026-12-24",
                "evidence_msg_id": "m_new_pl",
            },
        }

    asyncio.run(
        run_company_business_agent(
            db_path, "acc1", cid, llm_caller=latest_only_refresh_llm, trigger="manual_refresh"
        )
    )

    with closing(open_db(db_path)) as conn:
        det = get_company_detail(conn, "acc1", cid)
        habitual = det["company"]["cargo_profile"]
        latest = det["company"].get("latest_cargo_profile") or {}
        # Habitual ('常用') MUST keep Germany / Sea freight / Floor mats instead of being wiped by Poland!
        assert "德国" in habitual["target_markets"]
        assert "海运" in habitual["preferred_channels"]
        assert "地垫" in habitual["cargo_category"]
        assert "500KG+" in habitual["typical_volume"]
        # Latest ('最新') MUST surface the newest Poland / Truck / 26箱400KG 竹木制品 batch + quote!
        assert "波兰" in latest.get("target_market", "")
        assert latest.get("channel") == "卡航"
        assert "竹木制品" in latest.get("cargo_summary", "")
        assert "14.5/kg" in latest.get("quote_summary", "")
        assert latest.get("is_distinct_from_habitual") is True


def test_issue3_memory_ledger_mines_historical_pickup_locations_survives_commit_and_supports_patch_api(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, Services(auto_run=False))
    db_path = tmp_path / "archive.sqlite3"

    with closing(open_db(db_path)) as conn:
        migrate(conn)
        _seed_base_account(conn)
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, '', 0, 'active', ?, 1)",
            [
                ("c_factory", "王总-钧坤", "merchant"),
                ("c_fwd", "云途货运-温斯媚", "provider"),
            ],
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) VALUES ('acc1', 'grp_jk', 'group', '钧坤头程群', 'session')"
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_jk', ?)",
            [("self_op",), ("c_factory",), ("c_fwd",)],
        )
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
            "VALUES ('acc1', ?, 'grp_jk', ?, ?, 'text', ?, 'r1', '{}', ?)",
            [
                (
                    "m_pick_1",
                    "c_factory",
                    "2026-09-12T03:00:00Z",
                    "提货地址：广东省东莞市凤岗镇雁田祥新东路28号A栋1楼 联系人：王厂长 13800138000，工厂限进9.6米车，一般贸易退税报关，产品内置锂电有MSDS",
                    1,
                ),
                (
                    "m_fwd_wh",
                    "c_fwd",
                    "2026-09-12T03:05:00Z",
                    "收货入仓地址：深圳市宝安区福永街道怀德物流园3号仓（进仓请贴唛头）",
                    2,
                ),
            ],
        )
        for idx in range(3, 75):
            conn.execute(
                "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
                "VALUES ('acc1', ?, 'grp_jk', 'c_factory', ?, 'text', ?, 'r1', '{}', ?)",
                (
                    f"m_chat_{idx}",
                    f"2026-12-10T04:{idx // 60:02d}:{idx % 60:02d}Z",
                    f"德国海运常规补货沟通 {idx}",
                    idx,
                ),
            )
        cid = ensure_seed_company_for_contact(conn, "acc1", "c_factory")
        conn.commit()

    # 1. Even BEFORE running AI refresh, opening company detail / memory-doc mines historical pickup & constraints 0-Token!
    with TestClient(app) as client:
        r_doc = client.get(f"/api/v2/companies/{cid}/memory-doc", params={"account_id": "acc1"})
        assert r_doc.status_code == 200
        mdoc = r_doc.json()["memory_doc"]
        pickups = mdoc["profile"].get("pickup_locations") or []
        assert any("东莞市凤岗镇雁田祥新东路28号" in p and "13800138000" in p for p in pickups)
        # Forwarder's receiving warehouse MUST NOT pollute merchant pickup locations!
        assert not any("福永街道怀德物流园" in p for p in pickups)
        constraints = mdoc["profile"].get("operation_constraints") or []
        assert any("9.6米" in c for c in constraints)
        assert any("退税" in c for c in constraints)
        traits = mdoc["profile"].get("cargo_traits") or []
        assert any("锂电" in t or "MSDS" in t for t in traits)

    # 2. Running `action = 'commit'` MUST NOT wipe out `pickup_locations`, `operation_constraints`, or `cargo_traits`!
    async def simple_commit_llm(_sys: str, _usr: str) -> dict:
        return {
            "action": "commit",
            "updated_rolling_memory": "【最新动态】德国海运常规补货沟通中",
            "target_markets": "德国",
            "preferred_channels": "海运",
            "cargo_category": "储能电源",
            "typical_volume": "200箱",
            "recommended_stage": "需求沟通",
            "followup_plan": {"mode": "dormant"},
        }

    asyncio.run(
        run_company_business_agent(
            db_path, "acc1", cid, llm_caller=simple_commit_llm, trigger="manual_refresh"
        )
    )

    # 3. Verify persistence after commit + manual PATCH /memory-doc support for pickup_locations
    with TestClient(app) as client:
        r_after = client.get(f"/api/v2/companies/{cid}/memory-doc", params={"account_id": "acc1"})
        assert r_after.status_code == 200
        pickups_after = r_after.json()["memory_doc"]["profile"].get("pickup_locations") or []
        assert any("东莞市凤岗镇雁田祥新东路28号" in p for p in pickups_after)

        r_patch = client.patch(
            f"/api/v2/companies/{cid}/memory-doc",
            json={
                "account_id": "acc1",
                "pickup_locations": [
                    "广东省东莞市凤岗镇雁田祥新东路28号A栋1楼（王厂长 13800138000）",
                    "义乌北苑街道秋实路88号2楼（小货自送义乌仓）",
                ],
            },
        )
        assert r_patch.status_code == 200
        updated_pickups = r_patch.json()["memory_doc"]["profile"]["pickup_locations"]
        assert len(updated_pickups) == 2
        assert "义乌北苑街道秋实路88号2楼" in updated_pickups[1]


def test_issue4_novice_mac_installer_prebuilt_wx_cli_zero_brew_python_bootstrap_and_tcc_preflight(tmp_path):
    settings = Settings(data_dir=tmp_path, run_mode="cloud", admin_init_password="AdminPassword123!")
    app = create_app(settings, Services(auto_run=False))
    db_path = tmp_path / "archive.sqlite3"

    with closing(open_db(db_path)) as conn:
        migrate(conn)
        ensure_cloud_bootstrap(conn, settings)
        admin = authenticate_credentials(conn, "admin", "AdminPassword123!")
        assert admin is not None
        rep = create_cloud_user(
            conn,
            username="novice_rep",
            display_name="小白运营",
            password="RepPassword123!",
            role="rep",
            allowed_regions=["eu"],
        )
        admin_tok = get_or_create_user_bind_token(conn, admin.user_id)
        rep_tok = get_or_create_user_bind_token(conn, rep.user_id)
        conn.commit()

    # Valid 64-bit ARM64 Mach-O header (magic 0xFEEDFACF, cputype CPU_TYPE_ARM64 = 0x0100000C) + payload
    fake_macho_arm64 = struct.pack("<II", 0xFEEDFACF, 0x0100000C) + b"\x00" * 128 + b"wx-cli-prebuilt-arm64"

    with TestClient(app) as client:
        # Rep cannot upload prebuilt binary (403 admin only)
        r_rep_put = client.put(
            "/api/collector/v1/wx-cli-bin",
            params={"token": rep_tok, "arch": "arm64"},
            content=fake_macho_arm64,
        )
        assert r_rep_put.status_code == 403

        # Admin uploading non-Mach-O garbage is rejected (400)
        r_bad_put = client.put(
            "/api/collector/v1/wx-cli-bin",
            params={"token": admin_tok, "arch": "arm64"},
            content=b"#!/bin/sh\necho not-a-macho\n",
        )
        assert r_bad_put.status_code == 400

        # Admin uploads valid Mach-O arm64 prebuilt binary -> 200
        r_ok_put = client.put(
            "/api/collector/v1/wx-cli-bin",
            params={"token": admin_tok, "arch": "arm64"},
            content=fake_macho_arm64,
        )
        assert r_ok_put.status_code == 200

        # Novice colleague downloads prebuilt binary via their own bind_token -> 200 exact bytes!
        r_get_bin = client.get(
            "/api/collector/v1/wx-cli-bin",
            params={"token": rep_tok, "arch": "arm64"},
        )
        assert r_get_bin.status_code == 200
        assert r_get_bin.content == fake_macho_arm64

        # Inspect generated install.sh for pure-novice factory macOS protections
        r_script = client.get("/api/collector/v1/install.sh", params={"token": rep_tok})
        assert r_script.status_code == 200
        script = r_script.text
        # 1) Never blindly calls /usr/bin/python3 without checking xcode-select -p, checks python.org Framework & standalone python
        assert "xcode-select -p" in script
        assert "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" in script
        assert "${COLLECTOR_HOME}/python/bin/python3" in script
        assert "python-build-standalone" in script
        # 2) Downloads prebuilt wx-cli from cloud server + strips quarantine + ad-hoc codesigns on Apple Silicon
        assert "/api/collector/v1/wx-cli-bin" in script
        assert "com.apple.quarantine" in script
        assert "codesign --force --sign -" in script
        # 3) Rustup zero-brew fallback if prebuilt binary isn't cached for that architecture
        assert "sh.rustup.rs" in script
        # 4) WeChat app & TCC Full Disk Access preflight guidance for novice Mac users
        assert "/Applications/WeChat.app" in script
        assert "Privacy_AllFiles" in script


def test_multi_merchant_group_at_mention_in_get_company_bento_room_does_not_crash(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, Services(auto_run=False))
    db_path = tmp_path / "archive.sqlite3"

    with closing(open_db(db_path)) as conn:
        migrate(conn)
        _seed_base_account(conn)
        conn.executemany(
            "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, identity_state, role, role_locked) "
            "VALUES ('acc1', ?, ?, '', 0, 'active', 'merchant', 1)",
            [
                ("c_m1", "商家甲", ),
                ("c_m2", "商家乙", ),
            ],
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title, provenance) "
            "VALUES ('acc1', 'grp_multi', 'group', 'TEMU欧区大群', 'session')"
        )
        conn.executemany(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acc1', 'grp_multi', ?)",
            [("self_op",), ("c_m1",), ("c_m2",)],
        )
        conn.executemany(
            "INSERT INTO messages(account_id, message_id, conversation_id, sender_id, sent_at, kind, body, source_revision, raw_json, ingest_seq) "
            "VALUES ('acc1', ?, 'grp_multi', ?, ?, 'text', ?, 'r1', '{}', ?)",
            [
                ("m_multi_1", "c_m2", "2026-12-20T01:00:00Z", "@Danil77 别家提货地址：广州市白云区石井大道99号 李总 13900139000", 1),
                ("m_multi_2", "self_op", "2026-12-20T01:05:00Z", "@商家甲 你们一般贸易退税报关资料齐了吗？", 2),
                ("m_multi_3", "c_m1", "2026-12-20T01:06:00Z", "齐了，提货地址：深圳市龙岗区坂田街道五和大道108号 张主管 13700137000", 3),
            ],
        )
        cid1 = ensure_seed_company_for_contact(conn, "acc1", "c_m1")
        ensure_seed_company_for_contact(conn, "acc1", "c_m2")
        conn.commit()

    with TestClient(app) as client:
        r_bento = client.get(f"/api/v2/companies/{cid1}", params={"account_id": "acc1"})
        assert r_bento.status_code == 200
        data = r_bento.json()
        pickups = data["memory_doc"]["profile"]["pickup_locations"]
        assert any("深圳市龙岗区坂田街道五和大道108号" in x for x in pickups)
        assert not any("广州市白云区石井大道99号" in x for x in pickups)
        assert "一般贸易退税报关" in data["memory_doc"]["profile"]["operation_constraints"]
