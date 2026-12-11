"""TDD suite for Local Edition final gaps: live media attachments, configurable auto-sync & manual cooldown,
targeted pre-refresh wx-cli pull, EU-FH order search, purged contact unblock, and last_sync_at chronological sync."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import parse_qs, quote, urlparse

import pytest

from tests.factories import seed_case
from wechat_agent.source.adapter import SourceError, WXCLIAdapter
from wechat_agent.source.contracts import CapabilityReport, MessageRecord, SourcePage
from wechat_agent.source.probe import SourceConfig
from wechat_agent.source.repository import archive_page
from wechat_agent.source.wx_cli import parse_message
from wechat_agent.storage.db import open_db
from wechat_agent.v2.auto_pipeline import AutoPipelineCoordinator
from wechat_agent.v2.company_links import link_company_member


@pytest.fixture
def media_wx_server():
    """Spin up a lightweight loopback mock of wx-cli /api/v1/health + /api/v1/media."""
    calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            calls.append({"path": parsed.path, "query": qs, "auth": self.headers.get("Authorization")})
            if parsed.path == "/api/v1/health":
                body = json.dumps({
                    "ready": True,
                    "worker_id": "w-media",
                    "cli_version": "0.7.4+wechat-agent.2",
                    "current_account": {"wxid": "acct-1", "name": "Me"},
                    "metadata": {
                        "contract": "wechat-agent-source-v1",
                        "patch_id": "wechat-agent.2",
                        "mode": "sqlcipher",
                        "generation": 1,
                        "resolver_generation": 1,
                        "refreshed_at": "2026-12-11T00:00:00Z",
                        "refresh_state": "ready",
                    },
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/v1/media":
                fmt = qs.get("format", [None])[0]
                if fmt is not None and fmt not in {"ogg", "mp3"}:
                    err = json.dumps({"error": f"unsupported media format: {fmt}"}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                server_id = int(qs["server_id"][0])
                if server_id == 1001:
                    payload = b"\xff\xd8\xff\xe0FAKE_JPEG_BYTES"
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("x-wechat-media-quality", "original")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if server_id == 1002:
                    payload = b"PK\x03\x04FAKE_XLSX_PACKING_LIST"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if server_id == 1003:
                    payload = b"ID3_FAKE_VOICE_MP3" if fmt == "mp3" else b"OggS_FAKE_VOICE_OGG"
                    ctype = "audio/mpeg" if fmt == "mp3" else "audio/ogg"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", calls
    finally:
        server.shutdown()
        server.server_close()


def test_timeline_and_attachments_stream_live_wx_cli_media_with_filename_and_format(client, tmp_path, media_wx_server):
    base_url, calls = media_wx_server
    cfg_path = tmp_path / "source.json"
    cfg_path.write_text(
        json.dumps({"base_url": base_url, "expected_account_id": "acct-1"}),
        encoding="utf-8",
    )
    client.app.state.settings = replace(client.app.state.settings, source_config=cfg_path)

    img_rec = parse_message(
        {
            "sort_seq": 101,
            "server_id": 1001,
            "msg_type": 3,
            "sub_type": 0,
            "sender": "merchant-a",
            "talker": "merchant-a",
            "create_time": 1765400001,
            "content": {"Image": {"md5": "abc"}},
            "status": 2,
        },
        "acct-1",
    )
    file_rec = parse_message(
        {
            "sort_seq": 102,
            "server_id": 1002,
            "msg_type": 49,
            "sub_type": 6,
            "sender": "merchant-a",
            "talker": "merchant-a",
            "create_time": 1765400002,
            "content": {"File": {"title": "欧洲电池海运箱单-2026.xlsx"}},
            "status": 2,
        },
        "acct-1",
    )
    voice_rec = parse_message(
        {
            "sort_seq": 103,
            "server_id": 1003,
            "msg_type": 34,
            "sub_type": 0,
            "sender": "merchant-a",
            "talker": "group-1@chatroom",
            "create_time": 1765400003,
            "content": {"Voice": {"length_ms": 4200}},
            "status": 2,
        },
        "acct-1",
    )

    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)
        archive_page(
            conn,
            SourcePage(
                account_id="acct-1",
                conversation_id="merchant-a",
                conversation_kind="private",
                records=[img_rec, file_rec],
                next_cursor=None,
                complete=True,
            ),
        )
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acct-1', 'group-1@chatroom', 'group', '欧洲专线群') ON CONFLICT DO NOTHING"
        )
        conn.execute(
            "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acct-1', 'group-1@chatroom', 'merchant-a') ON CONFLICT DO NOTHING"
        )
        conn.commit()
        archive_page(
            conn,
            SourcePage(
                account_id="acct-1",
                conversation_id="group-1@chatroom",
                conversation_kind="group",
                records=[voice_rec],
                next_cursor=None,
                complete=True,
            ),
        )

    tl_resp = client.get("/api/contacts/merchant-a/messages", params={"account_id": "acct-1", "page_size": 50})
    assert tl_resp.status_code == 200
    items_by_id = {item["message_id"]: item for item in tl_resp.json()["items"]}

    img_att = items_by_id[img_rec.message_id]["attachments"][0]
    assert img_att["downloadable"] is True
    assert img_att["previewable"] is True
    assert img_att["media_kind"] == "image"

    file_att = items_by_id[file_rec.message_id]["attachments"][0]
    assert file_att["downloadable"] is True
    assert file_att["previewable"] is False
    assert file_att["media_kind"] == "file"
    assert file_att["filename"] == "欧洲电池海运箱单-2026.xlsx"

    voice_att = items_by_id[voice_rec.message_id]["attachments"][0]
    assert voice_att["downloadable"] is True
    assert voice_att["previewable"] is True
    assert voice_att["media_kind"] == "voice"

    # 1) Inline image preview omits unsupported format param and serves inline JPEG
    r_img = client.get(
        f"/api/attachments/{quote(img_att['id'], safe='')}",
        params={"account_id": "acct-1", "inline": "1"},
    )
    assert r_img.status_code == 200
    assert r_img.content == b"\xff\xd8\xff\xe0FAKE_JPEG_BYTES"
    assert r_img.headers["content-type"].startswith("image/jpeg")
    assert r_img.headers["content-disposition"].startswith("inline;")
    assert "format" not in calls[-1]["query"]

    # 2) File download preserves real UTF-8 filename in attachment Content-Disposition
    r_file = client.get(
        f"/api/attachments/{quote(file_att['id'], safe='')}",
        params={"account_id": "acct-1"},
    )
    assert r_file.status_code == 200
    assert r_file.content == b"PK\x03\x04FAKE_XLSX_PACKING_LIST"
    assert r_file.headers["content-disposition"].startswith("attachment;")
    assert quote("欧洲电池海运箱单-2026.xlsx", safe="") in r_file.headers["content-disposition"]

    # 3) Voice playback passes format=mp3 and decodes @chatroom talker properly
    r_voice = client.get(
        f"/api/attachments/{quote(voice_att['id'], safe='')}",
        params={"account_id": "acct-1", "inline": "1", "format": "mp3"},
    )
    assert r_voice.status_code == 200
    assert r_voice.content == b"ID3_FAKE_VOICE_MP3"
    assert r_voice.headers["content-type"].startswith("audio/mpeg")
    assert calls[-1]["query"]["talker"] == ["group-1@chatroom"]
    assert calls[-1]["query"]["format"] == ["mp3"]


async def test_wx_cli_adapter_fetch_attachment_reads_live_media(media_wx_server):
    base_url, _ = media_wx_server
    cfg = SourceConfig(base_url=base_url, expected_account_id="acct-1")
    async with WXCLIAdapter(cfg) as adapter:
        fetched = await adapter.fetch_attachment("media:wx-cli:merchant-a:1001")
    assert fetched.state == "original"
    assert fetched.mime == "image/jpeg"
    assert fetched.content == b"\xff\xd8\xff\xe0FAKE_JPEG_BYTES"


def test_purged_contact_wipes_cached_attachment_files_and_blocks_media_endpoint(client, media_wx_server):
    base_url, _ = media_wx_server
    cfg_path = client.app.state.settings.data_dir / "source.json"
    cfg_path.write_text(
        json.dumps({"base_url": base_url, "expected_account_id": "acct-1"}),
        encoding="utf-8",
    )
    client.app.state.settings = replace(client.app.state.settings, source_config=cfg_path)

    att_dir = client.app.state.settings.data_dir / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    cached_file = att_dir / "private_secret.jpg"
    cached_file.write_bytes(b"SECRET_PRIVATE_PHOTO")

    rec = parse_message(
        {
            "sort_seq": 201,
            "server_id": 1001,
            "msg_type": 3,
            "sub_type": 0,
            "sender": "merchant-a",
            "talker": "merchant-a",
            "create_time": 1765400100,
            "content": {"Image": {"md5": "secret"}},
            "status": 2,
        },
        "acct-1",
    )
    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)
        archive_page(
            conn,
            SourcePage(
                account_id="acct-1",
                conversation_id="merchant-a",
                conversation_kind="private",
                records=[rec],
                next_cursor=None,
                complete=True,
            ),
        )
        conn.execute(
            "UPDATE attachments SET state='original', local_path=?, mime='image/jpeg' WHERE attachment_id=?",
            (str(cached_file), rec.attachment_ids[0]),
        )
        conn.commit()

    assert cached_file.is_file()
    purge_resp = client.post(
        "/api/v2/contacts/purge",
        json={"account_id": "acct-1", "contact_ids": ["merchant-a"], "confirm_phrase": "确认永久移除"},
    )
    assert purge_resp.status_code == 200
    assert not cached_file.exists()

    # Even if someone replays or forged an attachment table entry for a purged contact, /api/attachments returns 404
    with closing(open_db(client.app.state.database_path)) as conn:
        conn.execute(
            "INSERT INTO conversations(account_id, conversation_id, kind) VALUES ('acct-1', 'group-1', 'group') ON CONFLICT DO NOTHING"
        )
        conn.execute(
            """
            INSERT INTO messages(account_id, message_id, conversation_id, revision, sender_id, sent_at, kind, body, source_revision, raw_json)
            VALUES ('acct-1', 'wx-cli:merchant-a:1001', 'group-1', 1, NULL, '2026-12-11T00:00:00+00:00', 'system', 'sys', 'rev1', '{}')
            """
        )
        conn.execute(
            "INSERT INTO attachments(account_id, attachment_id, message_id) VALUES ('acct-1', 'media:wx-cli:merchant-a:1001', 'wx-cli:merchant-a:1001')"
        )
        conn.commit()

    blocked = client.get(
        f"/api/attachments/{quote('media:wx-cli:merchant-a:1001', safe='')}",
        params={"account_id": "acct-1"},
    )
    assert blocked.status_code == 404


def test_auto_pipeline_interval_floor_and_manual_sync_cooldown_even_when_paused(client):
    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)

    st0 = client.get("/api/v2/pipeline/auto-status", params={"account_id": "acct-1"}).json()
    assert st0["interval_minutes"] == 60
    assert st0["min_interval_minutes"] == 5
    assert st0["manual_cooldown_seconds"] == 30

    # Rejects fastest floor violation (< 5 minutes)
    bad = client.post(
        "/api/v2/pipeline/auto-config",
        json={"account_id": "acct-1", "interval_minutes": 2},
    )
    assert bad.status_code == 422

    # Saves valid interval (15 minutes) and pauses automatic background loop
    ok = client.post(
        "/api/v2/pipeline/auto-config",
        json={"account_id": "acct-1", "enabled": False, "interval_minutes": 15},
    )
    assert ok.status_code == 200
    data = ok.json()
    assert data["enabled"] is False
    assert data["interval_minutes"] == 15

    # Manual trigger ("立即同步") runs a one-off cycle even when background auto-sync is paused
    t1 = client.post(
        "/api/v2/pipeline/auto-tick",
        json={"account_id": "acct-1", "force": True, "manual": True},
    )
    assert t1.status_code == 200
    d1 = t1.json()
    assert d1["throttled"] is False

    # Wait briefly for fast cycle completion, then immediately click manual sync again within 30s cap
    coord = client.app.state.auto_pipeline
    coord._running = False
    t2 = client.post(
        "/api/v2/pipeline/auto-tick",
        json={"account_id": "acct-1", "force": True, "manual": True},
    )
    assert t2.status_code == 200
    d2 = t2.json()
    assert d2["throttled"] is True
    assert d2["manual_cooldown_remaining_seconds"] > 0


def test_single_merchant_refresh_pulls_latest_wx_cli_messages_and_degrades_when_offline(client, monkeypatch):
    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)

    class LiveMerchantSource:
        account_id = "acct-1"

        def __init__(self):
            self.refreshed = False

        async def refresh_metadata(self):
            self.refreshed = True

        async def check(self):
            return CapabilityReport(
                component="source",
                status="passed",
                facts={"sender_provenance_verified": True, "ready": True},
            )

        async def messages(self, conversation_id: str, cursor: str | None, limit: int) -> SourcePage:
            if conversation_id == "merchant-a":
                rec = MessageRecord(
                    account_id="acct-1",
                    conversation_id="merchant-a",
                    message_id="wx-cli:merchant-a:9901",
                    sender_id="merchant-a",
                    sent_at=datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc),
                    kind="text",
                    body="老板刚下好系统单了 EU-FH2612119901 帮忙安排装柜",
                    attachment_ids=[],
                    source_revision="rev-9901",
                    raw={"server_id": 9901, "talker": "merchant-a"},
                )
                return SourcePage(
                    account_id="acct-1",
                    conversation_id="merchant-a",
                    conversation_kind="private",
                    records=[rec],
                    next_cursor=None,
                    complete=True,
                )
            return SourcePage(
                account_id="acct-1",
                conversation_id=conversation_id,
                conversation_kind="group" if conversation_id.endswith("@chatroom") else "private",
                records=[],
                next_cursor=None,
                complete=True,
            )

    live_src = LiveMerchantSource()
    client.app.state.services.source = live_src

    seen_in_llm: list[bool] = []

    async def fake_llm_refresh(db_path, key, creds, *, force=True):
        with closing(open_db(db_path)) as conn:
            row = conn.execute(
                "SELECT 1 FROM messages WHERE account_id=? AND message_id='wx-cli:merchant-a:9901'",
                (key.account_id,),
            ).fetchone()
            seen_in_llm.append(row is not None)

    monkeypatch.setattr("wechat_agent.api.v2_workspace.refresh_merchant_card_short_conn", fake_llm_refresh)

    resp = client.post("/api/v2/merchants/merchant-a/refresh", json={"account_id": "acct-1", "force": True})
    assert resp.status_code == 200
    assert live_src.refreshed is True
    assert seen_in_llm == [True]
    card = resp.json()
    assert "EU-FH2612119901" in card["tracking_numbers"]
    assert card["stage"] == "备货中"

    # Offline fallback: if wx-cli raises SourceError, single-merchant refresh still succeeds cleanly
    class OfflineSource:
        account_id = "acct-1"

        async def refresh_metadata(self):
            raise SourceError("source_unreachable")

        async def check(self):
            return CapabilityReport(component="source", status="failed", gaps=["source_unreachable"])

    client.app.state.services.source = OfflineSource()
    resp_offline = client.post("/api/v2/merchants/merchant-a/refresh", json={"account_id": "acct-1", "force": True})
    assert resp_offline.status_code == 200


def test_merchant_cards_aggregate_cluster_eu_fh_orders_for_search(client):
    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)
        link_company_member(conn, "acct-1", "merchant-a", "merchant-b", role_label="单证", now="2026-12-10T00:00:00Z")
        conn.execute(
            """
            INSERT INTO merchant_demand_entries (
                entry_id, account_id, contact_id, event_date, category,
                summary, evidence_msg_ids, source, dedupe_key,
                order_no, channel, order_status, resolution_note, created_at
            ) VALUES (
                'de-cluster-order', 'acct-1', 'merchant-b', '2026-12-10', '发货批次',
                '关联单证发送发货单', '[]', 'ai', 'order:EU-FH2612108877',
                'EU-FH2612108877', '海运', 'ordered', '', '2026-12-10T08:00:00Z'
            )
            """
        )
        conn.commit()

    all_resp = client.get("/api/v2/merchants", params={"account_id": "acct-1"})
    assert all_resp.status_code == 200
    card_a = next(item for item in all_resp.json()["items"] if item["contact_id"] == "merchant-a")
    assert "EU-FH2612108877" in card_a["tracking_numbers"]

    q_resp = client.get("/api/v2/merchants", params={"account_id": "acct-1", "q": "eu-fh2612108877"})
    assert q_resp.status_code == 200
    assert [item["contact_id"] for item in q_resp.json()["items"]] == ["merchant-a"]


def test_purged_contacts_list_and_unblock_api(client):
    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)

    p = client.post(
        "/api/v2/contacts/purge",
        json={"account_id": "acct-1", "contact_ids": ["merchant-b"], "confirm_phrase": "确认永久移除"},
    )
    assert p.status_code == 200

    listed = client.get("/api/v2/contacts/purged", params={"account_id": "acct-1"})
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 1
    assert body["items"][0]["contact_id"] == "merchant-b"
    assert "***" in body["items"][0]["masked_id"]
    assert body["items"][0]["purged_at"]

    unblock = client.delete("/api/v2/contacts/purged/merchant-b", params={"account_id": "acct-1"})
    assert unblock.status_code == 200
    assert unblock.json()["restored"] == "merchant-b"

    listed_after = client.get("/api/v2/contacts/purged", params={"account_id": "acct-1"}).json()
    assert listed_after["total"] == 0

    missing = client.delete("/api/v2/contacts/purged/merchant-b", params={"account_id": "acct-1"})
    assert missing.status_code == 404


def test_source_status_last_sync_at_picks_chronological_latest_across_tables_and_mixed_iso_offsets(client):
    """Ensure 最近同步 is never stuck on an older lexicographically-larger string (+08:00 vs Z)
    and reflects metadata / attempt / cursor / targeted refresh updates."""
    with closing(open_db(client.app.state.database_path)) as conn:
        seed_case(conn)
        conn.execute("UPDATE sync_cursors SET updated_at = '2026-12-11T07:00:00Z' WHERE account_id = 'acct-1'")
        # Older sync stored with +08:00 offset ('2026-12-11T16:00:00+08:00' == 08:00Z, string > '08:45Z'!)
        conn.execute(
            """
            INSERT INTO operations(account_id, id, action, idempotency_key, state, phase, created_at, updated_at)
            VALUES ('acct-1', 'op-old-offset', 'sync', 'k-old', 'succeeded', 'completed',
                    '2026-12-11T16:00:00+08:00', '2026-12-11T16:00:00+08:00')
            """
        )
        # Newer metadata sync 30 minutes later in UTC ('2026-12-11T08:30:00Z' == 16:30+08:00)
        conn.execute(
            """
            INSERT INTO source_metadata_status(
                account_id, observed_at, source_mode, people_seen, name_read_errors, groups_unreadable
            )
            VALUES ('acct-1', '2026-12-11T08:30:00.000000Z', 'sqlcipher', 5, 0, 0)
            ON CONFLICT(account_id) DO UPDATE SET observed_at = excluded.observed_at
            """
        )
        # Even newer single-conversation sync_attempts completion at 08:45Z (even if overall operation had a local room gap)
        conn.execute(
            """
            INSERT INTO sync_attempts(account_id, attempt_id, conversation_id, state, started_at, finished_at)
            VALUES ('acct-1', 'att-latest', 'group-1', 'succeeded', '2026-12-11T08:44:55Z', '2026-12-11T08:45:12.500000+00:00')
            """
        )
        conn.commit()

    res = client.get("/api/v2/source/status", params={"account_id": "acct-1"})
    assert res.status_code == 200
    last_sync_at = res.json()["last_sync_at"]
    parsed = datetime.fromisoformat(last_sync_at.replace("Z", "+00:00"))
    assert parsed == datetime(2026, 12, 11, 8, 45, 12, 500000, tzinfo=timezone.utc)


async def test_auto_pipeline_retries_once_when_sync_interrupted_by_source_metadata_changed(client):
    """When active desktop WeChat writes session.db mid-sync and causes source_metadata_changed,
    AutoPipelineCoordinator immediately queues 1 retry so sync completes and updates last_sync_at."""
    db_path = client.app.state.database_path
    with closing(open_db(db_path)) as conn:
        seed_case(conn)

    attempts: list[str] = []

    class FakeWake:
        def set(self):
            with closing(open_db(db_path)) as conn:
                row = conn.execute(
                    "SELECT id FROM operations WHERE account_id='acct-1' AND state='queued' ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if not row:
                    return
                op_id = row[0]
                attempts.append(op_id)
                if len(attempts) == 1:
                    conn.execute(
                        "UPDATE operations SET state='failed', error_code='source_incomplete', updated_at='2026-12-11T08:50:00Z' WHERE id=?",
                        (op_id,),
                    )
                    conn.execute(
                        "UPDATE operation_items SET state='failed', error_code='source_incomplete', gaps_json=? WHERE operation_id=? AND item_id='source'",
                        (json.dumps(["source_metadata_changed"]), op_id),
                    )
                else:
                    conn.execute(
                        "UPDATE operations SET state='succeeded', phase='completed', updated_at='2026-12-11T08:50:05Z' WHERE id=?",
                        (op_id,),
                    )
                    conn.execute(
                        "UPDATE operation_items SET state='succeeded', error_code=NULL, gaps_json='[]' WHERE operation_id=? AND item_id='source'",
                        (op_id,),
                    )
                conn.commit()

    class FakeWorker:
        def __init__(self):
            self.wake = FakeWake()

    fake_worker = FakeWorker()
    coord = AutoPipelineCoordinator(
        database_path=db_path,
        settings=client.app.state.settings,
        services=client.app.state.services,
        worker_getter=lambda: fake_worker,
    )
    note = await coord._try_local_wechat_sync("acct-1", manual=True)
    assert len(attempts) == 2
    assert note == "sync_succeeded"


def test_wx_cli_media_error_classification_and_attachment_diagnostics(client, tmp_path, monkeypatch):
    """Classify real wx-cli /api/v1/media failure responses into actionable diagnostic reason codes
    and apply the >=20s media timeout floor so concurrent/transcoding loads don't prematurely fail."""
    import time as _time

    class DiagHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/api/v1/health":
                body = json.dumps({
                    "ready": True,
                    "worker_id": "w-diag",
                    "cli_version": "0.7.4+wechat-agent.2",
                    "current_account": {"wxid": "acct-1", "name": "Me"},
                    "metadata": {
                        "contract": "wechat-agent-source-v1",
                        "patch_id": "wechat-agent.2",
                        "mode": "sqlcipher",
                        "generation": 1,
                        "resolver_generation": 1,
                        "refreshed_at": "2026-12-11T00:00:00Z",
                        "refresh_state": "ready",
                    },
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/v1/media":
                sid = int(qs["server_id"][0])
                responses = {
                    2001: (404, {"error": "media asset not found for key=deadbeef"}),
                    2002: (404, {"error": "image metadata missing for server_id=2002"}),
                    2003: (
                        415,
                        {
                            "error": (
                                "wxgf image for md5=deadbeef contains HEVC content that cannot be served directly; "
                                "Install ffmpeg (e.g. brew install ffmpeg)"
                            )
                        },
                    ),
                    2004: (
                        415,
                        {"error": "voice media for server_id=2004 requires ffmpeg to produce mp3; Install ffmpeg"},
                    ),
                    2005: (500, {"error": "decrypt_dat failed for deadbeef: V2 format requires AES key, none provided"}),
                }
                if sid == 2006:
                    # Simulate slow WXGF transcode / SQLCipher lock > short 50ms config timeout
                    _time.sleep(0.15)
                    payload = b"\x89PNG\r\n\x1a\nSLOW_TRANSCODED_PNG"
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                code, err_obj = responses[sid]
                raw = json.dumps(err_obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), DiagHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        base_url = f"http://{host}:{port}"
        cfg_path = tmp_path / "source_diag.json"
        # Intentionally set very tight timeout_seconds=0.05 to verify attachment proxy enforces >=20s media floor
        cfg_path.write_text(
            json.dumps({"base_url": base_url, "expected_account_id": "acct-1", "timeout_seconds": 0.05}),
            encoding="utf-8",
        )
        client.app.state.settings = replace(client.app.state.settings, source_config=cfg_path)

        records = [
            parse_message(
                {
                    "sort_seq": 200 + idx,
                    "server_id": sid,
                    "msg_type": 34 if sid == 2004 else 3,
                    "sub_type": 0,
                    "sender": "merchant-a",
                    "talker": "group-1@chatroom",
                    "create_time": 1765401000 + idx,
                    "content": {"Voice": {"length_ms": 1000}} if sid == 2004 else {"Image": {"md5": None if sid == 2002 else "deadbeef"}},
                    "status": 2,
                },
                "acct-1",
            )
            for idx, sid in enumerate((2001, 2002, 2003, 2004, 2005, 2006), start=1)
        ]

        with closing(open_db(client.app.state.database_path)) as conn:
            seed_case(conn)
            conn.execute(
                "INSERT INTO conversations(account_id, conversation_id, kind, title) VALUES ('acct-1', 'group-1@chatroom', 'group', '拼图架群') ON CONFLICT DO NOTHING"
            )
            conn.execute(
                "INSERT INTO members(account_id, conversation_id, contact_id) VALUES ('acct-1', 'group-1@chatroom', 'merchant-a') ON CONFLICT DO NOTHING"
            )
            conn.commit()
            archive_page(
                conn,
                SourcePage(
                    account_id="acct-1",
                    conversation_id="group-1@chatroom",
                    conversation_kind="group",
                    records=records,
                    next_cursor=None,
                    complete=True,
                ),
            )

        def get_att(sid: int, extra: dict | None = None):
            att_id = f"media:wx-cli:{quote('group-1@chatroom', safe='')}:{sid}"
            params = {"account_id": "acct-1", "inline": "1", **(extra or {})}
            return client.get(f"/api/attachments/{quote(att_id, safe='')}", params=params)

        r_uncached = get_att(2001)
        assert r_uncached.status_code == 404
        assert r_uncached.json()["details"]["reason"] == "media_not_cached_in_wechat"

        r_no_meta = get_att(2002)
        assert r_no_meta.status_code == 404
        assert r_no_meta.json()["details"]["reason"] == "media_metadata_missing"

        r_wxgf = get_att(2003)
        assert r_wxgf.status_code == 409
        assert r_wxgf.json()["details"]["reason"] == "media_wxgf_ffmpeg_required"

        r_voice_ff = get_att(2004, {"format": "mp3"})
        assert r_voice_ff.status_code == 409
        assert r_voice_ff.json()["details"]["reason"] == "media_voice_ffmpeg_required"

        r_v2 = get_att(2005)
        assert r_v2.status_code == 409
        assert r_v2.json()["details"]["reason"] == "media_v2_key_unavailable"

        # Slow transcode succeeds despite 0.05s config timeout thanks to dedicated media timeout floor
        r_slow = get_att(2006)
        assert r_slow.status_code == 200
        assert r_slow.content == b"\x89PNG\r\n\x1a\nSLOW_TRANSCODED_PNG"

        # Offline wx-cli reports source_unreachable explicitly instead of generic unknown failure
        cfg_path.write_text(
            json.dumps({"base_url": "http://127.0.0.1:1", "expected_account_id": "acct-1", "timeout_seconds": 0.2}),
            encoding="utf-8",
        )
        r_offline = get_att(2001)
        assert r_offline.status_code == 409
        assert r_offline.json()["details"]["reason"] == "source_unreachable"
    finally:
        server.shutdown()
        server.server_close()

    # Also verify /api/v2/source/status reports ffmpeg_available boolean
    import wechat_agent.api.v2_workspace as v2_mod
    monkeypatch.setattr(v2_mod, "detect_local_ffmpeg", lambda: False, raising=False)
    st_resp = client.get("/api/v2/source/status", params={"account_id": "acct-1"})
    assert st_resp.status_code == 200
    assert st_resp.json()["ffmpeg_available"] is False
