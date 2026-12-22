"""TDD suite for Milestone M4 Task 9:
Mac pure-text collector daemon (`wechat_agent.collector_daemon`), local SQLite cursor &
blacklist resync engine, personal-WeChat 409 circuit breaker, WeChat 4.2+ helper, and LaunchAgent installer.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import subprocess
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.blacklist import add_to_cloud_blacklist, remove_from_cloud_blacklist
from wechat_agent.cloud.ingest import register_or_update_collector
from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from wechat_agent.config import Settings
from wechat_agent.storage.db import open_existing_db

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_mock_wx_cli_app(state: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(
                200,
                json={
                    "ready": True,
                    "worker_id": "w_mac_1",
                    "cli_version": "0.7.4+wechat-agent.2",
                    "current_account": {"wxid": state["active_wxid"], "name": "小张工作号"},
                },
            )
        if path in ("/api/v1/identity/contacts", "/api/v1/contacts"):
            items = state["contacts"]
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "paging": {"limit": 500, "offset": 0, "returned": len(items), "has_more": False, "total": len(items)},
                    "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/sessions":
            items = state["sessions"]
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "paging": {"limit": 500, "offset": 0, "returned": len(items), "has_more": False, "total": len(items)},
                    "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/identity/groups":
            items = state.get("groups", [])
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "paging": {"limit": 500, "offset": 0, "returned": len(items), "has_more": False, "total": len(items)},
                    "stats": {"scanned": len(items), "skipped": 0, "shard_warnings": []},
                },
            )
        if path == "/api/v1/messages":
            contact = request.url.params.get("contact", "")
            offset = int(request.url.params.get("offset", "0"))
            limit = int(request.url.params.get("limit", "200"))
            all_msgs = state["messages_by_chat"].get(contact, [])
            sliced = all_msgs[offset : offset + limit]
            has_more = (offset + len(sliced)) < len(all_msgs)
            return httpx.Response(
                200,
                json={
                    "items": sliced,
                    "paging": {
                        "limit": limit,
                        "offset": offset,
                        "returned": len(sliced),
                        "has_more": has_more,
                        "total": len(all_msgs),
                    },
                    "stats": {"scanned": len(sliced), "skipped": 0, "shard_warnings": []},
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    return httpx.MockTransport(handler)


def test_mac_collector_daemon_pure_text_push_blacklist_resync_and_personal_wx_circuit_breaker(tmp_path: Path):
    from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon

    cloud_dir = tmp_path / "cloud_data"
    app = create_app(Settings(data_dir=cloud_dir, run_mode="cloud"), Services(auto_run=False))
    with TestClient(app):
        pass

    with closing(open_existing_db(app.state.database_path)) as conn:
        _, raw_token = register_or_update_collector(
            conn,
            collector_wxid="wxid_work_zhang",
            display_name="欧区小张",
            default_region="eu",
            rotate_token=True,
        )
    assert raw_token is not None

    now_ts = int(time.time())
    old_90d_ts = now_ts - 90 * 86400
    recent_5d_ts = now_ts - 5 * 86400

    wx_state = {
        "active_wxid": "wxid_work_zhang",
        "contacts": [
            {"user_name": "wxid_merchant_a", "remark": "蓝禾王总", "nick_name": "Wang"},
            {"user_name": "wxid_family_mom", "remark": "老妈", "nick_name": "Mom"},
            {"user_name": "wxid_unblock_later", "remark": "误拉黑李总", "nick_name": "Li"},
            {"user_name": "room_lanhe@chatroom", "remark": "蓝禾欧区头程群", "nick_name": "蓝禾欧区头程群"},
        ],
        "sessions": [
            {"username": "wxid_merchant_a", "display_name": "蓝禾王总"},
            {"username": "wxid_family_mom", "display_name": "老妈"},
            {"username": "wxid_unblock_later", "display_name": "误拉黑李总"},
            {"username": "room_lanhe@chatroom", "display_name": "蓝禾欧区头程群"},
        ],
        "messages_by_chat": {
            "wxid_merchant_a": [
                {
                    "sort_seq": 1,
                    "server_id": 1001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_merchant_a",
                    "talker": "wxid_merchant_a",
                    "create_time": old_90d_ts,
                    "content": {"Text": "90天前的老消息不应首扫入库"},
                    "status": 0,
                },
                {
                    "sort_seq": 2,
                    "server_id": 1002,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_merchant_a",
                    "talker": "wxid_merchant_a",
                    "create_time": recent_5d_ts,
                    "content": {"Text": "德国DTM2卡航45箱除湿器麻烦报个价"},
                    "status": 0,
                },
                {
                    "sort_seq": 3,
                    "server_id": 1003,
                    "msg_type": 49,
                    "sub_type": 6,
                    "sender": "wxid_merchant_a",
                    "talker": "wxid_merchant_a",
                    "create_time": recent_5d_ts + 60,
                    "content": {"File": {"title": "/Users/wang/Desktop/德国45箱箱单发票.xlsx"}},
                    "status": 0,
                },
                {
                    "sort_seq": 4,
                    "server_id": 1004,
                    "msg_type": 3,
                    "sub_type": 0,
                    "sender": "wxid_merchant_a",
                    "talker": "wxid_merchant_a",
                    "create_time": recent_5d_ts + 120,
                    "content": {},
                    "status": 0,
                },
            ],
            "wxid_family_mom": [
                {
                    "sort_seq": 1,
                    "server_id": 2001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_family_mom",
                    "talker": "wxid_family_mom",
                    "create_time": recent_5d_ts,
                    "content": {"Text": "今晚回家吃饭"},
                    "status": 0,
                },
            ],
            "wxid_unblock_later": [
                {
                    "sort_seq": 1,
                    "server_id": 3001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_unblock_later",
                    "talker": "wxid_unblock_later",
                    "create_time": recent_5d_ts,
                    "content": {"Text": "英国海运整柜下周出货"},
                    "status": 0,
                },
            ],
            "room_lanhe@chatroom": [
                {
                    "sort_seq": 1,
                    "server_id": 4001,
                    "msg_type": 1,
                    "sub_type": 0,
                    "sender": "wxid_merchant_a",
                    "talker": "room_lanhe@chatroom",
                    "create_time": recent_5d_ts + 180,
                    "content": {"Text": "单号已出 EU-FH261218000099"},
                    "status": 0,
                },
            ],
        },
    }

    # Pre-seed local_blacklist.txt AND one cloud-side blacklist entry that will later be unblocked
    local_bl = tmp_path / "local_blacklist.txt"
    local_bl.write_text("# 个人亲属不上传\nwxid_family_mom\n", encoding="utf-8")

    with closing(open_existing_db(app.state.database_path)) as conn:
        added_bl = add_to_cloud_blacklist(
            conn,
            target_type="contact",
            target_id="wxid_unblock_later",
            match_name="误拉黑李总",
            reason="误操作",
            actor="admin",
        )
        unblock_entry_id = added_bl["entry"]["entry_id"]

    cfg = CollectorConfig(
        cloud_base_url="https://cloud.example.invalid",
        collector_token=raw_token,
        wx_cli_base_url="http://127.0.0.1:9100",
        state_db_path=tmp_path / "collector_state.sqlite3",
        local_blacklist_path=local_bl,
        wechat_version="4.2.1.12",
        initial_lookback_days=30,
    )

    async def run_scenario():
        cloud_transport = httpx.ASGITransport(app=app)
        wx_transport = _make_mock_wx_cli_app(wx_state)
        daemon = CollectorDaemon(
            cfg,
            cloud_transport=cloud_transport,
            wx_transport=wx_transport,
        )

        # Cycle 1: registers local_blacklist.txt BEFORE sync, skips mom & wxid_unblock_later, skips 90d msg, pushes pure text + [文件] + [图片]
        r1 = await daemon.run_sync_cycle()
        assert r1["status"] == "ok"
        assert r1["pushed_messages"] == 4  # 3 recent private msgs of merchant_a + 1 group msg

        # Cycle 2 (idempotent): no new messages -> 0 pushed
        r2 = await daemon.run_sync_cycle()
        assert r2["status"] == "ok"
        assert r2["pushed_messages"] == 0

        # Verify cloud DB contents after Cycle 1 & 2
        with closing(open_existing_db(app.state.database_path, readonly=True)) as conn:
            mom_msgs = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE account_id = ? AND body LIKE '%回家吃饭%'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()[0]
            assert mom_msgs == 0

            old_msgs = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE account_id = ? AND body LIKE '%90天前%'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()[0]
            assert old_msgs == 0

            bodies = [
                r["body"]
                for r in conn.execute(
                    "SELECT body FROM messages WHERE account_id = ? ORDER BY sent_at ASC",
                    (CLOUD_SHARED_ACCOUNT_ID,),
                ).fetchall()
            ]
            assert "德国DTM2卡航45箱除湿器麻烦报个价" in bodies
            assert "[文件: 德国45箱箱单发票.xlsx]" in bodies
            assert "[图片]" in bodies
            assert "单号已出 EU-FH261218000099" in bodies

        # Admin unblocks `wxid_unblock_later` -> creates pending_resync_targets -> Cycle 3 resets local cursor, backfills & acks!
        with closing(open_existing_db(app.state.database_path)) as conn:
            remove_from_cloud_blacklist(conn, unblock_entry_id, actor="admin")

        r3 = await daemon.run_sync_cycle()
        assert r3["status"] == "ok"
        assert r3["pushed_messages"] == 1
        assert r3["acked_resync_tasks"] == 1

        with closing(open_existing_db(app.state.database_path, readonly=True)) as conn:
            backfilled = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE account_id = ? AND body LIKE '%英国海运整柜%'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()[0]
            assert backfilled == 1
            pending_cnt = conn.execute(
                "SELECT COUNT(*) FROM collector_resync_tasks WHERE status = 'pending'"
            ).fetchone()[0]
            assert pending_cnt == 0

        # Colleague switches Mac desktop WeChat to personal account -> 409 circuit breaker trips immediately!
        wx_state["active_wxid"] = "wxid_personal_life_999"
        wx_state["messages_by_chat"]["wxid_merchant_a"].append(
            {
                "sort_seq": 99,
                "server_id": 9999,
                "msg_type": 1,
                "sub_type": 0,
                "sender": "wxid_personal_life_999",
                "talker": "wxid_merchant_a",
                "create_time": now_ts,
                "content": {"Text": "私人微信号消息绝不能上传"},
                "status": 0,
            }
        )
        r4 = await daemon.run_sync_cycle()
        assert r4["status"] == "paused_account_mismatch"
        assert r4["pushed_messages"] == 0

        with closing(open_existing_db(app.state.database_path, readonly=True)) as conn:
            leaked = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE account_id = ? AND body LIKE '%私人微信号%'",
                (CLOUD_SHARED_ACCOUNT_ID,),
            ).fetchone()[0]
            assert leaked == 0

    asyncio.run(run_scenario())


def test_wx_key_macos_42_version_compatibility_and_installer_script_syntax(tmp_path: Path):
    helper_path = REPO_ROOT / "scripts/wx_key_macos_42.py"
    assert helper_path.is_file(), f"Missing {helper_path}"
    spec = importlib.util.spec_from_file_location("wx_key_macos_42", helper_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.is_supported_macos_wechat_version("4.1.7") is True
    assert mod.is_supported_macos_wechat_version("4.2.1.12") is True
    assert mod.is_supported_macos_wechat_version("4.2.6.0") is True
    assert mod.is_supported_macos_wechat_version("4.1.6") is False
    assert mod.is_supported_macos_wechat_version("3.8.5") is False

    # Verify idempotent source guard relaxation for fresh 4.2.x wx-cli builds
    sample_rs = tmp_path / "crates/wx-key/src/version_guard.rs"
    sample_rs.parent.mkdir(parents=True)
    sample_rs.write_text(
        'fn check(v: &str) -> bool { v.starts_with("4.1.7") || v.starts_with("4.1.8") }\n',
        encoding="utf-8",
    )
    patched_files = mod.relax_wx_cli_version_whitelist(tmp_path)
    assert patched_files == 1
    updated_rs = sample_rs.read_text(encoding="utf-8")
    assert 'v.starts_with("4.2.")' in updated_rs
    # Second run is idempotent
    assert mod.relax_wx_cli_version_whitelist(tmp_path) == 0

    install_sh = REPO_ROOT / "scripts/install-mac-collector.sh"
    assert install_sh.is_file(), f"Missing {install_sh}"
    subprocess.run(["bash", "-n", str(install_sh)], check=True)
    sh_text = install_sh.read_text(encoding="utf-8")
    assert "LaunchAgents" in sh_text
    assert "wechat-collector" in sh_text
