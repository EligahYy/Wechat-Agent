"""macOS Top-Right Menu Bar Graphical Collector Assistant (`wechat-collector menubar`).

Runs in the user's `Aqua` graphical session (`LSUIElement` / `NSApplicationActivationPolicyAccessory` so
zero Dock icon appears), decoupling UI display & quick controls from the headless `wechat-collector daemon`.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Callable
import webbrowser

from .cli import (
    CollectorDaemon,
    async_rebind_collector,
    discover_local_wechat_candidates,
    load_collector_config,
    notify_running_daemon_sigusr1,
)
from .macos_dialogs import (
    ask_rebind_purge_mode_macos_dialog,
    choose_account_via_macos_dialog,
    send_macos_notification,
    show_macos_alert,
)
from .pusher import discover_default_wx_cli_binary
from .status_store import CollectorStatusStore


@dataclass(frozen=True)
class MenuBarViewModel:
    title: str
    account_line: str
    summary_line: str
    sync_now_title: str
    sync_now_enabled: bool
    is_manually_paused: bool
    workspace_enabled: bool


def build_menubar_view_model(eff_status: dict[str, Any]) -> MenuBarViewModel:
    state = str(eff_status.get("state") or "starting")
    disp = str(eff_status.get("bound_nickname") or eff_status.get("bound_wxid") or "").strip()
    today = int(eff_status.get("pushed_today_count") or 0)
    is_paused = bool(eff_status.get("is_paused"))
    cloud_url = str(eff_status.get("cloud_base_url") or "").strip()

    if state == "syncing":
        title = "🔄 同步中..."
    elif state in {"paused", "account_mismatch"}:
        title = "🟡 已暂停"
    elif state in {"error", "unbound"}:
        title = "🔴 需处理"
    else:
        title = "🟢 头程采集"

    if state == "unbound" or not disp:
        account_line = "工作微信：未绑定（请点击下方绑定）"
    elif state == "syncing":
        account_line = f"工作微信：{disp}（同步中）"
    elif state == "paused":
        account_line = f"工作微信：{disp}（已暂停）"
    elif state == "account_mismatch":
        account_line = f"工作微信：{disp}（当前登录非绑定号）"
    elif state == "error":
        account_line = f"工作微信：{disp}（需处理）"
    else:
        account_line = f"工作微信：{disp}（在线）"

    if state == "syncing":
        summary_line = f"正在同步最新消息... · 今日已推 {today} 条"
    elif state == "paused":
        hhmm = str(eff_status.get("pause_until_beijing_hhmm") or "").strip()
        if eff_status.get("pause_mode") == "timed" and hhmm:
            summary_line = f"已暂停（{hhmm} 自动恢复） · 今日已推 {today} 条"
        else:
            summary_line = f"已手动暂停自动同步 · 今日已推 {today} 条"
    elif state == "account_mismatch":
        summary_line = "当前登录非绑定工作号，已自动熔断暂停"
    elif state in {"error", "unbound"}:
        summary_line = str(eff_status.get("last_error") or "").strip() or "桌面微信未就绪或云端未连接"
    else:
        rel = str(eff_status.get("last_sync_relative") or "等待首次同步")
        summary_line = f"上次同步：{rel} · 今日已推 {today} 条"

    sync_now_enabled = state != "syncing" and state != "unbound"
    sync_now_title = "正在同步最新消息..." if state == "syncing" else "立即同步最新消息"

    return MenuBarViewModel(
        title=title,
        account_line=account_line,
        summary_line=summary_line,
        sync_now_title=sync_now_title,
        sync_now_enabled=sync_now_enabled,
        is_manually_paused=is_paused,
        workspace_enabled=bool(cloud_url),
    )


def _default_open_url(url: str) -> bool:
    if not url:
        return False
    if sys.platform == "darwin":
        proc = subprocess.run(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if proc.returncode == 0:
            return True
    return bool(webbrowser.open(url))


def _default_open_path(path: Path) -> bool:
    target = Path(path).expanduser()
    if sys.platform == "darwin":
        res = subprocess.run(["open", "-a", "Console", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if res.returncode == 0:
            return True
        res2 = subprocess.run(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return res2.returncode == 0
    return False


def _default_run_once(config_path: Path) -> dict[str, Any]:
    cfg_p = Path(config_path).expanduser()
    lock_dir = cfg_p.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_fp = open(lock_dir / "collector.lock", "a+", encoding="utf-8")
    try:
        try:
            import fcntl

            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                # Active background daemon already holds collector.lock; let it handle sync without racing.
                return {"status": "skipped_locked", "skipped_locked": True}
        except ImportError:
            pass

        store = CollectorStatusStore(lock_dir, config_path=cfg_p)
        nonce = store.pending_force_sync_nonce()
        cfg = load_collector_config(cfg_p)
        if not cfg.collector_token:
            return store.record_cycle_result({"status": "unbound_token_revoked", "pushed_messages": 0}, handled_force_nonce=nonce)
        store.mark_syncing()
        res = asyncio.run(CollectorDaemon(cfg).run_sync_cycle())
        return store.record_cycle_result(res, handled_force_nonce=nonce)
    finally:
        try:
            lock_fp.close()
        except Exception:
            pass


def _default_rebind(**kwargs: Any) -> dict[str, Any]:
    return asyncio.run(async_rebind_collector(**kwargs))


def _hide_macos_dock_icon() -> None:
    """Force macOS `NSApplicationActivationPolicyAccessory` (1) so Homebrew Python never shows a Dock icon."""
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory  # type: ignore[import-not-found]

        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    except Exception:
        pass


def _show_macos_dock_icon() -> None:
    """Set macOS `NSApplicationActivationPolicyRegular` (0) when user explicitly requests Dock icon display."""
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyRegular  # type: ignore[import-not-found]

        app_ns = NSApplication.sharedApplication()
        app_ns.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        app_ns.activateIgnoringOtherApps_(True)
    except Exception:
        pass


class CollectorMenuBarController:
    """Platform-independent state & action coordinator for the macOS top-right Menu Bar UI."""

    def __init__(
        self,
        config_path: Path,
        *,
        url_opener: Callable[[str], bool] = _default_open_url,
        open_path_fn: Callable[[Path], bool] = _default_open_path,
        notify_fn: Callable[[str, str, str], bool] = send_macos_notification,
        alert_fn: Callable[[str, str], bool] = show_macos_alert,
        wake_daemon_fn: Callable[[Path], bool] = notify_running_daemon_sigusr1,
        run_once_fn: Callable[[Path], dict[str, Any]] = _default_run_once,
        discover_candidates_fn: Callable[[Path | None, str], list[dict[str, Any]]] = discover_local_wechat_candidates,
        choose_account_fn: Callable[..., tuple[dict[str, Any] | None, str]] = choose_account_via_macos_dialog,
        ask_rebind_mode_fn: Callable[[str, str], str] = ask_rebind_purge_mode_macos_dialog,
        rebind_fn: Callable[..., dict[str, Any]] = _default_rebind,
    ) -> None:
        self.config_path = Path(config_path).expanduser()
        self.collector_home = self.config_path.parent
        self.store = CollectorStatusStore(self.collector_home, config_path=self.config_path)
        self._url_opener = url_opener
        self._open_path_fn = open_path_fn
        self._notify_fn = notify_fn
        self._alert_fn = alert_fn
        self._wake_daemon_fn = wake_daemon_fn
        self._run_once_fn = run_once_fn
        self._discover_candidates_fn = discover_candidates_fn
        self._choose_account_fn = choose_account_fn
        self._ask_rebind_mode_fn = ask_rebind_mode_fn
        self._rebind_fn = rebind_fn
        self._pending_notify_nonce = ""
        self._action_lock = threading.Lock()
        self._rebind_busy = False

    def current_status(self) -> dict[str, Any]:
        return self.store.read_effective_status()

    def current_view_model(self) -> MenuBarViewModel:
        return build_menubar_view_model(self.current_status())

    def poll_status_and_notify(self, *, background_notify: bool = False) -> MenuBarViewModel:
        eff = self.current_status()
        pending = self._pending_notify_nonce
        if pending and eff.get("last_handled_force_nonce") == pending and eff.get("state") != "syncing":
            self._pending_notify_nonce = ""
            st_code = str(eff.get("status_code") or "")
            if st_code in {"ok", "partial_success"}:
                pushed = int(eff.get("last_pushed_messages") or 0)
                today = int(eff.get("pushed_today_count") or 0)
                self._dispatch_or_run(
                    lambda: self._notify_fn(
                        "半托头程CRM",
                        "即时同步已完成",
                        f"本次推送 {pushed} 条新消息（今日累计 {today} 条）",
                    ),
                    background=background_notify,
                )
            else:
                err_txt = str(eff.get("last_error") or "请检查桌面微信登录状态")
                self._dispatch_or_run(
                    lambda: self._notify_fn("半托头程CRM", "同步需处理", err_txt),
                    background=background_notify,
                )
        return build_menubar_view_model(eff)

    def _dispatch_or_run(self, fn: Callable[[], None], *, background: bool) -> None:
        if background:
            t = threading.Thread(target=fn, daemon=True)
            t.start()
        else:
            fn()

    def trigger_sync_now(self, *, background: bool = True) -> str:
        nonce = self.store.request_force_sync()
        self._pending_notify_nonce = nonce
        if self._wake_daemon_fn(self.config_path):
            return nonce
        self._dispatch_or_run(lambda: self._safe_run_once(), background=background)
        return nonce

    def _safe_run_once(self) -> None:
        try:
            self._run_once_fn(self.config_path)
        except Exception as exc:
            self.store.record_cycle_result(
                {"status": "sync_error", "error": str(exc), "pushed_messages": 0},
                handled_force_nonce=self.store.pending_force_sync_nonce(),
            )

    def pause_one_hour(self) -> None:
        self.store.pause_for_seconds(3600)
        self._wake_daemon_fn(self.config_path)

    def pause_until_manual_resume(self) -> None:
        self.store.pause_indefinitely()
        self._wake_daemon_fn(self.config_path)

    def resume_auto_sync(self, *, background: bool = True) -> None:
        self.store.resume_sync()
        self.store.request_force_sync()
        if not self._wake_daemon_fn(self.config_path):
            self._dispatch_or_run(lambda: self._safe_run_once(), background=background)

    def open_workspace(self) -> bool:
        base = str(self.current_status().get("cloud_base_url") or "").strip().rstrip("/")
        if not base:
            return False
        return self._url_opener(f"{base}/")

    def open_blacklist_settings(self) -> bool:
        base = str(self.current_status().get("cloud_base_url") or "").strip().rstrip("/")
        if not base:
            return False
        return self._url_opener(f"{base}/?page=settings#blacklist")

    def open_logs(self) -> bool:
        logs_dir = self.collector_home / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        err_log = logs_dir / "collector.err.log"
        out_log = logs_dir / "collector.out.log"
        target = err_log if (err_log.is_file() and err_log.stat().st_size > 0) else out_log
        if not target.is_file():
            target.write_text("", encoding="utf-8")
        return self._open_path_fn(target)

    def rebind_wechat_account(self, *, background: bool = True) -> None:
        with self._action_lock:
            if self._rebind_busy:
                return
            self._rebind_busy = True

        def _worker() -> None:
            try:
                raw_cfg: dict[str, Any] = {}
                if self.config_path.is_file():
                    try:
                        raw_cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
                    except Exception:
                        raw_cfg = {}
                wx_bin_str = str(raw_cfg.get("wx_cli_bin") or "").strip()
                wx_bin = Path(wx_bin_str).expanduser() if wx_bin_str else discover_default_wx_cli_binary()
                wx_url = str(raw_cfg.get("wx_cli_base_url") or "http://127.0.0.1:9100").strip()

                cands = self._discover_candidates_fn(wx_bin, wx_url)
                if not cands:
                    self._alert_fn(
                        "半托头程CRM · 未检测到桌面微信",
                        "请先在 Mac 登录要绑定的【工作微信】，再点击切换绑定。",
                    )
                    return

                eff = self.current_status()
                cur_wxid = str(eff.get("bound_wxid") or "").strip()
                cur_label = str(eff.get("bound_nickname") or cur_wxid).strip()
                chosen, pick_status = self._choose_account_fn(cands, current_bound_wxid=cur_wxid)
                if pick_status != "selected" or chosen is None:
                    return

                new_wxid = str(chosen["wxid"]).strip()
                new_nick = str(chosen.get("nickname") or "").strip()
                purge_prev = False
                if cur_wxid and cur_wxid != new_wxid:
                    mode = self._ask_rebind_mode_fn(cur_label, new_nick or new_wxid)
                    if mode == "cancel":
                        return
                    purge_prev = mode == "purge"

                self._rebind_fn(
                    config_path=self.config_path,
                    selected_wxid=new_wxid,
                    selected_nickname=new_nick,
                    purge_previous=purge_prev,
                )
                self._notify_fn(
                    "半托头程CRM",
                    "工作微信绑定已更新",
                    f"当前绑定：{new_nick or new_wxid}，正在后台同步最新消息",
                )
                if not self._wake_daemon_fn(self.config_path):
                    self._safe_run_once()
            except Exception as exc:
                self._alert_fn("切换工作微信失败", str(exc))
            finally:
                with self._action_lock:
                    self._rebind_busy = False

        self._dispatch_or_run(_worker, background=background)


def _set_menu_item_hidden(item: Any, hidden: bool) -> None:
    native = getattr(item, "_menuitem", None)
    if native is not None and hasattr(native, "setHidden_"):
        try:
            native.setHidden_(bool(hidden))
        except Exception:
            pass


def run_menubar_app(config_path: Path, *, show_dock: bool = False) -> int:
    """Launch the single-instance macOS top-right Menu Bar assistant (`rumps` / `AppKit`)."""
    cfg_p = Path(config_path).expanduser()
    home_dir = cfg_p.parent
    home_dir.mkdir(parents=True, exist_ok=True)
    lock_path = home_dir / "menubar.lock"
    pid_path = home_dir / "menubar.pid"

    lock_fp = open(lock_path, "a+", encoding="utf-8")
    try:
        import fcntl

        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_fp.close()
            return 0
    except ImportError:
        pass

    try:
        import rumps  # type: ignore[import-not-found]
    except ImportError:
        lock_fp.close()
        print("未检测到 rumps 状态栏组件，请执行: ~/.wechat-agent-collector/venv/bin/pip install 'rumps>=0.4,<1'", file=sys.stderr)
        return 2

    try:
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass

    env_dock = (os.getenv("WECHAT_COLLECTOR_SHOW_DOCK") or "").strip().lower() in {"1", "true", "yes", "on"}
    if show_dock or env_dock:
        _show_macos_dock_icon()
    else:
        _hide_macos_dock_icon()
    controller = CollectorMenuBarController(cfg_p)
    vm0 = controller.current_view_model()

    app = rumps.App("头程采集", title=vm0.title, quit_button=None)

    item_account = rumps.MenuItem(vm0.account_line, callback=None)
    item_summary = rumps.MenuItem(vm0.summary_line, callback=None)

    def _on_sync_now(_sender: Any) -> None:
        controller.trigger_sync_now(background=True)
        _refresh_ui()

    def _on_pause_1h(_sender: Any) -> None:
        controller.pause_one_hour()
        _refresh_ui()

    def _on_pause_manual(_sender: Any) -> None:
        controller.pause_until_manual_resume()
        _refresh_ui()

    def _on_resume(_sender: Any) -> None:
        controller.resume_auto_sync(background=True)
        _refresh_ui()

    def _on_open_workspace(_sender: Any) -> None:
        controller.open_workspace()

    def _on_open_blacklist(_sender: Any) -> None:
        controller.open_blacklist_settings()

    def _on_rebind(_sender: Any) -> None:
        controller.rebind_wechat_account(background=True)

    def _on_open_logs(_sender: Any) -> None:
        controller.open_logs()

    def _on_quit(_sender: Any) -> None:
        rumps.quit_application()

    item_sync_now = rumps.MenuItem(
        vm0.sync_now_title,
        callback=_on_sync_now if vm0.sync_now_enabled else None,
    )
    item_pause_primary = rumps.MenuItem(
        "恢复自动同步" if vm0.is_manually_paused else "暂停同步 1 小时",
        callback=_on_resume if vm0.is_manually_paused else _on_pause_1h,
    )
    item_pause_secondary = rumps.MenuItem(
        "暂停同步（直至手动恢复）",
        callback=None if vm0.is_manually_paused else _on_pause_manual,
    )
    item_open_ws = rumps.MenuItem(
        "打开半托头程CRM工作台",
        callback=_on_open_workspace if vm0.workspace_enabled else None,
    )
    item_open_bl = rumps.MenuItem(
        "管理个人同步黑名单...",
        callback=_on_open_blacklist if vm0.workspace_enabled else None,
    )
    item_rebind = rumps.MenuItem("切换 / 重新绑定工作微信...", callback=_on_rebind)
    item_logs = rumps.MenuItem("查看采集运行日志", callback=_on_open_logs)
    item_quit = rumps.MenuItem("退出状态栏图标", callback=_on_quit)

    app.menu = [
        item_account,
        item_summary,
        rumps.separator,
        item_sync_now,
        item_pause_primary,
        item_pause_secondary,
        rumps.separator,
        item_open_ws,
        item_open_bl,
        item_rebind,
        item_logs,
        rumps.separator,
        item_quit,
    ]
    _set_menu_item_hidden(item_pause_secondary, vm0.is_manually_paused)

    last_state = {
        "sync_enabled": vm0.sync_now_enabled,
        "paused": vm0.is_manually_paused,
        "ws_enabled": vm0.workspace_enabled,
    }

    def _refresh_ui(_timer: Any = None) -> None:
        vm = controller.poll_status_and_notify(background_notify=True)
        if app.title != vm.title:
            app.title = vm.title
        if item_account.title != vm.account_line:
            item_account.title = vm.account_line
        if item_summary.title != vm.summary_line:
            item_summary.title = vm.summary_line
        if item_sync_now.title != vm.sync_now_title:
            item_sync_now.title = vm.sync_now_title
        if last_state["sync_enabled"] != vm.sync_now_enabled:
            item_sync_now.set_callback(_on_sync_now if vm.sync_now_enabled else None)
            last_state["sync_enabled"] = vm.sync_now_enabled

        if last_state["paused"] != vm.is_manually_paused:
            if vm.is_manually_paused:
                item_pause_primary.title = "恢复自动同步"
                item_pause_primary.set_callback(_on_resume)
                item_pause_secondary.set_callback(None)
                _set_menu_item_hidden(item_pause_secondary, True)
            else:
                item_pause_primary.title = "暂停同步 1 小时"
                item_pause_primary.set_callback(_on_pause_1h)
                item_pause_secondary.title = "暂停同步（直至手动恢复）"
                item_pause_secondary.set_callback(_on_pause_manual)
                _set_menu_item_hidden(item_pause_secondary, False)
            last_state["paused"] = vm.is_manually_paused

        if last_state["ws_enabled"] != vm.workspace_enabled:
            item_open_ws.set_callback(_on_open_workspace if vm.workspace_enabled else None)
            item_open_bl.set_callback(_on_open_blacklist if vm.workspace_enabled else None)
            last_state["ws_enabled"] = vm.workspace_enabled

    timer = rumps.Timer(_refresh_ui, 2.5)
    timer.start()
    try:
        app.run()
    finally:
        try:
            if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
        try:
            lock_fp.close()
        except Exception:
            pass
    return 0
