"""Command-line entry point (`wechat-collector`) for macOS LaunchAgent / Terminal silent push daemon,
nickname-based local WeChat account selector (with recent session previews), self-service bind,
status bar sync control, and 1-click wrong-account unbind & physical cloud purge (`unbind --purge`).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import urllib.error
import urllib.request

import httpx

from ..source.wechat_app import detect_macos_wechat_app
from .pusher import (
    CollectorConfig,
    CollectorDaemon,
    DEFAULT_INITIAL_LOOKBACK_DAYS,
    cloud_tls,
    signal_owned_process,
    terminate_collector_wx_cli_workers,
)
from .status_store import CollectorStatusStore

DEFAULT_CONFIG_PATH = Path.home() / ".wechat-agent-collector" / "config.json"


def load_collector_config(config_path: Path) -> CollectorConfig:
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    wx_app = detect_macos_wechat_app()
    wechat_ver = str(raw.get("wechat_version") or wx_app.get("version") or "")
    ca_raw = str(raw.get("ca_cert_path") or "").strip()
    bl_raw = str(raw.get("local_blacklist_path") or "").strip()
    state_raw = str(raw.get("state_db_path") or "").strip()
    wx_bin_raw = str(raw.get("wx_cli_bin") or "").strip()
    return CollectorConfig(
        cloud_base_url=str(raw["cloud_base_url"]).strip(),
        collector_token=str(raw.get("collector_token") or os.environ.get("CRM_COLLECTOR_TOKEN") or "").strip(),
        expected_wxid=str(raw.get("expected_wxid") or "").strip(),
        wx_cli_base_url=str(raw.get("wx_cli_base_url") or "http://127.0.0.1:9100").strip(),
        wx_cli_token=str(raw.get("wx_cli_token") or os.environ.get("WX_CLI_TOKEN") or "").strip(),
        wx_cli_bin=Path(wx_bin_raw).expanduser() if wx_bin_raw else None,
        state_db_path=Path(state_raw).expanduser()
        if state_raw
        else Path.home() / ".wechat-agent-collector" / "collector_state.sqlite3",
        local_blacklist_path=Path(bl_raw).expanduser() if bl_raw else None,
        ca_cert_path=Path(ca_raw).expanduser() if ca_raw else None,
        wechat_version=wechat_ver,
        initial_lookback_days=int(raw["initial_lookback_days"]) if raw.get("initial_lookback_days") is not None else DEFAULT_INITIAL_LOOKBACK_DAYS,
    )


def notify_running_daemon_sigusr1(config_path: Path) -> bool:
    """Wake a running `wechat-collector daemon` immediately via `SIGUSR1` if owned & alive."""
    if not hasattr(signal, "SIGUSR1"):
        return False
    cfg_p = Path(config_path).expanduser()
    pid_p = cfg_p.parent / "collector.pid"
    if not pid_p.is_file():
        return False
    try:
        pid = int(pid_p.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return signal_owned_process(
        pid,
        f"--config {cfg_p} daemon",
        signal.SIGUSR1,
        required_tokens=("collector_daemon", "daemon"),
        required_paths=(cfg_p,),
    ) or signal_owned_process(
        pid,
        f"--config {cfg_p} daemon",
        signal.SIGUSR1,
        required_tokens=("wechat-collector", "daemon"),
        required_paths=(cfg_p,),
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _probe_wx_cli_account_and_previews(base_url: str, timeout: float = 1.5) -> dict[str, Any] | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(f"{base_url.rstrip('/')}/api/v1/health"), timeout=timeout) as resp:
            if resp.status != 200:
                return None
            health = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    acct = health.get("current_account") if isinstance(health, dict) else None
    if not isinstance(acct, dict):
        return None
    wxid = str(acct.get("wxid") or "").strip()
    if not wxid:
        return None
    nickname = str(acct.get("name") or "").strip() or wxid
    previews: list[str] = []
    try:
        with opener.open(urllib.request.Request(f"{base_url.rstrip('/')}/api/v1/sessions?offset=0&limit=6&show_hidden=1"), timeout=timeout) as s_resp:
            if s_resp.status == 200:
                s_data = json.loads(s_resp.read().decode("utf-8"))
                for item in (s_data.get("items") or []):
                    if not isinstance(item, dict):
                        continue
                    disp = str(item.get("display_name") or item.get("username") or "").strip()
                    if disp and not disp.startswith("gh_") and disp != "filehelper" and disp not in previews:
                        previews.append(disp)
                        if len(previews) >= 3:
                            break
    except Exception:
        pass
    return {
        "wxid": wxid,
        "nickname": nickname,
        "is_live": True,
        "session_previews": previews,
    }


def _scan_local_xwechat_account_dirs() -> list[str]:
    roots = [
        Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files",
        Path.home() / "Library/Application Support/com.tencent.xinWeChat/xwechat_files",
        Path.home() / "Documents/xwechat_files",
    ]
    found: list[str] = []
    skip_names = {"all_users", "backup", "WMPF", "config", "lock"}
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name in skip_names:
                continue
            if (child / "db_storage").is_dir() or child.name.startswith("wxid_"):
                raw_name = child.name
                wxid_guess = raw_name
                if raw_name.startswith("wxid_"):
                    parts = raw_name.rsplit("_", 1)
                    if len(parts) == 2 and len(parts[0]) > 6 and parts[1].isalnum() and len(parts[1]) <= 6:
                        wxid_guess = parts[0]
                if wxid_guess not in found:
                    found.append(wxid_guess)
                if raw_name != wxid_guess and raw_name not in found:
                    found.append(raw_name)
    return found


def discover_local_wechat_candidates(
    wx_cli_bin: Path | None = None,
    wx_cli_base_url: str = "http://127.0.0.1:9100",
    *,
    timeout_seconds: float = 45.0,
) -> list[dict[str, Any]]:
    """Discover local WeChat accounts on this Mac with nickname + 3 recent session previews.

    Uses isolated `wx-cli server _worker --runtime-root <tempdir>` probes on ephemeral ports so discovery
    never collides with global `wx-cli server run` state locks, never hits the 10-second `ready=true` kill timer,
    and never leaves detached orphan `_worker` processes behind.
    """
    by_wxid: dict[str, dict[str, Any]] = {}

    live = _probe_wx_cli_account_and_previews(wx_cli_base_url, timeout=3.0)
    if live is not None:
        by_wxid[live["wxid"]] = live
        return list(by_wxid.values())

    local_wxids = _scan_local_xwechat_account_dirs()
    probe_targets: list[str | None] = [None]
    for lw in local_wxids:
        if lw not in probe_targets:
            probe_targets.append(lw)

    last_stderr = ""
    if wx_cli_bin and Path(wx_cli_bin).is_file() and os.access(wx_cli_bin, os.X_OK):
        use_legacy_server_run = False
        for target_acc in probe_targets:
            if target_acc and (
                target_acc in by_wxid
                or any(target_acc.startswith(f"{known}_") for known in by_wxid)
            ):
                continue
            for _attempt in range(3):
                port = _pick_free_port()
                eph_url = f"http://127.0.0.1:{port}"
                with tempfile.TemporaryDirectory(prefix="wx_probe_rt_") as tmp_rt:
                    if use_legacy_server_run:
                        cmd = [str(wx_cli_bin), "server", "run", "--host", "127.0.0.1", "--port", str(port)]
                    else:
                        cmd = [
                            str(wx_cli_bin),
                            "server",
                            "_worker",
                            "--runtime-root",
                            tmp_rt,
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(port),
                        ]
                    if target_acc:
                        cmd.extend(["--account", target_acc])
                    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                    should_retry_legacy = False
                    try:
                        per_target_timeout = max(1.0, float(timeout_seconds))
                        deadline = time.monotonic() + max(1.0, per_target_timeout)
                        while time.monotonic() < deadline:
                            probed = _probe_wx_cli_account_and_previews(eph_url, timeout=0.8)
                            if probed is not None:
                                probed["is_live"] = target_acc is None or probed["wxid"] in by_wxid
                                if probed["wxid"] not in by_wxid:
                                    by_wxid[probed["wxid"]] = probed
                                break
                            if proc.poll() is not None:
                                err_txt = (proc.stderr.read() or "").strip() if proc.stderr is not None else ""
                                if not use_legacy_server_run and ("unrecognized subcommand" in err_txt or (proc.returncode == 0 and not err_txt)):
                                    use_legacy_server_run = True
                                    should_retry_legacy = True
                                elif target_acc is None and err_txt:
                                    last_stderr = err_txt
                                break
                            time.sleep(0.15)
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=2.5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=1.0)
                        if proc.stderr is not None:
                            try:
                                proc.stderr.close()
                            except Exception:
                                pass
                if should_retry_legacy:
                    continue
                break
    if not by_wxid and last_stderr:
        print(f"[wx-cli 诊断提示] {last_stderr.splitlines()[-1]}", file=sys.stderr)

    return list(by_wxid.values())


_TTY_DEVICE_PATH = "/dev/tty"


def _read_interactive_tty_line(prompt: str) -> str:
    try:
        with (
            open(_TTY_DEVICE_PATH, "w", encoding="utf-8") as tty_out,
            open(_TTY_DEVICE_PATH, "r", encoding="utf-8") as tty_in,
        ):
            tty_out.write(prompt)
            tty_out.flush()
            raw_line = tty_in.readline()
            if raw_line == "":
                raise RuntimeError(
                    "当前终端输入已关闭，无法确认要绑定的工作微信；请在本机终端重新运行安装命令。"
                )
            return raw_line.strip()
    except OSError:
        if not getattr(sys.stdin, "isatty", lambda: False)():
            raise RuntimeError(
                "当前为非交互管道环境且无法打开终端 /dev/tty，已中止自动绑定以防误绑私人微信；请加 --wxid 或 --nickname 参数，或直接在本机终端运行。"
            ) from None
        try:
            return input(prompt).strip()
        except EOFError:
            raise RuntimeError(
                "当前为非交互环境，无法确认要绑定的工作微信；请加 --wxid 或 --nickname 参数。"
            ) from None


def select_wechat_account_candidate(
    candidates: list[dict[str, Any]],
    *,
    nickname_query: str = "",
    wxid_query: str = "",
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], Any] = print,
    prefer_gui: bool | None = None,
    gui_only: bool = False,
    extract_more_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Select a WeChat account by `--wxid`, `--nickname` substring, or interactive numbered/nickname prompt."""
    if not candidates:
        raise RuntimeError(
            "未检测到本机已登录或已解密的桌面微信，请先登录【工作微信】后重试。"
            "（切勿关闭 SIP，无需 csrutil disable；Apple Silicon Mac 可运行 "
            "~/.wechat-agent-collector/venv/bin/python ~/.wechat-agent-collector/runtime/scripts/wx_key_macos_42.py "
            "--ensure-key --wx-cli-bin ~/.wechat-agent-collector/runtime/.local/tools/wx-cli/prebuilt/bin/wx-cli "
            "配置本地 wx-cli 密钥（不修改 WeChat.app））"
        )

    wq = (wxid_query or "").strip()
    if wq:
        for c in candidates:
            if c["wxid"] == wq:
                return c
        raise ValueError(f"未在本机找到指定的 wxid: {wq}")

    nq = (nickname_query or "").strip().lower()
    if nq:
        matched = [c for c in candidates if nq in str(c.get("nickname") or "").lower() or nq == str(c.get("wxid") or "").lower()]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            exact = [c for c in matched if str(c.get("nickname") or "").lower() == nq]
            if len(exact) == 1:
                return exact[0]

    should_try_gui = gui_only or (
        prefer_gui is True
        or (
            prefer_gui is None
            and input_fn is None
            and sys.platform == "darwin"
            and len(candidates) >= 2
            and os.environ.get("WECHAT_COLLECTOR_NO_GUI") != "1"
        )
    )
    if should_try_gui:
        from .macos_dialogs import choose_account_via_macos_dialog

        picked_cand, gui_status = choose_account_via_macos_dialog(candidates)
        if gui_status == "selected" and picked_cand is not None:
            return picked_cand
        if gui_status == "cancelled":
            raise RuntimeError("已取消绑定（请先切换登录工作微信后再运行安装命令）。")
        if gui_only:
            raise RuntimeError("无法弹出 macOS 图形选择窗口，请在终端重新运行安装命令。")

    def _render_list(items: list[dict[str, Any]]) -> int:
        output_fn("检测到本机以下微信账号（请核对昵称与最近会话预览，切勿选择私人微信）：")
        d_idx = 1
        for idx, c in enumerate(items, start=1):
            live_tag = " [当前登录]" if c.get("is_live") else ""
            if c.get("is_live"):
                d_idx = idx
            previews = c.get("session_previews") or []
            prev_txt = f" · 最近会话：{', '.join(previews[:3])}" if previews else ""
            output_fn(f"  [{idx}] {c.get('nickname') or c['wxid']} ({c['wxid']}){live_tag}{prev_txt}")
        if extract_more_fn is not None:
            output_fn("  [e] 未看到要绑定的工作微信？配置新工作微信号的本地 wx-cli 密钥")
        return d_idx

    default_idx = _render_list(candidates)
    reader = input_fn or _read_interactive_tty_line
    for _ in range(4):
        extra_hint = "，输入 e 提取新工作号密钥" if extract_more_fn is not None else ""
        ans = reader(
            f"请输入要绑定的工作微信序号 (1-{len(candidates)}) 或微信昵称 [回车默认选 {default_idx}{extra_hint}，输入 0 取消]: "
        ).strip()
        if ans.lower() in {"0", "q", "quit", "n", "no", "cancel"}:
            raise RuntimeError("已取消绑定（请先切换登录工作微信后再运行安装命令）。")
        if ans.lower() == "e" and extract_more_fn is not None:
            refreshed = extract_more_fn()
            if refreshed:
                candidates = list(refreshed)
                default_idx = _render_list(candidates)
            continue
        if not ans:
            return candidates[default_idx - 1]
        if ans.isdigit():
            pick = int(ans)
            if 1 <= pick <= len(candidates):
                return candidates[pick - 1]
        low = ans.lower()
        for c in candidates:
            if low == str(c.get("wxid") or "").lower() or low == str(c.get("nickname") or "").lower():
                return c
        sub_matches = [c for c in candidates if low in str(c.get("nickname") or "").lower()]
        if len(sub_matches) == 1:
            return sub_matches[0]
        output_fn(f"未匹配到唯一账号「{ans}」，请重新输入序号或更准确的昵称。")

    raise RuntimeError("多次输入未匹配到有效工作微信账号，已中止绑定。")


