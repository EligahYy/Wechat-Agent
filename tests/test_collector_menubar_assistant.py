"""TDD suite for macOS Menu Bar Graphical Collector Assistant:
- Task 1: Shared runtime status & pause control store, Beijing-day counter rollover,
  timed pause auto-expiry, concurrent pause/daemon write isolation, and daemon SIGUSR1 instant wakeup.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal

import pytest


def _write_sample_config(cfg_path: Path, **overrides) -> Path:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "cloud_base_url": "https://203.0.113.10",
        "collector_token": "col_live_test_token_123",
        "bind_token": "bind_test_user_token_456",
        "expected_wxid": "wxid_work_danil",
        "selected_nickname": "Danil77",
        "wx_cli_base_url": "http://127.0.0.1:9100",
        "wx_cli_bin": "",
        "ca_cert_path": "",
        "local_blacklist_path": "",
        "state_db_path": str(cfg_path.parent / "collector_state_test.sqlite3"),
        "initial_lookback_days": 0,
        "wechat_version": "4.2.1.12",
    }
    payload.update(overrides)
    cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cfg_path.chmod(0o600)
    return cfg_path


def test_status_store_concurrent_pause_isolation_beijing_rollover_and_timed_expiry(tmp_path: Path):
    from wechat_agent.collector_daemon.status_store import CollectorStatusStore

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")
    store = CollectorStatusStore(home, config_path=cfg_path)

    # 2026-12-23 15:50 UTC == 2026-12-23 23:50 Beijing (UTC+8)
    t1 = datetime(2026, 12, 23, 15, 50, 0, tzinfo=timezone.utc)
    store.record_cycle_result(
        {
            "status": "ok",
            "active_wxid": "wxid_work_danil",
            "pushed_messages": 120,
            "scanned_conversations": 18,
        },
        daemon_pid=43210,
        now=t1,
    )
    snap1 = store.read_effective_status(now=t1 + timedelta(seconds=90))
    assert snap1["state"] == "online"
    assert snap1["bound_nickname"] == "Danil77"
    assert snap1["pushed_today_count"] == 120
    assert (home / "runtime_status.json").stat().st_mode & 0o777 == 0o600

    # User clicks "暂停同步 1 小时" while an in-flight daemon cycle finishes 1s later:
    # daemon writing runtime_status.json MUST NOT overwrite control_state.json's paused_until!
    t_pause = t1 + timedelta(minutes=2)
    store.pause_for_seconds(3600, now=t_pause)
    store.record_cycle_result(
        {
            "status": "ok",
            "active_wxid": "wxid_work_danil",
            "pushed_messages": 5,
            "scanned_conversations": 18,
        },
        daemon_pid=43210,
        now=t_pause + timedelta(seconds=1),
    )

    snap_paused = store.read_effective_status(now=t_pause + timedelta(minutes=5))
    assert snap_paused["state"] == "paused"
    assert snap_paused["is_paused"] is True
    assert snap_paused["pause_mode"] == "timed"
    assert snap_paused["pushed_today_count"] == 125

    # Crossing Beijing midnight (2026-12-23 16:05 UTC == 2026-12-24 00:05 Beijing):
    # pushed_today_count rolls over to 0 immediately on read AND resets on next push!
    t_next_day_bj = datetime(2026, 12, 23, 16, 5, 0, tzinfo=timezone.utc)
    snap_midnight = store.read_effective_status(now=t_next_day_bj)
    assert snap_midnight["pushed_today_count"] == 0
    assert snap_midnight["is_paused"] is True  # 1-hour pause still has ~47m left

    # After 1 hour elapses, timed pause auto-expires cleanly without manual resume!
    t_after_1h = t_pause + timedelta(seconds=3601)
    snap_expired = store.read_effective_status(now=t_after_1h)
    assert snap_expired["is_paused"] is False
    assert snap_expired["state"] == "online"

    # Next day's push starts fresh from 0
    store.record_cycle_result(
        {
            "status": "ok",
            "active_wxid": "wxid_work_danil",
            "pushed_messages": 9,
            "scanned_conversations": 18,
        },
        daemon_pid=43210,
        now=t_after_1h + timedelta(seconds=10),
    )
    assert store.read_effective_status(now=t_after_1h + timedelta(seconds=12))["pushed_today_count"] == 9


def test_daemon_loop_respects_manual_pause_and_wakes_immediately_on_sigusr1(tmp_path: Path, monkeypatch):
    from wechat_agent.collector_daemon import cli
    from wechat_agent.collector_daemon.status_store import CollectorStatusStore

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")
    cfg = cli.load_collector_config(cfg_path)
    store = CollectorStatusStore(home, config_path=cfg_path)

    cycle_calls: list[str] = []

    class FakeDaemon:
        def __init__(self, _cfg):
            self.cfg = _cfg

        async def run_sync_cycle(self):
            cycle_calls.append("ran")
            return {
                "status": "ok",
                "active_wxid": "wxid_work_danil",
                "pushed_messages": 3,
                "scanned_conversations": 4,
            }

    monkeypatch.setattr(cli, "CollectorDaemon", FakeDaemon)

    # Start in manual pause: initial cycle must NOT pull/push WeChat messages!
    store.pause_indefinitely()

    async def drive():
        task = asyncio.create_task(cli._daemon_loop(cfg, interval_seconds=180, config_path=cfg_path))
        await asyncio.sleep(0.12)
        assert cycle_calls == []
        assert store.read_effective_status()["state"] == "paused"

        # Clicking "立即同步最新消息" requests a one-shot force sync + sends SIGUSR1 -> runs 1 cycle immediately!
        store.request_force_sync()
        os.kill(os.getpid(), signal.SIGUSR1)
        for _ in range(30):
            if len(cycle_calls) == 1:
                break
            await asyncio.sleep(0.05)
        assert len(cycle_calls) == 1
        # Still manually paused after one-shot manual sync, with today's count updated to 3
        eff = store.read_effective_status()
        assert eff["pushed_today_count"] == 3
        assert eff["is_paused"] is True

        # Clicking "恢复自动同步" clears pause + sends SIGUSR1 -> wakes immediately without waiting 180s!
        store.resume_sync()
        os.kill(os.getpid(), signal.SIGUSR1)
        for _ in range(30):
            if len(cycle_calls) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(cycle_calls) >= 2
        eff2 = store.read_effective_status()
        assert eff2["is_paused"] is False
        assert eff2["state"] == "online"
        assert eff2["pushed_today_count"] == 6

        os.kill(os.getpid(), signal.SIGTERM)
        rc = await asyncio.wait_for(task, timeout=3.0)
        assert rc == 0

    asyncio.run(drive())


def test_macos_dialog_account_picker_escapes_special_nicknames_via_argv_and_falls_back(monkeypatch):
    import subprocess
    from wechat_agent.collector_daemon.cli import select_wechat_account_candidate
    from wechat_agent.collector_daemon.macos_dialogs import (
        ask_rebind_purge_mode_macos_dialog,
        choose_account_via_macos_dialog,
    )

    candidates = [
        {
            "wxid": "wxid_personal_01",
            "nickname": '张张 "私人" \'生活号\' \\ 🏠',
            "is_live": False,
            "session_previews": ["老妈", "家庭群"],
        },
        {
            "wxid": "wxid_work_02",
            "nickname": 'Danil "EU" 77',
            "is_live": True,
            "session_previews": ["德国DTM2头程群", "蓝禾王总"],
        },
    ]

    captured_cmds: list[list[str]] = []

    def fake_runner_select(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        # Verify zero nickname interpolation inside AppleScript source (`cmd[2]`)!
        script_src = cmd[2]
        assert "Danil" not in script_src
        assert "私人" not in script_src
        # argv items carry the labels safely; simulate user picking item 2 (default live item)
        default_label = cmd[4]
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{default_label}\n", stderr="")

    chosen, status = choose_account_via_macos_dialog(candidates, runner=fake_runner_select)
    assert status == "selected"
    assert chosen is not None and chosen["wxid"] == "wxid_work_02"
    assert len(captured_cmds) == 1

    # Cancel button in native dialog raises clean cancellation error
    def fake_runner_cancel(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="\n", stderr="")

    chosen_cancel, st_cancel = choose_account_via_macos_dialog(candidates, runner=fake_runner_cancel)
    assert chosen_cancel is None and st_cancel == "cancelled"

    # When osascript fails (e.g. headless SSH session), select_wechat_account_candidate falls back to TTY input_fn
    # without ever spawning real osascript on macOS!
    patched_osascript_calls: list[list[str]] = []

    def _fake_failing_osascript(cmd, **kw):
        patched_osascript_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no window server")

    monkeypatch.setattr(
        "wechat_agent.collector_daemon.macos_dialogs.subprocess.run",
        _fake_failing_osascript,
    )
    tty_prompts: list[str] = []
    picked_fallback = select_wechat_account_candidate(
        candidates,
        prefer_gui=True,
        input_fn=lambda prompt: (tty_prompts.append(prompt) or "2"),
        output_fn=lambda _line: None,
    )
    assert len(patched_osascript_calls) == 1
    assert picked_fallback["wxid"] == "wxid_work_02"
    assert len(tty_prompts) == 1

    # Purge-vs-keep confirmation dialog parses button result safely via argv
    mode_purge = ask_rebind_purge_mode_macos_dialog(
        '张张 "私人"',
        'Danil "EU" 77',
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="切换并清除旧号私聊\n", stderr=""),
    )
    assert mode_purge == "purge"

    mode_keep = ask_rebind_purge_mode_macos_dialog(
        "旧工作号",
        "新工作号",
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="直接切换（保留旧记录）\n", stderr=""),
    )
    assert mode_keep == "keep"


def test_cloud_rebind_endpoint_and_fallback_after_web_purge(tmp_path: Path, monkeypatch):
    from contextlib import closing
    from fastapi.testclient import TestClient
    import httpx

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.auth import hash_password
    from wechat_agent.collector_daemon import cli
    from wechat_agent.config import Settings
    from wechat_agent.storage.db import open_existing_db

    cloud_dir = tmp_path / "cloud_data"
    settings = Settings(
        data_dir=cloud_dir,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="menubar-rebind-secret-32-chars-ok",
    )
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as client:
        with closing(open_existing_db(app.state.database_path)) as conn:
            conn.execute(
                """
                INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
                VALUES ('u_danil', 'danil', '欧区Danil', ?, 'rep', '["eu"]', 1)
                """,
                (hash_password("pass_123"),),
            )
            conn.commit()

        login_res = client.post("/api/cloud/auth/login", json={"username": "danil", "password": "pass_123"})
        assert login_res.status_code == 200
        bind_tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        cfg_path = tmp_path / "mac_home" / "config.json"
        transport = httpx.ASGITransport(app=app)

        # 1. Initial bind (accidentally bound personal WeChat `wxid_personal_oops`)
        asyncio.run(
            cli.async_bind_collector(
                config_path=cfg_path,
                cloud_base_url="https://127.0.0.1:8443",
                bind_token=bind_tok,
                selected_wxid="wxid_personal_oops",
                selected_nickname="私人生活号",
                cloud_transport=transport,
            )
        )
        saved_cfg_1 = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_cfg_1["expected_wxid"] == "wxid_personal_oops"
        assert saved_cfg_1["bind_token"] == bind_tok

        # Push one private chat under misbound personal WeChat
        p_res = client.post(
            "/api/collector/v1/push",
            headers={"Authorization": f"Bearer {saved_cfg_1['collector_token']}"},
            json={
                "active_wechat_wxid": "wxid_personal_oops",
                "contacts": [{"contact_id": "wxid_secret_family", "remark": "家人", "nickname": "Family"}],
                "conversations": [{"conversation_id": "wxid_secret_family", "kind": "private", "title": "家人"}],
                "messages": [
                    {
                        "conversation_id": "wxid_secret_family",
                        "conversation_kind": "private",
                        "server_id": "91001",
                        "sender_id": "wxid_secret_family",
                        "sent_at": "2026-12-23T08:00:00Z",
                        "kind": "text",
                        "body": "家庭私密对话不应保留",
                    }
                ],
            },
        )
        assert p_res.status_code == 200

        # 2. Switch to real work WeChat `wxid_work_danil` via Menu Bar rebind with `purge_previous=True`!
        terminated_workers: list[Path] = []
        monkeypatch.setattr(
            cli,
            "terminate_collector_wx_cli_workers",
            lambda home_p, wx_bin=None: terminated_workers.append(Path(home_p)),
        )
        rebind_res = asyncio.run(
            cli.async_rebind_collector(
                config_path=cfg_path,
                selected_wxid="wxid_work_danil",
                selected_nickname="Danil工作号",
                purge_previous=True,
                cloud_transport=transport,
            )
        )
        assert rebind_res["ok"] is True
        assert terminated_workers == [cfg_path.parent]

        saved_cfg_2 = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_cfg_2["expected_wxid"] == "wxid_work_danil"
        assert saved_cfg_2["selected_nickname"] == "Danil工作号"
        assert saved_cfg_2["collector_token"] != saved_cfg_1["collector_token"]

        # Old personal token is revoked & private message is physically wiped
        assert (
            client.post(
                "/api/collector/v1/heartbeat",
                headers={"Authorization": f"Bearer {saved_cfg_1['collector_token']}"},
                json={"active_wechat_wxid": "wxid_personal_oops"},
            ).status_code
            == 401
        )
        with closing(open_existing_db(app.state.database_path, readonly=True)) as conn:
            rem = conn.execute("SELECT COUNT(*) FROM messages WHERE body LIKE '%家庭私密对话%'").fetchone()[0]
            assert rem == 0

        # 3. Even if user first clicks "解绑并清除" on the Web UI (revoking collector_token),
        # Menu Bar rebind still succeeds seamlessly via stored `bind_token` fallback!
        web_purge = client.post("/api/cloud/me/collectors/wxid_work_danil/unbind-purge")
        assert web_purge.status_code == 200
        rebind_after_web_purge = asyncio.run(
            cli.async_rebind_collector(
                config_path=cfg_path,
                selected_wxid="wxid_work_danil_v2",
                selected_nickname="Danil二号机",
                purge_previous=False,
                cloud_transport=transport,
            )
        )
        assert rebind_after_web_purge["ok"] is True
        saved_cfg_3 = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_cfg_3["expected_wxid"] == "wxid_work_danil_v2"


def test_menubar_controller_view_models_actions_deep_links_and_rebind(tmp_path: Path):
    from datetime import datetime, timezone
    from wechat_agent.collector_daemon.menubar import (
        CollectorMenuBarController,
        build_menubar_view_model,
    )
    from wechat_agent.collector_daemon.status_store import CollectorStatusStore

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")
    store = CollectorStatusStore(home, config_path=cfg_path)

    t0 = datetime(2026, 12, 23, 9, 0, 0, tzinfo=timezone.utc)
    store.record_cycle_result(
        {"status": "ok", "active_wxid": "wxid_work_danil", "pushed_messages": 273, "scanned_conversations": 22},
        now=t0,
    )

    # 1. Online state view model
    vm_online = build_menubar_view_model(store.read_effective_status(now=t0))
    assert vm_online.title == "🟢 头程采集"
    assert vm_online.account_line == "工作微信：Danil77（在线）"
    assert "刚刚" in vm_online.summary_line and "273 条" in vm_online.summary_line
    assert vm_online.is_manually_paused is False

    # 2. Account mismatch circuit breaker view model
    store.record_cycle_result({"status": "paused_account_mismatch", "pushed_messages": 0}, now=t0)
    vm_mismatch = build_menubar_view_model(store.read_effective_status(now=t0))
    assert vm_mismatch.title == "🟡 已暂停"
    assert "非绑定" in vm_mismatch.account_line
    assert "当前登录非绑定工作号" in vm_mismatch.summary_line

    # 3. Error state view model
    store.record_cycle_result({"status": "wx_cli_not_ready", "pushed_messages": 0}, now=t0)
    vm_err = build_menubar_view_model(store.read_effective_status(now=t0))
    assert vm_err.title == "🔴 需处理"
    assert "桌面微信尚未登录" in vm_err.summary_line

    # 4. Controller actions: deep links, pause/resume, instant sync fallback + notification, and GUI rebind
    opened_urls: list[str] = []
    opened_paths: list[Path] = []
    notifications: list[tuple[str, str, str]] = []
    rebind_calls: list[dict] = []

    def fake_run_once(_cfg_p: Path):
        nonce = store.pending_force_sync_nonce()
        return store.record_cycle_result(
            {"status": "ok", "active_wxid": "wxid_work_danil", "pushed_messages": 7, "scanned_conversations": 10},
            handled_force_nonce=nonce,
        )

    ctrl = CollectorMenuBarController(
        cfg_path,
        url_opener=lambda u: opened_urls.append(u) or True,
        open_path_fn=lambda p: opened_paths.append(Path(p)) or True,
        notify_fn=lambda title, sub, msg: notifications.append((title, sub, msg)) or True,
        alert_fn=lambda title, msg: True,
        wake_daemon_fn=lambda _p: False,  # Simulate daemon not awake so fallback run_once executes
        run_once_fn=fake_run_once,
        discover_candidates_fn=lambda _bin, _url: [
            {"wxid": "wxid_work_danil", "nickname": "Danil77", "is_live": False, "session_previews": ["旧群"]},
            {"wxid": "wxid_work_new", "nickname": "Danil欧区新号", "is_live": True, "session_previews": ["德国卡航群"]},
        ],
        choose_account_fn=lambda cands, current_bound_wxid="": (cands[1], "selected"),
        ask_rebind_mode_fn=lambda old_l, new_l: "purge",
        rebind_fn=lambda **kw: rebind_calls.append(kw) or {"ok": True},
    )

    ctrl.open_workspace()
    ctrl.open_blacklist_settings()
    assert opened_urls == [
        "https://203.0.113.10/",
        "https://203.0.113.10/?page=settings#blacklist",
    ]

    ctrl.pause_one_hour()
    assert ctrl.current_view_model().title == "🟡 已暂停"
    assert ctrl.current_view_model().is_manually_paused is True

    ctrl.resume_auto_sync(background=False)
    assert ctrl.current_view_model().is_manually_paused is False
    assert ctrl.current_view_model().title == "🟢 头程采集"

    ctrl.trigger_sync_now(background=False)
    ctrl.poll_status_and_notify()
    assert any("7 条" in msg for (_t, _s, msg) in notifications)

    ctrl.rebind_wechat_account(background=False)
    assert len(rebind_calls) == 1
    assert rebind_calls[0]["selected_wxid"] == "wxid_work_new"
    assert rebind_calls[0]["purge_previous"] is True

    ctrl.open_logs()
    assert len(opened_paths) == 1
    assert opened_paths[0].parent == home / "logs"


def test_rumps_menubar_adapter_and_single_instance_lock(tmp_path: Path, monkeypatch):
    import fcntl
    import types
    from wechat_agent.collector_daemon import cli, menubar

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")

    # 1. Build a lightweight fake `rumps` module to verify native menu wiring & quit-without-stopping-daemon on Linux
    quit_called: list[bool] = []
    dock_hidden: list[int] = []

    class FakeMenuItem:
        def __init__(self, title: str, callback=None):
            self.title = title
            self.callback = callback

        def set_callback(self, cb):
            self.callback = cb

    class FakeTimer:
        def __init__(self, callback, interval):
            self.callback = callback
            self.interval = interval
            self.started = False

        def start(self):
            self.started = True

    class FakeApp:
        last_instance = None

        def __init__(self, name: str, title: str = "", quit_button=None):
            self.name = name
            self.title = title
            self.quit_button = quit_button
            self.menu: list = []
            FakeApp.last_instance = self

        def run(self):
            # Simulate one timer refresh tick and clicking "退出状态栏图标"
            for item in self.menu:
                if isinstance(item, FakeMenuItem) and item.title == "退出状态栏图标":
                    item.callback(item)
                    break

    fake_rumps = types.SimpleNamespace(
        App=FakeApp,
        MenuItem=FakeMenuItem,
        Timer=FakeTimer,
        separator="---",
        quit_application=lambda: quit_called.append(True),
    )

    monkeypatch.setitem(__import__("sys").modules, "rumps", fake_rumps)
    monkeypatch.setattr(menubar, "_hide_macos_dock_icon", lambda: dock_hidden.append(1))

    rc = cli.main(["--config", str(cfg_path), "menubar"])
    assert rc == 0
    assert dock_hidden == [1]
    assert quit_called == [True]
    assert FakeApp.last_instance is not None
    menu_titles = [m.title for m in FakeApp.last_instance.menu if isinstance(m, FakeMenuItem)]
    assert "立即同步最新消息" in menu_titles
    assert "暂停同步 1 小时" in menu_titles
    assert "打开半托头程CRM工作台" in menu_titles
    assert "管理个人同步黑名单..." in menu_titles
    assert "切换 / 重新绑定工作微信..." in menu_titles
    assert "查看采集运行日志" in menu_titles
    assert "退出状态栏图标" in menu_titles

    # 2. Single-instance flock guard: if menubar.lock is already held, second launch exits 0 immediately without launching App!
    FakeApp.last_instance = None
    lock_fp = open(home / "menubar.lock", "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc_dup = menubar.run_menubar_app(cfg_path)
        assert rc_dup == 0
        assert FakeApp.last_instance is None
    finally:
        lock_fp.close()


def test_cloud_install_script_and_bundle_provision_aqua_menubar_launchagent(tmp_path: Path):
    import io
    import subprocess
    import tarfile
    from fastapi.testclient import TestClient

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.config import Settings

    REPO_ROOT = Path(__file__).resolve().parents[1]
    settings = Settings(
        data_dir=tmp_path / "cloud_data",
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="menubar-install-secret-32-chars-ok",
    )
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "admin_password_123"}).status_code == 200
        bind_tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        sh_res = client.get("/api/collector/v1/install.sh", params={"token": bind_tok})
        assert sh_res.status_code == 200
        sh_text = sh_res.text
        assert "com.temucrm.wechat-collector-menubar.plist" in sh_text
        assert "<key>LimitLoadToSessionType</key>" in sh_text
        assert "<string>Aqua</string>" in sh_text
        assert "<key>SuccessfulExit</key>" in sh_text
        assert "rumps" in sh_text

        # Validate generated install.sh bash syntax cleanly
        gen_sh = tmp_path / "generated_install.sh"
        gen_sh.write_text(sh_text, encoding="utf-8")
        subprocess.run(["bash", "-n", str(gen_sh)], check=True)

        # Validate scripts/install-mac-collector.sh also provisions menubar LaunchAgent and passes bash -n
        local_sh = REPO_ROOT / "scripts/install-mac-collector.sh"
        local_txt = local_sh.read_text(encoding="utf-8")
        assert "com.temucrm.wechat-collector-menubar.plist" in local_txt
        subprocess.run(["bash", "-n", str(local_sh)], check=True)

        # Validate bundle.tar.gz packs all new Menu Bar modules
        bundle_res = client.get("/api/collector/v1/bundle.tar.gz", params={"token": bind_tok})
        assert bundle_res.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(bundle_res.content), mode="r:gz") as tf:
            names = set(tf.getnames())
        assert "src/wechat_agent/collector_daemon/menubar.py" in names
        assert "src/wechat_agent/collector_daemon/status_store.py" in names
        assert "src/wechat_agent/collector_daemon/macos_dialogs.py" in names


def test_review_fix_cross_tenant_bind_and_rebind_hijack_rejected_without_purging_caller(tmp_path: Path):
    from contextlib import closing
    from fastapi.testclient import TestClient

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.auth import hash_password
    from wechat_agent.config import Settings
    from wechat_agent.storage.db import open_existing_db

    settings = Settings(
        data_dir=tmp_path / "cloud_data",
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cross-tenant-rebind-secret-32-ok",
    )
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as anon:
        with closing(open_existing_db(app.state.database_path)) as conn:
            conn.execute(
                """
                INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
                VALUES
                  ('u_alice', 'alice', '欧区Alice', ?, 'rep', '["eu"]', 1),
                  ('u_bob', 'bob', '欧区Bob', ?, 'rep', '["eu"]', 1)
                """,
                (hash_password("pass_123"), hash_password("pass_123")),
            )
            conn.commit()

        alice_client = TestClient(app)
        assert alice_client.post("/api/cloud/auth/login", json={"username": "alice", "password": "pass_123"}).status_code == 200
        alice_bind_tok = alice_client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        bob_client = TestClient(app)
        assert bob_client.post("/api/cloud/auth/login", json={"username": "bob", "password": "pass_123"}).status_code == 200
        bob_bind_tok = bob_client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]

        alice_col_tok = anon.post(
            "/api/collector/v1/bind",
            json={"bind_token": alice_bind_tok, "collector_wxid": "wxid_alice_01", "wechat_nickname": "Alice号"},
        ).json()["collector_token"]
        bob_col_tok = anon.post(
            "/api/collector/v1/bind",
            json={"bind_token": bob_bind_tok, "collector_wxid": "wxid_bob_01", "wechat_nickname": "Bob号"},
        ).json()["collector_token"]

        # Alice pushes a legitimate private chat
        assert (
            anon.post(
                "/api/collector/v1/push",
                headers={"Authorization": f"Bearer {alice_col_tok}"},
                json={
                    "active_wechat_wxid": "wxid_alice_01",
                    "contacts": [{"contact_id": "wxid_alice_peer", "remark": "Alice客户", "nickname": "ClientA"}],
                    "conversations": [{"conversation_id": "wxid_alice_peer", "kind": "private", "title": "Alice客户"}],
                    "messages": [
                        {
                            "conversation_id": "wxid_alice_peer",
                            "conversation_kind": "private",
                            "server_id": "77001",
                            "sender_id": "wxid_alice_peer",
                            "sent_at": "2026-12-23T09:00:00Z",
                            "kind": "text",
                            "body": "Alice正常业务对话不应因换绑冲突被误删",
                        }
                    ],
                },
            ).status_code
            == 200
        )

        # 1. Alice attempts to rebind onto Bob's `wxid_bob_01` with `purge_previous=True`: MUST return 409!
        hijack_rebind = anon.post(
            "/api/collector/v1/rebind",
            headers={"Authorization": f"Bearer {alice_col_tok}"},
            json={"collector_wxid": "wxid_bob_01", "wechat_nickname": "抢号测试", "purge_previous": True},
        )
        assert hijack_rebind.status_code == 409

        # 2. Alice attempts to self-bind onto Bob's `wxid_bob_01`: MUST also return 409!
        hijack_bind = anon.post(
            "/api/collector/v1/bind",
            json={"bind_token": alice_bind_tok, "collector_wxid": "wxid_bob_01", "wechat_nickname": "抢号测试"},
        )
        assert hijack_bind.status_code == 409

        # 3. Bob's token AND Alice's original token + Alice's private messages remain 100% intact!
        assert (
            anon.post(
                "/api/collector/v1/heartbeat",
                headers={"Authorization": f"Bearer {bob_col_tok}"},
                json={"active_wechat_wxid": "wxid_bob_01"},
            ).status_code
            == 200
        )
        assert (
            anon.post(
                "/api/collector/v1/heartbeat",
                headers={"Authorization": f"Bearer {alice_col_tok}"},
                json={"active_wechat_wxid": "wxid_alice_01"},
            ).status_code
            == 200
        )
        with closing(open_existing_db(app.state.database_path, readonly=True)) as conn:
            msg_cnt = conn.execute("SELECT COUNT(*) FROM messages WHERE body LIKE '%Alice正常业务对话%'").fetchone()[0]
            assert msg_cnt == 1


def test_review_fix_read_effective_status_is_pure_read_and_fallback_run_once_respects_collector_lock(
    tmp_path: Path, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    import fcntl
    from wechat_agent.collector_daemon import menubar
    from wechat_agent.collector_daemon.status_store import CollectorStatusStore

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")
    store = CollectorStatusStore(home, config_path=cfg_path)

    t0 = datetime(2026, 12, 23, 9, 0, 0, tzinfo=timezone.utc)
    store.pause_for_seconds(60, now=t0)
    ctrl_mtime_before = store.control_state_path.stat().st_mtime_ns
    ctrl_raw_before = store.control_state_path.read_text(encoding="utf-8")

    # Reading after expiry reports is_paused=False WITHOUT mutating control_state.json on disk!
    eff = store.read_effective_status(now=t0 + timedelta(seconds=120))
    assert eff["is_paused"] is False
    assert store.control_state_path.read_text(encoding="utf-8") == ctrl_raw_before
    assert store.control_state_path.stat().st_mtime_ns == ctrl_mtime_before

    # When collector.lock is already held by a running daemon, _default_run_once must NOT run a concurrent cycle!
    ran_cycles: list[bool] = []

    class BoomDaemon:
        def __init__(self, _cfg):
            pass

        async def run_sync_cycle(self):
            ran_cycles.append(True)
            return {"status": "ok", "pushed_messages": 1}

    monkeypatch.setattr(menubar, "CollectorDaemon", BoomDaemon)
    lock_fp = open(home / "collector.lock", "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = menubar._default_run_once(cfg_path)
        assert ran_cycles == []
        assert res.get("skipped_locked") is True
    finally:
        lock_fp.close()


def test_review_fix_stop_managed_waits_for_menubar_exit_to_release_lock(tmp_path: Path):
    import fcntl
    import subprocess
    import sys
    from wechat_agent.collector_daemon.cli import stop_managed

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")
    lock_path = home / "menubar.lock"
    pid_path = home / "menubar.pid"

    # Spawn a subprocess holding menubar.lock that takes ~0.25s after SIGTERM before exiting
    child_code = (
        "import fcntl, signal, sys, time\n"
        f"fp = open({str(lock_path)!r}, 'a+')\n"
        "fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "stop = False\n"
        "def _h(s, f):\n"
        "    global stop\n"
        "    stop = True\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
        "while not stop:\n"
        "    time.sleep(0.02)\n"
        "time.sleep(0.25)\n"
        "sys.exit(0)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, "wechat-collector", "--config", str(cfg_path), "menubar"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")

        stop_managed(cfg_path, None, include_menubar=True)

        # Immediately after stop_managed returns, menubar.lock MUST already be free to acquire!
        check_fp = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(check_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            check_fp.close()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)


def test_reinstall_without_closing_old_collector_stops_implicit_config_daemon(tmp_path: Path, monkeypatch):
    import fcntl
    import subprocess
    import sys
    from wechat_agent.collector_daemon import cli

    home = tmp_path / ".wechat-agent-collector"
    cfg_path = _write_sample_config(home / "config.json")
    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", cfg_path)
    lock_path = home / "collector.lock"

    # Simulate an old collector daemon started WITHOUT `--config` (and even with missing collector.pid!)
    child_code = (
        "import fcntl, signal, sys, time\n"
        f"fp = open({str(lock_path)!r}, 'a+')\n"
        "fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, "wechat_agent.collector_daemon.cli", "daemon", "--interval", "180"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        # Note: even without collector.pid or explicit --config flag, stop_managed must terminate it!
        cli.stop_managed(cfg_path, None, include_menubar=True)

        check_fp = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(check_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            check_fp.close()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)


def test_multi_conversation_push_batching_and_scoped_seed_offline_signals_prevent_on2_hang(
    tmp_path: Path, monkeypatch
):
    from contextlib import closing
    import time
    from fastapi.testclient import TestClient
    import httpx

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.ingest import register_or_update_collector
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon
    from wechat_agent.config import Settings
    from wechat_agent.storage.db import open_existing_db
    from wechat_agent.v2 import rolling_engine
    from wechat_agent.v2.companies_service import create_company

    cloud_dir = tmp_path / "cloud_data"
    app = create_app(Settings(data_dir=cloud_dir, run_mode="cloud"), Services(auto_run=True))
    with TestClient(app):
        pass

    with closing(open_existing_db(app.state.database_path)) as conn:
        # Pre-seed 30 unrelated companies to verify /push does NOT full-scan all 30 companies on every push!
        for i in range(30):
            cid = f"wxid_old_merchant_{i}"
            conn.execute(
                "INSERT INTO contacts(account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state) VALUES (?, ?, ?, ?, 0, 'merchant', 1, 'active')",
                (CLOUD_SHARED_ACCOUNT_ID, cid, f"存量客户{i}", f"Old{i}"),
            )
            create_company(conn, CLOUD_SHARED_ACCOUNT_ID, f"存量公司{i}", primary_contact_id=cid, region="eu")
        _, raw_token = register_or_update_collector(
            conn,
            collector_wxid="wxid_work_danil",
            display_name="Danil77",
            default_region="eu",
            rotate_token=True,
        )
        conn.commit()
    assert raw_token is not None

    # Spy on seed_offline_company_signals to verify scoped parameters are passed
    seed_calls: list[dict] = []
    orig_seed = rolling_engine.seed_offline_company_signals

    def spy_seed(conn, account_id, **kwargs):
        seed_calls.append(dict(kwargs))
        return orig_seed(conn, account_id, **kwargs)

    monkeypatch.setattr(rolling_engine, "seed_offline_company_signals", spy_seed)

    now_ts = int(time.time())
    contacts = []
    sessions = []
    messages_by_chat = {}
    for idx in range(25):
        peer = f"wxid_small_peer_{idx}"
        rem = "商家-德国新客李总" if idx == 0 else f"普通联系人{idx}"
        contacts.append({"user_name": peer, "remark": rem, "nick_name": rem})
        sessions.append({"username": peer, "display_name": rem})
        messages_by_chat[peer] = [
            {
                "sort_seq": 1,
                "server_id": 80000 + idx * 10 + 1,
                "msg_type": 1,
                "sub_type": 0,
                "sender": peer,
                "talker": peer,
                "create_time": now_ts - 120,
                "content": {"Text": "德国DTM2卡航50箱询价 EU-FH261223000188" if idx == 0 else f"短消息 {idx}"},
                "status": 0,
            },
            {
                "sort_seq": 2,
                "server_id": 80000 + idx * 10 + 2,
                "msg_type": 1,
                "sub_type": 0,
                "sender": peer,
                "talker": peer,
                "create_time": now_ts - 60,
                "content": {"Text": f"补充消息 {idx}"},
                "status": 0,
            },
        ]

    push_http_calls = 0
    asgi_transport = httpx.ASGITransport(app=app)

    class CountingCloudTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal push_http_calls
            if request.url.path == "/api/collector/v1/push":
                push_http_calls += 1
            return await asgi_transport.handle_async_request(request)

    def wx_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/api/v1/health":
            return httpx.Response(200, json={"ready": True, "current_account": {"wxid": "wxid_work_danil", "name": "Danil77"}})
        if p in ("/api/v1/contacts", "/api/v1/identity/contacts"):
            return httpx.Response(200, json={"items": contacts, "paging": {"has_more": False}, "stats": {}})
        if p == "/api/v1/sessions":
            return httpx.Response(200, json={"items": sessions, "paging": {"has_more": False}, "stats": {}})
        if p == "/api/v1/messages":
            c = request.url.params.get("contact", "")
            off = int(request.url.params.get("offset", "0"))
            all_m = messages_by_chat.get(c, [])
            sl = all_m[off : off + 200]
            return httpx.Response(
                200,
                json={"items": sl, "paging": {"has_more": off + len(sl) < len(all_m), "total": len(all_m)}, "stats": {}},
            )
        return httpx.Response(200, json={"items": [], "paging": {"has_more": False}, "stats": {}})

    cfg = CollectorConfig(
        cloud_base_url="https://cloud.example.invalid",
        collector_token=raw_token,
        expected_wxid="wxid_work_danil",
        state_db_path=tmp_path / "collector_state.sqlite3",
        push_batch_size=200,
    )
    daemon = CollectorDaemon(
        cfg,
        cloud_transport=CountingCloudTransport(),
        wx_transport=httpx.MockTransport(wx_handler),
    )
    res = asyncio.run(daemon.run_sync_cycle())
    assert res["status"] == "ok"
    assert res["pushed_messages"] == 50
    # 25 small conversations (50 messages <= 200) MUST coalesce into 1 single push HTTP request (not 25)!
    assert push_http_calls == 1
    assert len(seed_calls) == 1
    assert seed_calls[0].get("only_contact_ids") is not None

    # And the explicit merchant remark contact + EU-FH order were still seeded immediately!
    with closing(open_existing_db(app.state.database_path, readonly=True)) as conn:
        order_cnt = conn.execute(
            "SELECT COUNT(*) FROM company_shipments WHERE order_no = 'EU-FH261223000188'"
        ).fetchone()[0]
        assert order_cnt == 1


def test_run_once_time_budget_streams_stderr_progress_and_install_sh_avoids_silent_capture(
    tmp_path: Path, capsys
):
    import time
    from fastapi.testclient import TestClient
    import httpx

    from wechat_agent.api.app import Services, create_app
    from wechat_agent.cloud.ingest import register_or_update_collector
    from wechat_agent.collector_daemon.pusher import CollectorConfig, CollectorDaemon
    from wechat_agent.config import Settings
    from wechat_agent.storage.db import open_existing_db
    from contextlib import closing

    app = create_app(
        Settings(
            data_dir=tmp_path / "cloud_data",
            run_mode="cloud",
            admin_init_username="admin",
            admin_init_password="admin_password_123",
            session_secret="budget-progress-secret-32-chars-ok",
        ),
        Services(auto_run=False),
    )
    with TestClient(app) as client:
        assert client.post("/api/cloud/auth/login", json={"username": "admin", "password": "admin_password_123"}).status_code == 200
        tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = client.get(f"/api/collector/v1/install.sh?token={tok}").text
        # install.sh must NOT swallow stderr via `run-once 2>&1`, must bound initial foreground sync, and fast-timeout mirror!
        assert 'run-once 2>&1' not in install_sh
        assert "--max-seconds" in install_sh and "--progress" in install_sh
        assert "--timeout 5 --retries 1" in install_sh

    with closing(open_existing_db(app.state.database_path)) as conn:
        _, raw_token = register_or_update_collector(
            conn,
            collector_wxid="wxid_work_danil",
            display_name="Danil77",
            default_region="eu",
            rotate_token=True,
        )
        conn.commit()
    assert raw_token is not None

    now_ts = int(time.time())
    sessions = [{"username": f"wxid_slow_{i}", "display_name": f"慢会话{i}"} for i in range(20)]

    class SlowWxTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            p = request.url.path
            if p == "/api/v1/health":
                return httpx.Response(200, json={"ready": True, "current_account": {"wxid": "wxid_work_danil", "name": "Danil77"}})
            if p == "/api/v1/sessions":
                return httpx.Response(200, json={"items": sessions, "paging": {"has_more": False}, "stats": {}})
            if p == "/api/v1/messages":
                await asyncio.sleep(0.02)
                c = request.url.params.get("contact", "")
                off = int(request.url.params.get("offset", "0"))
                if off > 0:
                    return httpx.Response(200, json={"items": [], "paging": {"has_more": False, "total": 1}, "stats": {}})
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "sort_seq": 1,
                                "server_id": 99000 + abs(hash(c)) % 900,
                                "msg_type": 1,
                                "sub_type": 0,
                                "sender": c,
                                "talker": c,
                                "create_time": now_ts - 30,
                                "content": {"Text": "测试首扫限时分批"},
                                "status": 0,
                            }
                        ],
                        "paging": {"has_more": False, "total": 1},
                        "stats": {},
                    },
                )
            return httpx.Response(200, json={"items": [], "paging": {"has_more": False}, "stats": {}})

    progress_lines: list[str] = []
    cfg = CollectorConfig(
        cloud_base_url="https://cloud.example.invalid",
        collector_token=raw_token,
        expected_wxid="wxid_work_danil",
        state_db_path=tmp_path / "budget_state.sqlite3",
    )
    daemon = CollectorDaemon(cfg, cloud_transport=httpx.ASGITransport(app=app), wx_transport=SlowWxTransport())
    res = asyncio.run(daemon.run_sync_cycle(time_budget_seconds=0.06, progress_cb=progress_lines.append))
    assert res["status"] == "ok"
    assert res.get("partial_initial_sync") is True
    assert 1 <= res["scanned_conversations"] < 20
    assert res["remaining_conversations"] == 20 - res["scanned_conversations"]
    assert res["pushed_messages"] == res["scanned_conversations"]
    assert len(progress_lines) >= 1


def test_collector_cli_uninstall_and_menubar_show_dock_and_sop_docs(tmp_path: Path, monkeypatch):
    import types
    from wechat_agent.collector_daemon import cli, menubar

    fake_home = tmp_path / "user_home"
    col_home = fake_home / ".wechat-agent-collector"
    la_dir = fake_home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True)
    cfg_path = _write_sample_config(col_home / "config.json")

    # 1. menubar --show-dock calls _show_macos_dock_icon instead of _hide_macos_dock_icon
    dock_shown: list[int] = []
    dock_hidden: list[int] = []

    class FakeMenuItem:
        def __init__(self, title: str, callback=None):
            self.title = title
            self.callback = callback

        def set_callback(self, cb):
            self.callback = cb

    class FakeTimer:
        def __init__(self, callback, interval):
            pass

        def start(self):
            pass

    class FakeApp:
        def __init__(self, name: str, title: str = "", quit_button=None):
            self.menu: list = []

        def run(self):
            for item in self.menu:
                if isinstance(item, FakeMenuItem) and item.title == "退出状态栏图标":
                    item.callback(item)
                    break

    fake_rumps = types.SimpleNamespace(
        App=FakeApp,
        MenuItem=FakeMenuItem,
        Timer=FakeTimer,
        separator="---",
        quit_application=lambda: None,
    )
    monkeypatch.setitem(__import__("sys").modules, "rumps", fake_rumps)
    monkeypatch.setattr(menubar, "_show_macos_dock_icon", lambda: dock_shown.append(1), raising=False)
    monkeypatch.setattr(menubar, "_hide_macos_dock_icon", lambda: dock_hidden.append(1))

    rc_dock = cli.main(["--config", str(cfg_path), "menubar", "--show-dock"])
    assert rc_dock == 0
    assert dock_shown == [1]
    assert dock_hidden == []

    # 2. uninstall unloads & deletes LaunchAgent plists, stops managed processes, and removes .wechat-agent-collector without touching cloud
    plist_names = (
        "com.temucrm.wechat-collector-menubar.plist",
        "com.temucrm.wechat-collector.plist",
        "com.temucrm.wx-cli-serve.plist",
    )
    for pn in plist_names:
        (la_dir / pn).write_text("<plist/>", encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    stopped_calls: list[tuple[Path, bool]] = []
    launchctl_calls: list[list[str]] = []
    monkeypatch.setattr(
        cli,
        "stop_managed",
        lambda cp, wx_bin=None, *, include_menubar=False: stopped_calls.append((Path(cp), include_menubar)),
    )
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kw: launchctl_calls.append(list(cmd)),
    )

    rc_uninst = cli.main(["--config", str(cfg_path), "uninstall"])
    assert rc_uninst == 0
    assert stopped_calls == [(cfg_path, True)]
    for pn in plist_names:
        assert not (la_dir / pn).exists(), f"{pn} should be removed by uninstall"
    assert not col_home.exists(), ".wechat-agent-collector directory should be removed by uninstall"

    # 3. USER_GUIDE.md documents install, uninstall, enable, disable, and menu bar / Dock commands
    repo_root = Path(__file__).resolve().parents[1]
    ug = (repo_root / "docs/USER_GUIDE.md").read_text(encoding="utf-8")
    for required_token in ("com.temucrm.wechat-collector.plist", "uninstall", "--show-dock", "launchctl"):
        assert required_token in ug, f"docs/USER_GUIDE.md missing collector SOP token: {required_token}"
    assert "输入备注名、昵称或群名下拉点选添加" not in ug
