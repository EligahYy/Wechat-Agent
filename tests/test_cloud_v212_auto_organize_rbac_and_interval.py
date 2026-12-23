"""TDD regression tests for v2.1.12:
1. Cloud AI Auto-Organize (`自动整理`) admin-only RBAC on `/api/v2/pipeline/auto-toggle` and `/api/v2/pipeline/auto-config`
   supporting 30m / 60m (default) / 2h / 4h / 8h / 12h / 24h (daily), while allowing any member (`rep`) to read status
   and trigger manual `立即整理` (`/api/v2/pipeline/auto-tick` with `manual=True`).
2. Collector message pushes run 0-Token deterministic signal seeding immediately without force-triggering LLM cycles on every push.
3. Collector default polling interval tuned from 45s to 180s (3 minutes) across install script and CLI parser.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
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
        session_secret="cloud-v212-auto-org-secret-32chr",
    )


def _login(app, username: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_cloud_auto_organize_admin_only_rbac_seven_intervals_and_rep_manual_organize(tmp_path: Path):
    settings = _make_cloud_settings(tmp_path / "cloud_auto_org")
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as anon:
        admin_c = _login(app, "admin", "admin_password_123")
        r_u = admin_c.post(
            "/api/cloud/admin/users",
            json={
                "username": "rep_li",
                "display_name": "小李",
                "password": "password_123",
                "role": "rep",
                "allowed_regions": ["eu"],
            },
        )
        assert r_u.status_code in (200, 201)
        rep_c = _login(app, "rep_li", "password_123")

        # Default interval is 60 minutes (hourly)
        st0 = rep_c.get(f"/api/v2/pipeline/auto-status?account_id={CLOUD_SHARED_ACCOUNT_ID}")
        assert st0.status_code == 200
        assert st0.json()["interval_minutes"] == 60
        assert st0.json()["enabled"] is True

        # Rep CANNOT toggle auto-organize or change interval (403 forbidden_admin_only)
        rep_toggle = rep_c.post(
            "/api/v2/pipeline/auto-toggle",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "enabled": False},
        )
        assert rep_toggle.status_code == 403
        assert rep_toggle.json()["code"] == "forbidden_admin_only"

        rep_cfg = rep_c.post(
            "/api/v2/pipeline/auto-config",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "interval_minutes": 120},
        )
        assert rep_cfg.status_code == 403
        assert rep_cfg.json()["code"] == "forbidden_admin_only"

        # Rep CAN trigger manual "立即整理" (`auto-tick` with `manual=True`)
        rep_manual = rep_c.post(
            "/api/v2/pipeline/auto-tick",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "force": True, "manual": True},
        )
        assert rep_manual.status_code == 200

        # Non-manual background browser poke (`manual=False`) from rep is ignored in cloud mode
        # and Admin can configure all 7 supported intervals: 30m, 60m, 2h, 4h, 8h, 12h, 24h (daily)
        for mins in (30, 60, 120, 240, 480, 720, 1440):
            adm_cfg = admin_c.post(
                "/api/v2/pipeline/auto-config",
                json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "interval_minutes": mins},
            )
            assert adm_cfg.status_code == 200, adm_cfg.text
            assert adm_cfg.json()["interval_minutes"] == mins

        adm_pause = admin_c.post(
            "/api/v2/pipeline/auto-toggle",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "enabled": False},
        )
        assert adm_pause.status_code == 200
        assert adm_pause.json()["enabled"] is False

        # Verify collector push does NOT force-trigger LLM auto_pipeline on every push
        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        col_tok = anon.post(
            "/api/collector/v1/bind",
            json={"bind_token": bind_tok, "collector_wxid": "wxid_col_adm", "wechat_nickname": "AdminWX"},
        ).json()["collector_token"]

        admin_c.post(
            "/api/v2/pipeline/auto-toggle",
            json={"account_id": CLOUD_SHARED_ACCOUNT_ID, "enabled": True},
        )

        triggered_calls: list[tuple[str, bool, bool]] = []
        orig_trigger = app.state.auto_pipeline.trigger_tick

        def _spy_trigger(acc_id: str, *, force: bool = False, manual: bool = False):
            triggered_calls.append((acc_id, force, manual))
            return app.state.auto_pipeline.status_snapshot(acc_id)

        app.state.auto_pipeline.trigger_tick = _spy_trigger
        try:
            push_res = anon.post(
                "/api/collector/v1/push",
                headers={"Authorization": f"Bearer {col_tok}"},
                json={
                    "active_wechat_wxid": "wxid_col_adm",
                    "contacts": [{"contact_id": "wxid_m1", "remark": "商家-测试客户", "nickname": "Test"}],
                    "conversations": [{"conversation_id": "wxid_m1", "kind": "private", "title": "商家-测试客户"}],
                    "messages": [
                        {
                            "conversation_id": "wxid_m1",
                            "conversation_kind": "private",
                            "server_id": "99001",
                            "sender_id": "wxid_m1",
                            "sent_at": "2026-12-23T06:40:00Z",
                            "kind": "text",
                            "body": "这周有单 EU-FH261223000088 发德国仓",
                        }
                    ],
                },
            )
            assert push_res.status_code == 200
            assert push_res.json()["inserted_messages"] == 1
            # Collector push must NOT invoke force=True LLM pipeline!
            assert not any(force for _, force, _ in triggered_calls)
        finally:
            app.state.auto_pipeline.trigger_tick = orig_trigger

        # Verify self-service install script uses 180s (3-minute) polling interval instead of 45s
        sh_res = anon.get(f"/api/collector/v1/install.sh?token={bind_tok}")
        assert sh_res.status_code == 200
        assert 'SYNC_INTERVAL="180"' in sh_res.text


RAW_QUOTE_REPLY_XML_TRUNCATED = (
    '<msg><appmsg appid="" sdkver="0"><title>这地址写在最前面...</title><des></des><action></action>'
    '<type>57</type><showtype>0</showtype><soundtype>0</soundtype><mediatagname></mediatagname>'
    '<messageext></messageext><messageaction></messageaction><content></content><contentattr>0</contentattr>'
    '<url></url><lowurl></lowurl><dataurl></dataurl><lowdataurl></lowdataurl><songalbumurl></songalbumurl>'
    '<songlyric></songlyric><template_id></template_id><appattach><totallen>0</totallen><attachid></attachid>'
    '<emoticonmd5></emoticonmd5><fileext></fileext><aeskey></aeskey></appattach><extinfo></extinfo>'
    '<sourceusername></sourceusername><sourcedisplayname></sourcedisplayname><thumburl></thumburl>'
    '<md5></md5><statextstr></statextstr><refermsg><partialtext><start><![CDATA[波]]></start>'
    '<end><![CDATA[：]]></end><startindex>0</startindex><endindex>0</endindex>'
    '<quotemd5>b0f86460fc1845486e19ff1798344e39</quotemd5></partialtext>'
    '<chatusr>wxid_aiy75c1qgjcl22</chatusr><type>1</type><createtime>1792563177</createtime>'
    '<msgsource>&lt;msgsource&gt;&lt;alnode&gt;&lt;fr&gt;1&lt;/fr&gt;&lt;/alnode&gt;&lt;/msgsource&gt;</msgsource>'
    '<displayname></displayname><svrid>702993323972402646</svrid>'
    '<fromusr>wxid_aiy75c1qgjcl22</fromusr><content>波兰仓地址'
)

RAW_SPECIAL_FILE_XML = (
    'wxid_sender123:\n<msg><appmsg appid="" sdkver="0"><title>波兰仓300kg手持风扇箱单.xlsx</title>'
    '<des></des><type>74</type><appattach><totallen>48120</totallen><fileext>xlsx</fileext></appattach>'
    '</appmsg></msg>'
)


def test_wechat_xml_parser_and_collector_normalize_prevents_raw_xml_leak():
    from wechat_agent.collector_daemon.pusher import normalize_wx_wire_message_for_cloud
    from wechat_agent.identities import usable_name
    from wechat_agent.messages.presentation import display_body
    from wechat_agent.wechat_xml import is_wechat_xml_payload, parse_wechat_xml_message, sanitize_display_name

    # 1. XML payload detection distinguishes WeChat XML from normal bracketed nicknames
    assert is_wechat_xml_payload(RAW_QUOTE_REPLY_XML_TRUNCATED) is True
    assert is_wechat_xml_payload(RAW_SPECIAL_FILE_XML) is True
    assert is_wechat_xml_payload("<蓝禾>小王") is False
    assert is_wechat_xml_payload("商家-A+A+A@huanggg") is False

    assert usable_name(RAW_QUOTE_REPLY_XML_TRUNCATED, "wxid_peer1") is None
    assert sanitize_display_name(RAW_QUOTE_REPLY_XML_TRUNCATED, "wxid_peer1") == ""
    assert usable_name("<蓝禾>小王", "wxid_peer1") == "<蓝禾>小王"

    # 2. Truncated quote-reply XML (<type>57</type>) extracts reply text & svrid without XML garbage
    q_kind, q_body, q_fname, q_svrid = parse_wechat_xml_message(RAW_QUOTE_REPLY_XML_TRUNCATED)
    assert q_kind == "text"
    assert q_body == "这地址写在最前面..."
    assert q_fname == ""
    assert q_svrid == "702993323972402646"

    # 3. Special file XML (<type>74</type> / <type>6</type>) extracts clean basename
    f_kind, f_body, f_fname, f_svrid = parse_wechat_xml_message(RAW_SPECIAL_FILE_XML)
    assert f_kind == "file"
    assert f_fname == "波兰仓300kg手持风扇箱单.xlsx"
    assert f_body == "[文件: 波兰仓300kg手持风扇箱单.xlsx]"
    assert f_svrid is None

    # 4. Collector wire normalization handles raw XML string content for both quote-reply and special file
    m_quote = normalize_wx_wire_message_for_cloud(
        {
            "server_id": 88001,
            "talker": "199887766@chatroom",
            "msg_type": 49,
            "sub_type": 0,
            "sender": "wxid_colleague_lh",
            "create_time": 1792563200,
            "content": RAW_QUOTE_REPLY_XML_TRUNCATED,
        }
    )
    assert m_quote is not None
    assert m_quote.kind == "text"
    assert m_quote.body == "这地址写在最前面..."
    assert m_quote.reply_to_server_id == "702993323972402646"

    m_file = normalize_wx_wire_message_for_cloud(
        {
            "server_id": 88002,
            "talker": "199887766@chatroom",
            "msg_type": 49,
            "sub_type": 74,
            "sender": "wxid_colleague_lh",
            "create_time": 1792563210,
            "content": RAW_SPECIAL_FILE_XML,
        }
    )
    assert m_file is not None
    assert m_file.kind == "file"
    assert m_file.file_name == "波兰仓300kg手持风扇箱单.xlsx"
    assert m_file.body == "[文件: 波兰仓300kg手持风扇箱单.xlsx]"

    # 5. Presentation fallback also renders readable quote/file text rather than raw XML or generic error
    assert display_body("text", RAW_QUOTE_REPLY_XML_TRUNCATED) == "这地址写在最前面..."
    assert display_body("text", RAW_SPECIAL_FILE_XML) == "[文件: 波兰仓300kg手持风扇箱单.xlsx]"


def test_cloud_ingest_and_startup_repair_scrubs_xml_polluted_merge_suggestions_and_messages(tmp_path: Path):
    """Reproduces screenshot `image_15e263.jpg` (`蓝禾电子` -> `发现同群对接人 <msg><appmsg...>`):
    - Startup repair cleans already-polluted `contacts.nickname`, `contact_collector_remarks`, `contact_names`,
      and raw XML `messages.body` in the database.
    - Nameless opaque `wxid_...` bystanders whose only observed 'name' was leaked XML do NOT appear as
      `发现同群对接人 wxid_...`, while genuinely named group colleagues (`蓝禾-单证小陈`) DO appear cleanly.
    - Cloud ingest also blocks un-upgraded collectors from re-injecting XML into contact names or message bodies.
    """
    from wechat_agent.v2.companies_service import create_company, get_company_detail

    cloud_dir = tmp_path / "cloud_xml_repair"
    settings = _make_cloud_settings(cloud_dir)
    db_path = cloud_dir / "archive.sqlite3"

    with closing(open_db(db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts (account_id, display_name, created_at) VALUES (?, 'Cloud Shared Pool', '2026-12-22T00:00:00Z')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.executemany(
            """
            INSERT INTO contacts (account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state)
            VALUES (?, ?, ?, ?, 0, ?, ?, 'active')
            """,
            [
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_aiy75c1qgjcl22", "Danil77", "Danil77", "platform", 1),
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_lh_boss", "商家-A+A+A@@huanggg", "huanggg", "merchant", 1),
                # Polluted group member whose nickname became raw <msg><appmsg> quote-reply XML (no other name known)
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_nameless_bystander", "", RAW_QUOTE_REPLY_XML_TRUNCATED, "unknown", 0),
                # Polluted group colleague who ALSO has a valid clean alias in contact_names / collector remarks
                (CLOUD_SHARED_ACCOUNT_ID, "wxid_lh_chen", "", RAW_QUOTE_REPLY_XML_TRUNCATED, "unknown", 0),
            ],
        )
        conn.execute(
            """
            INSERT INTO contact_collector_remarks (collector_wxid, contact_id, remark, nickname, updated_at)
            VALUES ('wxid_aiy75c1qgjcl22', 'wxid_nameless_bystander', '', ?, '2026-12-22T01:00:00Z')
            """,
            (RAW_QUOTE_REPLY_XML_TRUNCATED,),
        )
        conn.execute(
            """
            INSERT INTO conversations (account_id, conversation_id, kind, title)
            VALUES (?, '889900@chatroom', 'group', '蓝禾电子-TEMU&凯腾 欧洲头程对接')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO contact_names (account_id, contact_id, origin, conversation_id, value, state, current, observed_at)
            VALUES (?, 'wxid_lh_chen', 'group_member', '889900@chatroom', '蓝禾-单证小陈', 'known', 1, '2026-12-22T01:00:00Z')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        for m_cid in ("wxid_aiy75c1qgjcl22", "wxid_lh_boss", "wxid_nameless_bystander", "wxid_lh_chen"):
            conn.execute(
                "INSERT INTO members (account_id, conversation_id, contact_id) VALUES (?, '889900@chatroom', ?)",
                (CLOUD_SHARED_ACCOUNT_ID, m_cid),
            )
        conn.executemany(
            """
            INSERT INTO messages (account_id, message_id, conversation_id, sender_id, sent_at, kind, body, reply_to, source_revision, raw_json)
            VALUES (?, ?, '889900@chatroom', ?, ?, 'text', ?, NULL, ?, '{}')
            """,
            [
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:889900%40chatroom:702993323972402646",
                    "wxid_aiy75c1qgjcl22",
                    "2026-12-22T02:00:00Z",
                    "波兰仓地址：ul. Logistyczna 12",
                    "srv:702993323972402646",
                ),
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:889900%40chatroom:702993323972409999",
                    "wxid_lh_chen",
                    "2026-12-22T02:01:00Z",
                    RAW_QUOTE_REPLY_XML_TRUNCATED,
                    "srv:702993323972409999",
                ),
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:889900%40chatroom:702993323972410000",
                    "wxid_lh_boss",
                    "2026-12-22T02:02:00Z",
                    RAW_SPECIAL_FILE_XML,
                    "srv:702993323972410000",
                ),
            ],
        )
        co = create_company(
            conn,
            CLOUD_SHARED_ACCOUNT_ID,
            "蓝禾电子",
            name_confirmed=True,
            primary_contact_id="wxid_lh_boss",
            region="eu",
        )
        co_id = co["company_id"]
        conn.commit()

    # Booting the app runs lifespan auto-repair automatically!
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as anon:
        admin_c = _login(app, "admin", "admin_password_123")
        det_res = admin_c.get(f"/api/v2/companies/{co_id}?account_id={CLOUD_SHARED_ACCOUNT_ID}")
        assert det_res.status_code == 200
        sugs = det_res.json()["merge_suggestions"]
        # ZERO `<msg><appmsg` XML in merge_suggestions, ZERO nameless `wxid_nameless_bystander`,
        # while named colleague `蓝禾-单证小陈` IS cleanly recovered and surfaced!
        assert [s["display_name"] for s in sugs] == ["蓝禾-单证小陈"]
        assert all("<msg" not in s["display_name"] and "<appmsg" not in s["display_name"] for s in sugs)

        with closing(open_db(db_path)) as conn:
            m_quote_row = conn.execute(
                "SELECT kind, body, reply_to FROM messages WHERE message_id = 'wx-cli:889900%40chatroom:702993323972409999'"
            ).fetchone()
            assert m_quote_row["kind"] == "text"
            assert m_quote_row["body"] == "这地址写在最前面..."
            assert m_quote_row["reply_to"] == "wx-cli:889900%40chatroom:702993323972402646"

            m_file_row = conn.execute(
                "SELECT kind, body FROM messages WHERE message_id = 'wx-cli:889900%40chatroom:702993323972410000'"
            ).fetchone()
            assert m_file_row["kind"] == "file"
            assert m_file_row["body"] == "[文件: 波兰仓300kg手持风扇箱单.xlsx]"

        # Also verify an older un-upgraded Mac collector pushing raw XML contact nickname + raw XML message body is sanitized on ingest!
        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        col_tok = anon.post(
            "/api/collector/v1/bind",
            json={"bind_token": bind_tok, "collector_wxid": "wxid_aiy75c1qgjcl22", "wechat_nickname": "Danil77"},
        ).json()["collector_token"]
        p_res = anon.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {col_tok}"},
            json={
                "active_wechat_wxid": "wxid_aiy75c1qgjcl22",
                "contacts": [
                    {
                        "contact_id": "wxid_lh_chen",
                        "remark": "",
                        "nickname": RAW_QUOTE_REPLY_XML_TRUNCATED,
                    }
                ],
                "conversations": [
                    {
                        "conversation_id": "889900@chatroom",
                        "kind": "group",
                        "title": "蓝禾电子-TEMU&凯腾 欧洲头程对接",
                        "members": ["wxid_lh_boss", "wxid_lh_chen"],
                    }
                ],
                "messages": [
                    {
                        "conversation_id": "889900@chatroom",
                        "conversation_kind": "group",
                        "server_id": "702993323972420001",
                        "sender_id": "wxid_lh_chen",
                        "sent_at": "2026-12-22T03:00:00Z",
                        "kind": "text",
                        "body": RAW_QUOTE_REPLY_XML_TRUNCATED,
                    }
                ],
            },
        )
        assert p_res.status_code == 200
        with closing(open_db(db_path)) as conn:
            c_chen = conn.execute(
                "SELECT nickname FROM contacts WHERE account_id = ? AND contact_id = 'wxid_lh_chen'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()
            assert c_chen["nickname"] == "蓝禾-单证小陈"
            m_ing = conn.execute(
                "SELECT kind, body, reply_to FROM messages WHERE message_id = 'wx-cli:889900%40chatroom:702993323972420001'"
            ).fetchone()
            assert m_ing["kind"] == "text"
            assert m_ing["body"] == "这地址写在最前面..."
            assert m_ing["reply_to"] == "wx-cli:889900%40chatroom:702993323972402646"



def test_startup_xml_repair_preserves_null_sender_check_constraint_and_xml_prolog_media(tmp_path: Path):
    """Regression test for startup crash:
    `sqlite3.IntegrityError: CHECK constraint failed: (sender_id IS NOT NULL AND length(trim(sender_id))>0) OR (sender_id IS NULL AND kind IN ('system', 'revoke'))`
    when `messages` contains XML rows with `sender_id IS NULL` (`kind='revoke'` or `kind='system'`)
    or `<?xml version="1.0"?>` prolog media rows (`<msg><img .../></msg>`, `<msg><emoji .../></msg>`).
    """
    cloud_dir = tmp_path / "cloud_null_sender_xml"
    settings = _make_cloud_settings(cloud_dir)
    db_path = cloud_dir / "archive.sqlite3"

    with closing(open_db(db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts (account_id, display_name, created_at) VALUES (?, 'Cloud Shared Pool', '2026-12-22T00:00:00Z')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO contacts (account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state)
            VALUES (?, 'wxid_m_xml', '商家-测试', '测试', 0, 'merchant', 1, 'active')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO conversations (account_id, conversation_id, kind, title)
            VALUES (?, '991122@chatroom', 'group', '测试群')
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.executemany(
            """
            INSERT INTO messages (account_id, message_id, conversation_id, sender_id, sent_at, kind, body, reply_to, source_revision, raw_json)
            VALUES (?, ?, '991122@chatroom', ?, ?, ?, ?, NULL, ?, '{}')
            """,
            [
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:991122%40chatroom:1001",
                    None,
                    "2026-12-22T01:00:00Z",
                    "revoke",
                    '<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["商家" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>',
                    "srv:1001",
                ),
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:991122%40chatroom:1002",
                    None,
                    "2026-12-22T01:01:00Z",
                    "system",
                    '<?xml version="1.0"?><msg><appmsg sdkver="0"><title>入群系统卡片</title></appmsg></msg>',
                    "srv:1002",
                ),
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:991122%40chatroom:1003",
                    "wxid_m_xml",
                    "2026-12-22T01:02:00Z",
                    "text",
                    '<?xml version="1.0"?>\n<msg><img aeskey="abc" cdnthumburl="xyz" length="12345" /></msg>',
                    "srv:1003",
                ),
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    "wx-cli:991122%40chatroom:1004",
                    "wxid_m_xml",
                    "2026-12-22T01:03:00Z",
                    "text",
                    '<?xml version="1.0"?>\n<msg><emoji fromusername="wxid_m_xml" md5="deadbeef" /></msg>',
                    "srv:1004",
                ),
            ],
        )
        conn.commit()

    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as client:
        h = client.get("/api/health")
        assert h.status_code == 200

    with closing(open_db(db_path)) as conn:
        r1 = conn.execute("SELECT kind, body, sender_id FROM messages WHERE message_id = 'wx-cli:991122%40chatroom:1001'").fetchone()
        assert r1["sender_id"] is None
        assert r1["kind"] == "revoke"
        assert "撤回了一条消息" in r1["body"]

        r2 = conn.execute("SELECT kind, body, sender_id FROM messages WHERE message_id = 'wx-cli:991122%40chatroom:1002'").fetchone()
        assert r2["sender_id"] is None
        assert r2["kind"] == "system"
        assert "<msg" not in r2["body"]

        r3 = conn.execute("SELECT kind, body FROM messages WHERE message_id = 'wx-cli:991122%40chatroom:1003'").fetchone()
        assert (r3["kind"], r3["body"]) == ("image", "[图片]")

        r4 = conn.execute("SELECT kind, body FROM messages WHERE message_id = 'wx-cli:991122%40chatroom:1004'").fetchone()
        assert (r4["kind"], r4["body"]) == ("emoji", "[表情]")
