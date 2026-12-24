"""Cloud collector bearer-token authentication, multi-WeChat group deduplication,
per-seat private chat isolation (`priv:<collector_wxid>:<peer_wxid>`), non-destructive
remark merging, pure-text metadata normalization, and account-mismatch circuit breaker.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import PurePosixPath, PureWindowsPath
import secrets
import sqlite3
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, Field

from ..identities import is_person_identifier
from ..wechat_xml import is_wechat_xml_payload, parse_wechat_xml_message, sanitize_display_name
from ..time_utils import beijing_today
from ..v2.company_links import atomic_transaction
from .regions import CLOUD_SHARED_ACCOUNT_ID, VALID_REGIONS, normalize_region


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hash_collector_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class CollectorAccountMismatchError(Exception):
    def __init__(self, expected_wxid: str, actual_wxid: str) -> None:
        self.expected_wxid = expected_wxid
        self.actual_wxid = actual_wxid
        super().__init__(f"expected {expected_wxid}, got {actual_wxid}")


class CollectorOwnershipConflictError(Exception):
    def __init__(self, collector_wxid: str) -> None:
        self.collector_wxid = collector_wxid
        super().__init__(f"collector_wxid {collector_wxid} is already bound to another active user")


def _assert_collector_not_owned_by_other_active_user(
    conn: sqlite3.Connection,
    collector_wxid: str,
    caller_owner_uid: str | None,
) -> None:
    wxid = (collector_wxid or "").strip()
    if not wxid:
        return
    row = conn.execute(
        """
        SELECT c.owner_user_id, COALESCE(u.active, 0) AS owner_active
        FROM collector_accounts c
        LEFT JOIN cloud_users u ON u.user_id = c.owner_user_id
        WHERE c.collector_wxid = ?
        """,
        (wxid,),
    ).fetchone()
    if row is None:
        return
    existing_owner = str(row["owner_user_id"] or "").strip()
    caller_uid = (caller_owner_uid or "").strip()
    if existing_owner and existing_owner != caller_uid and int(row["owner_active"] or 0) == 1:
        raise CollectorOwnershipConflictError(wxid)


class CollectorContactItem(BaseModel):
    contact_id: str
    remark: str = ""
    nickname: str = ""


class CollectorConversationItem(BaseModel):
    conversation_id: str
    kind: Literal["private", "group"] = "private"
    title: str = ""
    members: list[str] = Field(default_factory=list)


class CollectorMessageItem(BaseModel):
    conversation_id: str
    conversation_kind: Literal["private", "group"] = "private"
    server_id: str
    sender_id: str | None = None
    sent_at: str
    kind: str = "text"
    body: str = ""
    file_name: str = ""
    reply_to_server_id: str | None = None


class CollectorPushBatch(BaseModel):
    active_wechat_wxid: str = ""
    wechat_version: str = ""
    collector_version: str = ""
    wechat_unlocked: bool = True
    contacts: list[CollectorContactItem] = Field(default_factory=list)
    conversations: list[CollectorConversationItem] = Field(default_factory=list)
    messages: list[CollectorMessageItem] = Field(default_factory=list, max_length=500)


def _ensure_shared_account_and_operator_contact(
    conn: sqlite3.Connection,
    collector_wxid: str,
    display_name: str,
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO accounts (account_id, display_name, created_at)
        VALUES (?, 'Cloud Shared Pool', ?)
        ON CONFLICT(account_id) DO NOTHING
        """,
        (CLOUD_SHARED_ACCOUNT_ID, now),
    )
    if is_person_identifier(collector_wxid):
        conn.execute(
            """
            INSERT INTO contacts (
                account_id, contact_id, remark, nickname, is_self, role, role_locked, role_source, identity_state
            ) VALUES (?, ?, ?, ?, 0, 'platform', 1, 'collector_seat', 'active')
            ON CONFLICT(account_id, contact_id) DO UPDATE SET
                role = 'platform',
                role_locked = 1,
                role_source = 'collector_seat',
                nickname = CASE WHEN contacts.nickname IS NULL OR contacts.nickname = '' THEN excluded.nickname ELSE contacts.nickname END
            """,
            (CLOUD_SHARED_ACCOUNT_ID, collector_wxid, display_name, display_name),
        )


def register_or_update_collector(
    conn: sqlite3.Connection,
    *,
    collector_wxid: str,
    display_name: str = "",
    owner_user_id: str | None = None,
    default_region: str = "eu",
    enabled: bool = True,
    rotate_token: bool = True,
) -> tuple[dict[str, Any], str | None]:
    wxid = (collector_wxid or "").strip()
    if not wxid or wxid.endswith("@chatroom"):
        raise ValueError("invalid_collector_wxid")
    reg = normalize_region(default_region)
    dname = (display_name or "").strip() or wxid
    now = _utc_now()
    raw_token: str | None = None
    tok_hash = ""
    tok_hint = ""
    if rotate_token:
        raw_token = f"col_live_{secrets.token_urlsafe(24)}"
        tok_hash = _hash_collector_token(raw_token)
        tok_hint = f"{raw_token[:12]}...{raw_token[-4:]}"

    with atomic_transaction(conn):
        eff_owner = (owner_user_id or "").strip() or None
        if eff_owner:
            u = conn.execute("SELECT 1 FROM cloud_users WHERE user_id = ?", (eff_owner,)).fetchone()
            if u is None:
                raise ValueError("owner_user_not_found")
        _ensure_shared_account_and_operator_contact(conn, wxid, dname, now)
        existing = conn.execute(
            "SELECT * FROM collector_accounts WHERE collector_wxid = ?",
            (wxid,),
        ).fetchone()
        if existing is None:
            if not raw_token:
                raw_token = f"col_live_{secrets.token_urlsafe(24)}"
                tok_hash = _hash_collector_token(raw_token)
                tok_hint = f"{raw_token[:12]}...{raw_token[-4:]}"
            conn.execute(
                """
                INSERT INTO collector_accounts (
                    collector_wxid, display_name, owner_user_id, default_region,
                    token_hash, token_hint, enabled, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'offline', ?, ?)
                """,
                (wxid, dname, eff_owner, reg, tok_hash, tok_hint, 1 if enabled else 0, now, now),
            )
        else:
            sets = [
                "display_name = ?",
                "owner_user_id = ?",
                "default_region = ?",
                "enabled = ?",
                "updated_at = ?",
            ]
            vals: list[Any] = [dname, eff_owner, reg, 1 if enabled else 0, now]
            if rotate_token and tok_hash:
                sets.extend(["token_hash = ?", "token_hint = ?"])
                vals.extend([tok_hash, tok_hint])
            vals.append(wxid)
            conn.execute(f"UPDATE collector_accounts SET {', '.join(sets)} WHERE collector_wxid = ?", vals)
        row = conn.execute(
            """
            SELECT c.*, COALESCE(u.display_name, '') AS owner_display_name
            FROM collector_accounts c
            LEFT JOIN cloud_users u ON u.user_id = c.owner_user_id
            WHERE c.collector_wxid = ?
            """,
            (wxid,),
        ).fetchone()
    return dict(row), raw_token