def _write_collector_config_atomic(cfg_p: Path, payload: dict[str, Any]) -> None:
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cfg_p.parent) as staging:
        new_config = Path(staging) / "config.json"
        new_config.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        new_config.chmod(0o600)
        new_config.replace(cfg_p)


async def async_bind_collector(
    *,
    config_path: Path,
    cloud_base_url: str,
    bind_token: str,
    selected_wxid: str,
    selected_nickname: str = "",
    wx_cli_base_url: str = "http://127.0.0.1:9100",
    wx_cli_bin: Path | None = None,
    local_blacklist_path: Path | None = None,
    ca_cert_path: Path | None = None,
    wechat_version: str = "",
    cloud_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    verify = cloud_tls(cloud_base_url, ca_cert_path, cloud_transport)
    async with httpx.AsyncClient(
        base_url=cloud_base_url.rstrip("/"),
        timeout=20.0,
        trust_env=False,
        verify=verify,
        transport=cloud_transport,
    ) as client:
        resp = await client.post(
            "/api/collector/v1/bind",
            json={
                "bind_token": bind_token.strip(),
                "collector_wxid": selected_wxid.strip(),
                "wechat_nickname": selected_nickname.strip(),
                "wechat_version": wechat_version.strip(),
            },
        )
        resp.raise_for_status()
        data = resp.json()

    cfg_p = Path(config_path).expanduser()
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    # Token rotation keeps the registration. Purge + bind creates a new registration.
    registration = (data.get("collector") or {}).get("created_at") or data["collector_token"]
    scope = [cloud_base_url.rstrip("/"), selected_wxid.strip(), registration]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:32]
    state_db_p = cfg_p.parent / f"collector_state_{key}.sqlite3"

    payload = {
        "cloud_base_url": cloud_base_url.rstrip("/"),
        "collector_token": data["collector_token"],
        "bind_token": bind_token.strip(),
        "expected_wxid": selected_wxid.strip(),
        "selected_nickname": selected_nickname.strip(),
        "wx_cli_base_url": wx_cli_base_url.rstrip("/"),
        "wx_cli_bin": str(Path(wx_cli_bin).expanduser()) if wx_cli_bin else "",
        "ca_cert_path": str(ca_cert_path) if ca_cert_path else "",
        "local_blacklist_path": str(local_blacklist_path) if local_blacklist_path else "",
        "state_db_path": str(state_db_p),
        "initial_lookback_days": DEFAULT_INITIAL_LOOKBACK_DAYS,
        "wechat_version": wechat_version.strip(),
    }
    _write_collector_config_atomic(cfg_p, payload)
    CollectorStatusStore(cfg_p.parent, config_path=cfg_p).resume_sync()
    return data


