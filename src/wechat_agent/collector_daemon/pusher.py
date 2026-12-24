"""Pure-text incremental WeChat push engine (`wx-cli` 127.0.0.1:9100 -> Cloud `/api/collector/v1/*`)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import ssl
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import signal
import subprocess
import time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from ..cloud.ingest import (
    CollectorContactItem,
    CollectorConversationItem,
    CollectorMessageItem,
    CollectorPushBatch,
)
from ..identities import is_person_identifier
from ..wechat_xml import is_wechat_xml_payload, parse_wechat_xml_message, sanitize_display_name
from .state_db import CollectorStateDB

COLLECTOR_VERSION = "2.1.16"
DEFAULT_INITIAL_LOOKBACK_DAYS = 0
_REFER_SVRID_RE = re.compile(r"<svrid>(\d+)</svrid>")

_WECHAT_SYSTEM_PSEUDO_IDS = frozenset(
    {
        "weixin",
        "filehelper",
        "fmessage",
        "medianote",
        "floatbottle",
        "qmessage",
        "tmessage",
        "newsapp",
        "notifymessage",
        "brandsessionholder",
        "brandservicesessionholder",
        "officialaccounts",
        "service_notification",
        "placeholder_foldgroup",
        "qqmail",
        "lbsapp",
        "shakeapp",
        "masssendapp",
        "feedsapp",
        "readerapp",
        "voiceinputapp",
        "voipapp",
        "blogapp",
        "linkedinplugin",
    }
)


def is_syncable_wechat_target(identifier: str | None) -> bool:
    """Return True for real work contacts (`wxid_*`, custom aliases, `*@openim`) and `*@chatroom` groups,
    while skipping Official Accounts (`gh_*`) and WeChat built-in system pseudo-sessions.
    """
    cid = (identifier or "").strip()
    if not cid:
        return False
    low = cid.lower()
    if low.startswith("gh_") or low.startswith("brandsession") or low in _WECHAT_SYSTEM_PSEUDO_IDS:
        return False
    if cid.endswith("@chatroom"):
        return True
    return is_person_identifier(cid)


def _normalize_unix_seconds(raw_ts: Any) -> int:
    try:
        ts = int(raw_ts or 0)
    except (TypeError, ValueError):
        return 0
    if ts <= 0:
        return 0
    if ts > 10_000_000_000:
        ts //= 1000
    return ts


def _extract_wire_name(val: Any, identifier: str = "") -> str:
    if isinstance(val, str):
        return sanitize_display_name(val, identifier)
    if isinstance(val, dict):
        v = val.get("value")
        if isinstance(v, str):
            return sanitize_display_name(v, identifier)
    return ""


def _safe_basename(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if "\\" in s:
        return PureWindowsPath(s).name
    return PurePosixPath(s).name


def parse_local_blacklist_file(path: Path | None) -> list[dict[str, str]]:
    """Parse `local_blacklist.txt` lines (`wxid_xxx`, `123@chatroom`, `name:家人群`) before first push."""
    if path is None or not Path(path).is_file():
        return []
    out: list[dict[str, str]] = []
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("name:"):
            mname = line[5:].strip()
            if mname:
                out.append({"target_type": "contact", "target_id": "", "match_name": mname})
            continue
        if line.endswith("@chatroom"):
            out.append({"target_type": "group", "target_id": line, "match_name": ""})
        else:
            out.append({"target_type": "contact", "target_id": line, "match_name": ""})
    return out


def normalize_wx_wire_message_for_cloud(raw: dict[str, Any]) -> CollectorMessageItem | None:
    """Convert a `wx-cli` message row into a Phase 1 pure-text `CollectorMessageItem` (0 binary uploads)."""
    try:
        server_id = int(raw.get("server_id") or 0)
    except (TypeError, ValueError):
        server_id = 0
    if server_id < 0:
        server_id = server_id & ((1 << 64) - 1)
    talker = str(raw.get("talker") or "").strip()
    if server_id <= 0 or not talker:
        return None

    msg_type = int(raw.get("msg_type") or 0)
    sub_type = int(raw.get("sub_type") or 0)
    create_time = _normalize_unix_seconds(raw.get("create_time"))
    sent_at = datetime.fromtimestamp(max(create_time, 0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw_sender = str(raw.get("sender") or "").strip()
    sender_id = raw_sender if (is_person_identifier(raw_sender) and is_syncable_wechat_target(raw_sender)) else None
    conv_kind = "group" if talker.endswith("@chatroom") else "private"

    kind = {1: "text", 3: "image", 34: "voice", 43: "video", 47: "emoji", 10000: "system", 10002: "revoke"}.get(
        msg_type, "text"
    )
    if msg_type == 49:
        kind = {6: "file", 74: "file", 57: "quote", 19: "merged_messages", 40: "merged_messages"}.get(sub_type, "text")

    content = raw.get("content")
    body = ""
    file_name = ""
    reply_to_sid: str | None = None

    if isinstance(content, str) and is_wechat_xml_payload(content):
        kind, body, file_name, reply_to_sid = parse_wechat_xml_message(content, fallback_kind=kind)
    elif kind == "image":
        body = "[图片]"
    elif kind == "voice":
        body = "[语音]"
    elif kind == "video":
        body = "[视频]"
    elif kind == "emoji":
        body = "[表情]"
    elif kind == "file":
        raw_title = ""
        if isinstance(content, dict) and isinstance(content.get("File"), dict):
            raw_title = str(content["File"].get("title") or "")
        elif isinstance(content, str):
            raw_title = content
        file_name = _safe_basename(raw_title) or "未命名文件"
        body = f"[文件: {file_name}]"
    elif kind == "quote" and isinstance(content, dict) and isinstance(content.get("Quote"), dict):
        q = content["Quote"]
        body = str(q.get("reply_text") or "").strip()
        if is_wechat_xml_payload(body):
            _, body, _, _ = parse_wechat_xml_message(body, fallback_kind="quote")
        raw_xml = str(q.get("raw_xml") or "")
        m = _REFER_SVRID_RE.search(raw_xml)
        if m:
            reply_to_sid = m.group(1)
        kind = "text"
    else:
        if isinstance(content, str):
            body = content.strip()
        elif isinstance(content, dict):
            for k in ("Text", "System", "Revoke"):
                if isinstance(content.get(k), str):
                    body = content[k].strip()
                    break
            else:
                extracted_title = ""
                for sub_key, prefix in (("Link", "链接"), ("Share", "链接"), ("Merged", "聊天记录"), ("App", "卡片")):
                    sub_val = content.get(sub_key)
                    if isinstance(sub_val, dict) and str(sub_val.get("title") or "").strip():
                        extracted_title = f"[{prefix}: {str(sub_val['title']).strip()}]"
                        break
                if not extracted_title and str(content.get("title") or "").strip():
                    extracted_title = str(content["title"]).strip()
                body = extracted_title or json.dumps(content, ensure_ascii=False)

    return CollectorMessageItem(
        conversation_id=talker,
        conversation_kind=conv_kind,
        server_id=str(server_id),
        sender_id=sender_id,
        sent_at=sent_at,
        kind=kind,
        body=body,
        file_name=file_name,
        reply_to_server_id=reply_to_sid,
    )



def cloud_tls(base_url: str, ca_cert_path: Path | None, transport=None) -> ssl.SSLContext:
    url = urlparse(base_url)
    if url.scheme != "https" and not (url.scheme == "http" and (
        url.hostname in {"127.0.0.1", "::1", "localhost"} or isinstance(transport, (httpx.ASGITransport, httpx.MockTransport))
    )):
        raise ValueError("collector_requires_https")
    ctx = ssl.create_default_context()
    if ca_cert_path:
        ctx.load_verify_locations(cafile=str(Path(ca_cert_path).expanduser()))
    return ctx


def signal_owned_process(
    pid: int,
    command: str,
    sig: int,
    *,
    required_tokens: tuple[str, ...] = (),
    required_paths: tuple[Path, ...] = (),
) -> bool:
    """PID files can outlive their process. Verify command identity and resolved scoped paths at each signal."""
    if pid <= 1 or pid == os.getpid():
        return False
    try:
        result = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                                capture_output=True, text=True, timeout=2, check=True)
        cmdline = f" {result.stdout.strip()} "
        matched = bool(command and f" {command} " in cmdline)
        if not matched and (required_tokens or required_paths):
            tokens_ok = all(tok in cmdline for tok in required_tokens)
            paths_ok = True
            for req_p in required_paths:
                raw_s = str(Path(req_p).expanduser())
                try:
                    res_s = str(Path(req_p).expanduser().resolve())
                except OSError:
                    res_s = raw_s
                if raw_s not in cmdline and res_s not in cmdline:
                    paths_ok = False
                    break
            matched = tokens_ok and paths_ok
        if not matched:
            return False
        os.kill(pid, sig)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def terminate_collector_wx_cli_workers(collector_home: Path, wx_cli_bin: Path | None = None) -> None:
    """Stop only the worker launched with this collector's private runtime root."""
    if not wx_cli_bin:
        return
    home_p = Path(collector_home).expanduser()
    candidate_pids: list[int] = []

    pid_file = home_p / "wx-cli.pid"
    if pid_file.is_file():
        try:
            raw_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if raw_pid > 0 and raw_pid not in candidate_pids:
                candidate_pids.append(raw_pid)
        except Exception:
            pass

    rt_state_file = home_p / "wx-runtime" / "state.json"
    if rt_state_file.is_file():
        try:
            st_data = json.loads(rt_state_file.read_text(encoding="utf-8"))
            st_pid = int(st_data.get("pid") or 0)
            if st_pid > 0 and st_pid not in candidate_pids:
                candidate_pids.append(st_pid)
        except Exception:
            pass

    rt_dir = home_p / "wx-runtime"
    for pid in candidate_pids:
        command = f"{wx_cli_bin} server _worker --runtime-root {rt_dir}"
        req_toks = ("server", "_worker", "--runtime-root")
        req_paths = (rt_dir,)
        if not signal_owned_process(pid, command, signal.SIGTERM, required_tokens=req_toks, required_paths=req_paths):
            continue
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            time.sleep(0.05)
        else:
            signal_owned_process(pid, command, signal.SIGKILL, required_tokens=req_toks, required_paths=req_paths)


