"""Tests for GET /api/v2/source/status live wx-cli loopback probe."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket
import threading

from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.services import Services
from wechat_agent.storage.db import migrate, open_db


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_account(tmp_path):
    db_path = tmp_path / "archive.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', '头程产品经理')")
    conn.commit()
    conn.close()


def test_source_status_returns_clean_offline_state_when_wx_cli_unreachable(tmp_path):
    _seed_account(tmp_path)
    dead_port = _free_local_port()
    src_cfg = tmp_path / "source.json"
    src_cfg.write_text(json.dumps({"base_url": f"http://127.0.0.1:{dead_port}"}), encoding="utf-8")

    with TestClient(create_app(Settings(data_dir=tmp_path, source_config=src_cfg), Services(auto_run=False))) as client:
        resp = client.get("/api/v2/source/status", params={"account_id": "acc1"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["configured"] is True
        assert body["base_url"] == f"http://127.0.0.1:{dead_port}"
        assert body["reachable"] is False
        assert body["ready"] is False
        assert body["bound_account_id"] == "acc1"
        assert isinstance(body["message"], str) and len(body["message"]) > 0


def test_source_status_reports_online_when_wx_cli_health_responds(tmp_path):
    _seed_account(tmp_path)

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/v1/health":
                payload = json.dumps({"status": "ok", "ready": True, "version": "1.0.0"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        src_cfg = tmp_path / "source.json"
        src_cfg.write_text(json.dumps({"base_url": f"http://127.0.0.1:{port}"}), encoding="utf-8")
        with TestClient(create_app(Settings(data_dir=tmp_path, source_config=src_cfg), Services(auto_run=False))) as client:
            resp = client.get("/api/v2/source/status", params={"account_id": "acc1"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["configured"] is True
            assert body["base_url"] == f"http://127.0.0.1:{port}"
            assert body["reachable"] is True
            assert body["ready"] is True
            assert body["bound_account_id"] == "acc1"
    finally:
        server.shutdown()
        server.server_close()


def test_source_status_returns_bound_and_active_wechat_nicknames_online_offline_and_on_mismatch(tmp_path):
    _seed_account(tmp_path)
    dead_port = _free_local_port()
    src_cfg = tmp_path / "source.json"
    src_cfg.write_text(json.dumps({"base_url": f"http://127.0.0.1:{dead_port}"}), encoding="utf-8")

    # 1) Offline fallback reads stored WeChat nickname from SQLite (accounts.display_name / contacts is_self=1)
    with TestClient(create_app(Settings(data_dir=tmp_path, source_config=src_cfg), Services(auto_run=False))) as client:
        offline = client.get("/api/v2/source/status", params={"account_id": "acc1"}).json()
        assert offline["bound_account_name"] == "头程产品经理"
        assert offline["active_account_name"] == ""

    # 2) Online matching wx-cli health overrides bound_account_name with live current_account.name
    state = {"wxid": "acc1", "name": "欧区物流阿泽"}

    class _PatchedHealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/v1/health":
                payload = json.dumps(
                    {
                        "ready": True,
                        "worker_id": "w-live",
                        "cli_version": "0.7.4+wechat-agent.2",
                        "current_account": {"wxid": state["wxid"], "name": state["name"]},
                        "metadata": {
                            "contract": "wechat-agent-source-v1",
                            "patch_id": "wechat-agent.2",
                            "mode": "sqlcipher",
                            "generation": 1,
                            "resolver_generation": 1,
                            "refreshed_at": "2026-12-13T09:50:00Z",
                            "refresh_state": "ready",
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _PatchedHealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        src_cfg.write_text(json.dumps({"base_url": f"http://127.0.0.1:{port}"}), encoding="utf-8")
        with TestClient(create_app(Settings(data_dir=tmp_path, source_config=src_cfg), Services(auto_run=False))) as client:
            online = client.get("/api/v2/source/status", params={"account_id": "acc1"}).json()
            assert online["ready"] is True
            assert online["bound_account_name"] == "欧区物流阿泽"
            assert online["active_account_name"] == "欧区物流阿泽"

            # 3) Mismatched desktop WeChat preserves bound_account_name while surfacing active_account_name in warning
            state["wxid"] = "wxid_private_99"
            state["name"] = "阿泽私人号"
            mismatch = client.get("/api/v2/source/status", params={"account_id": "acc1"}).json()
            assert mismatch["warning_level"] == "account_mismatch"
            assert mismatch["bound_account_name"] == "头程产品经理"
            assert mismatch["active_account_name"] == "阿泽私人号"
            assert "阿泽私人号" in mismatch["message"]
    finally:
        server.shutdown()
        server.server_close()
