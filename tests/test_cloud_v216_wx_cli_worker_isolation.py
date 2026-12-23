"""Regression tests for v2.1.6 `wx-cli server _worker --runtime-root` isolation & legacy orphan cleanup.

Models the exact Rust behavior of `pandorafuture/wx-cli` v0.7.4 (`crates/wx-cli/src/cmd/server/manager.rs`):
- `wx-cli server run` uses a global singleton `state.json` + `config.json`, spawns a detached `server _worker`
  child and exits `0` immediately, rejects any port/account change with
  `error: server already running with different launch configuration`, and kills `_worker` if `health.ready` is False.
- `wx-cli server _worker --runtime-root <dir>` runs as a true foreground HTTP server with isolated state/lock files
  while still reading global `keys.toml` and `caches`, avoiding global singleton deadlocks, detached orphans,
  premature `server run` parent exit (`kill -0` race), and the 10-second `ready=true` kill timer.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

from fastapi.testclient import TestClient
import httpx

from wechat_agent.api.app import Services, create_app
from wechat_agent.collector_daemon.cli import async_unbind_collector, discover_local_wechat_candidates
from wechat_agent.collector_daemon.pusher import COLLECTOR_VERSION, CollectorConfig, CollectorDaemon
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _write_realistic_rust_modeled_wx_cli(bin_path: Path, global_dir: Path, worker_pids_log: Path) -> Path:
    """Create an executable modeling upstream Rust `wx-cli` (`server run` vs `server _worker --runtime-root`)."""
    now_ts = int(time.time())
    bin_path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, signal, subprocess, sys, time, urllib.request\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "from urllib.parse import urlparse\n"
        f"GLOBAL_DIR = pathlib.Path({str(global_dir)!r})\n"
        f"PIDS_LOG = pathlib.Path({str(worker_pids_log)!r})\n"
        "GLOBAL_DIR.mkdir(parents=True, exist_ok=True)\n"
        "args = sys.argv[1:]\n"
        "def _arg_val(flag, default=None):\n"
        "    if flag in args:\n"
        "        idx = args.index(flag)\n"
        "        if idx + 1 < len(args):\n"
        "            return args[idx + 1]\n"
        "    return default\n"
        "rt_root = pathlib.Path(_arg_val('--runtime-root')) if _arg_val('--runtime-root') else GLOBAL_DIR\n"
        "rt_root.mkdir(parents=True, exist_ok=True)\n"
        "state_f = rt_root / 'state.json'\n"
        "cfg_f = rt_root / 'config.json'\n"
        "def _alive(pid):\n"
        "    try:\n"
        "        os.kill(int(pid), 0)\n"
        "        return True\n"
        "    except Exception:\n"
        "        return False\n"
        "if args[:2] == ['server', 'stop']:\n"
        "    if state_f.is_file():\n"
        "        st = json.loads(state_f.read_text())\n"
        "        if _alive(st.get('pid', 0)):\n"
        "            try: os.kill(int(st['pid']), signal.SIGTERM)\n"
        "            except Exception: pass\n"
        "            for _ in range(30):\n"
        "                if not _alive(st['pid']): break\n"
        "                time.sleep(0.05)\n"
        "        state_f.unlink(missing_ok=True)\n"
        "    raise SystemExit(0)\n"
        "if args[:2] == ['server', 'run']:\n"
        "    host = _arg_val('--host', '127.0.0.1')\n"
        "    port = int(_arg_val('--port', '9100'))\n"
        "    acc = _arg_val('--account', '')\n"
        "    cur_cfg = {'host': host, 'port': port, 'account': acc}\n"
        "    if state_f.is_file():\n"
        "        st = json.loads(state_f.read_text())\n"
        "        if _alive(st.get('pid', 0)):\n"
        "            old_cfg = json.loads(cfg_f.read_text()) if cfg_f.is_file() else {}\n"
        "            if old_cfg != cur_cfg:\n"
        "                sys.stderr.write('error: server already running with different launch configuration; stop or restart it before changing host/port/token\\n')\n"
        "                raise SystemExit(1)\n"
        "    cfg_f.write_text(json.dumps(cur_cfg))\n"
        "    w_cmd = [sys.executable, __file__, 'server', '_worker', '--host', host, '--port', str(port)]\n"
        "    if _arg_val('--runtime-root'): w_cmd += ['--runtime-root', str(rt_root)]\n"
        "    if acc: w_cmd += ['--account', acc]\n"
        "    child = subprocess.Popen(w_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n"
        "    state_f.write_text(json.dumps({'pid': child.pid, 'port': port}))\n"
        "    # Like Rust manager.rs wait_for_worker_ready: requires health.ready == True or kills child!\n"
        "    deadline = time.time() + 1.2\n"
        "    while time.time() < deadline:\n"
        "        try:\n"
        "            with urllib.request.urlopen(f'http://{host}:{port}/api/v1/health', timeout=0.4) as r:\n"
        "                hd = json.loads(r.read().decode())\n"
        "                if hd.get('ready') is True:\n"
        "                    raise SystemExit(0)\n"
        "        except SystemExit:\n"
        "            raise\n"
        "        except Exception:\n"
        "            pass\n"
        "        time.sleep(0.1)\n"
        "    try: child.kill()\n"
        "    except Exception: pass\n"
        "    sys.stderr.write('error: server worker did not become ready within 10s\\n')\n"
        "    raise SystemExit(1)\n"
        "if args[:2] == ['server', '_worker']:\n"
        "    host = _arg_val('--host', '127.0.0.1')\n"
        "    port = int(_arg_val('--port', '9100'))\n"
        "    state_f.write_text(json.dumps({'pid': os.getpid(), 'port': port}))\n"
        "    with open(PIDS_LOG, 'a', encoding='utf-8') as pf:\n"
        "        pf.write(f'{os.getpid()}\\n')\n"
        "    def _on_term(*_):\n"
        "        state_f.unlink(missing_ok=True)\n"
        "        raise SystemExit(0)\n"
        "    signal.signal(signal.SIGTERM, _on_term)\n"
        "    signal.signal(signal.SIGINT, _on_term)\n"
        "    class H(BaseHTTPRequestHandler):\n"
        "        def log_message(self, *a): pass\n"
        "        def do_POST(self):\n"
        "            self.send_response(202); self.send_header('Content-Type','application/json'); self.end_headers()\n"
        "            self.wfile.write(b'{\"generation\":1,\"refresh_state\":\"queued\"}')\n"
        "        def do_GET(self):\n"
        "            u = urlparse(self.path)\n"
        "            if u.path == '/api/v1/health':\n"
        "                # Simulate WeChat 4.2.1 where ready=False (e.g. monitor/refresh degraded) while REST DB queries work!\n"
        "                body = {'ready': False, 'worker_id': 'w_fg', 'cli_version': '0.7.4+wechat-agent.2',\n"
        "                        'current_account': {'wxid': 'wxid_aiy75c1qgjcl22', 'name': 'Danil77'},\n"
        "                        'metadata': {'refresh_state': 'failed', 'generation': 0}}\n"
        "            elif u.path in ('/api/v1/identity/contacts', '/api/v1/contacts'):\n"
        "                body = {'items': [{'user_name': 'wxid_yuntu_01', 'remark': {'value': '云途阿杰'}, 'nickname': {'value': 'Ajie'}}],\n"
        "                        'paging': {'limit': 200, 'offset': 0, 'returned': 1, 'has_more': False, 'total': 1}}\n"
        "            elif u.path == '/api/v1/identity/groups':\n"
        "                self.send_response(500); self.end_headers(); self.wfile.write(b'{\"error\":\"group_metadata_read_failed\"}'); return\n"
        "            elif u.path == '/api/v1/sessions':\n"
        "                body = {'items': [{'username': '56994524217@chatroom', 'display_name': 'Temu&云途货运半托欧海沟通群'}],\n"
        "                        'paging': {'limit': 200, 'offset': 0, 'returned': 1, 'has_more': False, 'total': 1}}\n"
        "            elif u.path == '/api/v1/messages':\n"
        f"                body = {{'items': [{{'sort_seq': 1, 'server_id': 991001, 'msg_type': 1, 'sub_type': 0, 'sender': 'wxid_yuntu_01', 'talker': '56994524217@chatroom', 'create_time': {now_ts - 60}, 'content': {{'Text': '欧区头程海运本周四装柜报价单已出'}}, 'status': 2}}],\n"
        "                        'paging': {'limit': 200, 'offset': 0, 'returned': 1, 'has_more': False, 'total': 1}}\n"
        "            else:\n"
        "                self.send_response(404); self.end_headers(); return\n"
        "            raw = json.dumps(body).encode('utf-8')\n"
        "            self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(raw)\n"
        "    HTTPServer((host, port), H).serve_forever()\n"
        "sys.stderr.write(f'error: unrecognized subcommand {args}\\n')\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )
    bin_path.chmod(0o755)
    return bin_path


def test_foreground_server_worker_defeats_orphan_singleton_lock_and_ready_false_kill(tmp_path: Path):
    assert tuple(int(x) for x in COLLECTOR_VERSION.split(".")) >= (2, 1, 6)

    global_wx_dir = tmp_path / "global_wx_state"
    pids_log = tmp_path / "spawned_workers.log"
    wx_bin = _write_realistic_rust_modeled_wx_cli(tmp_path / "wx-cli", global_wx_dir, pids_log)

    # Pre-seed an active orphan process holding global_wx_state on random port 54321 (exact v2.1.4 user symptom!)
    orphan = subprocess.Popen(["python3", "-c", "import time; time.sleep(120)"], start_new_session=True)
    global_wx_dir.mkdir(parents=True, exist_ok=True)
    (global_wx_dir / "state.json").write_text(json.dumps({"pid": orphan.pid, "port": 54321}), encoding="utf-8")
    (global_wx_dir / "config.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 54321, "account": ""}),
        encoding="utf-8",
    )

    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v216-worker-secret-key-32ch",
    )
    app = create_app(settings, Services(auto_run=False))

    collector_home = tmp_path / "collector_home"
    collector_home.mkdir(parents=True, exist_ok=True)
    wx_port = _free_tcp_port()

    try:
        # 1. Discovery MUST succeed via isolated `server _worker --runtime-root` even when `ready=False`
        #    and MUST terminate its ephemeral worker cleanly (zero leaked background workers)!
        cands = discover_local_wechat_candidates(
            wx_cli_bin=wx_bin,
            wx_cli_base_url=f"http://127.0.0.1:{wx_port}",
            timeout_seconds=5.0,
        )
        assert len(cands) >= 1
        assert cands[0]["wxid"] == "wxid_aiy75c1qgjcl22"
        assert cands[0]["nickname"] == "Danil77"

        time.sleep(0.2)
        if pids_log.is_file():
            for raw_pid in pids_log.read_text(encoding="utf-8").splitlines():
                if raw_pid.strip().isdigit():
                    assert not _pid_alive(int(raw_pid.strip())), f"Discovery leaked orphan worker PID {raw_pid}"

        # 2. CollectorDaemon self-heal MUST spawn foreground `server _worker --runtime-root`, record a LIVE PID
        #    in `wx-cli.pid`, survive `ready=False`, and push messages to Cloud!
        with TestClient(app) as anon:
            admin_c = TestClient(app)
            r = admin_c.post("/api/cloud/auth/login", json={"username": "admin", "password": "admin_password_123"})
            assert r.status_code == 200
            bind_tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
            col_tok = anon.post(
                "/api/collector/v1/bind",
                json={"bind_token": bind_tok, "collector_wxid": "wxid_aiy75c1qgjcl22", "wechat_nickname": "Danil77"},
            ).json()["collector_token"]

            cfg_path = collector_home / "config.json"
            cfg = CollectorConfig(
                cloud_base_url="http://testserver",
                collector_token=col_tok,
                expected_wxid="wxid_aiy75c1qgjcl22",
                wx_cli_base_url=f"http://127.0.0.1:{wx_port}",
                wx_cli_bin=wx_bin,
                state_db_path=collector_home / "collector_state.sqlite3",
                wechat_version="4.2.1",
            )
            cfg_path.write_text(
                json.dumps(
                    {
                        "cloud_base_url": "http://testserver",
                        "collector_token": col_tok,
                        "expected_wxid": "wxid_aiy75c1qgjcl22",
                        "wx_cli_base_url": f"http://127.0.0.1:{wx_port}",
                        "wx_cli_bin": str(wx_bin),
                        "state_db_path": str(collector_home / "collector_state.sqlite3"),
                    }
                ),
                encoding="utf-8",
            )

            daemon = CollectorDaemon(cfg, cloud_transport=httpx.ASGITransport(app=app))
            cycle = asyncio.run(daemon.run_sync_cycle())
            assert cycle["status"] == "ok", cycle
            assert cycle["pushed_messages"] == 1

            pid_file = collector_home / "wx-cli.pid"
            assert pid_file.is_file()
            live_worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
            assert _pid_alive(live_worker_pid), "wx-cli.pid must hold the LIVE server _worker PID, not an exited manager CLI!"

            # Unbind must cleanly terminate the live foreground `_worker` PID too
            asyncio.run(async_unbind_collector(config_path=cfg_path, purge=True, cloud_transport=httpx.ASGITransport(app=app)))
            time.sleep(0.3)
            assert not _pid_alive(live_worker_pid)
    finally:
        if _pid_alive(orphan.pid):
            try:
                os.kill(orphan.pid, signal.SIGKILL)
            except Exception:
                pass
        if pids_log.is_file():
            for raw_pid in pids_log.read_text(encoding="utf-8").splitlines():
                if raw_pid.strip().isdigit() and _pid_alive(int(raw_pid.strip())):
                    try:
                        os.kill(int(raw_pid.strip()), signal.SIGKILL)
                    except Exception:
                        pass


def test_install_sh_uses_server_worker_runtime_root_and_always_refreshes_wrapper(tmp_path: Path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-v216-install-secret-key-32c",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app):
        admin_c = TestClient(app)
        assert admin_c.post("/api/cloud/auth/login", json={"username": "admin", "password": "admin_password_123"}).status_code == 200
        tok = admin_c.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = admin_c.get(f"/api/collector/v1/install.sh?token={tok}").text

        # Must launch foreground `server _worker --runtime-root` under nohup instead of `nohup ... server run`
        assert 'server _worker --runtime-root "${WX_RUNTIME_DIR}"' in install_sh
        assert 'nohup "${WX_CLI_BIN}" server run' not in install_sh
        # Wrapper script `${VENV_DIR}/bin/wechat-collector` must overwrite any stale pip/runtime wechat_agent.collector_daemon script
        assert 'grep -q "wechat_agent.collector_daemon"' in install_sh
