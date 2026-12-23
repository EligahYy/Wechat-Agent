"""Safety checks for promoting a curated Mac archive and continuing collection."""
import asyncio
from contextlib import closing
import gzip
import json
import os
from pathlib import Path
import subprocess
import ssl
from threading import Event
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from tests.test_model_settings import config
from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.seed_from_local import seed_cloud_from_local_sqlite
from wechat_agent.collector_daemon.cli import async_bind_collector, load_collector_config
from wechat_agent.collector_daemon.pusher import (
    CollectorConfig, CollectorDaemon, cloud_tls, terminate_collector_wx_cli_workers,
)
from wechat_agent.collector_daemon.state_db import CollectorStateDB
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db
from wechat_agent.v2.companies_service import create_or_update_shipment
from wechat_agent.wechat_xml import parse_wechat_xml_message


def cloud_app(path):
    return create_app(Settings(
        data_dir=path, run_mode="cloud", admin_init_username="admin",
        admin_init_password="admin_password_123", session_secret="test-only-session-12345678901234567890",
    ), Services(auto_run=False))


def test_startup_preserves_manual_revision_of_ai_shipment_and_original_xml(tmp_path):
    db = tmp_path / "archive.sqlite3"
    xml = ('<msg><appmsg><title>明天可以发货</title><type>57</type><refermsg><svrid>42</svrid>'
           '<content><![CDATA[<sysmsg type="revokemsg"><revokemsg><replacemsg>已撤回</replacemsg>'
           '</revokemsg></sysmsg>]]></content></refermsg></appmsg></msg>')
    assert parse_wechat_xml_message(xml) == ("text", "明天可以发货", "", "42")
    with closing(open_db(db)) as c:
        migrate(c)
        c.executescript("""
            INSERT INTO accounts(account_id) VALUES('cloud_shared');
            INSERT INTO contacts(account_id,contact_id) VALUES('cloud_shared','wxid_c');
            INSERT INTO conversations(account_id,conversation_id,kind) VALUES('cloud_shared','g@chatroom','group');
            INSERT INTO companies(account_id,company_id,company_name,primary_contact_id,region,lead_source)
            VALUES ('cloud_shared','eu','甲','wxid_c','eu','native'),
                   ('cloud_shared','us','乙','wxid_c','us','cross_region');
            INSERT INTO company_contacts(account_id,company_id,contact_id,region)
            VALUES ('cloud_shared','eu','wxid_c','eu'),('cloud_shared','us','wxid_c','us');
        """)
        c.executemany("""INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,
                         kind,body,source_revision,raw_json)
                         VALUES('cloud_shared',?,'g@chatroom','wxid_c','2026-01-01','text',?,'r1','{}')""",
                      [('wx-cli:g%40chatroom:43', xml), ('normal', '请确认 <appmsg> 标签')])
        ship = create_or_update_shipment(c, 'cloud_shared', 'us', source='ai', cargo_summary='10箱')
        create_or_update_shipment(c, 'cloud_shared', 'us', source='manual',
                                  shipment_id=ship['shipment_id'], quote_note='手动修订')
        c.commit()
    for _ in range(2):
        with TestClient(cloud_app(tmp_path)), closing(open_db(db)) as c:
            assert c.execute("SELECT quote_note FROM company_shipments").fetchone()[0] == '手动修订'
            assert c.execute("SELECT body FROM messages WHERE message_id='normal'").fetchone()[0] == '请确认 <appmsg> 标签'
            assert [r[0] for r in c.execute("SELECT body FROM message_revisions")] == [xml]
            assert c.execute("SELECT reply_to FROM messages WHERE revision=2").fetchone()[0] == 'wx-cli:g%40chatroom:42'