def _diag_meta_key(collector_wxid: str) -> str:
    return f"collector_diag:{collector_wxid}"


def _save_collector_diagnostic(
    conn: sqlite3.Connection,
    collector_wxid: str,
    *,
    status_override: str = "",
    last_error: str = "",
    now: str,
) -> None:
    key = _diag_meta_key(collector_wxid)
    err_clean = (last_error or "").strip()[:360]
    ov_clean = (status_override or "").strip()
    if not err_clean and not ov_clean:
        conn.execute("DELETE FROM cloud_meta WHERE meta_key = ?", (key,))
        return
    payload = json.dumps({"status_override": ov_clean, "last_error": err_clean}, ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO cloud_meta (meta_key, int_value, text_value, updated_at)
        VALUES (?, 0, ?, ?)
        ON CONFLICT(meta_key) DO UPDATE SET
            text_value = excluded.text_value,
            updated_at = excluded.updated_at
        """,
        (key, payload, now),
    )


def load_collector_diagnostics_map(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    try:
        rows = conn.execute(
            "SELECT meta_key, text_value FROM cloud_meta WHERE meta_key LIKE 'collector_diag:%'"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for r in rows:
        mk = str(r["meta_key"] or "")
        wxid = mk[len("collector_diag:") :]
        if not wxid:
            continue
        try:
            parsed = json.loads(str(r["text_value"] or "{}"))
            if isinstance(parsed, dict):
                out[wxid] = {
                    "status_override": str(parsed.get("status_override") or ""),
                    "last_error": str(parsed.get("last_error") or ""),
                }
        except Exception:
            continue
    return out


COLLECTOR_HEARTBEAT_TTL_SECONDS = 480


def _is_heartbeat_stale(
    last_heartbeat_at: Any,
    *,
    now_dt: datetime | None = None,
    ttl_seconds: int = COLLECTOR_HEARTBEAT_TTL_SECONDS,
) -> bool:
    raw = str(last_heartbeat_at or "").strip()
    if not raw:
        return False
    try:
        hb_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if hb_dt.tzinfo is None:
            hb_dt = hb_dt.replace(tzinfo=timezone.utc)
        ref_now = now_dt or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        return (ref_now - hb_dt).total_seconds() > float(ttl_seconds)
    except ValueError:
        return False


def _apply_collector_diag(
    item: dict[str, Any],
    diag_map: dict[str, dict[str, str]],
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    d = diag_map.get(str(item.get("collector_wxid") or ""))
    if d:
        if d.get("status_override") and item.get("status") == "offline":
            item["status"] = d["status_override"]
        item["last_error"] = d.get("last_error") or ""
    else:
        item["last_error"] = ""

    if _is_heartbeat_stale(item.get("last_heartbeat_at"), now_dt=now_dt):
        if item.get("status") in ("online", "wechat_locked", "wx_cli_error"):
            item["status"] = "offline"
            item["last_error"] = ""

    if "pushed_today_count" in item and "pushed_today_date" in item:
        pt_date = str(item.get("pushed_today_date") or "").strip()
        if pt_date and pt_date != beijing_today().isoformat():
            item["pushed_today_count"] = 0
    return item


def list_collector_accounts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    diag_map = load_collector_diagnostics_map(conn)
    rows = conn.execute(
        """
        SELECT c.collector_wxid, c.display_name, c.owner_user_id,
               COALESCE(u.display_name, '') AS owner_display_name,
               c.default_region, c.token_hint, c.enabled, c.status,
               c.active_wechat_wxid, c.wechat_version, c.collector_version,
               c.last_heartbeat_at, c.last_push_at, c.pushed_today_count, c.pushed_today_date,
               c.created_at, c.updated_at
        FROM collector_accounts c
        LEFT JOIN cloud_users u ON u.user_id = c.owner_user_id
        ORDER BY c.default_region ASC, c.created_at ASC
        """
    ).fetchall()
    return [_apply_collector_diag(dict(r), diag_map) for r in rows]


def list_user_collector_accounts(conn: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    diag_map = load_collector_diagnostics_map(conn)
    rows = conn.execute(
        """
        SELECT collector_wxid, display_name, default_region, status, wechat_version,
               last_heartbeat_at, last_push_at, pushed_today_count, pushed_today_date
        FROM collector_accounts
        WHERE owner_user_id = ? AND enabled = 1 AND trim(COALESCE(token_hash, '')) != ''
        ORDER BY created_at ASC
        """,
        (user_id,),
    ).fetchall()
    return [_apply_collector_diag(dict(r), diag_map) for r in rows]


def authenticate_collector_token(conn: sqlite3.Connection, bearer_token: str | None) -> dict[str, Any] | None:
    raw = (bearer_token or "").strip()
    if not raw:
        return None
    th = _hash_collector_token(raw)
    row = conn.execute(
        "SELECT * FROM collector_accounts WHERE token_hash = ? AND enabled = 1",
        (th,),
    ).fetchone()
    return dict(row) if row is not None else None


def resolve_best_contact_remark(
    conn: sqlite3.Connection,
    contact_id: str,
    preferred_owner_user_id: str | None = None,
) -> str:
    """Priority: manual `custom_remark` > owner collector's non-empty `remark` > latest non-empty team `remark` > `nickname` > `contact_id`."""
    c_row = conn.execute(
        "SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id = ?",
        (CLOUD_SHARED_ACCOUNT_ID, contact_id),
    ).fetchone()
    if c_row is not None:
        c_cust = sanitize_display_name(str(c_row["custom_remark"] or ""), contact_id)
        if c_cust:
            return c_cust

    if preferred_owner_user_id:
        owner_rem = conn.execute(
            """
            SELECT r.remark
            FROM contact_collector_remarks r
            JOIN collector_accounts ca ON ca.collector_wxid = r.collector_wxid
            WHERE r.contact_id = ? AND ca.owner_user_id = ? AND trim(r.remark) != ''
            ORDER BY r.updated_at DESC
            LIMIT 1
            """,
            (contact_id, preferred_owner_user_id),
        ).fetchone()
        if owner_rem is not None:
            o_clean = sanitize_display_name(str(owner_rem["remark"] or ""), contact_id)
            if o_clean:
                return o_clean

    team_rem = conn.execute(
        """
        SELECT remark FROM contact_collector_remarks
        WHERE contact_id = ? AND trim(remark) != ''
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (contact_id,),
    ).fetchone()
    if team_rem is not None:
        t_clean = sanitize_display_name(str(team_rem["remark"] or ""), contact_id)
        if t_clean:
            return t_clean

    if c_row is not None:
        c_rem = sanitize_display_name(str(c_row["remark"] or ""), contact_id)
        if c_rem:
            return c_rem
        c_nick = sanitize_display_name(str(c_row["nickname"] or ""), contact_id)
        if c_nick:
            return c_nick
    return contact_id


def _extract_safe_basename(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if "\\" in s:
        return PureWindowsPath(s).name
    return PurePosixPath(s).name


def _normalize_pure_text_body(
    kind: str,
    body: str,
    file_name: str = "",
) -> tuple[str, str, str, str | None]:
    mk = (kind or "text").strip().lower()
    raw_body = (body or "").strip()
    if is_wechat_xml_payload(raw_body):
        xml_kind, xml_body, xml_fname, xml_svrid = parse_wechat_xml_message(raw_body, fallback_kind=mk)
        eff_fname = _extract_safe_basename(file_name) or xml_fname
        if xml_kind == "file" and eff_fname:
            return "file", f"[文件: {eff_fname}]", eff_fname, xml_svrid
        return xml_kind, xml_body, eff_fname, xml_svrid
    if mk == "file":
        fname = _extract_safe_basename(file_name) or _extract_safe_basename(raw_body) or "未命名文件"
        if fname.startswith("[文件:") and fname.endswith("]"):
            return "file", fname, "", None
        return "file", f"[文件: {fname}]", fname, None
    if mk == "image":
        return "image", "[图片]", "", None
    if mk in ("voice", "audio"):
        return "voice", "[语音]", "", None
    if mk == "video":
        return "video", "[视频]", "", None
    if mk in ("emoji", "sticker"):
        return "emoji", "[表情]", "", None
    return mk or "text", raw_body, _extract_safe_basename(file_name), None


def _collector_blacklist_scopes(conn: sqlite3.Connection, collector_wxid: str) -> list[str]:
    scopes = ["*", collector_wxid]
    owner_row = conn.execute(
        "SELECT COALESCE(owner_user_id, '') FROM collector_accounts WHERE collector_wxid = ?",
        (collector_wxid,),
    ).fetchone()
    if owner_row and str(owner_row[0] or "").strip():
        scopes.append(f"user:{str(owner_row[0]).strip()}")
    return scopes


def _load_active_blacklist_for_collector(
    conn: sqlite3.Connection,
    collector_wxid: str,
) -> tuple[set[str], set[str], set[str]]:
    bl_contacts: set[str] = set()
    bl_groups: set[str] = set()
    bl_names: set[str] = set()
    scopes = _collector_blacklist_scopes(conn, collector_wxid)
    ph = ",".join("?" for _ in scopes)
    for r in conn.execute(
        f"""
        SELECT target_type, target_id, match_name
        FROM sync_blacklist
        WHERE active = 1 AND scope_collector_wxid IN ({ph})
        """,
        scopes,
    ).fetchall():
        tid = str(r["target_id"] or "").strip()
        mname = str(r["match_name"] or "").strip().lower()
        if tid:
            if r["target_type"] == "group":
                bl_groups.add(tid)
            else:
                bl_contacts.add(tid)
        elif mname:
            bl_names.add(mname)
    return bl_contacts, bl_groups, bl_names


def get_collector_policy_snapshot(conn: sqlite3.Connection, collector_wxid: str) -> dict[str, Any]:
    ver_row = conn.execute(
        "SELECT int_value FROM cloud_meta WHERE meta_key = 'blacklist_policy_version'"
    ).fetchone()
    policy_version = int(ver_row["int_value"]) if ver_row else 1
    scopes = _collector_blacklist_scopes(conn, collector_wxid)
    ph = ",".join("?" for _ in scopes)
    bl_rows = conn.execute(
        f"""
        SELECT entry_id, target_type, target_id, match_name
        FROM sync_blacklist
        WHERE active = 1 AND scope_collector_wxid IN ({ph})
        ORDER BY created_at ASC
        """,
        scopes,
    ).fetchall()
    resync_rows = conn.execute(
        """
        SELECT task_id, target_type, target_id
        FROM collector_resync_tasks
        WHERE collector_wxid = ? AND status = 'pending'
        ORDER BY created_at ASC
        """,
        (collector_wxid,),
    ).fetchall()
    return {
        "policy_version": policy_version,
        "blacklist": [dict(r) for r in bl_rows],
        "pending_resync_targets": [dict(r) for r in resync_rows],
    }


def record_collector_heartbeat(
    conn: sqlite3.Connection,
    collector_wxid: str,
    *,
    active_wechat_wxid: str = "",
    wechat_version: str = "",
    collector_version: str = "",
    wechat_unlocked: bool = True,
    wx_cli_reachable: bool = True,
    last_error: str = "",
) -> dict[str, Any]:
    now = _utc_now()
    act_wxid = (active_wechat_wxid or "").strip()
    status_override = ""
    if not wx_cli_reachable:
        db_status = "offline"
        status_override = "wx_cli_error"
    elif not wechat_unlocked:
        db_status = "wechat_locked"
    elif act_wxid and act_wxid != collector_wxid:
        db_status = "account_mismatch"
    else:
        db_status = "online"

    eff_status = status_override or db_status
    err_msg = (last_error or "").strip()
    if not wx_cli_reachable and not err_msg:
        err_msg = "本机 wx-cli 数据源未连接"

    with atomic_transaction(conn):
        conn.execute(
            """
            UPDATE collector_accounts
            SET status = ?,
                active_wechat_wxid = COALESCE(NULLIF(?, ''), active_wechat_wxid),
                wechat_version = COALESCE(NULLIF(?, ''), wechat_version),
                collector_version = COALESCE(NULLIF(?, ''), collector_version),
                last_heartbeat_at = ?,
                updated_at = ?
            WHERE collector_wxid = ?
            """,
            (db_status, act_wxid, wechat_version.strip(), collector_version.strip(), now, now, collector_wxid),
        )
        _save_collector_diagnostic(
            conn,
            collector_wxid,
            status_override=status_override,
            last_error=err_msg,
            now=now,
        )
    snap = get_collector_policy_snapshot(conn, collector_wxid)
    snap["status"] = eff_status
    if db_status == "account_mismatch":
        raise CollectorAccountMismatchError(collector_wxid, act_wxid)
    return snap


def mark_collector_offline(
    conn: sqlite3.Connection,
    collector_wxid: str,
    *,
    reason: str = "",
) -> dict[str, Any]:
    now = _utc_now()
    with atomic_transaction(conn):
        conn.execute(
            """
            UPDATE collector_accounts
            SET status = 'offline',
                updated_at = ?
            WHERE collector_wxid = ?
            """,
            (now, collector_wxid),
        )
        _save_collector_diagnostic(
            conn,
            collector_wxid,
            status_override="",
            last_error=(reason or "").strip(),
            now=now,
        )
    return {"ok": True, "collector_wxid": collector_wxid, "status": "offline"}


def ingest_collector_batch(
    conn: sqlite3.Connection,
    collector_wxid: str,
    payload: CollectorPushBatch,
) -> dict[str, Any]:
    """Idempotently ingest contacts, conversations, and pure-text messages into `cloud_shared`."""
    policy_snap = record_collector_heartbeat(
        conn,
        collector_wxid,
        active_wechat_wxid=payload.active_wechat_wxid,
        wechat_version=payload.wechat_version,
        collector_version=payload.collector_version,
        wechat_unlocked=payload.wechat_unlocked,
    )

    now = _utc_now()
    today_iso = beijing_today().isoformat()
    bl_contacts, bl_groups, bl_names = _load_active_blacklist_for_collector(conn, collector_wxid)

    all_operator_wxids = {
        str(r["collector_wxid"])
        for r in conn.execute("SELECT collector_wxid FROM collector_accounts").fetchall()
    }

    inserted_messages = 0
    deduplicated_messages = 0
    dropped_blacklisted = 0
    touched_contacts: set[str] = set()
    touched_groups: set[str] = set()
    upserted_contacts: set[str] = set()
    dirty_coids: set[str] = set()

    with atomic_transaction(conn):
        col_row = conn.execute(
            "SELECT display_name, pushed_today_count, pushed_today_date FROM collector_accounts WHERE collector_wxid = ?",
            (collector_wxid,),
        ).fetchone()
        col_disp = str(col_row["display_name"] or collector_wxid) if col_row else collector_wxid
        _ensure_shared_account_and_operator_contact(conn, collector_wxid, col_disp, now)

        # 1. Upsert contacts & non-destructive collector remarks
        blacklisted_by_name_cids: set[str] = set()
        for ct in payload.contacts:
            cid = (ct.contact_id or "").strip()
            if not cid or cid.endswith("@chatroom") or not is_person_identifier(cid):
                continue
            rem = sanitize_display_name(ct.remark, cid)
            nick = sanitize_display_name(ct.nickname, cid)
            if cid in bl_contacts or (rem and rem.lower() in bl_names) or (nick and nick.lower() in bl_names):
                blacklisted_by_name_cids.add(cid)
                continue
            upserted_contacts.add(cid)

            conn.execute(
                """
                INSERT INTO contact_collector_remarks (collector_wxid, contact_id, remark, nickname, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(collector_wxid, contact_id) DO UPDATE SET
                    remark = CASE WHEN excluded.remark != '' THEN excluded.remark ELSE contact_collector_remarks.remark END,
                    nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE contact_collector_remarks.nickname END,
                    updated_at = excluded.updated_at
                """,
                (collector_wxid, cid, rem, nick, now),
            )
            is_op = cid in all_operator_wxids
            rule_dec = None
            if not is_op and (rem or nick):
                from ..contacts.classifier import RuleDecision, classify_by_rules
                from ..v2.effective_comm import has_explicit_merchant_remark

                rule_dec = classify_by_rules(rem or nick) or (classify_by_rules(nick) if (rem and nick) else None)
                if rule_dec is None and has_explicit_merchant_remark(rem, nick):
                    rule_dec = RuleDecision(role="merchant", reason="规则识别：显式商家备注标识", exclude_scope=False)
            init_role = "platform" if is_op else (rule_dec.role if rule_dec else "unknown")
            init_source = "collector_seat" if is_op else ("rule" if rule_dec else "unknown")
            init_reason = "" if is_op else (rule_dec.reason if rule_dec else "")
            conn.execute(
                """
                INSERT INTO contacts (
                    account_id, contact_id, remark, nickname, is_self, role, role_locked, role_source, role_reason, identity_state
                ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, 'active')
                ON CONFLICT(account_id, contact_id) DO UPDATE SET
                    remark = CASE WHEN excluded.remark != '' THEN excluded.remark ELSE contacts.remark END,
                    nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE contacts.nickname END,
                    role = CASE
                        WHEN ? = 1 THEN 'platform'
                        WHEN contacts.role_locked = 0 AND contacts.role = 'unknown' AND ? != 'unknown' THEN ?
                        ELSE contacts.role
                    END,
                    role_source = CASE
                        WHEN ? = 1 THEN 'collector_seat'
                        WHEN contacts.role_locked = 0 AND contacts.role = 'unknown' AND ? != 'unknown' THEN 'rule'
                        ELSE contacts.role_source
                    END,
                    role_reason = CASE
                        WHEN contacts.role_locked = 0 AND contacts.role = 'unknown' AND ? != 'unknown' THEN ?
                        ELSE contacts.role_reason
                    END,
                    role_locked = CASE WHEN ? = 1 THEN 1 ELSE contacts.role_locked END
                """,
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    cid,
                    rem,
                    nick,
                    init_role,
                    1 if is_op else 0,
                    init_source,
                    init_reason,
                    1 if is_op else 0,
                    init_role,
                    init_role,
                    1 if is_op else 0,
                    init_role,
                    init_role,
                    init_reason,
                    1 if is_op else 0,
                ),
            )
            if not is_op and rule_dec and rule_dec.role in ("provider", "platform"):
                ct_state = conn.execute(
                    "SELECT role, role_locked FROM contacts WHERE account_id = ? AND contact_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, cid),
                ).fetchone()
                if ct_state is not None and str(ct_state["role"]) == "merchant" and int(ct_state["role_locked"] or 0) == 0:
                    try:
                        conn.execute(
                            """
                            UPDATE companies
                            SET suspected_role = ?, suspected_role_reason = ?, updated_at = ?
                            WHERE account_id = ? AND company_id IN (
                                SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?
                            )
                            """,
                            (rule_dec.role, rule_dec.reason, now, CLOUD_SHARED_ACCOUNT_ID, CLOUD_SHARED_ACCOUNT_ID, cid),
                        )
                    except sqlite3.OperationalError:
                        pass

        effective_bl_contacts = bl_contacts | blacklisted_by_name_cids

        # 2. Upsert conversations & group members
        def _resolve_conv(raw_cid: str, kind: str) -> tuple[str, str | None]:
            rc = raw_cid.strip()
            if kind == "group" or rc.endswith("@chatroom"):
                return rc, None
            if rc.startswith("priv:"):
                parts = rc.split(":", 2)
                peer = parts[2] if len(parts) == 3 else rc
                return rc, peer
            return f"priv:{collector_wxid}:{rc}", rc

        for cv in payload.conversations:
            raw_cid = (cv.conversation_id or "").strip()
            if not raw_cid:
                continue
            ckind = "group" if raw_cid.endswith("@chatroom") else cv.kind
            norm_cid, peer_cid = _resolve_conv(raw_cid, ckind)
            title = sanitize_display_name(cv.title, raw_cid)
            if ckind == "group" and (norm_cid in bl_groups or (title and title.lower() in bl_names)):
                dropped_blacklisted += 1
                continue
            if ckind == "private" and peer_cid and peer_cid in effective_bl_contacts:
                dropped_blacklisted += 1
                continue

            if peer_cid and is_person_identifier(peer_cid):
                is_op_peer = peer_cid in all_operator_wxids
                conn.execute(
                    """
                    INSERT INTO contacts (
                        account_id, contact_id, remark, nickname, is_self, role, role_locked, identity_state
                    ) VALUES (?, ?, '', ?, 0, ?, ?, 'active')
                    ON CONFLICT(account_id, contact_id) DO UPDATE SET
                        nickname = CASE
                            WHEN (contacts.nickname IS NULL OR trim(contacts.nickname) = '') AND excluded.nickname != ''
                            THEN excluded.nickname
                            ELSE contacts.nickname
                        END
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, peer_cid, title, "platform" if is_op_peer else "unknown", 1 if is_op_peer else 0),
                )

            conn.execute(
                """
                INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE conversations.title END,
                    collector_wxid = CASE WHEN conversations.collector_wxid = '' THEN excluded.collector_wxid ELSE conversations.collector_wxid END,
                    peer_contact_id = COALESCE(conversations.peer_contact_id, excluded.peer_contact_id)
                """,
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    norm_cid,
                    ckind,
                    title,
                    collector_wxid if ckind == "private" else "",
                    peer_cid,
                ),
            )
            conn.execute(
                """
                INSERT INTO conversation_collectors (account_id, conversation_id, collector_wxid, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_id, conversation_id, collector_wxid) DO UPDATE SET last_seen_at = excluded.last_seen_at
                """,
                (CLOUD_SHARED_ACCOUNT_ID, norm_cid, collector_wxid, now, now),
            )
            if ckind == "group" and cv.members:
                for mcid in cv.members:
                    mc = (mcid or "").strip()
                    if not mc or mc in effective_bl_contacts or not is_person_identifier(mc):
                        continue
                    is_op_m = mc in all_operator_wxids
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO contacts (account_id, contact_id, is_self, role, role_locked, identity_state)
                        VALUES (?, ?, 0, ?, ?, 'active')
                        """,
                        (CLOUD_SHARED_ACCOUNT_ID, mc, "platform" if is_op_m else "unknown", 1 if is_op_m else 0),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO members (account_id, conversation_id, contact_id, provenance)
                        VALUES (?, ?, ?, 'group_member')
                        """,
                        (CLOUD_SHARED_ACCOUNT_ID, norm_cid, mc),
                    )

        # 3. Ingest messages idempotently
        min_ts_by_cid: dict[str, str] = {}
        min_ts_by_grp: dict[str, str] = {}
        for msg in payload.messages:
            raw_cid = (msg.conversation_id or "").strip()
            srv_id = (msg.server_id or "").strip()
            if not raw_cid or not srv_id:
                continue
            ckind = "group" if raw_cid.endswith("@chatroom") else msg.conversation_kind
            norm_cid, peer_cid = _resolve_conv(raw_cid, ckind)
            sid = (msg.sender_id or "").strip() or None

            if ckind == "group" and norm_cid in bl_groups:
                dropped_blacklisted += 1
                continue
            if ckind == "private" and peer_cid and peer_cid in effective_bl_contacts:
                dropped_blacklisted += 1
                continue
            if sid and sid in effective_bl_contacts and ckind == "private":
                dropped_blacklisted += 1
                continue

            # Ensure conversation & sender rows exist for FK integrity
            conn.execute(
                """
                INSERT OR IGNORE INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
                VALUES (?, ?, ?, '', ?, ?)
                """,
                (CLOUD_SHARED_ACCOUNT_ID, norm_cid, ckind, collector_wxid if ckind == "private" else "", peer_cid),
            )
            conn.execute(
                """
                INSERT INTO conversation_collectors (account_id, conversation_id, collector_wxid, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_id, conversation_id, collector_wxid) DO UPDATE SET last_seen_at = excluded.last_seen_at
                """,
                (CLOUD_SHARED_ACCOUNT_ID, norm_cid, collector_wxid, now, now),
            )
            if sid and is_person_identifier(sid):
                is_op_s = sid in all_operator_wxids
                conn.execute(
                    """
                    INSERT OR IGNORE INTO contacts (account_id, contact_id, is_self, role, role_locked, identity_state)
                    VALUES (?, ?, 0, ?, ?, 'active')
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, sid, "platform" if is_op_s else "unknown", 1 if is_op_s else 0),
                )
                if ckind == "group":
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO members (account_id, conversation_id, contact_id, provenance)
                        VALUES (?, ?, ?, 'observed_sender')
                        """,
                        (CLOUD_SHARED_ACCOUNT_ID, norm_cid, sid),
                    )
            if peer_cid and is_person_identifier(peer_cid):
                is_op_p = peer_cid in all_operator_wxids
                conn.execute(
                    """
                    INSERT OR IGNORE INTO contacts (account_id, contact_id, is_self, role, role_locked, identity_state)
                    VALUES (?, ?, 0, ?, ?, 'active')
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, peer_cid, "platform" if is_op_p else "unknown", 1 if is_op_p else 0),
                )

            enc_conv = norm_cid if norm_cid.startswith("priv:") else quote(norm_cid, safe="")
            message_id = f"wx-cli:{enc_conv}:{srv_id}"
            norm_kind, norm_body, norm_fname, xml_reply_sid = _normalize_pure_text_body(msg.kind, msg.body, msg.file_name)
            eff_sid = sid if (sid and is_person_identifier(sid)) else None
            if eff_sid is None and norm_kind not in ("system", "revoke"):
                norm_kind = "revoke" if (msg.kind or "").strip().lower() == "revoke" else "system"
            eff_reply_sid = (msg.reply_to_server_id or "").strip() or (xml_reply_sid or "")
            reply_to_mid = f"wx-cli:{enc_conv}:{eff_reply_sid}" if eff_reply_sid else None
            raw_meta: dict[str, Any] = {"collector_wxid": collector_wxid, "server_id": srv_id}
            if reply_to_mid:
                raw_meta["reply_to"] = reply_to_mid
            if norm_fname:
                raw_meta["file_name"] = norm_fname

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    account_id, message_id, conversation_id, sender_id, sent_at,
                    kind, body, reply_to, source_revision, revision, raw_json, ingested_by_wxid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    CLOUD_SHARED_ACCOUNT_ID,
                    message_id,
                    norm_cid,
                    eff_sid,
                    msg.sent_at,
                    norm_kind,
                    norm_body,
                    reply_to_mid,
                    f"srv:{srv_id}",
                    json.dumps(raw_meta, ensure_ascii=False),
                    collector_wxid,
                ),
            )
            if cur.rowcount and cur.rowcount > 0:
                inserted_messages += 1
                m_ts = str(msg.sent_at or "").strip()
                if ckind == "private" and peer_cid:
                    touched_contacts.add(peer_cid)
                    if m_ts and (peer_cid not in min_ts_by_cid or m_ts < min_ts_by_cid[peer_cid]):
                        min_ts_by_cid[peer_cid] = m_ts
                elif ckind == "group":
                    touched_groups.add(norm_cid)
                    if m_ts and (norm_cid not in min_ts_by_grp or m_ts < min_ts_by_grp[norm_cid]):
                        min_ts_by_grp[norm_cid] = m_ts
                    if sid:
                        touched_contacts.add(sid)
                        if m_ts and (sid not in min_ts_by_cid or m_ts < min_ts_by_cid[sid]):
                            min_ts_by_cid[sid] = m_ts
            else:
                deduplicated_messages += 1

        # 4. Stamp dirty_since on bound companies (works for BOTH real-time AND delayed older-timestamp backfills!)
        if touched_contacts or touched_groups:
            if touched_contacts:
                cph = ",".join("?" for _ in touched_contacts)
                for r in conn.execute(
                    f"SELECT DISTINCT company_id FROM company_contacts WHERE account_id = ? AND contact_id IN ({cph})",
                    [CLOUD_SHARED_ACCOUNT_ID, *touched_contacts],
                ).fetchall():
                    dirty_coids.add(str(r["company_id"]))
            if touched_groups:
                gph = ",".join("?" for _ in touched_groups)
                for r in conn.execute(
                    f"""
                    SELECT DISTINCT cc.company_id
                    FROM members m
                    JOIN company_contacts cc ON cc.account_id = m.account_id AND cc.contact_id = m.contact_id
                    WHERE m.account_id = ? AND m.conversation_id IN ({gph})
                    """,
                    [CLOUD_SHARED_ACCOUNT_ID, *touched_groups],
                ).fetchall():
                    dirty_coids.add(str(r["company_id"]))
            if dirty_coids:
                dph = ",".join("?" for _ in dirty_coids)
                conn.execute(
                    f"""
                    UPDATE companies
                    SET dirty_since = COALESCE(dirty_since, ?),
                        updated_at = ?
                    WHERE account_id = ? AND company_id IN ({dph})
                    """,
                    [now, now, CLOUD_SHARED_ACCOUNT_ID, *dirty_coids],
                )
                if min_ts_by_cid or min_ts_by_grp:
                    try:
                        co_min_rows = conn.execute(
                            f"""
                            SELECT company_id, COALESCE(history_initialized, 0) AS hi, COALESCE(history_min_msg_ts, '') AS hmin
                            FROM companies
                            WHERE account_id = ? AND company_id IN ({dph}) AND COALESCE(history_initialized, 0) = 1 AND COALESCE(history_min_msg_ts, '') != ''
                            """,
                            [CLOUD_SHARED_ACCOUNT_ID, *dirty_coids],
                        ).fetchall()
                        for cmr in co_min_rows:
                            coid_chk = str(cmr["company_id"])
                            hmin_ts = str(cmr["hmin"])
                            cand_ts_list: list[str] = []
                            for cc_r in conn.execute(
                                "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                                (CLOUD_SHARED_ACCOUNT_ID, coid_chk),
                            ).fetchall():
                                ccid_k = str(cc_r[0])
                                if ccid_k in min_ts_by_cid:
                                    cand_ts_list.append(min_ts_by_cid[ccid_k])
                                for mg_r in conn.execute(
                                    "SELECT conversation_id FROM members WHERE account_id = ? AND contact_id = ?",
                                    (CLOUD_SHARED_ACCOUNT_ID, ccid_k),
                                ).fetchall():
                                    mg_k = str(mg_r[0])
                                    if mg_k in min_ts_by_grp:
                                        cand_ts_list.append(min_ts_by_grp[mg_k])
                            if cand_ts_list and min(cand_ts_list) < hmin_ts:
                                conn.execute(
                                    "UPDATE companies SET history_initialized = 0 WHERE account_id = ? AND company_id = ?",
                                    (CLOUD_SHARED_ACCOUNT_ID, coid_chk),
                                )
                    except sqlite3.OperationalError:
                        pass

        # 5. Update collector push stats
        prev_cnt = int(col_row["pushed_today_count"] or 0) if (col_row and col_row["pushed_today_date"] == today_iso) else 0
        conn.execute(
            """
            UPDATE collector_accounts
            SET last_push_at = CASE WHEN ? > 0 THEN ? ELSE last_push_at END,
                pushed_today_count = ?,
                pushed_today_date = ?,
                updated_at = ?
            WHERE collector_wxid = ?
            """,
            (inserted_messages, now, prev_cnt + inserted_messages, today_iso, now, collector_wxid),
        )

    return {
        "inserted_messages": inserted_messages,
        "deduplicated_messages": deduplicated_messages,
        "dropped_blacklisted": dropped_blacklisted,
        "touched_contact_ids": sorted(touched_contacts | upserted_contacts),
        "dirty_company_ids": sorted(dirty_coids),
        **policy_snap,
    }



def get_or_create_user_bind_token(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    rotate: bool = False,
) -> str:
    """Return a persistent per-user self-service collector installation bind token (`bind_<secret>`)."""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id_required")
    now = _utc_now()
    with atomic_transaction(conn):
        if not rotate:
            row = conn.execute(
                "SELECT raw_token FROM cloud_user_bind_tokens WHERE user_id = ?",
                (uid,),
            ).fetchone()
            if row is not None and str(row["raw_token"] or "").strip():
                return str(row["raw_token"]).strip()
        raw_tok = f"bind_{secrets.token_urlsafe(24)}"
        th = _hash_collector_token(raw_tok)
        conn.execute(
            """
            INSERT INTO cloud_user_bind_tokens (user_id, token_hash, raw_token, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                token_hash = excluded.token_hash,
                raw_token = excluded.raw_token,
                updated_at = excluded.updated_at
            """,
            (uid, th, raw_tok, now, now),
        )
    return raw_tok


def authenticate_user_bind_token(
    conn: sqlite3.Connection,
    raw_bind_token: str | None,
) -> dict[str, Any] | None:
    tok = (raw_bind_token or "").strip()
    if not tok:
        return None
    th = _hash_collector_token(tok)
    row = conn.execute(
        """
        SELECT u.user_id, u.username, u.display_name, u.role, u.allowed_regions_json, u.active
        FROM cloud_user_bind_tokens bt
        JOIN cloud_users u ON u.user_id = bt.user_id
        WHERE bt.token_hash = ? AND u.active = 1
        """,
        (th,),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        regs = json.loads(d.get("allowed_regions_json") or '["eu"]')
        d["allowed_regions"] = [r for r in regs if r in VALID_REGIONS] or ["eu"]
    except Exception:
        d["allowed_regions"] = ["eu"]
    return d


def claim_collector_by_bind_token(
    conn: sqlite3.Connection,
    raw_bind_token: str,
    *,
    collector_wxid: str,
    wechat_nickname: str = "",
    default_region: str | None = None,
    wechat_version: str = "",
) -> tuple[dict[str, Any], str]:
    """Self-service bind: authenticate user via `bind_token` and automatically bind `collector_wxid`."""
    user_info = authenticate_user_bind_token(conn, raw_bind_token)
    if user_info is None:
        raise PermissionError("invalid_bind_token")
    uid = str(user_info["user_id"])
    user_disp = str(user_info["display_name"] or user_info["username"]).strip()
    allowed_regs: list[str] = user_info["allowed_regions"]
    eff_reg = normalize_region(default_region) if (default_region and default_region in allowed_regs) else allowed_regs[0]
    nick_clean = (wechat_nickname or "").strip()
    if nick_clean and nick_clean != user_disp:
        seat_disp = f"{user_disp}（{nick_clean}）"
    else:
        seat_disp = user_disp or nick_clean or collector_wxid.strip()

    with atomic_transaction(conn):
        _assert_collector_not_owned_by_other_active_user(conn, collector_wxid, uid)
        col, raw_col_tok = register_or_update_collector(
            conn,
            collector_wxid=collector_wxid,
            display_name=seat_disp[:64],
            owner_user_id=uid,
            default_region=eff_reg,
            enabled=True,
            rotate_token=True,
        )
    assert raw_col_tok is not None
    with atomic_transaction(conn):
        conn.execute(
            """
            UPDATE collector_accounts
            SET status = 'offline',
                wechat_version = COALESCE(NULLIF(?, ''), wechat_version),
                updated_at = ?
            WHERE collector_wxid = ?
            """,
            (wechat_version.strip(), _utc_now(), str(col["collector_wxid"])),
        )
        conn.execute("DELETE FROM cloud_meta WHERE meta_key = ?", (_diag_meta_key(str(col["collector_wxid"])),))
        refreshed = conn.execute(
            """
            SELECT c.*, COALESCE(u.display_name, '') AS owner_display_name
            FROM collector_accounts c
            LEFT JOIN cloud_users u ON u.user_id = c.owner_user_id
            WHERE c.collector_wxid = ?
            """,
            (str(col["collector_wxid"]),),
        ).fetchone()
        if refreshed is not None:
            col = dict(refreshed)
            col["last_error"] = ""
    return col, raw_col_tok


def rebind_collector_seat(
    conn: sqlite3.Connection,
    current_collector: dict[str, Any],
    *,
    new_collector_wxid: str,
    wechat_nickname: str = "",
    wechat_version: str = "",
    purge_previous: bool = False,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    """Switch an authenticated Mac collector from `current_collector` to `new_collector_wxid`.

    Preserves `owner_user_id` and `default_region`. If `purge_previous=True` and `new_wxid != old_wxid`,
    physically scrubs all private chats and exclusive groups uploaded by `old_wxid`; otherwise disables
    the old seat token while retaining historical business records.
    """
    old_wxid = str(current_collector.get("collector_wxid") or "").strip()
    new_wxid = (new_collector_wxid or "").strip()
    if not new_wxid or new_wxid.endswith("@chatroom"):
        raise ValueError("invalid_collector_wxid")

    owner_uid = str(current_collector.get("owner_user_id") or "").strip() or None
    user_disp = ""
    if owner_uid:
        u_row = conn.execute(
            "SELECT display_name, username, active FROM cloud_users WHERE user_id = ?",
            (owner_uid,),
        ).fetchone()
        if u_row is None or int(u_row["active"] or 0) != 1:
            raise PermissionError("owner_user_inactive")
        user_disp = str(u_row["display_name"] or u_row["username"] or "").strip()

    eff_reg = normalize_region(str(current_collector.get("default_region") or "eu"))
    nick_clean = (wechat_nickname or "").strip()
    if user_disp and nick_clean and nick_clean != user_disp:
        seat_disp = f"{user_disp}（{nick_clean}）"
    else:
        seat_disp = nick_clean or user_disp or new_wxid

    purge_stats: dict[str, Any] | None = None
    with atomic_transaction(conn):
        _assert_collector_not_owned_by_other_active_user(conn, new_wxid, owner_uid)
        if old_wxid and old_wxid != new_wxid:
            if purge_previous:
                purge_stats = purge_and_unbind_collector(conn, old_wxid)
            else:
                conn.execute(
                    """
                    UPDATE collector_accounts
                    SET enabled = 0, status = 'offline', updated_at = ?
                    WHERE collector_wxid = ?
                    """,
                    (_utc_now(), old_wxid),
                )

        col, raw_col_tok = register_or_update_collector(
            conn,
            collector_wxid=new_wxid,
            display_name=seat_disp[:64],
            owner_user_id=owner_uid,
            default_region=eff_reg,
            enabled=True,
            rotate_token=True,
        )
        assert raw_col_tok is not None
        conn.execute(
            """
            UPDATE collector_accounts
            SET status = 'offline',
                wechat_version = COALESCE(NULLIF(?, ''), wechat_version),
                updated_at = ?
            WHERE collector_wxid = ?
            """,
            (wechat_version.strip(), _utc_now(), str(col["collector_wxid"])),
        )
        conn.execute("DELETE FROM cloud_meta WHERE meta_key = ?", (_diag_meta_key(str(col["collector_wxid"])),))
        refreshed = conn.execute(
            """
            SELECT c.*, COALESCE(u.display_name, '') AS owner_display_name
            FROM collector_accounts c
            LEFT JOIN cloud_users u ON u.user_id = c.owner_user_id
            WHERE c.collector_wxid = ?
            """,
            (str(col["collector_wxid"]),),
        ).fetchone()
        if refreshed is not None:
            col = dict(refreshed)
            col["last_error"] = ""
    return col, raw_col_tok, purge_stats


def purge_and_unbind_collector(
    conn: sqlite3.Connection,
    collector_wxid: str,
) -> dict[str, Any]:
    """Remediation for a mistakenly bound WeChat account:
    Revoke & delete the collector seat and physically wipe all private chats (`priv:<wxid>:*`),
    exclusive group chats, exclusive messages, FTS5 entries, and orphan contacts/companies
    brought in solely by `collector_wxid`, while preserving shared business group chats.
    """
    from .blacklist import _wipe_conversation_rows

    wxid = (collector_wxid or "").strip()
    if not wxid:
        raise ValueError("collector_wxid_required")

    purged_priv_count = 0
    purged_group_count = 0
    purged_contact_count = 0
    purged_company_count = 0

    with atomic_transaction(conn):
        candidate_contacts: set[str] = set()

        # Collect contacts touched by this collector before wiping conversations
        for r in conn.execute(
            "SELECT contact_id FROM contact_collector_remarks WHERE collector_wxid = ?",
            (wxid,),
        ).fetchall():
            if r["contact_id"]:
                candidate_contacts.add(str(r["contact_id"]))

        priv_rows = conn.execute(
            """
            SELECT conversation_id, peer_contact_id
            FROM conversations
            WHERE account_id = ?
              AND (collector_wxid = ? OR conversation_id LIKE ?)
            """,
            (CLOUD_SHARED_ACCOUNT_ID, wxid, f"priv:{wxid}:%"),
        ).fetchall()
        for pr in priv_rows:
            if pr["peer_contact_id"]:
                candidate_contacts.add(str(pr["peer_contact_id"]))

        # Groups linked to this collector
        grp_rows = conn.execute(
            """
            SELECT conversation_id
            FROM conversation_collectors
            WHERE account_id = ? AND collector_wxid = ?
            """,
            (CLOUD_SHARED_ACCOUNT_ID, wxid),
        ).fetchall()
        exclusive_groups: list[str] = []
        shared_groups: list[str] = []
        for gr in grp_rows:
            cid = str(gr["conversation_id"])
            if cid.startswith("priv:"):
                continue
            other_cnt = conn.execute(
                """
                SELECT COUNT(*) FROM conversation_collectors
                WHERE account_id = ? AND conversation_id = ? AND collector_wxid != ?
                """,
                (CLOUD_SHARED_ACCOUNT_ID, cid, wxid),
            ).fetchone()[0]
            if other_cnt == 0:
                exclusive_groups.append(cid)
            else:
                shared_groups.append(cid)

        for eg in exclusive_groups:
            for mr in conn.execute(
                "SELECT contact_id FROM members WHERE account_id = ? AND conversation_id = ?",
                (CLOUD_SHARED_ACCOUNT_ID, eg),
            ).fetchall():
                if mr["contact_id"]:
                    candidate_contacts.add(str(mr["contact_id"]))
            for sr in conn.execute(
                "SELECT DISTINCT sender_id FROM messages WHERE account_id = ? AND conversation_id = ? AND sender_id IS NOT NULL",
                (CLOUD_SHARED_ACCOUNT_ID, eg),
            ).fetchall():
                if sr["sender_id"]:
                    candidate_contacts.add(str(sr["sender_id"]))

        # 1. Wipe all private conversations of this collector
        for pr in priv_rows:
            _wipe_conversation_rows(conn, CLOUD_SHARED_ACCOUNT_ID, str(pr["conversation_id"]))
            purged_priv_count += 1

        # 2. Wipe all groups exclusively collected by this collector
        for eg in exclusive_groups:
            _wipe_conversation_rows(conn, CLOUD_SHARED_ACCOUNT_ID, eg)
            purged_group_count += 1

        # 3. Detach from shared groups (preserving shared business group messages!)
        for sg in shared_groups:
            conn.execute(
                "DELETE FROM conversation_collectors WHERE account_id = ? AND conversation_id = ? AND collector_wxid = ?",
                (CLOUD_SHARED_ACCOUNT_ID, sg, wxid),
            )

        # 4. Wipe remarks, resync tasks, scoped blacklist, and collector seat itself
        conn.execute("DELETE FROM contact_collector_remarks WHERE collector_wxid = ?", (wxid,))
        conn.execute("DELETE FROM collector_resync_tasks WHERE collector_wxid = ?", (wxid,))
        conn.execute("DELETE FROM sync_blacklist WHERE scope_collector_wxid = ?", (wxid,))
        conn.execute("DELETE FROM cloud_meta WHERE meta_key = ?", (_diag_meta_key(wxid),))
        conn.execute("DELETE FROM collector_accounts WHERE collector_wxid = ?", (wxid,))

        other_operator_wxids = {
            str(r["collector_wxid"])
            for r in conn.execute("SELECT collector_wxid FROM collector_accounts").fetchall()
        }
        candidate_contacts.add(wxid)
        candidate_contacts -= other_operator_wxids

        # 5. Scrub orphan contacts & orphan companies that have zero remaining messages/remarks/group memberships
        affected_companies: set[str] = set()
        for cid in sorted(candidate_contacts):
            has_msg = conn.execute(
                "SELECT 1 FROM messages WHERE account_id = ? AND sender_id = ? LIMIT 1",
                (CLOUD_SHARED_ACCOUNT_ID, cid),
            ).fetchone()
            has_priv_peer = conn.execute(
                "SELECT 1 FROM conversations WHERE account_id = ? AND peer_contact_id = ? LIMIT 1",
                (CLOUD_SHARED_ACCOUNT_ID, cid),
            ).fetchone()
            has_rem = conn.execute(
                "SELECT 1 FROM contact_collector_remarks WHERE contact_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            has_grp_mem = conn.execute(
                "SELECT 1 FROM members WHERE account_id = ? AND contact_id = ? LIMIT 1",
                (CLOUD_SHARED_ACCOUNT_ID, cid),
            ).fetchone()
            if has_msg or has_priv_peer or has_rem or has_grp_mem:
                continue

            for cr in conn.execute(
                "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                (CLOUD_SHARED_ACCOUNT_ID, cid),
            ).fetchall():
                affected_companies.add(str(cr["company_id"]))

            for dep_tbl in (
                "company_contacts",
                "merchant_cards",
                "merchant_todos",
                "merchant_orders",
                "merchant_followups",
                "company_links",
                "contact_profiles",
                "contact_profile_Meta",
                "manual_profiles",
                "contact_scope_overrides",
                "contact_name_evidence",
                "contact_names",
            ):
                try:
                    if dep_tbl == "company_links":
                        conn.execute(
                            "DELETE FROM company_links WHERE account_id = ? AND (primary_contact_id = ? OR member_contact_id = ?)",
                            (CLOUD_SHARED_ACCOUNT_ID, cid, cid),
                        )
                    else:
                        conn.execute(
                            f'DELETE FROM "{dep_tbl}" WHERE account_id = ? AND contact_id = ?',
                            (CLOUD_SHARED_ACCOUNT_ID, cid),
                        )
                except sqlite3.OperationalError:
                    pass

            del_cur = conn.execute(
                "DELETE FROM contacts WHERE account_id = ? AND contact_id = ?",
                (CLOUD_SHARED_ACCOUNT_ID, cid),
            )
            if del_cur.rowcount and del_cur.rowcount > 0 and cid != wxid:
                purged_contact_count += 1

        for coid in sorted(affected_companies):
            rem_cnt = conn.execute(
                "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ?",
                (CLOUD_SHARED_ACCOUNT_ID, coid),
            ).fetchone()[0]
            if rem_cnt == 0:
                del_co = conn.execute(
                    "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, coid),
                )
                if del_co.rowcount and del_co.rowcount > 0:
                    purged_company_count += 1

    return {
        "ok": True,
        "collector_wxid": wxid,
        "purged_private_conversations": purged_priv_count,
        "purged_exclusive_groups": purged_group_count,
        "purged_contacts": purged_contact_count,
        "purged_companies": purged_company_count,
    }
