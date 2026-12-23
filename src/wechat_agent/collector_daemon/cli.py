"""Command-line entry point (`wechat-collector`) for macOS LaunchAgent / Terminal silent push daemon,
nickname-based local WeChat account selector (with recent session previews), self-service bind,
and 1-click wrong-account unbind & physical cloud purge (`unbind --purge`).
"""
from __future__ import annotations

import argparse
import asyncio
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
from .pusher import CollectorConfig, CollectorDaemon, DEFAULT_INITIAL_LOOKBACK_DAYS, terminate_collector_wx_cli_workers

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
    return found


def discover_local_wechat_candidates(
    wx_cli_bin: Path | None = None,
    wx_cli_base_url: str = "http://127.0.0.1:9100",
    *,
    timeout_seconds: float = 20.0,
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
        stopped_existing_once = False
        try:
            for target_acc in probe_targets:
                if target_acc and target_acc in by_wxid:
                    continue
                for attempt in range(3):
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
                        should_retry_after_stop = False
                        try:
                            per_target_timeout = timeout_seconds if target_acc is None else min(timeout_seconds, 8.0)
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
                                    elif (
                                        use_legacy_server_run
                                        and not stopped_existing_once
                                        and ("server already running" in err_txt or "different launch configuration" in err_txt)
                                    ):
                                        stopped_existing_once = True
                                        should_retry_after_stop = True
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
                    if should_retry_after_stop:
                        subprocess.run(
                            [str(wx_cli_bin), "server", "stop"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                            check=False,
                        )
                        time.sleep(0.3)
                        continue
                    break
        finally:
            if use_legacy_server_run:
                try:
                    subprocess.run(
                        [str(wx_cli_bin), "server", "stop"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        check=False,
                    )
                except Exception:
                    pass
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
) -> dict[str, Any]:
    """Select a WeChat account by `--wxid`, `--nickname` substring, or interactive numbered/nickname prompt."""
    if not candidates:
        raise RuntimeError("未检测到本机已登录或已解密的桌面微信，请先登录【工作微信】后重试。")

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

    output_fn("检测到本机以下微信账号（请核对昵称与最近会话预览，切勿选择私人微信）：")
    default_idx = 1
    for idx, c in enumerate(candidates, start=1):
        live_tag = " [当前登录]" if c.get("is_live") else ""
        if c.get("is_live"):
            default_idx = idx
        previews = c.get("session_previews") or []
        prev_txt = f" · 最近会话：{', '.join(previews[:3])}" if previews else ""
        output_fn(f"  [{idx}] {c.get('nickname') or c['wxid']} ({c['wxid']}){live_tag}{prev_txt}")

    reader = input_fn or _read_interactive_tty_line
    for _ in range(3):
        ans = reader(
            f"请输入要绑定的工作微信序号 (1-{len(candidates)}) 或微信昵称 [回车默认选 {default_idx}，输入 0 取消]: "
        ).strip()
        if ans.lower() in {"0", "q", "quit", "n", "no", "cancel"}:
            raise RuntimeError("已取消绑定（请先切换登录工作微信后再运行安装命令）。")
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
    verify: bool | str = False
    if ca_cert_path and Path(ca_cert_path).is_file():
        verify = str(ca_cert_path)
    elif cloud_transport is not None:
        verify = True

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
    state_db_p = cfg_p.parent / "collector_state.sqlite3"
    # Always reset local cursor DB on bind/re-bind so re-installing after a web unbind-purge performs a clean 30-day sync
    for suffix in ("", "-wal", "-shm"):
        cand_db = Path(f"{state_db_p}{suffix}")
        if cand_db.exists():
            try:
                cand_db.unlink()
            except OSError:
                pass

    payload = {
        "cloud_base_url": cloud_base_url.rstrip("/"),
        "collector_token": data["collector_token"],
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
    cfg_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cfg_p.chmod(0o600)
    return data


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
    if purge and cfg.collector_token:
        verify: bool | str = False
        if cfg.ca_cert_path and Path(cfg.ca_cert_path).is_file():
            verify = str(cfg.ca_cert_path)
        elif cloud_transport is not None:
            verify = True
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
    for plist_name in ("com.temucrm.wechat-collector.plist", "com.temucrm.wx-cli-serve.plist"):
        plist_p = la_dir / plist_name
        if plist_p.is_file():
            subprocess.run(["launchctl", "unload", str(plist_p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    col_pid_p = cfg_p.parent / "collector.pid"
    if col_pid_p.is_file():
        try:
            os.kill(int(col_pid_p.read_text(encoding="utf-8").strip()), signal.SIGTERM)
        except Exception:
            pass
        try:
            col_pid_p.unlink()
        except OSError:
            pass

    terminate_collector_wx_cli_workers(cfg_p.parent, cfg.wx_cli_bin)

    if cfg.state_db_path:
        for suffix in ("", "-wal", "-shm"):
            cand_db = Path(f"{cfg.state_db_path}{suffix}")
            if cand_db.exists():
                try:
                    cand_db.unlink()
                except OSError:
                    pass
    try:
        cfg_p.unlink()
    except OSError:
        pass
    return result


async def _daemon_loop(cfg: CollectorConfig, interval_seconds: int) -> int:
    lock_dir = Path(cfg.state_db_path).expanduser().parent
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

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    daemon = CollectorDaemon(cfg)
    try:
        while not stop_event.is_set():
            try:
                res = await daemon.run_sync_cycle()
                print(json.dumps(res, ensure_ascii=False), flush=True)
                if res.get("status") == "unbound_token_revoked":
                    break
            except Exception as exc:
                print(json.dumps({"status": "cycle_error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr, flush=True)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max(10, interval_seconds))
            except asyncio.TimeoutError:
                continue
    finally:
        try:
            lock_fp.close()
        except Exception:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="半托头程CRM Mac 纯文本静默推送采集守护进程")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="采集器配置文件路径")
    sub = parser.add_subparsers(dest="cmd", required=False)

    sub.add_parser("run-once", help="立即执行一轮增量采集与推送")
    p_daemon = sub.add_parser("daemon", help="常驻后台定时增量推送（供终端后台与 LaunchAgent 调用）")
    p_daemon.add_argument("--interval", type=int, default=180, help="轮询间隔秒数（默认 180 秒 / 3 分钟）")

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
    p_unbind.add_argument("--purge", action="store_true", default=True, help="同时从云端物理清除该微信号已上传数据（默认开启）")

    args = parser.parse_args(argv)
    cmd = args.cmd or "run-once"

    if cmd == "discover-accounts":
        cands = discover_local_wechat_candidates(args.wx_cli_bin, f"http://127.0.0.1:{args.wx_port}")
        print(json.dumps({"items": cands}, ensure_ascii=False, indent=2))
        return 0

    if cmd == "bind":
        wx_url = f"http://127.0.0.1:{args.wx_port}"
        cands = discover_local_wechat_candidates(args.wx_cli_bin, wx_url)
        try:
            chosen = select_wechat_account_candidate(cands, nickname_query=args.nickname, wxid_query=args.wxid)
        except (RuntimeError, ValueError) as exc:
            print(f"\n⚠️  {exc}", file=sys.stderr)
            return 1
        wx_app = detect_macos_wechat_app()
        res = asyncio.run(
            async_bind_collector(
                config_path=args.config,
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
        res = asyncio.run(async_unbind_collector(config_path=args.config, purge=bool(args.purge)))
        print(json.dumps(res, ensure_ascii=False))
        return 0

    cfg = load_collector_config(args.config)
    if not cfg.collector_token:
        print("Missing collector_token in config or CRM_COLLECTOR_TOKEN", file=sys.stderr)
        return 2

    if cmd == "daemon":
        return asyncio.run(_daemon_loop(cfg, getattr(args, "interval", 180)))

    res = asyncio.run(CollectorDaemon(cfg).run_sync_cycle())
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("status") in ("ok", "paused_account_mismatch") else 1


if __name__ == "__main__":
    raise SystemExit(main())
