"""Holistic regression tests for v2.1.5 collector sync audit:
1. Bind must NOT fake `online` status before first daemon check; `wx_cli_unreachable` / `wx_cli_not_ready` / sync errors
   are reported to Cloud `/api/collector/v1/heartbeat` and surfaced in Admin & Settings APIs.
2. `CollectorDaemon` self-heals when local `wx-cli` is down by spawning `wx_cli_bin` directly (with `--account` ->
   auto-account fallback when WeChat 4.2.1 `xwechat_files` directory suffixes reject `--account`).
3. Post-heartbeat WeChat 4.2.1 resilience: `/api/v1/identity/groups` HTTP 500, `refresh_state=failed` (`ready=False`)
   with `/api/v1/identity/contacts` HTTP 500 fallback to `/api/v1/contacts`, `@openim` Enterprise WeChat contacts,
   Official Account (`gh_*` / `filehelper`) filtering, per-conversation `/api/v1/messages` fault isolation,
   and O(log N) binary offset jump on multi-year historical chats.
4. `async_bind_collector` resets stale `collector_state.sqlite3` cursors across re-binds and persists `wx_cli_bin`.
5. `install.sh` starts `wx-cli` directly in the Terminal TCC context (with no-`--account` fallback) instead of relying
   solely on a `launchd`-isolated `com.temucrm.wx-cli-serve.plist`.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import subprocess
import time

from fastapi.testclient import TestClient
import httpx

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.collector_daemon.cli import async_bind_collector, load_collector_config
from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_cloud_app(tmp_path: Path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v215-audit-secret-key-32ch",
    )
    return create_app(settings, Services(auto_run=False))


def _login_client(app, username: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/cloud/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_bind_does_not_fake_online_and_unreachable_wx_cli_reports_real_error_to_cloud(tmp_path: Path):
    app = _make_cloud_app(tmp_path)
    with TestClient(app) as anon:
        admin_c = _login_client(app, "admin", "admin_password_123")
        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        bind_res = anon.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": bind_tok,
                "collector_wxid": "wxid_aiy75c1qgjcl22",
                "wechat_nickname": "Danil77",
                "wechat_version": "4.2.1",
            },
        )
        assert bind_res.status_code == 200
        col_tok = bind_res.json()["collector_token"]

        # Immediately after bind (before any daemon health check), status MUST NOT lie as "online"!
        cols_after_bind = admin_c.get("/api/cloud/admin/collectors").json()["items"]
        assert len(cols_after_bind) == 1
        assert cols_after_bind[0]["wechat_version"] == "4.2.1"
        assert cols_after_bind[0]["status"] != "online"

        # Now run CollectorDaemon when local wx-cli is unreachable (ConnectError) and no wx_cli_bin exists
        def failing_wx_transport(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("All connection attempts failed", request=request)

        cfg = CollectorConfig(
            cloud_base_url="http://testserver",
            collector_token=col_tok,
            expected_wxid="wxid_aiy75c1qgjcl22",
            wx_cli_base_url="http://127.0.0.1:19199",
            state_db_path=tmp_path / "collector_state.sqlite3",
            wechat_version="4.2.1",
            initial_lookback_days=30,
        )
        daemon = CollectorDaemon(
            cfg,
            cloud_transport=httpx.ASGITransport(app=app),
            wx_transport=httpx.MockTransport(failing_wx_transport),
        )
        res = asyncio.run(daemon.run_sync_cycle())
        assert res["status"] == "wx_cli_unreachable"

        # Cloud admin & settings onboarding & source/status MUST reflect the real wx-cli error, NOT "online"!
        cols_after_fail = admin_c.get("/api/cloud/admin/collectors").json()["items"]
        assert cols_after_fail[0]["status"] == "wx_cli_error"
        assert "wx-cli" in cols_after_fail[0]["last_error"] or "All connection attempts failed" in cols_after_fail[0]["last_error"]

        onboard = admin_c.get("/api/cloud/me/collector-onboarding").json()
        assert onboard["collectors"][0]["status"] == "wx_cli_error"
        assert onboard["collectors"][0]["last_error"] != ""

        src_status = admin_c.get(f"/api/v2/source/status?account_id={CLOUD_SHARED_ACCOUNT_ID}").json()
        assert src_status["ready"] is False
        assert src_status["warning_level"] != "none"


def test_collector_daemon_self_heals_by_spawning_local_wx_cli_with_account_fallback(tmp_path: Path):
    app = _make_cloud_app(tmp_path)
    port = _free_tcp_port()
    now_ts = int(time.time())
    pid_track = tmp_path / "spawned_wx.pid"

    # Mock wx-cli executable that FAILS when `--account` is passed (simulating xwechat_files `wxid_..._1a2b` mismatch)
    # and SUCCEEDS when started without `--account`, serving real sessions & messages on `127.0.0.1:<port>`.
    fake_wx_cli = tmp_path / "fake-wx-cli"
    fake_wx_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "from urllib.parse import urlparse, parse_qs\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['server', 'stop']:\n"
        "    raise SystemExit(0)\n"
        "if '--account' in args:\n"
        "    sys.stderr.write('error: account directory not matched for bare wxid\\n')\n"
        "    raise SystemExit(1)\n"
        "port = int(args[args.index('--port') + 1])\n"
        f"open({str(pid_track)!r}, 'w').write(str(os.getpid()))\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_POST(self):\n"
        "        self.send_response(202); self.send_header('Content-Type','application/json'); self.end_headers()\n"
        "        self.wfile.write(b'{\"generation\":1,\"refresh_state\":\"queued\"}')\n"
        "    def do_GET(self):\n"
        "        u = urlparse(self.path)\n"
        "        if u.path == '/api/v1/health':\n"
        "            body = {'ready': True, 'worker_id': 'w1', 'cli_version': '0.7.4+wechat-agent.2',\n"
        "                    'current_account': {'wxid': 'wxid_aiy75c1qgjcl22', 'name': 'Danil77'},\n"
        "                    'metadata': {'contract':'wechat-agent-source-v1','patch_id':'wechat-agent.2',\n"
        "                                 'mode':'decrypted_cache','generation':1,'resolver_generation':1,\n"
        "                                 'refreshed_at':'2026-12-22T14:15:00Z','refresh_state':'ready'}}\n"
        "        elif u.path in ('/api/v1/identity/contacts', '/api/v1/contacts'):\n"
        "            body = {'items': [{'user_name':'wxid_yuntu_sales','remark':{'value':'云途阿杰','state':'known'},'nickname':{'value':'Ajie','state':'known'}}],\n"
        "                    'paging':{'limit':200,'offset':0,'returned':1,'has_more':False,'total':1},\n"
        "                    'stats':{'scanned':1,'skipped':0,'shard_warnings':[]}}\n"
        "        elif u.path == '/api/v1/identity/groups':\n"
        "            self.send_response(500); self.send_header('Content-Type','application/json'); self.end_headers()\n"
        "            self.wfile.write(b'{\"error\":\"group_metadata_read_failed\"}'); return\n"
        "        elif u.path == '/api/v1/sessions':\n"
        "            body = {'items': [{'username':'56994524217@chatroom','display_name':'Temu&云途货运半托欧海沟通群'}],\n"
        "                    'paging':{'limit':200,'offset':0,'returned':1,'has_more':False,'total':1},\n"
        "                    'stats':{'scanned':1,'skipped':0,'shard_warnings':[]}}\n"
        "        elif u.path == '/api/v1/messages':\n"
        f"            body = {{'items': [{{'sort_seq':1,'server_id':88001,'msg_type':1,'sub_type':0,'sender':'wxid_yuntu_sales','talker':'56994524217@chatroom','create_time':{now_ts - 120},'content':{{'Text':'欧区海运普船下周二截单报价已更新'}},'status':2}}],\n"
        "                    'paging':{'limit':200,'offset':0,'returned':1,'has_more':False,'total':1},\n"
        "                    'stats':{'scanned':1,'skipped':0,'shard_warnings':[]}}\n"
        "        else:\n"
        "            self.send_response(404); self.end_headers(); return\n"
        "        raw = json.dumps(body).encode('utf-8')\n"
        "        self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(raw)\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
        encoding="utf-8",
    )
    fake_wx_cli.chmod(0o755)

    try:
        with TestClient(app) as anon:
            admin_c = _login_client(app, "admin", "admin_password_123")
            bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
            col_tok = anon.post(
                "/api/collector/v1/bind",
                json={"bind_token": bind_tok, "collector_wxid": "wxid_aiy75c1qgjcl22", "wechat_nickname": "Danil77"},
            ).json()["collector_token"]

            cfg = CollectorConfig(
                cloud_base_url="http://testserver",
                collector_token=col_tok,
                expected_wxid="wxid_aiy75c1qgjcl22",
                wx_cli_base_url=f"http://127.0.0.1:{port}",
                wx_cli_bin=fake_wx_cli,
                state_db_path=tmp_path / "collector_state.sqlite3",
                wechat_version="4.2.1",
                initial_lookback_days=30,
            )
            daemon = CollectorDaemon(cfg, cloud_transport=httpx.ASGITransport(app=app))
            cycle = asyncio.run(daemon.run_sync_cycle())
            assert cycle["status"] == "ok", cycle
            assert cycle["pushed_messages"] == 1

            cols = admin_c.get("/api/cloud/admin/collectors").json()["items"]
            assert cols[0]["status"] == "online"
            assert cols[0]["pushed_today_count"] == 1
            assert cols[0].get("last_error", "") == ""
    finally:
        if pid_track.is_file():
            try:
                os.kill(int(pid_track.read_text().strip()), 9)
            except Exception:
                pass


def test_wechat_421_groups_500_failed_refresh_openim_and_per_conversation_fault_isolation(tmp_path: Path):
    app = _make_cloud_app(tmp_path)
    now_ts = int(time.time())
    old_ts = now_ts - 240 * 86400
    recent_ts = now_ts - 1800

    # Build a 4,000-message chatroom where first 3,850 are 120 days old and last 150 are 30 mins ago
    big_chat_msgs = [
        {
            "sort_seq": i + 1,
            "server_id": 500000 + i + 1,
            "msg_type": 1,
            "sub_type": 0,
            "sender": "wxid_shunyi_peer",
            "talker": "43510658287@chatroom",
            "create_time": old_ts + i if i < 3850 else recent_ts + (i - 3850),
            "content": {"Text": f"顺易欧区海运拼箱询价批次 #{i + 1} 50箱发德国仓"},
            "status": 2,
            "sender_display_name": "顺易王经理 (wxid_shunyi_peer)",
        }
        for i in range(4000)
    ]

    msg_call_counts: dict[str, int] = {}
    refresh_failed = {"value": False}

    def wechat_421_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/identity/refresh":
            refresh_failed["value"] = True
            return httpx.Response(202, json={"generation": 0, "refresh_state": "queued"})
        if path == "/api/v1/health":
            # Simulate refresh failing on WeChat 4.2.1 (`ready: False, refresh_state: "failed"`) while DB from startup is valid!
            r_state = "failed" if refresh_failed["value"] else "ready"
            return httpx.Response(
                200,
                json={
                    "ready": not refresh_failed["value"],
                    "worker_id": "w_421",
                    "cli_version": "0.7.4+wechat-agent.2",
                    "current_account": {"wxid": "wxid_aiy75c1qgjcl22", "name": "Danil77"},
                    "metadata": {
                        "contract": "wechat-agent-source-v1",
                        "patch_id": "wechat-agent.2",
                        "mode": "decrypted_cache",
                        "generation": 0,
                        "resolver_generation": 0,
                        "refreshed_at": "2026-12-22T12:00:00Z",
                        "refresh_state": r_state,
                    },
                },
            )
        if path == "/api/v1/identity/contacts":
            # Because refresh_state == "failed", identity/contacts returns HTTP 500 metadata_refresh_not_ready!
            return httpx.Response(500, json={"error": "metadata_refresh_not_ready"})
        if path == "/api/v1/contacts":
            # Note: @openim contact is intentionally absent from `contact` table, testing session display_name enrichment!
            items = [
                {"user_name": "wxid_shunyi_peer", "remark": "", "nick_name": ""},
            ]
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "paging": {"limit": 200, "offset": 0, "returned": len(items), "has_more": False, "total": len(items)},
                    "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/identity/groups":
            # WeChat 4.2.1 missing/changed chat_room schema returns HTTP 500!
            return httpx.Response(500, json={"error": "group_metadata_read_failed"})
        if path == "/api/v1/sessions":
            items = [
                {"username": "gh_3dfda90e39d6", "display_name": "微信支付"},
                {"username": "filehelper", "display_name": "文件传输助手"},
                {"username": "wxid_corrupted_shard", "display_name": "损坏分片会话"},
                {"username": "25984981743030503@openim", "display_name": "曾依童"},
                {"username": "43510658287@chatroom", "display_name": "顺易-TEMU头程海运资源对接群"},
            ]
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "paging": {"limit": 200, "offset": 0, "returned": len(items), "has_more": False, "total": len(items)},
                    "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/messages":
            contact = request.url.params.get("contact", "")
            msg_call_counts[contact] = msg_call_counts.get(contact, 0) + 1
            if contact == "wxid_corrupted_shard":
                return httpx.Response(500, json={"error": "message_shard_corrupt"})
            offset = int(request.url.params.get("offset", "0"))
            limit = int(request.url.params.get("limit", "200"))
            if contact == "25984981743030503@openim":
                # Only outgoing message from Danil77 (`wxid_aiy75c1qgjcl22`) + millisecond timestamp edge case!
                all_m = [
                    {
                        "sort_seq": 1,
                        "server_id": 770001,
                        "msg_type": 1,
                        "sub_type": 0,
                        "sender": "wxid_aiy75c1qgjcl22",
                        "talker": "25984981743030503@openim",
                        "create_time": (recent_ts + 10) * 1000,
                        "content": {"Text": "这票欧区英国BHX4海运30箱麻烦看下舱位和报价"},
                        "status": 2,
                    }
                ]
            elif contact == "43510658287@chatroom":
                all_m = big_chat_msgs
            else:
                all_m = []
            sliced = all_m[offset : offset + limit]
            return httpx.Response(
                200,
                json={
                    "items": sliced,
                    "paging": {
                        "limit": limit,
                        "offset": offset,
                        "returned": len(sliced),
                        "has_more": (offset + len(sliced)) < len(all_m),
                        "total": len(all_m),
                    },
                    "stats": {"scanned": len(sliced), "skipped": 0, "shard_warnings": []},
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    with TestClient(app) as anon:
        admin_c = _login_client(app, "admin", "admin_password_123")
        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        col_tok = anon.post(
            "/api/collector/v1/bind",
            json={"bind_token": bind_tok, "collector_wxid": "wxid_aiy75c1qgjcl22", "wechat_nickname": "Danil77"},
        ).json()["collector_token"]

        cfg = CollectorConfig(
            cloud_base_url="http://testserver",
            collector_token=col_tok,
            expected_wxid="wxid_aiy75c1qgjcl22",
            wx_cli_base_url="http://127.0.0.1:9100",
            state_db_path=tmp_path / "collector_state.sqlite3",
            wechat_version="4.2.1",
            initial_lookback_days=30,
        )
        daemon = CollectorDaemon(
            cfg,
            cloud_transport=httpx.ASGITransport(app=app),
            wx_transport=httpx.MockTransport(wechat_421_handler),
        )
        res = asyncio.run(daemon.run_sync_cycle())
        assert res["status"] == "partial_success", res
        # 150 recent messages from 43510658287@chatroom + 1 recent message from 25984981743030503@openim = 151!
        assert res["pushed_messages"] == 151
        assert res["failed_conversations"] == 1

        # Official account & filehelper were never polled for messages
        assert "gh_3dfda90e39d6" not in msg_call_counts
        assert "filehelper" not in msg_call_counts

        # O(log N) binary offset jump scanned 4,000-msg chat in <= 8 HTTP calls instead of 20 sequential pages!
        assert msg_call_counts["43510658287@chatroom"] <= 8

        # Both `曾依童` (@openim) and `顺易王经理` (enriched from sender_display_name despite empty contact table row) appear in 联系人身份!
        directory = admin_c.get(f"/api/v2/contacts/directory?account_id={CLOUD_SHARED_ACCOUNT_ID}&scope=mine").json()
        by_id = {item["contact_id"]: item for item in directory["items"]}
        assert "25984981743030503@openim" in by_id
        assert by_id["25984981743030503@openim"]["display_name"] == "曾依童"
        assert "wxid_shunyi_peer" in by_id
        assert by_id["wxid_shunyi_peer"]["display_name"] == "顺易王经理"


def test_rebind_resets_local_state_db_cursors_and_install_sh_uses_direct_terminal_launch(tmp_path: Path):
    app = _make_cloud_app(tmp_path)
    now_ts = int(time.time())

    def simple_wx_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(
                200,
                json={
                    "ready": True,
                    "worker_id": "w1",
                    "cli_version": "0.7.4+wechat-agent.2",
                    "current_account": {"wxid": "wxid_aiy75c1qgjcl22", "name": "Danil77"},
                },
            )
        if path in ("/api/v1/identity/contacts", "/api/v1/contacts"):
            return httpx.Response(
                200,
                json={
                    "items": [{"user_name": "wxid_peer_1", "remark": "客户林总", "nick_name": "Lin"}],
                    "paging": {"limit": 200, "offset": 0, "returned": 1, "has_more": False, "total": 1},
                    "stats": {"scanned": 1, "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/identity/groups":
            return httpx.Response(404, json={"error": "not_found"})
        if path == "/api/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "items": [{"username": "wxid_peer_1", "display_name": "客户林总"}],
                    "paging": {"limit": 200, "offset": 0, "returned": 1, "has_more": False, "total": 1},
                    "stats": {"scanned": 1, "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/messages":
            offset = int(request.url.params.get("offset", "0"))
            all_m = [
                {
                    "sort_seq": 1,
                    "server_id": 61001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_peer_1",
                    "talker": "wxid_peer_1",
                    "create_time": now_ts - 60,
                    "content": {"Text": "德国FRA海运20箱报价请发我"},
                    "status": 2,
                }
            ]
            sliced = all_m[offset : offset + 200]
            return httpx.Response(
                200,
                json={
                    "items": sliced,
                    "paging": {"limit": 200, "offset": offset, "returned": len(sliced), "has_more": False, "total": len(all_m)},
                    "stats": {"scanned": len(sliced), "skipped": 0, "shard_warnings": []},
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    with TestClient(app) as anon:
        admin_c = _login_client(app, "admin", "admin_password_123")
        bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        cfg_path = tmp_path / "collector_home" / "config.json"
        fake_bin = tmp_path / "wx-cli"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)

        # First bind & first sync
        asyncio.run(
            async_bind_collector(
                config_path=cfg_path,
                cloud_base_url="http://testserver",
                bind_token=bind_tok,
                selected_wxid="wxid_aiy75c1qgjcl22",
                selected_nickname="Danil77",
                wx_cli_bin=fake_bin,
                wechat_version="4.2.1",
                cloud_transport=httpx.ASGITransport(app=app),
            )
        )
        loaded_cfg = load_collector_config(cfg_path)
        assert loaded_cfg.wx_cli_bin == fake_bin

        d1 = CollectorDaemon(
            loaded_cfg,
            cloud_transport=httpx.ASGITransport(app=app),
            wx_transport=httpx.MockTransport(simple_wx_handler),
        )
        r1 = asyncio.run(d1.run_sync_cycle())
        assert r1["pushed_messages"] == 1

        # Admin unbinds & wipes cloud DB via Web UI (local Mac still has collector_state.sqlite3!)
        assert admin_c.delete("/api/cloud/admin/collectors/wxid_aiy75c1qgjcl22").status_code == 200
        assert admin_c.get(f"/api/v2/contacts/directory?account_id={CLOUD_SHARED_ACCOUNT_ID}&scope=mine").json()["items"] == []

        # User re-runs bind on same Mac -> MUST automatically reset collector_state.sqlite3 so messages re-sync!
        asyncio.run(
            async_bind_collector(
                config_path=cfg_path,
                cloud_base_url="http://testserver",
                bind_token=bind_tok,
                selected_wxid="wxid_aiy75c1qgjcl22",
                selected_nickname="Danil77",
                wx_cli_bin=fake_bin,
                wechat_version="4.2.1",
                cloud_transport=httpx.ASGITransport(app=app),
            )
        )
        d2 = CollectorDaemon(
            load_collector_config(cfg_path),
            cloud_transport=httpx.ASGITransport(app=app),
            wx_transport=httpx.MockTransport(simple_wx_handler),
        )
        r2 = asyncio.run(d2.run_sync_cycle())
        assert r2["pushed_messages"] == 1
        assert len(admin_c.get(f"/api/v2/contacts/directory?account_id={CLOUD_SHARED_ACCOUNT_ID}&scope=mine").json()["items"]) == 1

        # Verify install.sh syntax & direct terminal wx-cli launch (no conflicting com.temucrm.wx-cli-serve.plist launchctl load)
        install_sh = anon.get(f"/api/collector/v1/install.sh?token={bind_tok}").text
        syntax_chk = subprocess.run(["bash", "-n"], input=install_sh, text=True, capture_output=True)
        assert syntax_chk.returncode == 0, syntax_chk.stderr
        assert install_sh.index('test -f "${BUNDLE_DIR}/src/wechat_agent/collector_daemon/cli.py"') < install_sh.index(
            'mv "${RUNTIME_DIR}/src/wechat_agent" "${BUNDLE_DIR}/previous"'
        )
        assert '--cacert "${CA_FILE}"' in install_sh and '--ca-cert "${CA_FILE}"' in install_sh
        assert "nohup" in install_sh
        assert 'launchctl load -w "${WX_PLIST}"' not in install_sh