async def async_rebind_collector(
    *,
    config_path: Path,
    selected_wxid: str,
    selected_nickname: str = "",
    purge_previous: bool = False,
    wechat_version: str = "",
    cloud_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Switch the bound work WeChat account on this Mac from Menu Bar / CLI without opening Terminal.

    Uses `POST /api/collector/v1/rebind` with the active `collector_token`, and automatically falls back
    to `POST /api/collector/v1/bind` with stored `bind_token` if the previous `collector_token` was
    already revoked via the Web UI.
    """
    cfg_p = Path(config_path).expanduser()
    if not cfg_p.is_file():
        raise FileNotFoundError(f"未找到本机采集器配置文件：{cfg_p}")
    raw = json.loads(cfg_p.read_text(encoding="utf-8"))
    cloud_base_url = str(raw.get("cloud_base_url") or "").strip().rstrip("/")
    if not cloud_base_url:
        raise ValueError("配置文件缺少云端地址 cloud_base_url")
    col_tok = str(raw.get("collector_token") or "").strip()
    bind_tok = str(raw.get("bind_token") or "").strip()
    ca_raw = str(raw.get("ca_cert_path") or "").strip()
    ca_cert_path = Path(ca_raw).expanduser() if ca_raw else None
    wx_bin_raw = str(raw.get("wx_cli_bin") or "").strip()
    wx_cli_bin = Path(wx_bin_raw).expanduser() if wx_bin_raw else None
    eff_ver = wechat_version.strip() or str(raw.get("wechat_version") or detect_macos_wechat_app().get("version") or "").strip()

    verify = cloud_tls(cloud_base_url, ca_cert_path, cloud_transport)
    data: dict[str, Any] | None = None
    async with httpx.AsyncClient(
        base_url=cloud_base_url,
        timeout=25.0,
        trust_env=False,
        verify=verify,
        transport=cloud_transport,
    ) as client:
        if col_tok:
            resp = await client.post(
                "/api/collector/v1/rebind",
                headers={"Authorization": f"Bearer {col_tok}"},
                json={
                    "collector_wxid": selected_wxid.strip(),
                    "wechat_nickname": selected_nickname.strip(),
                    "wechat_version": eff_ver,
                    "purge_previous": bool(purge_previous),
                },
            )
            if resp.status_code == 200:
                data = resp.json()
            elif resp.status_code != 401 or not bind_tok:
                resp.raise_for_status()

        if data is None:
            if not bind_tok:
                raise PermissionError("当前采集令牌已失效且本地无绑定令牌，请前往网页工作台「设置」复制安装命令重新绑定。")
            resp2 = await client.post(
                "/api/collector/v1/bind",
                json={
                    "bind_token": bind_tok,
                    "collector_wxid": selected_wxid.strip(),
                    "wechat_nickname": selected_nickname.strip(),
                    "wechat_version": eff_ver,
                },
            )
            resp2.raise_for_status()
            data = resp2.json()

    registration = (data.get("collector") or {}).get("created_at") or data["collector_token"]
    scope = [cloud_base_url, selected_wxid.strip(), registration]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:32]
    state_db_p = cfg_p.parent / f"collector_state_{key}.sqlite3"

    new_payload = {
        **raw,
        "cloud_base_url": cloud_base_url,
        "collector_token": data["collector_token"],
        "expected_wxid": selected_wxid.strip(),
        "selected_nickname": selected_nickname.strip(),
        "state_db_path": str(state_db_p),
        "wechat_version": eff_ver,
    }
    _write_collector_config_atomic(cfg_p, new_payload)
    legacy_wx_plist = Path.home() / "Library" / "LaunchAgents" / "com.temucrm.wx-cli-serve.plist"
    if legacy_wx_plist.is_file():
        uid = os.getuid() if hasattr(os, "getuid") else 0
        for lcmd in (
            ["launchctl", "bootout", f"gui/{uid}", str(legacy_wx_plist)],
            ["launchctl", "unload", "-w", str(legacy_wx_plist)],
        ):
            try:
                subprocess.run(lcmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            except OSError:
                pass
        try:
            legacy_wx_plist.unlink()
        except OSError:
            pass
    terminate_collector_wx_cli_workers(cfg_p.parent, wx_cli_bin)
    store = CollectorStatusStore(cfg_p.parent, config_path=cfg_p)
    store.resume_sync()
    store.request_force_sync()
    notify_running_daemon_sigusr1(cfg_p)
    return data




async def async_upload_wx_cli_binary(
    *,
    cloud_base_url: str,
    bind_token: str,
    wx_cli_bin: Path | None = None,
    arch: str = "",
    ca_cert_path: Path | None = None,
    cloud_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    from .pusher import discover_default_wx_cli_binary
    import platform

    target_bin = Path(wx_cli_bin).expanduser() if wx_cli_bin else discover_default_wx_cli_binary()
    if target_bin is None or not target_bin.is_file():
        raise FileNotFoundError("未找到本机可上传的 wx-cli 可执行文件")
    eff_arch = (arch or platform.machine() or "arm64").strip().lower()
    if eff_arch in ("aarch64", "arm64"):
        eff_arch = "arm64"
    elif eff_arch in ("x86_64", "amd64"):
        eff_arch = "x86_64"
    blob = target_bin.read_bytes()
    verify = cloud_tls(cloud_base_url, ca_cert_path, cloud_transport)
    async with httpx.AsyncClient(
        base_url=cloud_base_url.rstrip("/"),
        timeout=60.0,
        trust_env=False,
        verify=verify,
        transport=cloud_transport,
    ) as client:
        resp = await client.put(
            "/api/collector/v1/wx-cli-bin",
            params={"token": bind_token.strip(), "arch": eff_arch},
            content=blob,
        )
        resp.raise_for_status()
        return resp.json()


def _load_wx_key_helper_module():
    import importlib.util

    candidates = [
        Path.home() / ".wechat-agent-collector/runtime/scripts/wx_key_macos_42.py",
        Path(__file__).resolve().parents[3] / "scripts/wx_key_macos_42.py",
    ]
    for script_p in candidates:
        if script_p.is_file():
            spec = importlib.util.spec_from_file_location("wx_key_macos_42_cli", script_p)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise FileNotFoundError("未找到 wx_key_macos_42.py 辅助模块")


def run_extract_key_command(
    *,
    wx_cli_bin: Path | None = None,
    timeout: float = 180.0,
    yes: bool = False,
    wxid: str = "",
) -> int:
    from .pusher import discover_default_wx_cli_binary

    target_bin = Path(wx_cli_bin).expanduser() if wx_cli_bin else discover_default_wx_cli_binary()
    if target_bin is None or not target_bin.is_file():
        print("⚠️ 未找到本机 wx-cli 组件，请先运行一键安装脚本。", file=sys.stderr)
        return 1
    mod = _load_wx_key_helper_module()
    return int(
        mod.auto_extract_and_configure_key(
            target_bin,
            wxid=wxid,
            timeout=timeout,
            interactive=not yes,
        )
    )


def _terminate_owned_pid_file(
    pid_file: Path,
    *,
    command: str,
    subcmd_token: str,
    cfg_p: Path,
    wait_seconds: float = 2.5,
) -> None:
    if not pid_file.is_file():
        return
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = 0
    if pid > 1:
        signaled = signal_owned_process(
            pid,
            command,
            signal.SIGTERM,
            required_tokens=("collector_daemon", subcmd_token),
            required_paths=(cfg_p,),
        ) or signal_owned_process(
            pid,
            command,
            signal.SIGTERM,
            required_tokens=("wechat-collector", subcmd_token),
            required_paths=(cfg_p,),
        )
        if signaled:
            deadline = time.monotonic() + max(0.2, wait_seconds)
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.04)
            else:
                (
                    signal_owned_process(
                        pid,
                        command,
                        signal.SIGKILL,
                        required_tokens=("collector_daemon", subcmd_token),
                        required_paths=(cfg_p,),
                    )
                    or signal_owned_process(
                        pid,
                        command,
                        signal.SIGKILL,
                        required_tokens=("wechat-collector", subcmd_token),
                        required_paths=(cfg_p,),
                    )
                )
    try:
        pid_file.unlink()
    except OSError:
        pass


def _terminate_lingering_collector_processes(cfg_p: Path, *, include_menubar: bool = False, wait_seconds: float = 2.5) -> None:
    """Find and cleanly stop any same-user collector (`daemon`, `run-once`, optional `menubar`)
    targeting `cfg_p` — including processes started without an explicit `--config` when `cfg_p`
    matches `DEFAULT_CONFIG_PATH` or whose PID file was missing/stale.
    """
    raw_cfg = str(Path(cfg_p).expanduser())
    try:
        res_cfg = str(Path(cfg_p).expanduser().resolve())
    except OSError:
        res_cfg = raw_cfg
    try:
        def_cfg = str(Path(DEFAULT_CONFIG_PATH).expanduser().resolve())
        is_default_cfg = res_cfg == def_cfg
    except OSError:
        is_default_cfg = raw_cfg == str(Path(DEFAULT_CONFIG_PATH).expanduser())

    target_subcmds = {"daemon", "run-once"}
    if include_menubar:
        target_subcmds.add("menubar")

    try:
        ps_res = subprocess.run(
            ["ps", "-ww", "-u", str(os.getuid()), "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return

    my_pid = os.getpid()
    matched_pids: list[int] = []
    for line in (ps_res.stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid <= 1 or pid == my_pid:
            continue
        cmdline = parts[1]
        if "collector_daemon" not in cmdline and "wechat-collector" not in cmdline:
            continue
        tokens = cmdline.split()
        if "stop-managed" in tokens or "bind" in tokens or "unbind" in tokens:
            continue
        if not any(sc in tokens for sc in target_subcmds):
            continue
        has_cfg_path = (raw_cfg in cmdline) or (res_cfg in cmdline)
        uses_implicit_default = is_default_cfg and ("--config" not in tokens)
        if not (has_cfg_path or uses_implicit_default):
            continue
        matched_pids.append(pid)

    for pid in matched_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    if matched_pids:
        deadline = time.monotonic() + max(0.2, wait_seconds)
        alive = list(matched_pids)
        while alive and time.monotonic() < deadline:
            still: list[int] = []
            for pid in alive:
                try:
                    os.kill(pid, 0)
                    still.append(pid)
                except (ProcessLookupError, PermissionError):
                    pass
            if not still:
                break
            alive = still
            time.sleep(0.04)
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def stop_managed(cfg_p: Path, wx_cli_bin: Path | None, *, include_menubar: bool = False) -> None:
    _terminate_owned_pid_file(
        cfg_p.parent / "collector.pid",
        command=f"--config {cfg_p} daemon",
        subcmd_token="daemon",
        cfg_p=cfg_p,
    )
    if include_menubar:
        _terminate_owned_pid_file(
            cfg_p.parent / "menubar.pid",
            command=f"--config {cfg_p} menubar",
            subcmd_token="menubar",
            cfg_p=cfg_p,
        )
    _terminate_lingering_collector_processes(cfg_p, include_menubar=include_menubar)
    terminate_collector_wx_cli_workers(cfg_p.parent, wx_cli_bin)


async def _notify_cloud_collector_offline(
    cfg: CollectorConfig,
    *,
    cloud_transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    if not cfg.collector_token or not cfg.cloud_base_url:
        return False
    try:
        verify = cloud_tls(cfg.cloud_base_url, cfg.ca_cert_path, cloud_transport)
        async with httpx.AsyncClient(
            base_url=cfg.cloud_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {cfg.collector_token}"},
            timeout=httpx.Timeout(3.0, connect=1.5),
            trust_env=False,
            verify=verify,
            transport=cloud_transport,
        ) as client:
            resp = await client.post("/api/collector/v1/offline")
            return resp.status_code == 200
    except Exception:
        return False


async def async_unbind_collector(
    *,
    config_path: Path,
    purge: bool = True,
    cloud_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    cfg_p = Path(config_path).expanduser()
    if not cfg_p.is_file():
        return {"ok": True, "already_unbound": True}
    cfg = load_collector_config(cfg_p)
    result: dict[str, Any] = {"ok": True}
    if not purge and cfg.collector_token:
        result["notified_offline"] = await _notify_cloud_collector_offline(cfg, cloud_transport=cloud_transport)
    if purge and cfg.collector_token:
        verify = cloud_tls(cfg.cloud_base_url, cfg.ca_cert_path, cloud_transport)
        async with httpx.AsyncClient(
            base_url=cfg.cloud_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {cfg.collector_token}"},
            timeout=25.0,
            trust_env=False,
            verify=verify,
            transport=cloud_transport,
        ) as client:
            resp = await client.post("/api/collector/v1/unbind-purge")
            if resp.status_code not in (200, 401, 404):
                resp.raise_for_status()
            if resp.status_code == 200:
                result = resp.json()

    la_dir = Path.home() / "Library/LaunchAgents"
    for plist_name in (
        "com.temucrm.wechat-collector-menubar.plist",
        "com.temucrm.wechat-collector.plist",
        "com.temucrm.wx-cli-serve.plist",
    ):
        plist_p = la_dir / plist_name
        if plist_p.is_file():
            subprocess.run(["launchctl", "unload", str(plist_p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    stop_managed(cfg_p, cfg.wx_cli_bin, include_menubar=True)

    if cfg.state_db_path:
        for suffix in ("", "-wal", "-shm"):
            cand_db = Path(f"{cfg.state_db_path}{suffix}")
            if cand_db.exists():
                try:
                    cand_db.unlink()
                except OSError:
                    pass
    for state_file in ("runtime_status.json", "control_state.json"):
        sf = cfg_p.parent / state_file
        if sf.exists():
            try:
                sf.unlink()
            except OSError:
                pass
    try:
        cfg_p.unlink()
    except OSError:
        pass
    return result


async def async_uninstall_collector(
    *,
    config_path: Path,
    purge_cloud: bool = False,
    keep_files: bool = False,
    cloud_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    import shutil

    cfg_p = Path(config_path).expanduser()
    wx_bin: Path | None = None
    result: dict[str, Any] = {"ok": True, "purged_cloud": False}
    if cfg_p.is_file():
        try:
            cfg = load_collector_config(cfg_p)
            wx_bin = cfg.wx_cli_bin
            if not purge_cloud and cfg.collector_token:
                result["notified_offline"] = await _notify_cloud_collector_offline(cfg, cloud_transport=cloud_transport)
            if purge_cloud and cfg.collector_token:
                verify = cloud_tls(cfg.cloud_base_url, cfg.ca_cert_path, cloud_transport)
                async with httpx.AsyncClient(
                    base_url=cfg.cloud_base_url.rstrip("/"),
                    headers={"Authorization": f"Bearer {cfg.collector_token}"},
                    timeout=25.0,
                    trust_env=False,
                    verify=verify,
                    transport=cloud_transport,
                ) as client:
                    resp = await client.post("/api/collector/v1/unbind-purge")
                    if resp.status_code not in (200, 401, 404):
                        resp.raise_for_status()
                    if resp.status_code == 200:
                        result["purged_cloud"] = True
                        result["cloud_response"] = resp.json()
        except Exception:
            if purge_cloud:
                raise

    la_dir = Path.home() / "Library" / "LaunchAgents"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    removed_plists: list[str] = []
    for plist_name in (
        "com.temucrm.wechat-collector-menubar.plist",
        "com.temucrm.wechat-collector.plist",
        "com.temucrm.wx-cli-serve.plist",
    ):
        plist_p = la_dir / plist_name
        if plist_p.is_file():
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            subprocess.run(["launchctl", "unload", "-w", str(plist_p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            try:
                plist_p.unlink()
                removed_plists.append(plist_name)
            except OSError:
                pass

    stop_managed(cfg_p, wx_bin, include_menubar=True)

    col_home = cfg_p.parent
    removed_home = False
    if not keep_files and col_home.exists() and col_home.name == ".wechat-agent-collector":
        shutil.rmtree(col_home, ignore_errors=True)
        removed_home = not col_home.exists()
    result["removed_plists"] = removed_plists
    result["removed_home"] = removed_home
    return result


async def _wait_for_stop_or_wake(stop_event: asyncio.Event, wake_event: asyncio.Event, timeout_s: float) -> None:
    if stop_event.is_set() or wake_event.is_set():
        return
    stop_task = asyncio.create_task(stop_event.wait())
    wake_task = asyncio.create_task(wake_event.wait())
    try:
        await asyncio.wait({stop_task, wake_task}, timeout=max(0.5, float(timeout_s)), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (stop_task, wake_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(stop_task, wake_task, return_exceptions=True)


async def _daemon_loop(cfg: CollectorConfig, interval_seconds: int, *, config_path: Path | None = None) -> int:
    cfg_p = Path(config_path).expanduser() if config_path is not None else None
    lock_dir = cfg_p.parent if cfg_p is not None else Path(cfg.state_db_path).expanduser().parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "collector.lock"
    pid_path = lock_dir / "collector.pid"
    lock_fp = open(lock_path, "a+", encoding="utf-8")
    try:
        import fcntl

        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Another wechat-collector daemon instance is already active
            lock_fp.close()
            return 0
    except ImportError:
        pass

    try:
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass

    store = CollectorStatusStore(lock_dir, config_path=cfg_p)
    stop_event = asyncio.Event()
    wake_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    if hasattr(signal, "SIGUSR1"):
        try:
            loop.add_signal_handler(signal.SIGUSR1, wake_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    active_cfg = cfg
    last_cfg_mtime: int | None = cfg_p.stat().st_mtime_ns if (cfg_p and cfg_p.is_file()) else None
    daemon = CollectorDaemon(active_cfg)
    try:
        while not stop_event.is_set():
            wake_event.clear()
            if cfg_p is not None and cfg_p.is_file():
                try:
                    cur_mtime = cfg_p.stat().st_mtime_ns
                    if last_cfg_mtime != cur_mtime:
                        reloaded = load_collector_config(cfg_p)
                        if reloaded.collector_token:
                            active_cfg = reloaded
                            daemon = CollectorDaemon(active_cfg)
                        last_cfg_mtime = cur_mtime
                except Exception:
                    pass

            eff = store.read_effective_status()
            force_nonce = store.pending_force_sync_nonce()
            if eff["is_paused"] and not force_nonce:
                store.mark_paused_idle(daemon_pid=os.getpid())
            else:
                store.mark_syncing(daemon_pid=os.getpid())
                try:
                    res = await daemon.run_sync_cycle()
                    store.record_cycle_result(
                        res,
                        daemon_pid=os.getpid(),
                        handled_force_nonce=force_nonce,
                    )
                    print(json.dumps(res, ensure_ascii=False), flush=True)
                    if res.get("status") == "unbound_token_revoked":
                        break
                except Exception as exc:
                    err_res = {"status": "cycle_error", "error": str(exc), "pushed_messages": 0}
                    store.record_cycle_result(
                        err_res,
                        daemon_pid=os.getpid(),
                        handled_force_nonce=force_nonce,
                    )
                    print(json.dumps({"status": "cycle_error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr, flush=True)

            wait_s = float(max(10, interval_seconds))
            post_eff = store.read_effective_status()
            rem = post_eff.get("pause_remaining_seconds")
            if isinstance(rem, int) and rem > 0:
                wait_s = min(wait_s, float(rem) + 0.5)
            await _wait_for_stop_or_wake(stop_event, wake_event, wait_s)
    finally:
        if stop_event.is_set():
            try:
                await _notify_cloud_collector_offline(active_cfg)
            except Exception:
                pass
        if hasattr(signal, "SIGUSR1"):
            try:
                loop.remove_signal_handler(signal.SIGUSR1)
            except Exception:
                pass
        try:
            lock_fp.close()
        except Exception:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="半托头程CRM Mac 纯文本静默推送采集守护进程与状态栏助手")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="采集器配置文件路径")
    sub = parser.add_subparsers(dest="cmd", required=False)

    p_ro = sub.add_parser("run-once", help="立即执行一轮增量采集与推送")
    p_ro.add_argument("--max-seconds", type=float, default=None, help="前台首次同步时间预算（秒），超出部分交由后台继续同步")
    p_ro.add_argument("--progress", action="store_true", default=False, help="向 stderr 输出实时同步进度")
    p_daemon = sub.add_parser("daemon", help="常驻后台定时增量推送（供终端后台与 LaunchAgent 调用）")
    p_daemon.add_argument("--interval", type=int, default=180, help="轮询间隔秒数（默认 180 秒 / 3 分钟）")
    p_mb = sub.add_parser("menubar", help="启动 macOS 右上角状态栏图形化采集助手（默认不占 Dock 栏，加 --show-dock 同时在 Dock 显示）")
    p_mb.add_argument("--show-dock", action="store_true", default=False, help="同时在 macOS 底部 Dock 栏显示采集助手图标")

    sub.add_parser("status", help="输出当前采集器与暂停控制状态 JSON")
    sub.add_parser("trigger-sync", help="向后台守护进程发送即时同步唤醒信号")
    p_pause = sub.add_parser("pause", help="暂停后台自动采集")
    p_pause.add_argument("--minutes", type=int, default=0, help="暂停分钟数（传 0 或不传表示暂停至手动恢复）")
    sub.add_parser("resume", help="恢复后台自动采集并立即唤醒同步")

    p_stop = sub.add_parser("stop-managed")
    p_stop.add_argument("--wx-cli-bin", type=Path)
    p_stop.add_argument("--include-menubar", action="store_true", default=False)
    p_disc = sub.add_parser("discover-accounts", help="列出本机微信昵称与最近会话预览")
    p_disc.add_argument("--wx-cli-bin", type=Path, default=None)
    p_disc.add_argument("--wx-port", type=int, default=9100)

    p_bind = sub.add_parser("bind", help="按微信昵称选择工作号并自动绑定到当前登录云端账号")
    p_bind.add_argument("--server", required=True, help="云端服务地址")
    p_bind.add_argument("--bind-token", required=True, help="当前登录账号安装绑定令牌")
    p_bind.add_argument("--wx-cli-bin", type=Path, default=None)
    p_bind.add_argument("--wx-port", type=int, default=9100)
    p_bind.add_argument("--nickname", default="", help="直接按微信昵称匹配选择")
    p_bind.add_argument("--wxid", default="", help="直接按底层 wxid 选择")
    p_bind.add_argument("--blacklist-file", type=Path, default=None)
    p_bind.add_argument("--ca-cert", type=Path, default=None)

    p_unbind = sub.add_parser("unbind", help="解绑本机采集器并可选清除该微信号全部云端上传记录")
    p_unbind.add_argument("--purge", dest="purge", action="store_true", default=True, help="同时从云端物理清除该微信号已上传数据（默认开启）")
    p_unbind.add_argument("--no-purge", dest="purge", action="store_false", help="仅解绑本机，保留云端已上传历史数据")

    p_ext = sub.add_parser("extract-key", help="免关闭 SIP 自动提取本机微信数据库密钥并写入 wx-cli")
    p_ext.add_argument("--wx-cli-bin", type=Path, default=None)
    p_ext.add_argument("--wxid", default="", help="可选指定微信账号目录 ID")
    p_ext.add_argument("--timeout", type=float, default=180.0)
    p_ext.add_argument("--yes", action="store_true", default=False)

    p_up = sub.add_parser("upload-wx-cli", help="管理员将本机预编译 wx-cli 上传固化至云端供团队免编译秒装")
    p_up.add_argument("--server", required=True, help="云端服务地址")
    p_up.add_argument("--bind-token", required=True, help="管理员安装绑定令牌")
    p_up.add_argument("--wx-cli-bin", type=Path, default=None)
    p_up.add_argument("--arch", default="", help="arm64 或 x86_64（默认自动识别本机架构）")
    p_up.add_argument("--ca-cert", type=Path, default=None)

    p_uninst = sub.add_parser("uninstall", help="彻底停止并卸载本机采集器 LaunchAgent 与运行目录")
    p_uninst.add_argument("--purge-cloud", action="store_true", default=False, help="卸载前同时清除该微信号已上传至云端的数据")
    p_uninst.add_argument("--keep-files", action="store_true", default=False, help="仅停止并移除开机自启 LaunchAgent，保留 ~/.wechat-agent-collector 目录")

    args = parser.parse_args(argv)
    cmd = args.cmd or "run-once"
    cfg_path = args.config.expanduser()

    if cmd == "extract-key":
        return run_extract_key_command(
            wx_cli_bin=getattr(args, "wx_cli_bin", None),
            timeout=float(getattr(args, "timeout", 180.0)),
            yes=bool(getattr(args, "yes", False)),
            wxid=str(getattr(args, "wxid", "") or ""),
        )

    if cmd == "upload-wx-cli":
        res_up = asyncio.run(
            async_upload_wx_cli_binary(
                cloud_base_url=args.server,
                bind_token=args.bind_token,
                wx_cli_bin=args.wx_cli_bin,
                arch=args.arch,
                ca_cert_path=args.ca_cert,
            )
        )
        print(json.dumps(res_up, ensure_ascii=False))
        return 0 if res_up.get("ok") else 1

    if cmd == "stop-managed":
        stop_managed(cfg_path, args.wx_cli_bin, include_menubar=bool(getattr(args, "include_menubar", False)))
        return 0

    if cmd == "menubar":
        from .menubar import run_menubar_app

        return run_menubar_app(cfg_path, show_dock=bool(getattr(args, "show_dock", False)))

    if cmd == "uninstall":
        res_u = asyncio.run(
            async_uninstall_collector(
                config_path=cfg_path,
                purge_cloud=bool(getattr(args, "purge_cloud", False)),
                keep_files=bool(getattr(args, "keep_files", False)),
            )
        )
        print(json.dumps(res_u, ensure_ascii=False))
        return 0

    if cmd == "status":
        snap = CollectorStatusStore(cfg_path.parent, config_path=cfg_path).read_effective_status()
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0

    if cmd == "pause":
        store = CollectorStatusStore(cfg_path.parent, config_path=cfg_path)
        mins = int(getattr(args, "minutes", 0) or 0)
        if mins > 0:
            store.pause_for_seconds(mins * 60)
        else:
            store.pause_indefinitely()
        notify_running_daemon_sigusr1(cfg_path)
        print(json.dumps(store.read_effective_status(), ensure_ascii=False))
        return 0

    if cmd == "resume":
        store = CollectorStatusStore(cfg_path.parent, config_path=cfg_path)
        store.resume_sync()
        notify_running_daemon_sigusr1(cfg_path)
        print(json.dumps(store.read_effective_status(), ensure_ascii=False))
        return 0

    if cmd == "trigger-sync":
        store = CollectorStatusStore(cfg_path.parent, config_path=cfg_path)
        nonce = store.request_force_sync()
        woke = notify_running_daemon_sigusr1(cfg_path)
        print(json.dumps({"ok": True, "woke_daemon": woke, "nonce": nonce}, ensure_ascii=False))
        return 0

    if cmd == "discover-accounts":
        cands = discover_local_wechat_candidates(args.wx_cli_bin, f"http://127.0.0.1:{args.wx_port}")
        print(json.dumps({"items": cands}, ensure_ascii=False, indent=2))
        return 0

    if cmd == "bind":
        wx_url = f"http://127.0.0.1:{args.wx_port}"
        cands = discover_local_wechat_candidates(args.wx_cli_bin, wx_url)
        if not cands and _scan_local_xwechat_account_dirs():
            # Freshly logged-in WeChat right after LLDB key capture may still be initializing contact/session DBs.
            for _retry in range(2):
                time.sleep(2.0)
                cands = discover_local_wechat_candidates(args.wx_cli_bin, wx_url)
                if cands:
                    break
        local_dirs = _scan_local_xwechat_account_dirs()
        extract_cb = None
        if sys.platform == "darwin" and args.wx_cli_bin and len(local_dirs) > len(cands):
            def _extract_and_rescan() -> list[dict[str, Any]]:
                run_extract_key_command(wx_cli_bin=args.wx_cli_bin, timeout=180.0, yes=False)
                return discover_local_wechat_candidates(args.wx_cli_bin, wx_url)
            extract_cb = _extract_and_rescan
        try:
            chosen = select_wechat_account_candidate(
                cands,
                nickname_query=args.nickname,
                wxid_query=args.wxid,
                extract_more_fn=extract_cb,
            )
        except (RuntimeError, ValueError) as exc:
            print(f"\n⚠️  {exc}", file=sys.stderr)
            return 1
        wx_app = detect_macos_wechat_app()
        res = asyncio.run(
            async_bind_collector(
                config_path=cfg_path,
                cloud_base_url=args.server,
                bind_token=args.bind_token,
                selected_wxid=chosen["wxid"],
                selected_nickname=str(chosen.get("nickname") or ""),
                wx_cli_base_url=wx_url,
                wx_cli_bin=args.wx_cli_bin,
                local_blacklist_path=args.blacklist_file,
                ca_cert_path=args.ca_cert,
                wechat_version=str(wx_app.get("version") or ""),
            )
        )
        print(f"已绑定工作微信：{chosen.get('nickname')} ({chosen['wxid']})")
        return 0 if res.get("ok") else 1

    if cmd == "unbind":
        res = asyncio.run(async_unbind_collector(config_path=cfg_path, purge=bool(args.purge)))
        print(json.dumps(res, ensure_ascii=False))
        return 0

    cfg = load_collector_config(cfg_path)
    if not cfg.collector_token:
        print("Missing collector_token in config or CRM_COLLECTOR_TOKEN", file=sys.stderr)
        return 2

    if cmd == "daemon":
        return asyncio.run(_daemon_loop(cfg, getattr(args, "interval", 180), config_path=cfg_path))

    lock_dir = cfg_path.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_fp = open(lock_dir / "collector.lock", "a+", encoding="utf-8")
    try:
        try:
            import fcntl

            lock_deadline = time.monotonic() + 8.0
            while True:
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= lock_deadline:
                        print("另一采集进程正在同步中，请稍后重试", file=sys.stderr)
                        return 1
                    time.sleep(0.1)
        except ImportError:
            pass

        max_s = getattr(args, "max_seconds", None)
        show_prog = bool(getattr(args, "progress", False))

        def _stderr_progress(msg: str) -> None:
            if show_prog:
                print(f"   [同步进度] {msg}", file=sys.stderr, flush=True)

        store = CollectorStatusStore(lock_dir, config_path=cfg_path)
        store.mark_syncing()
        res = asyncio.run(
            CollectorDaemon(cfg).run_sync_cycle(
                time_budget_seconds=max_s,
                progress_cb=_stderr_progress if show_prog else None,
            )
        )
        store.record_cycle_result(res)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("status") == "ok" else 1
    finally:
        try:
            lock_fp.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