def test_base_snapshot_preserves_wal_and_references_and_refuses_existing_target(tmp_path):
    src, dst = tmp_path / "mac.sqlite3", tmp_path / "cloud.sqlite3"
    with closing(open_db(src)) as c:
        migrate(c)
        c.executescript("""
            INSERT INTO accounts(account_id) VALUES('wxid_work');
            INSERT INTO contacts(account_id,contact_id) VALUES('wxid_work','123@openim');
            INSERT INTO conversations(account_id,conversation_id,kind) VALUES('wxid_work','123@openim','private');
            INSERT INTO messages(account_id,message_id,conversation_id,sender_id,sent_at,kind,body,reply_to,source_revision,raw_json)
            VALUES('wxid_work','wx-cli:123%40openim:2','123@openim','123@openim','2026-01-01','text','回复','wx-cli:123%40openim:1','r1','{}'),
                  ('wxid_work','wx-cli:123%40openim:1','123@openim','123@openim','2025-12-31','text','报价',NULL,'r1','{}');
            INSERT INTO conversation_watermarks(account_id,conversation_id,last_scanned_msg_id,scene_locked)
            VALUES('wxid_work','123@openim','wx-cli:123%40openim:2',1);
            INSERT INTO companies(account_id,company_id,company_name) VALUES('wxid_work','a','客户');
        """)
        create_or_update_shipment(c, 'wxid_work', 'a', source='manual', cargo_summary='10箱',
                                  evidence_msg_ids=['wx-cli:123%40openim:1'])
        assert Path(str(src) + '-wal').stat().st_size
        seed_cloud_from_local_sqlite(src, dst)
        assert c.execute("SELECT account_id FROM accounts").fetchone()[0] == "wxid_work"
        with pytest.raises(FileExistsError):
            seed_cloud_from_local_sqlite(src, dst)
        c.execute("INSERT INTO accounts(account_id) VALUES('wxid_private')")
        c.commit()
        other = tmp_path / 'other.sqlite3'
        with pytest.raises(ValueError, match='single_local_account'):
            seed_cloud_from_local_sqlite(src, other)
        assert not other.exists()
    with closing(open_db(dst)) as c:
        ref = "wx-cli:priv:wxid_work:123@openim:1"
        assert c.execute("SELECT reply_to FROM messages WHERE body='回复'").fetchone()[0] == ref
        assert json.loads(c.execute("SELECT evidence_msg_ids FROM company_shipments").fetchone()[0]) == [ref]
        assert c.execute("""SELECT count(*) FROM conversation_watermarks w JOIN messages m
                         ON w.last_scanned_msg_id=m.message_id AND w.conversation_id=m.conversation_id
                         WHERE w.scene_locked=1""").fetchone()[0] == 1
        assert not c.execute('PRAGMA foreign_key_check').fetchall()


def test_resync_requires_complete_pages_and_retries_only_failed_work(tmp_path):
    tasks = {"all": "*", "a": "wxid_a", "b": "wxid_b", "missing": "wxid_missing"}
    pushed, acks = [], []
    recovery = False
    sent_at = int(time.time()) - 100

    def wx(req):
        if req.url.path.endswith("health"):
            return httpx.Response(200, json={"ready": True, "current_account": {"wxid": "wxid_work"}})
        rows, stats = [], {}
        if req.url.path.endswith("sessions"):
            rows = [{"username": "wxid_a"}, {"username": "wxid_b"}]
        if req.url.path.endswith("messages"):
            cid = req.url.params["contact"]
            if cid == "wxid_b" and not recovery:
                stats["shard_warnings"] = ["unavailable"]
            rows = [dict(server_id=-1, talker=cid, sender=cid, sort_seq=1, msg_type=1,
                         content="消息", create_time=sent_at)]
        return httpx.Response(200, json={"items": rows, "stats": stats, "paging": {"has_more": False}})

    def cloud(req):
        if req.url.path.endswith("heartbeat"):
            return httpx.Response(200, json={"pending_resync_targets": [
                dict(task_id=k, target_id=v) for k, v in tasks.items()
            ]})
        if req.url.path.endswith("push"):
            pushed.extend(m["server_id"] for m in json.loads(gzip.decompress(req.content))["messages"])
        if req.url.path.endswith("resync-ack"):
            ids = json.loads(req.content)["task_ids"]
            acks.append(ids)
            if recovery:
                return httpx.Response(200, json={"acked_count": 0})
            for key in ids:
                tasks.pop(key)
            return httpx.Response(200, json={"acked_count": len(ids)})
        return httpx.Response(200, json={"ok": True})

    daemon = CollectorDaemon(CollectorConfig("https://mock.invalid", "fake", state_db_path=tmp_path/"state.db"),
                             cloud_transport=httpx.MockTransport(cloud), wx_transport=httpx.MockTransport(wx))
    result = asyncio.run(daemon.run_sync_cycle())
    assert result["status"] == "partial_success" and acks == [["a"]]
    assert daemon.state_db.get_cursor("wxid_a").last_server_id == 2**64 - 1
    assert daemon.state_db.get_cursor("wxid_b") is None
    recovery = True
    result = asyncio.run(daemon.run_sync_cycle())
    assert set(acks[-1]) == {"all", "b"} and result["acked_resync_tasks"] == 0
    assert pushed == [str(2**64 - 1)] * 2
    assert asyncio.run(daemon.run_sync_cycle())["pushed_messages"] == 0


