"""Pure-text incremental WeChat push engine (`wx-cli` 127.0.0.1:9100 -> Cloud `/api/collector/v1/*`)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import time
from typing import Any

import httpx

from ..cloud.ingest import (
    CollectorContactItem,
    CollectorConversationItem,
    CollectorMessageItem,
    CollectorPushBatch,
)
from ..identities import is_person_identifier
from .state_db import CollectorStateDB

COLLECTOR_VERSION = "2.0.0"
_REFER_SVRID_RE = re.compile(r"<svrid>(\d+)</svrid>")


def _extract_wire_name(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        v = val.get("value")
        if isinstance(v, str):
            return v.strip()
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
    server_id = int(raw.get("server_id") or 0)
    talker = str(raw.get("talker") or "").strip()
    if server_id <= 0 or not talker:
        return None

    msg_type = int(raw.get("msg_type") or 0)
    sub_type = int(raw.get("sub_type") or 0)
    create_time = int(raw.get("create_time") or 0)
    sent_at = datetime.fromtimestamp(max(create_time, 0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw_sender = str(raw.get("sender") or "").strip()
    sender_id = raw_sender if is_person_identifier(raw_sender) else None
    conv_kind = "group" if talker.endswith("@chatroom") else "private"

    kind = {1: "text", 3: "image", 34: "voice", 43: "video", 47: "emoji", 10000: "system", 10002: "revoke"}.get(
        msg_type, "text"
    )
    if msg_type == 49:
        kind = {6: "file", 57: "quote", 19: "merged_messages"}.get(sub_type, "text")

    content = raw.get("content")
    body = ""
    file_name = ""
    reply_to_sid: str | None = None

    if kind == "image":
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
                body = json.dumps(content, ensure_ascii=False)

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


@dataclass
class CollectorConfig:
    cloud_base_url: str
    collector_token: str
    expected_wxid: str = ""
    wx_cli_base_url: str = "http://127.0.0.1:9100"
    wx_cli_token: str = ""
    state_db_path: Path = Path.home() / ".wechat-agent-collector" / "collector_state.sqlite3"
    local_blacklist_path: Path | None = None
    ca_cert_path: Path | None = None
    wechat_version: str = ""
    initial_lookback_days: int = 30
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
        verify: bool | str = False
        if self.config.ca_cert_path and Path(self.config.ca_cert_path).is_file():
            verify = str(self.config.ca_cert_path)
        elif self._cloud_transport is not None:
            verify = True
        return httpx.AsyncClient(
            base_url=self.config.cloud_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {self.config.collector_token}"},
            timeout=self.config.timeout_seconds,
            trust_env=False,
            verify=verify,
            transport=self._cloud_transport,
        )

    async def _refresh_wx_cli_metadata_if_supported(
        self,
        wx_client: httpx.AsyncClient,
        initial_health: dict[str, Any],
    ) -> dict[str, Any]:
        """Trigger `POST /api/v1/identity/refresh` on patched `wx-cli` (`0.7.4+wechat-agent.*`)
        so `decrypted_cache` / `IdentityRuntime` picks up newly arrived WeChat messages and recovers from `stale` (`ready=False`).
        """
        meta = initial_health.get("metadata")
        if not isinstance(meta, dict):
            return initial_health
        prev_gen = int(meta.get("generation") or 0)
        try:
            r_resp = await wx_client.post("/api/v1/identity/refresh")
        except Exception:
            return initial_health
        if r_resp.status_code == 404:
            return initial_health
        if r_resp.status_code != 202:
            return initial_health

        deadline = time.monotonic() + 60.0
        latest = initial_health
        while time.monotonic() < deadline:
            h_resp = await wx_client.get("/api/v1/health")
            h_resp.raise_for_status()
            latest = h_resp.json()
            cur_meta = latest.get("metadata")
            if not isinstance(cur_meta, dict):
                return latest
            r_state = str(cur_meta.get("refresh_state") or "")
            cur_gen = int(cur_meta.get("generation") or 0)
            if r_state == "failed":
                return latest
            if r_state == "ready" and bool(latest.get("ready", False)) and (cur_gen > prev_gen or meta.get("refresh_state") != "ready"):
                return latest
            await asyncio.sleep(0.15)
        return latest

    async def _fetch_all_pages(
        self,
        wx_client: httpx.AsyncClient,
        path: str,
        *,
        generation: int | None = None,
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
                "order": "asc",
            }
            if "/identity/" in path and cur_gen is not None:
                params["generation"] = cur_gen
            resp = await wx_client.get(path, params=params)
            if resp.status_code == 404 and path == "/api/v1/identity/contacts":
                return await self._fetch_all_pages(wx_client, "/api/v1/contacts")
            if resp.status_code == 404 and path == "/api/v1/identity/groups":
                return []
            if resp.status_code == 409 and "/identity/" in path and not _retried_conflict:
                h_resp = await wx_client.get("/api/v1/health")
                h_resp.raise_for_status()
                refreshed = await self._refresh_wx_cli_metadata_if_supported(wx_client, h_resp.json())
                new_gen = (refreshed.get("metadata") or {}).get("generation") if isinstance(refreshed.get("metadata"), dict) else None
                return await self._fetch_all_pages(
                    wx_client,
                    path,
                    generation=int(new_gen) if isinstance(new_gen, int) else None,
                    _retried_conflict=True,
                )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items") or []
            out.extend(items)
            paging = data.get("paging") or {}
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

    async def run_sync_cycle(self) -> dict[str, Any]:
        async with self._build_wx_client() as wx_client, self._build_cloud_client() as cloud_client:
            # 1. Probe local wx-cli health
            try:
                h_resp = await wx_client.get("/api/v1/health")
                h_resp.raise_for_status()
                wx_health = h_resp.json()
            except Exception as exc:
                return {"status": "wx_cli_unreachable", "pushed_messages": 0, "error": str(exc)}

            active_wxid = str((wx_health.get("current_account") or {}).get("wxid") or "").strip()
            if self.config.expected_wxid and active_wxid and active_wxid != self.config.expected_wxid:
                await cloud_client.post(
                    "/api/collector/v1/heartbeat",
                    json={
                        "active_wechat_wxid": active_wxid,
                        "wechat_version": self.config.wechat_version,
                        "collector_version": COLLECTOR_VERSION,
                        "wechat_unlocked": bool(wx_health.get("ready", True)),
                    },
                )
                return {"status": "paused_account_mismatch", "pushed_messages": 0}

            wx_health = await self._refresh_wx_cli_metadata_if_supported(wx_client, wx_health)
            active_wxid = str((wx_health.get("current_account") or {}).get("wxid") or "").strip()
            wx_ready = bool(wx_health.get("ready", False))
            if not active_wxid or not wx_ready:
                return {"status": "wx_cli_not_ready", "pushed_messages": 0}

            if self.config.expected_wxid and active_wxid != self.config.expected_wxid:
                await cloud_client.post(
                    "/api/collector/v1/heartbeat",
                    json={
                        "active_wechat_wxid": active_wxid,
                        "wechat_version": self.config.wechat_version,
                        "collector_version": COLLECTOR_VERSION,
                        "wechat_unlocked": wx_ready,
                    },
                )
                return {"status": "paused_account_mismatch", "pushed_messages": 0}

            # 2. Pre-first-sync local_blacklist.txt registration (zero personal leakage before sync starts)
            if self.state_db.get_meta("local_blacklist_registered", "0") != "1":
                local_items = parse_local_blacklist_file(self.config.local_blacklist_path)
                if local_items:
                    reg_resp = await cloud_client.post(
                        "/api/collector/v1/blacklist/register",
                        json={"items": local_items},
                    )
                    if reg_resp.status_code == 409:
                        return {"status": "paused_account_mismatch", "pushed_messages": 0}
                    reg_resp.raise_for_status()
                self.state_db.set_meta("local_blacklist_registered", "1")

            # 3. Cloud heartbeat: check account-mismatch circuit breaker, blacklist policy & resync tasks
            hb_resp = await cloud_client.post(
                "/api/collector/v1/heartbeat",
                json={
                    "active_wechat_wxid": active_wxid,
                    "wechat_version": self.config.wechat_version,
                    "collector_version": COLLECTOR_VERSION,
                    "wechat_unlocked": wx_ready,
                },
            )
            if hb_resp.status_code == 401:
                import subprocess as _sp

                la_wx = Path.home() / "Library/LaunchAgents/com.temucrm.wx-cli-serve.plist"
                if la_wx.is_file():
                    _sp.run(["launchctl", "unload", str(la_wx)], stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, check=False)
                return {"status": "unbound_token_revoked", "pushed_messages": 0}
            if hb_resp.status_code == 409:
                return {"status": "paused_account_mismatch", "pushed_messages": 0}
            hb_resp.raise_for_status()
            hb_data = hb_resp.json()

            cloud_policy_ver = int(hb_data.get("policy_version") or 1)
            self.state_db.replace_blacklist(cloud_policy_ver, hb_data.get("blacklist") or [])
            bl_contacts, bl_groups, bl_names = self.state_db.load_blacklist_sets()

            pending_resync = hb_data.get("pending_resync_targets") or []
            resync_task_ids: list[str] = []
            for task in pending_resync:
                tid = str(task.get("target_id") or "").strip()
                task_id = str(task.get("task_id") or "").strip()
                if tid:
                    self.state_db.reset_conversation_cursor(tid)
                if task_id:
                    resync_task_ids.append(task_id)

            # 4. Read local contacts, groups, and sessions; filter against blacklist locally
            meta_obj = wx_health.get("metadata") if isinstance(wx_health.get("metadata"), dict) else None
            cur_gen = int(meta_obj["generation"]) if (meta_obj and isinstance(meta_obj.get("generation"), int)) else None
            raw_contacts = await self._fetch_all_pages(wx_client, "/api/v1/identity/contacts", generation=cur_gen)
            raw_sessions = await self._fetch_all_pages(wx_client, "/api/v1/sessions")
            raw_groups = await self._fetch_all_pages(wx_client, "/api/v1/identity/groups", generation=cur_gen)

            group_members_map: dict[str, list[str]] = {}
            group_member_names: dict[str, str] = {}
            for gr in raw_groups:
                g_id = str(gr.get("username") or "").strip()
                if not g_id.endswith("@chatroom"):
                    continue
                m_list = []
                for m in gr.get("members") or []:
                    if isinstance(m, dict) and is_person_identifier(m.get("user_name")):
                        m_uid = str(m["user_name"])
                        m_list.append(m_uid)
                        m_disp = str(m.get("display_name") or "").strip()
                        if m_disp and m_disp != m_uid and m_uid not in group_member_names:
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
                if not uid:
                    continue
                rem = _extract_wire_name(row.get("remark"))
                nick = _extract_wire_name(row.get("nickname")) or _extract_wire_name(row.get("nick_name"))
                if _is_blacklisted(uid, rem, nick):
                    continue
                if uid.endswith("@chatroom"):
                    group_titles[uid] = rem or nick
                elif is_person_identifier(uid):
                    contact_lookup[uid] = CollectorContactItem(contact_id=uid, remark=rem, nickname=nick)

            conversations_to_scan: list[CollectorConversationItem] = []
            seen_convs: set[str] = set()
            for sess in raw_sessions:
                cid = str(sess.get("username") or "").strip()
                if not cid or cid in seen_convs:
                    continue
                title = str(sess.get("display_name") or group_titles.get(cid) or "").strip()
                if _is_blacklisted(cid, title):
                    continue
                if not cid.endswith("@chatroom") and not is_person_identifier(cid):
                    continue
                seen_convs.add(cid)
                ckind = "group" if cid.endswith("@chatroom") else "private"
                conversations_to_scan.append(
                    CollectorConversationItem(
                        conversation_id=cid,
                        kind=ckind,
                        title=title,
                        members=group_members_map.get(cid, []) if ckind == "group" else [active_wxid, cid],
                    )
                )

            # 5. Scan new messages per conversation (applying 30-day lookback cutoff on initial scan).
            # Only contacts & conversations with actual active messages in the window are uploaded (zero zombie address-book dump).
            now_ts = int(time.time())
            initial_cutoff_ts = now_ts - max(1, int(self.config.initial_lookback_days)) * 86400
            total_pushed = 0
            sent_contact_ids: set[str] = set()

            for conv in conversations_to_scan:
                cur = self.state_db.get_cursor(conv.conversation_id)
                offset = cur.last_offset if cur is not None else 0
                last_key = (
                    (cur.last_sort_seq, cur.last_create_time, cur.last_server_id)
                    if cur is not None
                    else (0, 0, 0)
                )
                is_initial_scan = cur is None

                while True:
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
                    if not page_items:
                        break

                    out_msgs: list[CollectorMessageItem] = []
                    new_last_key = last_key
                    for raw_msg in page_items:
                        s_seq = int(raw_msg.get("sort_seq") or 0)
                        c_time = int(raw_msg.get("create_time") or 0)
                        s_id = int(raw_msg.get("server_id") or 0)
                        key = (s_seq, c_time, s_id)
                        if cur is not None and key <= last_key:
                            continue
                        new_last_key = max(new_last_key, key)
                        if is_initial_scan and c_time > 0 and c_time < initial_cutoff_ts:
                            continue
                        norm_item = normalize_wx_wire_message_for_cloud(raw_msg)
                        if norm_item is not None:
                            if (
                                norm_item.sender_id
                                and norm_item.sender_id not in contact_lookup
                                and norm_item.sender_id != active_wxid
                                and not _is_blacklisted(norm_item.sender_id)
                            ):
                                s_disp = str(raw_msg.get("sender_display_name") or "").strip()
                                if s_disp.endswith(f" ({norm_item.sender_id})"):
                                    s_disp = s_disp[: -len(f" ({norm_item.sender_id})")].strip()
                                if not s_disp or s_disp == norm_item.sender_id:
                                    s_disp = group_member_names.get(norm_item.sender_id, "")
                                if s_disp and not _is_blacklisted(norm_item.sender_id, s_disp):
                                    contact_lookup[norm_item.sender_id] = CollectorContactItem(
                                        contact_id=norm_item.sender_id,
                                        remark="",
                                        nickname=s_disp,
                                    )
                            out_msgs.append(norm_item)

                    if out_msgs:
                        for start in range(0, len(out_msgs), self.config.push_batch_size):
                            chunk = out_msgs[start : start + self.config.push_batch_size]
                            active_cids: set[str] = set()
                            if conv.kind == "private" and is_person_identifier(conv.conversation_id):
                                active_cids.add(conv.conversation_id)
                            for cm in chunk:
                                if cm.sender_id and is_person_identifier(cm.sender_id) and cm.sender_id != active_wxid:
                                    if not _is_blacklisted(cm.sender_id):
                                        active_cids.add(cm.sender_id)

                            chunk_contacts: list[CollectorContactItem] = []
                            for acid in sorted(active_cids):
                                if acid not in sent_contact_ids and acid in contact_lookup:
                                    chunk_contacts.append(contact_lookup[acid])
                                    sent_contact_ids.add(acid)

                            active_conv = CollectorConversationItem(
                                conversation_id=conv.conversation_id,
                                kind=conv.kind,
                                title=conv.title,
                                members=sorted(active_cids) if conv.kind == "group" else [active_wxid, conv.conversation_id],
                            )
                            batch = CollectorPushBatch(
                                active_wechat_wxid=active_wxid,
                                wechat_version=self.config.wechat_version,
                                collector_version=COLLECTOR_VERSION,
                                wechat_unlocked=True,
                                contacts=chunk_contacts,
                                conversations=[active_conv],
                                messages=chunk,
                            )
                            p_resp = await self._post_gzip_push(cloud_client, batch)
                            if p_resp.status_code == 409:
                                return {
                                    "status": "paused_account_mismatch",
                                    "pushed_messages": total_pushed,
                                    "acked_resync_tasks": 0,
                                }
                            p_resp.raise_for_status()
                            total_pushed += len(chunk)

                    offset += len(page_items)
                    last_key = new_last_key
                    self.state_db.save_cursor(
                        conv.conversation_id,
                        last_offset=offset,
                        last_sort_seq=last_key[0],
                        last_create_time=last_key[1],
                        last_server_id=last_key[2],
                    )
                    if not paging.get("has_more"):
                        break

            # 6. Acknowledge completed resync tasks
            acked_count = 0
            if resync_task_ids:
                ack_resp = await cloud_client.post(
                    "/api/collector/v1/resync-ack",
                    json={"task_ids": resync_task_ids},
                )
                ack_resp.raise_for_status()
                acked_count = int(ack_resp.json().get("acked_count") or len(resync_task_ids))

            return {
                "status": "ok",
                "active_wxid": active_wxid,
                "pushed_messages": total_pushed,
                "acked_resync_tasks": acked_count,
                "policy_version": cloud_policy_ver,
            }