def discover_default_wx_cli_binary() -> Path | None:
    home = Path.home()
    candidates: list[Path] = []
    for base in (
        home / ".wechat-agent-collector/runtime/.local/tools/wx-cli",
        home / "Codes/Wechat-Agent/.local/tools/wx-cli",
        home / "Wechat-Agent/.local/tools/wx-cli",
        Path("/opt/Wechat-Agent/.local/tools/wx-cli"),
    ):
        if base.is_dir():
            for child in sorted(base.iterdir()):
                b = child / "bin/wx-cli"
                if b.is_file() and os.access(b, os.X_OK):
                    candidates.append(b)
    if candidates:
        return candidates[-1]
    which_p = shutil.which("wx-cli")
    return Path(which_p) if which_p else None


@dataclass
class CollectorConfig:
    cloud_base_url: str
    collector_token: str
    expected_wxid: str = ""
    wx_cli_base_url: str = "http://127.0.0.1:9100"
    wx_cli_token: str = ""
    wx_cli_bin: Path | None = None
    state_db_path: Path = Path.home() / ".wechat-agent-collector" / "collector_state.sqlite3"
    local_blacklist_path: Path | None = None
    ca_cert_path: Path | None = None
    wechat_version: str = ""
    initial_lookback_days: int = DEFAULT_INITIAL_LOOKBACK_DAYS
    page_limit: int = 200
    push_batch_size: int = 200
    timeout_seconds: float = 20.0