def test_tls_rebind_and_stale_pid(tmp_path, monkeypatch):
    ctx = cloud_tls("https://example.com", None)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    with pytest.raises(FileNotFoundError):
        cloud_tls("https://example.com", tmp_path / "missing.crt")
    with pytest.raises(ValueError):
        cloud_tls("http://example.com", None)
    (tmp_path/"wx-cli.pid").write_text("12345")
    monkeypatch.setattr("os.kill", lambda *_: pytest.fail("must not signal an unrelated PID"))
    terminate_collector_wx_cli_workers(tmp_path, tmp_path/"wx-cli")
    cfg = tmp_path / 'config.json'

    def bind(stamp):
        asyncio.run(async_bind_collector(
            config_path=cfg, cloud_base_url="https://example.com", bind_token="fake", selected_wxid="wxid_work",
            cloud_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={
                "collector_token": "rotated", "collector": {"created_at": stamp},
            })),
        ))
        return CollectorStateDB(load_collector_config(cfg).state_db_path)

    db = bind("old")
    db.set_meta("test", "kept")
    assert bind("old").get_meta("test") == "kept"
    assert bind("new").get_meta("test") == ""
    assert db.get_meta("test") == "kept"


def test_model_save_schedules_on_running_loop(tmp_path, monkeypatch):
    app = cloud_app(tmp_path)
    ran = Event()

    async def cycle(account_id, *, manual):
        assert account_id == "cloud_shared" and not manual
        ran.set()

    with TestClient(app) as c:
        c.post("/api/cloud/auth/login", json={"username":"admin","password":"admin_password_123"}).raise_for_status()
        monkeypatch.setattr(app.state.auto_pipeline, "run_cycle", cycle)
        app.state.services.auto_run = True
        data = config()
        data["account_id"] = "cloud_shared"
        c.put("/api/model", json=data).raise_for_status()
        assert ran.wait(2)


def test_cloud_boot_never_upgrades_desktop_archive_in_place_or_discovers_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CRM_INIT_SEED_DB", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    from wechat_agent.cloud.seed_from_local import default_local_edition_db_path

    desktop = default_local_edition_db_path()
    with closing(open_db(desktop)) as db:
        migrate(db)
        db.execute("INSERT INTO accounts(account_id) VALUES('wxid_desktop')")
        db.commit()
    original = desktop.read_bytes()
    with pytest.raises(ValueError, match="WECHAT_AGENT_DATA_DIR"), TestClient(cloud_app(desktop.parent)):
        pass
    with TestClient(cloud_app(tmp_path / "cloud")), closing(open_db(tmp_path / "cloud/archive.sqlite3")) as db:
        assert not db.execute("SELECT 1 FROM collector_accounts").fetchall()
    assert desktop.read_bytes() == original


def test_deploy_stages_only_explicit_base_and_refuses_to_replace(tmp_path):
    # Simulate a deployment with no host swap changes, Docker daemon or external services.
    for directory in ("scripts", "deploy/cloud", "frontend/dist", "bin"):
        (tmp_path / directory).mkdir(parents=True)
    script = tmp_path / "scripts/deploy-cloud.sh"
    script.write_bytes((Path(__file__).parents[1] / "scripts/deploy-cloud.sh").read_bytes())
    (tmp_path / "frontend/dist/index.html").touch()
    cert = tmp_path / ".cloud-data/caddy_data/caddy/pki/authorities/local/root.crt"
    cert.parent.mkdir(parents=True)
    cert.write_text("test CA")
    for tool, command in (("uname", "echo Test"), ("docker", "exit 0"), ("swapon", "exit 1")):
        exe = tmp_path / "bin" / tool
        exe.write_text("#!/bin/sh\n" + command + "\n")
        exe.chmod(0o700)
    env = dict(os.environ, PATH=f"{tmp_path}/bin:{os.environ['PATH']}")
    src = tmp_path / "mac.db"
    with closing(open_db(src)) as db:
        migrate(db)
        db.execute("INSERT INTO accounts(account_id) VALUES('wxid_work')")
        db.commit()
        cmd = ["bash", str(script), "--public-ip", "127.0.0.1", "--base-db", str(src)]
        subprocess.run(cmd, env=env, check=True, capture_output=True)
        staged = tmp_path / ".cloud-data/crm/init_seed.sqlite3"
        assert staged.stat().st_mode & 0o777 == 0o600
        staged.rename(staged.with_name("archive.sqlite3"))
        result = subprocess.run(cmd, env=env, text=True, capture_output=True)
        assert result.returncode and "已有数据库" in result.stderr
        assert not staged.exists()
