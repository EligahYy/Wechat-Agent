"""Shared atomic runtime status & pause control store for macOS Collector Daemon and Menu Bar Assistant.

Separates `control_state.json` (written by Menu Bar UI / CLI control actions) from `runtime_status.json`
(written by the background sync daemon / `run-once`) inside `~/.wechat-agent-collector/` (`0600`) so
toggling pause or triggering instant sync never races with an in-flight sync cycle.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Any

BEIJING_TZ = timezone(timedelta(hours=8))


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _beijing_date_str(dt_utc: datetime) -> str:
    return dt_utc.astimezone(BEIJING_TZ).strftime("%Y-%m-%d")


def _beijing_hhmm_str(dt_utc: datetime) -> str:
    return dt_utc.astimezone(BEIJING_TZ).strftime("%H:%M")


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        try:
            tmp_path.chmod(0o600)
        except OSError:
            pass
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def format_relative_time_zh(iso_ts: str, *, now: datetime | None = None) -> str:
    dt = _parse_iso_utc(iso_ts)
    if dt is None:
        return "等待首次同步"
    ref = _utc_now(now)
    delta_s = max(0.0, (ref - dt).total_seconds())
    if delta_s < 60.0:
        return "刚刚"
    if delta_s < 3600.0:
        return f"{max(1, int(delta_s // 60))} 分钟前"
    if delta_s < 86400.0:
        return f"{max(1, int(delta_s // 3600))} 小时前"
    return dt.astimezone(BEIJING_TZ).strftime("%m-%d %H:%M")


def humanize_sync_error(result: dict[str, Any]) -> str:
    st = str(result.get("status") or "").strip()
    raw_err = str(result.get("error") or "").strip()
    if st in {"ok", "partial_success"}:
        return ""
    if st == "paused_account_mismatch":
        return "当前登录非绑定工作号，已自动熔断暂停"
    if st == "unbound_token_revoked":
        return "采集绑定已解除，请重新绑定工作微信"
    if st == "wx_cli_not_ready":
        return "桌面微信尚未登录或本地数据库未解锁"
    if st == "wx_cli_unreachable":
        return "本机微信数据源未就绪，后台正自动重试"
    low = raw_err.lower()
    if any(k in low for k in ("connect", "timeout", "network", "ssl", "eof")):
        return "云端网络连接异常，后台将自动重试"
    if raw_err:
        clean = raw_err.splitlines()[-1].strip()
        return f"同步异常：{clean[:72]}"
    return "采集同步异常，后台将自动重试"


class CollectorStatusStore:
    """File-backed state bridge between `wechat-collector daemon` and `wechat-collector menubar`."""

    def __init__(self, collector_home: Path, *, config_path: Path | None = None) -> None:
        self.collector_home = Path(collector_home).expanduser()
        self.config_path = Path(config_path).expanduser() if config_path else (self.collector_home / "config.json")
        self.runtime_status_path = self.collector_home / "runtime_status.json"
        self.control_state_path = self.collector_home / "control_state.json"
        self.lock_path = self.collector_home / "status_store.lock"

    @contextmanager
    def _exclusive_lock(self):
        self.collector_home.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            try:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
            except ImportError:
                pass
            yield
        finally:
            try:
                fp.close()
            except Exception:
                pass

    def _read_config_meta(self) -> dict[str, str]:
        cfg = _read_json_safe(self.config_path)
        return {
            "cloud_base_url": str(cfg.get("cloud_base_url") or "").strip(),
            "bound_wxid": str(cfg.get("expected_wxid") or "").strip(),
            "bound_nickname": str(cfg.get("selected_nickname") or "").strip(),
            "has_token": "1" if str(cfg.get("collector_token") or "").strip() else "",
        }

    def pause_for_seconds(self, seconds: int, *, now: datetime | None = None) -> dict[str, Any]:
        ref = _utc_now(now)
        until = _format_utc(ref + timedelta(seconds=max(1, int(seconds))))
        with self._exclusive_lock():
            ctrl = _read_json_safe(self.control_state_path)
            ctrl["paused_until"] = until
            ctrl["updated_at"] = _format_utc(ref)
            _atomic_write_json(self.control_state_path, ctrl)
            return ctrl

    def pause_indefinitely(self, *, now: datetime | None = None) -> dict[str, Any]:
        ref = _utc_now(now)
        with self._exclusive_lock():
            ctrl = _read_json_safe(self.control_state_path)
            ctrl["paused_until"] = "manual"
            ctrl["updated_at"] = _format_utc(ref)
            _atomic_write_json(self.control_state_path, ctrl)
            return ctrl

    def resume_sync(self, *, now: datetime | None = None) -> dict[str, Any]:
        ref = _utc_now(now)
        with self._exclusive_lock():
            ctrl = _read_json_safe(self.control_state_path)
            ctrl["paused_until"] = ""
            ctrl["updated_at"] = _format_utc(ref)
            _atomic_write_json(self.control_state_path, ctrl)
            return ctrl

    def request_force_sync(self, *, now: datetime | None = None) -> str:
        ref = _utc_now(now)
        nonce = f"{int(ref.timestamp() * 1000)}_{secrets.token_hex(4)}"
        with self._exclusive_lock():
            ctrl = _read_json_safe(self.control_state_path)
            ctrl["force_sync_nonce"] = nonce
            ctrl["force_sync_requested_at"] = _format_utc(ref)
            ctrl["updated_at"] = _format_utc(ref)
            _atomic_write_json(self.control_state_path, ctrl)
            return nonce

    def pending_force_sync_nonce(self) -> str:
        ctrl = _read_json_safe(self.control_state_path)
        rt = _read_json_safe(self.runtime_status_path)
        nonce = str(ctrl.get("force_sync_nonce") or "").strip()
        handled = str(rt.get("last_handled_force_nonce") or "").strip()
        return nonce if (nonce and nonce != handled) else ""

    def mark_syncing(self, *, daemon_pid: int | None = None, now: datetime | None = None) -> dict[str, Any]:
        ref = _utc_now(now)
        with self._exclusive_lock():
            rt = _read_json_safe(self.runtime_status_path)
            rt["state"] = "syncing"
            rt["last_attempt_at"] = _format_utc(ref)
            if daemon_pid is not None:
                rt["daemon_pid"] = int(daemon_pid)
            rt["updated_at"] = _format_utc(ref)
            _atomic_write_json(self.runtime_status_path, rt)
            return rt

    def mark_paused_idle(self, *, daemon_pid: int | None = None, now: datetime | None = None) -> dict[str, Any]:
        ref = _utc_now(now)
        with self._exclusive_lock():
            rt = _read_json_safe(self.runtime_status_path)
            if rt.get("state") == "syncing":
                rt["state"] = str(rt.get("last_steady_state") or "online")
            elif "state" not in rt:
                rt["state"] = "paused"
            if daemon_pid is not None:
                rt["daemon_pid"] = int(daemon_pid)
            rt["updated_at"] = _format_utc(ref)
            _atomic_write_json(self.runtime_status_path, rt)
            return rt

    def record_cycle_result(
        self,
        result: dict[str, Any],
        *,
        daemon_pid: int | None = None,
        handled_force_nonce: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ref = _utc_now(now)
        now_iso = _format_utc(ref)
        bj_date = _beijing_date_str(ref)
        with self._exclusive_lock():
            return self._record_cycle_result_unlocked(
                result,
                ref=ref,
                now_iso=now_iso,
                bj_date=bj_date,
                daemon_pid=daemon_pid,
                handled_force_nonce=handled_force_nonce,
            )

    def _record_cycle_result_unlocked(
        self,
        result: dict[str, Any],
        *,
        ref: datetime,
        now_iso: str,
        bj_date: str,
        daemon_pid: int | None = None,
        handled_force_nonce: str = "",
    ) -> dict[str, Any]:
        rt = _read_json_safe(self.runtime_status_path)
        st = str(result.get("status") or "sync_error").strip()
        pushed = max(0, int(result.get("pushed_messages") or 0))
        prev_cnt = max(0, int(rt.get("pushed_today_count") or 0)) if rt.get("pushed_today_date") == bj_date else 0
        today_total = prev_cnt + pushed

        if st in {"ok", "partial_success"}:
            steady_state = "online"
            rt["last_sync_at"] = now_iso
        elif st == "paused_account_mismatch":
            steady_state = "account_mismatch"
        elif st == "unbound_token_revoked":
            steady_state = "unbound"
        else:
            steady_state = "error"

        rt["state"] = steady_state
        rt["last_steady_state"] = steady_state
        rt["status_code"] = st
        if result.get("active_wxid"):
            rt["active_wxid"] = str(result["active_wxid"]).strip()
        if "scanned_conversations" in result:
            rt["scanned_conversations"] = int(result.get("scanned_conversations") or 0)
        rt["last_pushed_messages"] = pushed
        rt["pushed_today_date"] = bj_date
        rt["pushed_today_count"] = today_total
        rt["last_attempt_at"] = now_iso
        rt["last_error"] = humanize_sync_error(result)
        if handled_force_nonce:
            rt["last_handled_force_nonce"] = handled_force_nonce
        if daemon_pid is not None:
            rt["daemon_pid"] = int(daemon_pid)
        rt["updated_at"] = now_iso
        _atomic_write_json(self.runtime_status_path, rt)
        return rt

    def read_effective_status(self, *, now: datetime | None = None) -> dict[str, Any]:
        ref = _utc_now(now)
        bj_date = _beijing_date_str(ref)
        cfg_meta = self._read_config_meta()
        rt = _read_json_safe(self.runtime_status_path)
        ctrl = _read_json_safe(self.control_state_path)

        raw_paused_until = str(ctrl.get("paused_until") or "").strip()
        is_paused = False
        pause_mode = ""
        pause_remaining_seconds: int | None = None
        pause_until_beijing_hhmm = ""

        if raw_paused_until == "manual":
            is_paused = True
            pause_mode = "manual"
        elif raw_paused_until:
            until_dt = _parse_iso_utc(raw_paused_until)
            if until_dt is not None and until_dt > ref:
                is_paused = True
                pause_mode = "timed"
                pause_remaining_seconds = max(1, int((until_dt - ref).total_seconds()))
                pause_until_beijing_hhmm = _beijing_hhmm_str(until_dt)

        if not cfg_meta["has_token"]:
            raw_state = "unbound"
        else:
            raw_state = str(rt.get("state") or "starting")

        if raw_state == "syncing":
            eff_state = "syncing"
        elif is_paused and raw_state != "unbound":
            eff_state = "paused"
        elif raw_state == "paused":
            # Runtime status had initial paused marker, now resumed without a cycle yet
            eff_state = str(rt.get("last_steady_state") or "starting")
        else:
            eff_state = raw_state

        pushed_today = int(rt.get("pushed_today_count") or 0) if rt.get("pushed_today_date") == bj_date else 0
        last_sync_at = str(rt.get("last_sync_at") or "").strip()

        return {
            "state": eff_state,
            "raw_state": raw_state,
            "status_code": str(rt.get("status_code") or ""),
            "cloud_base_url": cfg_meta["cloud_base_url"],
            "bound_wxid": cfg_meta["bound_wxid"],
            "bound_nickname": cfg_meta["bound_nickname"],
            "active_wxid": str(rt.get("active_wxid") or ""),
            "is_paused": is_paused,
            "pause_mode": pause_mode,
            "pause_remaining_seconds": pause_remaining_seconds,
            "pause_until_beijing_hhmm": pause_until_beijing_hhmm,
            "pushed_today_count": max(0, pushed_today),
            "last_pushed_messages": max(0, int(rt.get("last_pushed_messages") or 0)),
            "scanned_conversations": max(0, int(rt.get("scanned_conversations") or 0)),
            "last_sync_at": last_sync_at,
            "last_sync_relative": format_relative_time_zh(last_sync_at, now=ref),
            "last_error": str(rt.get("last_error") or ""),
            "daemon_pid": int(rt.get("daemon_pid") or 0),
            "last_handled_force_nonce": str(rt.get("last_handled_force_nonce") or ""),
            "updated_at": str(rt.get("updated_at") or ""),
        }