class CollectorDaemon:
    """Stateless-per-cycle coordinator reading local `wx-cli` and pushing gzip pure-text batches to Cloud."""

    def __init__(
        self,
        config: CollectorConfig,
        *,
        cloud_transport: httpx.AsyncBaseTransport | None = None,
        wx_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.state_db = CollectorStateDB(config.state_db_path)
        self._cloud_transport = cloud_transport
        self._wx_transport = wx_transport

    def _build_wx_client(self) -> httpx.AsyncClient:
        headers: dict[str, str] = {}
        if self.config.wx_cli_token:
            headers["Authorization"] = f"Bearer {self.config.wx_cli_token}"
        return httpx.AsyncClient(
            base_url=self.config.wx_cli_base_url.rstrip("/"),
            headers=headers,
            timeout=self.config.timeout_seconds,
            trust_env=False,
            transport=self._wx_transport,
        )

    def _build_cloud_client(self) -> httpx.AsyncClient:
        verify = cloud_tls(self.config.cloud_base_url, self.config.ca_cert_path, self._cloud_transport)
        return httpx.AsyncClient(
            base_url=self.config.cloud_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {self.config.collector_token}"},
            timeout=self.config.timeout_seconds,
            trust_env=False,
            verify=verify,
            transport=self._cloud_transport,
        )

    async def _ensure_local_wx_cli_running(self, wx_client: httpx.AsyncClient) -> tuple[bool, str]:
        """Self-heal when local `wx-cli` HTTP server is not running by spawning foreground
        `wx-cli server _worker --runtime-root <collector_home>/wx-runtime` directly (avoiding `server run`
        global singleton deadlocks, detached PID loss, and the 10-second `ready=true` kill timer).
        """
        if self._wx_transport is not None:
            return False, ""
        bin_cand = self.config.wx_cli_bin
        if bin_cand is None or not Path(bin_cand).is_file() or not os.access(bin_cand, os.X_OK):
            bin_cand = discover_default_wx_cli_binary()
        if bin_cand is None or not Path(bin_cand).is_file() or not os.access(bin_cand, os.X_OK):
            return False, "未找到可执行 wx-cli 组件"

        parsed = urlparse(self.config.wx_cli_base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 9100

        collector_home = Path(self.config.state_db_path).expanduser().parent
        logs_dir = collector_home / "logs"
        wx_runtime_dir = collector_home / "wx-runtime"
        logs_dir.mkdir(parents=True, exist_ok=True)
        wx_runtime_dir.mkdir(parents=True, exist_ok=True)
        out_log_p = logs_dir / "wx-cli.out.log"
        err_log_p = logs_dir / "wx-cli.err.log"
        pid_p = collector_home / "wx-cli.pid"

        account_modes: list[str | None] = []
        if self.config.expected_wxid.strip():
            exp_wxid = self.config.expected_wxid.strip()
            account_modes.append(exp_wxid)
            for xroot in (
                Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files",
                Path.home() / "Library/Application Support/com.tencent.xinWeChat/xwechat_files",
                Path.home() / "Documents/xwechat_files",
            ):
                try:
                    if not xroot.is_dir():
                        continue
                    for child in sorted(xroot.iterdir()):
                        if child.is_dir() and child.name.startswith(f"{exp_wxid}_") and child.name not in account_modes:
                            account_modes.append(child.name)
                except OSError:
                    continue
        account_modes.append(None)

        last_err = ""
        use_legacy_server_run = False
        for acc_flag in account_modes:
            for subcmd_try in range(2):
                terminate_collector_wx_cli_workers(collector_home, bin_cand)
                if use_legacy_server_run:
                    cmd = [str(bin_cand), "server", "run", "--host", host, "--port", str(port)]
                else:
                    cmd = [
                        str(bin_cand),
                        "server",
                        "_worker",
                        "--runtime-root",
                        str(wx_runtime_dir),
                        "--host",
                        host,
                        "--port",
                        str(port),
                    ]
                if acc_flag:
                    cmd.extend(["--account", acc_flag])

                err_offset = err_log_p.stat().st_size if err_log_p.is_file() else 0
                out_f = open(out_log_p, "a", encoding="utf-8")
                err_f = open(err_log_p, "a", encoding="utf-8")
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=out_f,
                        stderr=err_f,
                        start_new_session=True,
                    )
                except Exception as exc:
                    out_f.close()
                    err_f.close()
                    last_err = str(exc)
                    break
                finally:
                    try:
                        out_f.close()
                        err_f.close()
                    except Exception:
                        pass

                retry_with_legacy = False
                deadline = time.monotonic() + (25.0 if acc_flag else 35.0)
                while time.monotonic() < deadline:
                    try:
                        resp = await wx_client.get("/api/v1/health", timeout=1.5)
                        if resp.status_code == 200:
                            try:
                                pid_p.write_text(f"{proc.pid}\n", encoding="utf-8")
                            except OSError:
                                pass
                            return True, ""
                    except Exception:
                        pass
                    if proc.poll() is not None:
                        try:
                            raw_err = err_log_p.read_bytes()[err_offset:].decode("utf-8", errors="ignore")
                            if not use_legacy_server_run and subcmd_try == 0 and ("unrecognized subcommand" in raw_err or (proc.returncode == 0 and not raw_err.strip())):
                                use_legacy_server_run = True
                                retry_with_legacy = True
                                break
                            tail = [ln.strip() for ln in raw_err.splitlines() if ln.strip()]
                            if tail:
                                last_err = tail[-1]
                        except Exception:
                            pass
                        break
                    await asyncio.sleep(0.35)

                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                if retry_with_legacy:
                    continue
                break

        return False, last_err or "wx-cli 启动超时或未能打开本机微信数据库"

    async def _report_diagnostic_heartbeat(
        self,
        cloud_client: httpx.AsyncClient,
        *,
        active_wxid: str = "",
        wechat_unlocked: bool = True,
        wx_cli_reachable: bool = True,
        last_error: str = "",
    ) -> httpx.Response | None:
        try:
            return await cloud_client.post(
                "/api/collector/v1/heartbeat",
                json={
                    "active_wechat_wxid": active_wxid,
                    "wechat_version": self.config.wechat_version,
                    "collector_version": COLLECTOR_VERSION,
                    "wechat_unlocked": wechat_unlocked,
                    "wx_cli_reachable": wx_cli_reachable,
                    "last_error": (last_error or "").strip()[:360],
                },
            )
        except Exception:
            return None

    async def _refresh_wx_cli_metadata_if_supported(
        self,
        wx_client: httpx.AsyncClient,
        initial_health: dict[str, Any],
    ) -> dict[str, Any]:
        """Trigger `POST /api/v1/identity/refresh` on patched `wx-cli` (`0.7.4+wechat-agent.*`)
        when cache is stale or older than 20s, so `decrypted_cache` picks up newly arrived WeChat messages.
        """
        meta = initial_health.get("metadata")
        if not isinstance(meta, dict):
            return initial_health

        if str(meta.get("refresh_state") or "") == "ready" and bool(initial_health.get("ready", False)):
            ref_str = str(meta.get("refreshed_at") or "").strip()
            if ref_str:
                try:
                    ref_dt = datetime.fromisoformat(ref_str.replace("Z", "+00:00"))
                    age_s = (datetime.now(timezone.utc) - ref_dt).total_seconds()
                    if 0 <= age_s <= 20.0:
                        return initial_health
                except ValueError:
                    pass

        prev_gen = int(meta.get("generation") or 0)
        try:
            r_resp = await wx_client.post("/api/v1/identity/refresh")
        except Exception:
            return initial_health
        if r_resp.status_code != 202:
            return initial_health

        deadline = time.monotonic() + 35.0
        latest = initial_health
        while time.monotonic() < deadline:
            try:
                h_resp = await wx_client.get("/api/v1/health")
                h_resp.raise_for_status()
                latest = h_resp.json()
            except Exception:
                return latest
            cur_meta = latest.get("metadata")
            if not isinstance(cur_meta, dict):
                return latest
            r_state = str(cur_meta.get("refresh_state") or "")
            cur_gen = int(cur_meta.get("generation") or 0)
            if r_state == "failed":
                return latest
            if r_state == "ready" and bool(latest.get("ready", False)):
                return latest
            await asyncio.sleep(0.15)
        return latest

    async def _fetch_all_pages(
        self,
        wx_client: httpx.AsyncClient,
        path: str,
        *,
        generation: int | None = None,
        order: str = "asc",
        _retried_conflict: bool = False,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        limit = 200
        cur_gen = generation
        while True:
            params: dict[str, Any] = {
                "offset": offset,
                "limit": limit,
                "show_hidden": "1",
                "order": order,
            }
            if "/identity/" in path and cur_gen is not None:
                params["generation"] = cur_gen
            resp = await wx_client.get(path, params=params)
            if resp.status_code in (404, 500, 502, 503) and path == "/api/v1/identity/contacts":
                return await self._fetch_all_pages(wx_client, "/api/v1/contacts", order=order)
            if resp.status_code in (404, 500, 502, 503) and path == "/api/v1/identity/groups":
                return []
            if resp.status_code == 409 and "/identity/" in path and not _retried_conflict:
                h_resp = await wx_client.get("/api/v1/health")
                h_resp.raise_for_status()
                refreshed = await self._refresh_wx_cli_metadata_if_supported(wx_client, h_resp.json())
                ref_meta = refreshed.get("metadata") if isinstance(refreshed.get("metadata"), dict) else None
                if ref_meta and ref_meta.get("refresh_state") == "ready" and isinstance(ref_meta.get("generation"), int):
                    return await self._fetch_all_pages(
                        wx_client,
                        path,
                        generation=int(ref_meta["generation"]),
                        order=order,
                        _retried_conflict=True,
                    )
                if path == "/api/v1/identity/contacts":
                    return await self._fetch_all_pages(wx_client, "/api/v1/contacts", order=order)
                return []
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items") or []
            out.extend(items)
            paging = data.get("paging") or {}
            if path.endswith("/sessions") and ((data.get("stats") or {}).get("shard_warnings")
                    or (not items and paging.get("has_more"))):
                raise ValueError("incomplete_session_page")
            if not paging.get("has_more") or not items:
                break
            offset += len(items)
        return out

    async def _post_gzip_push(
        self,
        cloud_client: httpx.AsyncClient,
        batch: CollectorPushBatch,
    ) -> httpx.Response:
        raw_bytes = json.dumps(batch.model_dump(), ensure_ascii=False).encode("utf-8")
        compressed = gzip.compress(raw_bytes, compresslevel=6)
        return await cloud_client.post(
            "/api/collector/v1/push",
            content=compressed,
            headers={
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
            },
        )

    async def _binary_jump_initial_scan_page(
        self,
        wx_client: httpx.AsyncClient,
        conversation_id: str,
        *,
        total_messages: int,
        now_ts: int,
        initial_cutoff_ts: int,
    ) -> tuple[int, dict[str, Any] | None, tuple[int, int, int]]:
        """When page 0 (`offset=0`) of a large historical chat only has messages older than `initial_cutoff_ts`,
        binary-search pages `1..hi` in `O(log N)` requests to find the exact first page entering the 30-day window.
        """
        limit = self.config.page_limit
        lo_p = 1
        hi_p = max(1, (total_messages - 1) // limit)
        found_offset: int | None = None
        found_data: dict[str, Any] | None = None
        best_skipped_offset = limit
        best_skipped_key = (0, 0, 0)

        while lo_p <= hi_p:
            mid_p = (lo_p + hi_p) // 2
            mid_offset = mid_p * limit
            m_resp = await wx_client.get(
                "/api/v1/messages",
                params={
                    "contact": conversation_id,
                    "offset": mid_offset,
                    "limit": limit,
                    "until": now_ts + 60,
                    "order": "asc",
                    "show_hidden": "1",
                },
            )
            m_resp.raise_for_status()
            m_data = m_resp.json()
            items = m_data.get("items") or []
            if not items:
                hi_p = mid_p - 1
                continue

            last_item = items[-1]
            last_ctime = _normalize_unix_seconds(last_item.get("create_time"))
            if 0 < last_ctime < initial_cutoff_ts:
                end_off = mid_offset + len(items)
                end_sid = int(last_item.get("server_id") or 0)
                if end_sid < 0:
                    end_sid = end_sid & ((1 << 64) - 1)
                end_key = (int(last_item.get("sort_seq") or 0), last_ctime, end_sid)
                if end_off >= best_skipped_offset:
                    best_skipped_offset = end_off
                    best_skipped_key = max(best_skipped_key, end_key)
                lo_p = mid_p + 1
            else:
                found_offset = mid_offset
                found_data = m_data
                hi_p = mid_p - 1

        if found_offset is not None and found_data is not None:
            return found_offset, found_data, best_skipped_key
        return best_skipped_offset, None, best_skipped_key

    async def run_sync_cycle(
        self,
        *,
        time_budget_seconds: float | None = None,
        progress_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        cycle_started = time.monotonic()
        last_progress_at = 0.0

        def _emit_progress(msg: str, *, force: bool = False) -> None:
            nonlocal last_progress_at
            if progress_cb is None:
                return
            now_m = time.monotonic()
            if force or (now_m - last_progress_at) >= 0.8:
                last_progress_at = now_m
                progress_cb(msg)

        _emit_progress("正在连接本机微信数据源与云端工作台...", force=True)
        async with self._build_wx_client() as wx_client, self._build_cloud_client() as cloud_client:
            # 1. Probe local wx-cli health (self-healing if wx-cli is not running yet)
            wx_health: dict[str, Any] | None = None
            probe_err = ""
            try:
                h_resp = await wx_client.get("/api/v1/health")
                h_resp.raise_for_status()
                wx_health = h_resp.json()
            except Exception as exc:
                probe_err = str(exc)
                started, spawn_err = await self._ensure_local_wx_cli_running(wx_client)
                if started:
                    try:
                        h_resp = await wx_client.get("/api/v1/health")
                        h_resp.raise_for_status()
                        wx_health = h_resp.json()
                        probe_err = ""
                    except Exception as exc2:
                        probe_err = str(exc2)
                elif spawn_err:
                    probe_err = f"{probe_err} ({spawn_err})" if probe_err else spawn_err

            if wx_health is None:
                await self._report_diagnostic_heartbeat(
                    cloud_client,
                    wx_cli_reachable=False,
                    last_error=f"本机 wx-cli 未连接: {probe_err}",
                )
                return {"status": "wx_cli_unreachable", "pushed_messages": 0, "error": probe_err}

            active_wxid = str((wx_health.get("current_account") or {}).get("wxid") or "").strip()
            if self.config.expected_wxid and active_wxid and active_wxid != self.config.expected_wxid:
                await self._report_diagnostic_heartbeat(
                    cloud_client,
                    active_wxid=active_wxid,
                    wechat_unlocked=bool(wx_health.get("ready", True)),
                    wx_cli_reachable=True,
                )
                return {"status": "paused_account_mismatch", "pushed_messages": 0}

            wx_health = await self._refresh_wx_cli_metadata_if_supported(wx_client, wx_health)
            active_wxid = str((wx_health.get("current_account") or {}).get("wxid") or "").strip()
            meta_obj = wx_health.get("metadata") if isinstance(wx_health.get("metadata"), dict) else None
            wx_ready = bool(wx_health.get("ready", False))
            # Note: on patched wx-cli, `health.ready` can flip to False purely when background metadata refresh
            # is `stale`/`failed`, even though `state.db` and `resolver` from startup remain open and valid!
            if not active_wxid or (meta_obj is None and not wx_ready):
                await self._report_diagnostic_heartbeat(
                    cloud_client,
                    active_wxid=active_wxid,
                    wechat_unlocked=False,
                    wx_cli_reachable=True,
                    last_error="桌面微信尚未登录或本地数据库未解锁",
                )
                return {"status": "wx_cli_not_ready", "pushed_messages": 0}

            if self.config.expected_wxid and active_wxid != self.config.expected_wxid:
                await self._report_diagnostic_heartbeat(
                    cloud_client,
                    active_wxid=active_wxid,
                    wechat_unlocked=True,
                    wx_cli_reachable=True,
                )
                return {"status": "paused_account_mismatch", "pushed_messages": 0}

            try:
                # 2. Pre-first-sync local_blacklist.txt registration (zero personal leakage before sync starts)
                local_items = parse_local_blacklist_file(self.config.local_blacklist_path)
                fingerprint = hashlib.sha256(json.dumps(local_items, sort_keys=True).encode()).hexdigest()
                if self.state_db.get_meta("local_blacklist_registered") != fingerprint:
                    if local_items:
                        reg_resp = await cloud_client.post(
                            "/api/collector/v1/blacklist/register",
                            json={"items": local_items},
                        )
                        if reg_resp.status_code == 409:
                            return {"status": "paused_account_mismatch", "pushed_messages": 0}
                        reg_resp.raise_for_status()
                    self.state_db.set_meta("local_blacklist_registered", fingerprint)

                # 3. Cloud heartbeat: check account-mismatch circuit breaker, blacklist policy & resync tasks
                hb_resp = await cloud_client.post(
                    "/api/collector/v1/heartbeat",
                    json={
                        "active_wechat_wxid": active_wxid,
                        "wechat_version": self.config.wechat_version,
                        "collector_version": COLLECTOR_VERSION,
                        "wechat_unlocked": True,
                        "wx_cli_reachable": True,
                        "last_error": "",
                    },
                )
                if hb_resp.status_code == 401:
                    la_col = Path.home() / "Library/LaunchAgents/com.temucrm.wechat-collector.plist"
                    la_wx = Path.home() / "Library/LaunchAgents/com.temucrm.wx-cli-serve.plist"
                    for plist_p in (la_wx, la_col):
                        if plist_p.is_file():
                            subprocess.run(
                                ["launchctl", "unload", str(plist_p)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                check=False,
                            )
                    terminate_collector_wx_cli_workers(
                        Path(self.config.state_db_path).expanduser().parent,
                        self.config.wx_cli_bin or discover_default_wx_cli_binary(),
                    )
                    return {"status": "unbound_token_revoked", "pushed_messages": 0}
                if hb_resp.status_code == 409:
                    return {"status": "paused_account_mismatch", "pushed_messages": 0}
                hb_resp.raise_for_status()
                hb_data = hb_resp.json()

                cloud_policy_ver = int(hb_data.get("policy_version") or 1)
                self.state_db.replace_blacklist(cloud_policy_ver, hb_data.get("blacklist") or [])
                bl_contacts, bl_groups, bl_names = self.state_db.load_blacklist_sets()

                pending_resync = hb_data.get("pending_resync_targets") or []
                targets = {}
                for task in pending_resync:
                    tid = str(task.get("target_id") or "").strip()
                    task_id = str(task.get("task_id") or "").strip()
                    if tid and task_id:
                        targets[task_id] = tid
                        self.state_db.start_resync(task_id, tid)
                completed: set[str] = set()

                # 4. Read local contacts, groups, and sessions; tolerate WeChat 4.2.1 partial endpoint errors gracefully
                cur_gen = (
                    int(meta_obj["generation"])
                    if (meta_obj and meta_obj.get("refresh_state") == "ready" and isinstance(meta_obj.get("generation"), int))
                    else None
                )
                try:
                    contacts_path = "/api/v1/identity/contacts" if (meta_obj and meta_obj.get("refresh_state") == "ready") else "/api/v1/contacts"
                    raw_contacts = await self._fetch_all_pages(wx_client, contacts_path, generation=cur_gen)
                except Exception:
                    try:
                        raw_contacts = await self._fetch_all_pages(wx_client, "/api/v1/contacts")
                    except Exception:
                        raw_contacts = []

                raw_sessions = await self._fetch_all_pages(wx_client, "/api/v1/sessions", order="desc")

                try:
                    raw_groups = (
                        await self._fetch_all_pages(wx_client, "/api/v1/identity/groups", generation=cur_gen)
                        if (meta_obj and meta_obj.get("refresh_state") == "ready")
                        else []
                    )
                except Exception:
                    # WeChat 4.2+ `chat_room` schema changes can cause `/api/v1/identity/groups` HTTP 500;
                    # match Local Edition `WXCLIAdapter` and continue syncing sessions & messages!
                    raw_groups = []

                group_members_map: dict[str, list[str]] = {}
                group_member_names: dict[str, str] = {}
                for gr in raw_groups:
                    g_id = str(gr.get("username") or "").strip()
                    if not g_id.endswith("@chatroom"):
                        continue
                    m_list = []
                    for m in gr.get("members") or []:
                        if isinstance(m, dict) and is_syncable_wechat_target(m.get("user_name")) and not str(m.get("user_name")).endswith("@chatroom"):
                            m_uid = str(m["user_name"])
                            m_list.append(m_uid)
                            m_disp = sanitize_display_name(str(m.get("display_name") or ""), m_uid)
                            if m_disp and m_uid not in group_member_names:
                                group_member_names[m_uid] = m_disp
                    group_members_map[g_id] = m_list

                contact_lookup: dict[str, CollectorContactItem] = {}
                group_titles: dict[str, str] = {}

                def _is_blacklisted(target_id: str, *names: str) -> bool:
                    if target_id.endswith("@chatroom"):
                        if target_id in bl_groups:
                            return True
                    elif target_id in bl_contacts:
                        return True
                    for nm in names:
                        clean_nm = (nm or "").strip().lower()
                        if clean_nm and clean_nm in bl_names:
                            return True
                    return False

                for row in raw_contacts:
                    uid = str(row.get("user_name") or "").strip()
                    if not uid or not is_syncable_wechat_target(uid):
                        continue
                    rem = _extract_wire_name(row.get("remark"))
                    nick = _extract_wire_name(row.get("nickname")) or _extract_wire_name(row.get("nick_name"))
                    if _is_blacklisted(uid, rem, nick):
                        continue
                    if uid.endswith("@chatroom"):
                        group_titles[uid] = rem or nick
                    else:
                        contact_lookup[uid] = CollectorContactItem(contact_id=uid, remark=rem, nickname=nick)

                session_sender_names: dict[str, str] = {}
                conversations_to_scan: list[CollectorConversationItem] = []
                seen_convs: set[str] = set()
                for sess in raw_sessions:
                    cid = str(sess.get("username") or "").strip()
                    if not cid or cid in seen_convs or not is_syncable_wechat_target(cid):
                        continue
                    title = sanitize_display_name(str(sess.get("display_name") or group_titles.get(cid) or ""), cid)
                    if _is_blacklisted(cid, title):
                        continue
                    seen_convs.add(cid)
                    ckind = "group" if cid.endswith("@chatroom") else "private"

                    last_sender = str(sess.get("last_msg_sender") or "").strip()
                    raw_last_disp = str(sess.get("last_sender_display_name") or "").strip()
                    if last_sender and raw_last_disp.endswith(f" ({last_sender})"):
                        raw_last_disp = raw_last_disp[: -len(f" ({last_sender})")].strip()
                    last_s_disp = sanitize_display_name(raw_last_disp, last_sender)
                    if last_sender and last_s_disp and is_syncable_wechat_target(last_sender):
                        if last_sender not in session_sender_names:
                            session_sender_names[last_sender] = last_s_disp

                    if ckind == "private" and title and title != cid:
                        existing_ct = contact_lookup.get(cid)
                        if existing_ct is None:
                            contact_lookup[cid] = CollectorContactItem(contact_id=cid, remark="", nickname=title)
                        elif not existing_ct.remark and not existing_ct.nickname:
                            contact_lookup[cid] = CollectorContactItem(contact_id=cid, remark="", nickname=title)

                    conversations_to_scan.append(
                        CollectorConversationItem(
                            conversation_id=cid,
                            kind=ckind,
                            title=title,
                            members=group_members_map.get(cid, []) if ckind == "group" else [active_wxid, cid],
                        )
                    )

                for target_cid in dict.fromkeys(targets.values()):
                    if not target_cid or target_cid == "*" or target_cid in seen_convs:
                        continue
                    if not is_syncable_wechat_target(target_cid) or _is_blacklisted(target_cid):
                        continue
                    if target_cid in contact_lookup:
                        ct_item = contact_lookup[target_cid]
                        seen_convs.add(target_cid)
                        conversations_to_scan.append(
                            CollectorConversationItem(
                                conversation_id=target_cid,
                                kind="private",
                                title=ct_item.remark or ct_item.nickname,
                                members=[active_wxid, target_cid],
                            )
                        )
                    elif target_cid.endswith("@chatroom") and (target_cid in group_titles or target_cid in group_members_map):
                        seen_convs.add(target_cid)
                        conversations_to_scan.append(
                            CollectorConversationItem(
                                conversation_id=target_cid,
                                kind="group",
                                title=group_titles.get(target_cid, ""),
                                members=group_members_map.get(target_cid, []),
                            )
                        )

                # 5. Scan new messages per conversation (coalescing small conversations into <= push_batch_size batches).
                total_convs = len(conversations_to_scan)
                _emit_progress(f"已读取 {total_convs} 个工作微信会话，正在增量扫描消息...", force=True)
                now_ts = int(time.time())
                raw_lookback = int(self.config.initial_lookback_days)
                if "*" in targets.values() or raw_lookback <= 0:
                    initial_cutoff_ts = 0
                else:
                    initial_cutoff_ts = now_ts - raw_lookback * 86400
                total_pushed = 0
                failed_conversations = 0
                last_conv_err = ""
                sent_contact_ids: set[str] = set()

                max_batch_msgs = max(1, min(int(self.config.push_batch_size), 500))
                buf_contacts: list[CollectorContactItem] = []
                buf_convs: dict[str, CollectorConversationItem] = {}
                buf_msgs: list[CollectorMessageItem] = []
                buf_cursors: dict[str, tuple[int, tuple[int, int, int]]] = {}
                buf_completed_convs: set[str] = set()

                async def _flush_push_buffer() -> bool:
                    nonlocal total_pushed
                    if not buf_msgs:
                        for cid_k, (c_off, c_key) in buf_cursors.items():
                            self.state_db.save_cursor(
                                cid_k,
                                last_offset=c_off,
                                last_sort_seq=c_key[0],
                                last_create_time=c_key[1],
                                last_server_id=c_key[2],
                            )
                        completed.update(buf_completed_convs)
                        buf_cursors.clear()
                        buf_completed_convs.clear()
                        return True

                    batch = CollectorPushBatch(
                        active_wechat_wxid=active_wxid,
                        wechat_version=self.config.wechat_version,
                        collector_version=COLLECTOR_VERSION,
                        wechat_unlocked=True,
                        contacts=list(buf_contacts),
                        conversations=list(buf_convs.values()),
                        messages=list(buf_msgs),
                    )
                    try:
                        p_resp = await self._post_gzip_push(cloud_client, batch)
                        if p_resp.status_code == 409:
                            return False
                        p_resp.raise_for_status()
                    except Exception:
                        buf_contacts.clear()
                        buf_convs.clear()
                        buf_msgs.clear()
                        buf_cursors.clear()
                        buf_completed_convs.clear()
                        raise
                    total_pushed += len(buf_msgs)
                    for cid_k, (c_off, c_key) in buf_cursors.items():
                        self.state_db.save_cursor(
                            cid_k,
                            last_offset=c_off,
                            last_sort_seq=c_key[0],
                            last_create_time=c_key[1],
                            last_server_id=c_key[2],
                        )
                    completed.update(buf_completed_convs)
                    buf_contacts.clear()
                    buf_convs.clear()
                    buf_msgs.clear()
                    buf_cursors.clear()
                    buf_completed_convs.clear()
                    return True

                scanned_count = 0
                stopped_by_budget = False

                for conv_idx, conv in enumerate(conversations_to_scan):
                    if (
                        conv_idx > 0
                        and time_budget_seconds is not None
                        and time_budget_seconds > 0
                        and not targets
                        and (time.monotonic() - cycle_started) >= time_budget_seconds
                    ):
                        stopped_by_budget = True
                        break

                    try:
                        cur = self.state_db.get_cursor(conv.conversation_id)
                        offset = cur.last_offset if cur is not None else 0
                        last_key = (
                            (cur.last_sort_seq, cur.last_create_time, cur.last_server_id)
                            if cur is not None
                            else (0, 0, 0)
                        )
                        is_initial_scan = cur is None
                        cutoff = 0 if conv.conversation_id in targets.values() else initial_cutoff_ts
                        prefetched_data: dict[str, Any] | None = None

                        while True:
                            if prefetched_data is not None:
                                m_data = prefetched_data
                                prefetched_data = None
                            else:
                                m_resp = await wx_client.get(
                                    "/api/v1/messages",
                                    params={
                                        "contact": conv.conversation_id,
                                        "offset": offset,
                                        "limit": self.config.page_limit,
                                        "until": now_ts + 60,
                                        "order": "asc",
                                        "show_hidden": "1",
                                    },
                                )
                                m_resp.raise_for_status()
                                m_data = m_resp.json()

                            page_items = m_data.get("items") or []
                            paging = m_data.get("paging") or {}
                            stats = m_data.get("stats") or {}
                            if stats.get("shard_warnings") or (not page_items and paging.get("has_more")):
                                raise ValueError("incomplete_message_page")
                            if not page_items:
                                break

                            # Fast O(log N) binary jump over multi-year history on initial 30-day scan
                            if (
                                is_initial_scan
                                and offset == 0
                                and paging.get("has_more")
                                and int(paging.get("total") or 0) > self.config.page_limit * 2
                            ):
                                p0_last_ct = _normalize_unix_seconds(page_items[-1].get("create_time"))
                                if 0 < p0_last_ct < cutoff:
                                    jumped_off, jumped_data, skipped_key = await self._binary_jump_initial_scan_page(
                                        wx_client,
                                        conv.conversation_id,
                                        total_messages=int(paging["total"]),
                                        now_ts=now_ts,
                                        initial_cutoff_ts=cutoff,
                                    )
                                    last_key = max(last_key, skipped_key)
                                    if jumped_data is None:
                                        self.state_db.save_cursor(
                                            conv.conversation_id,
                                            last_offset=jumped_off,
                                            last_sort_seq=last_key[0],
                                            last_create_time=last_key[1],
                                            last_server_id=last_key[2],
                                        )
                                        break
                                    offset = jumped_off
                                    prefetched_data = jumped_data
                                    continue

                            out_msgs: list[CollectorMessageItem] = []
                            new_last_key = last_key
                            for raw_msg in page_items:
                                s_seq = int(raw_msg.get("sort_seq") or 0)
                                c_time = _normalize_unix_seconds(raw_msg.get("create_time"))
                                s_id = int(raw_msg.get("server_id") or 0)
                                if s_id < 0:
                                    s_id = s_id & ((1 << 64) - 1)
                                key = (s_seq, c_time, s_id)
                                if cur is not None and key <= last_key:
                                    continue
                                new_last_key = max(new_last_key, key)
                                if is_initial_scan and c_time > 0 and c_time < cutoff:
                                    continue
                                norm_item = normalize_wx_wire_message_for_cloud(raw_msg)
                                if norm_item is not None:
                                    existing_sender_ct = contact_lookup.get(norm_item.sender_id) if norm_item.sender_id else None
                                    needs_sender_name = (
                                        existing_sender_ct is None
                                        or (not existing_sender_ct.remark and not existing_sender_ct.nickname)
                                    )
                                    if (
                                        norm_item.sender_id
                                        and needs_sender_name
                                        and norm_item.sender_id != active_wxid
                                        and not _is_blacklisted(norm_item.sender_id)
                                    ):
                                        raw_s_disp = str(raw_msg.get("sender_display_name") or "").strip()
                                        if raw_s_disp.endswith(f" ({norm_item.sender_id})"):
                                            raw_s_disp = raw_s_disp[: -len(f" ({norm_item.sender_id})")].strip()
                                        s_disp = sanitize_display_name(raw_s_disp, norm_item.sender_id)
                                        if not s_disp:
                                            s_disp = (
                                                group_member_names.get(norm_item.sender_id)
                                                or session_sender_names.get(norm_item.sender_id)
                                                or ""
                                            )
                                        s_disp = sanitize_display_name(s_disp, norm_item.sender_id)
                                        if s_disp and not _is_blacklisted(norm_item.sender_id, s_disp):
                                            contact_lookup[norm_item.sender_id] = CollectorContactItem(
                                                contact_id=norm_item.sender_id,
                                                remark=existing_sender_ct.remark if existing_sender_ct else "",
                                                nickname=s_disp,
                                            )
                                            sent_contact_ids.discard(norm_item.sender_id)
                                    out_msgs.append(norm_item)

                            next_offset = offset + len(page_items)
                            if out_msgs:
                                for start in range(0, len(out_msgs), max_batch_msgs):
                                    chunk = out_msgs[start : start + max_batch_msgs]
                                    if buf_msgs and (len(buf_msgs) + len(chunk) > max_batch_msgs or len(buf_convs) >= 50):
                                        if not await _flush_push_buffer():
                                            return {
                                                "status": "paused_account_mismatch",
                                                "pushed_messages": total_pushed,
                                                "acked_resync_tasks": 0,
                                            }
                                    active_cids: set[str] = set()
                                    if conv.kind == "private" and is_person_identifier(conv.conversation_id):
                                        active_cids.add(conv.conversation_id)
                                    for cm in chunk:
                                        if cm.sender_id and is_person_identifier(cm.sender_id) and cm.sender_id != active_wxid:
                                            if not _is_blacklisted(cm.sender_id):
                                                active_cids.add(cm.sender_id)

                                    for acid in sorted(active_cids):
                                        if acid not in sent_contact_ids and acid in contact_lookup:
                                            buf_contacts.append(contact_lookup[acid])
                                            sent_contact_ids.add(acid)

                                    existing_cv = buf_convs.get(conv.conversation_id)
                                    if existing_cv is None:
                                        buf_convs[conv.conversation_id] = CollectorConversationItem(
                                            conversation_id=conv.conversation_id,
                                            kind=conv.kind,
                                            title=conv.title,
                                            members=sorted(active_cids) if conv.kind == "group" else [active_wxid, conv.conversation_id],
                                        )
                                    elif conv.kind == "group":
                                        merged_m = sorted(set(existing_cv.members) | active_cids)
                                        buf_convs[conv.conversation_id] = CollectorConversationItem(
                                            conversation_id=conv.conversation_id,
                                            kind=conv.kind,
                                            title=conv.title,
                                            members=merged_m,
                                        )
                                    buf_msgs.extend(chunk)
                                    if start + max_batch_msgs >= len(out_msgs):
                                        buf_cursors[conv.conversation_id] = (next_offset, new_last_key)
                                    if len(buf_msgs) >= max_batch_msgs:
                                        if not await _flush_push_buffer():
                                            return {
                                                "status": "paused_account_mismatch",
                                                "pushed_messages": total_pushed,
                                                "acked_resync_tasks": 0,
                                            }
                            else:
                                if conv.conversation_id in buf_cursors:
                                    buf_cursors[conv.conversation_id] = (next_offset, new_last_key)
                                else:
                                    self.state_db.save_cursor(
                                        conv.conversation_id,
                                        last_offset=next_offset,
                                        last_sort_seq=new_last_key[0],
                                        last_create_time=new_last_key[1],
                                        last_server_id=new_last_key[2],
                                    )

                            offset = next_offset
                            last_key = new_last_key
                            if not paging.get("has_more"):
                                break

                        if conv.conversation_id in buf_cursors:
                            buf_completed_convs.add(conv.conversation_id)
                        else:
                            completed.add(conv.conversation_id)
                        scanned_count += 1
                        _emit_progress(f"已扫描 {scanned_count}/{total_convs} 个会话（累计推送 {total_pushed + len(buf_msgs)} 条消息）...")
                    except Exception as conv_exc:
                        failed_conversations += 1
                        last_conv_err = type(conv_exc).__name__
                        scanned_count += 1
                        continue

                if not await _flush_push_buffer():
                    return {
                        "status": "paused_account_mismatch",
                        "pushed_messages": total_pushed,
                        "acked_resync_tasks": 0,
                    }

                # 6. Acknowledge completed resync tasks
                acked_count = 0
                resync_task_ids = [
                    task_id for task_id, target in targets.items()
                    if target in completed or (target == "*" and not stopped_by_budget and (completed or not conversations_to_scan) and not failed_conversations)
                ]
                if resync_task_ids:
                    ack_resp = await cloud_client.post(
                        "/api/collector/v1/resync-ack",
                        json={"task_ids": resync_task_ids},
                    )
                    ack_resp.raise_for_status()
                    acked_count = int(ack_resp.json().get("acked_count", 0))

                pending = len(targets) - acked_count
                status = "ok"
                if failed_conversations or pending:
                    status = "partial_success" if (completed or not conversations_to_scan) else "failed"
                    await self._report_diagnostic_heartbeat(
                        cloud_client,
                        active_wxid=active_wxid,
                        wechat_unlocked=True,
                        wx_cli_reachable=True,
                        last_error=f"失败会话 {failed_conversations}，待补采任务 {pending} {last_conv_err}",
                    )

                remaining_convs = max(0, total_convs - scanned_count) if stopped_by_budget else 0
                out_res: dict[str, Any] = {
                    "status": status,
                    "active_wxid": active_wxid,
                    "scanned_conversations": scanned_count,
                    "failed_conversations": failed_conversations,
                    "pushed_messages": total_pushed,
                    "acked_resync_tasks": acked_count,
                    "policy_version": cloud_policy_ver,
                }
                if stopped_by_budget and remaining_convs > 0:
                    out_res["partial_initial_sync"] = True
                    out_res["remaining_conversations"] = remaining_convs
                return out_res
            except Exception as sync_exc:
                await self._report_diagnostic_heartbeat(
                    cloud_client,
                    active_wxid=active_wxid,
                    wechat_unlocked=True,
                    wx_cli_reachable=True,
                    last_error=f"同步过程异常: {sync_exc}",
                )
                return {
                    "status": "sync_error",
                    "active_wxid": active_wxid,
                    "pushed_messages": 0,
                    "error": str(sync_exc),
                }
