"""Bidirectional cloud-collector blacklist sync, contact/group scoped atomic purge,
CompanyMemoryDoc detachment, and un-blacklist cursor resync queue.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any, Literal
import uuid

from ..v2.company_links import atomic_transaction
from ..v2.memory_ledger import detach_contact_from_memory_doc, load_company_memory_doc
from ..v2.privacy_purge import CONFIRM_PURGE_PHRASE, purge_contacts
from .ingest import get_collector_policy_snapshot
from .regions import CLOUD_SHARED_ACCOUNT_ID


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _bump_policy_version(conn: sqlite3.Connection, now: str) -> int:
    conn.execute(
        """
        INSERT INTO cloud_meta (meta_key, int_value, text_value, updated_at)
        VALUES ('blacklist_policy_version', 2, '', ?)
        ON CONFLICT(meta_key) DO UPDATE SET
            int_value = cloud_meta.int_value + 1,
            updated_at = excluded.updated_at
        """,
        (now,),
    )
    row = conn.execute(
        "SELECT int_value FROM cloud_meta WHERE meta_key = 'blacklist_policy_version'"
    ).fetchone()
    return int(row["int_value"]) if row else 1


def _wipe_conversation_rows(conn: sqlite3.Connection, account_id: str, conv_id: str) -> None:
    conn.execute(
        """
        DELETE FROM attachments
        WHERE account_id = ? AND message_id IN (
            SELECT message_id FROM messages WHERE account_id = ? AND conversation_id = ?
        )
        """,
        (account_id, account_id, conv_id),
    )
    conn.execute(
        """
        DELETE FROM message_revisions
        WHERE account_id = ? AND message_id IN (
            SELECT message_id FROM messages WHERE account_id = ? AND conversation_id = ?
        )
        """,
        (account_id, account_id, conv_id),
    )
    conn.execute(
        "DELETE FROM messages WHERE account_id = ? AND conversation_id = ?",
        (account_id, conv_id),
    )
    for tbl in (
        "conversation_watermarks",
        "conversation_collectors",
        "members",
        "source_issues",
        "sync_cursors",
        "sync_leases",
        "sync_attempts",
        "conversation_names",
        "contact_name_evidence",
        "archive_changes",
    ):
        try:
            conn.execute(
                f'DELETE FROM "{tbl}" WHERE account_id = ? AND conversation_id = ?',
                (account_id, conv_id),
            )
        except sqlite3.OperationalError:
            pass
    conn.execute(
        "DELETE FROM conversations WHERE account_id = ? AND conversation_id = ?",
        (account_id, conv_id),
    )


def _purge_cloud_contact_records(conn: sqlite3.Connection, contact_id: str, now: str) -> None:
    cid = (contact_id or "").strip()
    if not cid or cid.endswith("@chatroom"):
        return
    # Never purge a registered internal work WeChat seat
    is_col = conn.execute(
        "SELECT 1 FROM collector_accounts WHERE collector_wxid = ?",
        (cid,),
    ).fetchone()
    if is_col is not None:
        raise ValueError("cannot_blacklist_collector_seat")

    # 1. Scrub contact's roles & exclusive threads from any multi-contact CompanyMemoryDoc BEFORE purge_contacts detaches them
    bound_cos = [
        str(r["company_id"])
        for r in conn.execute(
            "SELECT DISTINCT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
            (CLOUD_SHARED_ACCOUNT_ID, cid),
        ).fetchall()
    ]
    for coid in bound_cos:
        member_cnt = conn.execute(
            "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ? AND contact_id != ?",
            (CLOUD_SHARED_ACCOUNT_ID, coid, cid),
        ).fetchone()[0]
        if member_cnt >= 1:
            doc = load_company_memory_doc(conn, CLOUD_SHARED_ACCOUNT_ID, coid, auto_bootstrap=False)
            cleaned_doc, _, _ = detach_contact_from_memory_doc(doc, cid)
            conn.execute(
                "UPDATE companies SET memory_doc_json = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                (json.dumps(cleaned_doc.model_dump(), ensure_ascii=False), now, CLOUD_SHARED_ACCOUNT_ID, coid),
            )

    # 2. Wipe all per-seat private conversations `priv:*:<cid>` or `peer_contact_id == cid` (NEVER touching shared group chats!)
    priv_convs = [
        str(r["conversation_id"])
        for r in conn.execute(
            """
            SELECT conversation_id FROM conversations
            WHERE account_id = ? AND kind = 'private'
              AND (conversation_id = ? OR peer_contact_id = ? OR conversation_id LIKE ?)
            """,
            (CLOUD_SHARED_ACCOUNT_ID, cid, cid, f"priv:%:{cid}"),
        ).fetchall()
    ]
    for pconv in priv_convs:
        _wipe_conversation_rows(conn, CLOUD_SHARED_ACCOUNT_ID, pconv)

    conn.execute("DELETE FROM contact_collector_remarks WHERE contact_id = ?", (cid,))

    # 3. Delegate remaining contact-scoped cleanup & solo shell company removal to tested purge_contacts
    purge_contacts(
        conn,
        CLOUD_SHARED_ACCOUNT_ID,
        [cid],
        confirm_phrase=CONFIRM_PURGE_PHRASE,
        now=now,
    )


def _purge_cloud_group_records(conn: sqlite3.Connection, group_id: str) -> None:
    gid = (group_id or "").strip()
    if not gid:
        return
    _wipe_conversation_rows(conn, CLOUD_SHARED_ACCOUNT_ID, gid)


def add_to_cloud_blacklist(
    conn: sqlite3.Connection,
    *,
    target_type: Literal["contact", "group"],
    target_id: str = "",
    match_name: str = "",
    scope_collector_wxid: str = "*",
    reason: str = "",
    actor: str = "",
) -> dict[str, Any]:
    ttype: Literal["contact", "group"] = "group" if target_type == "group" else "contact"
    tid = (target_id or "").strip()
    mname = (match_name or "").strip()
    scope = (scope_collector_wxid or "*").strip() or "*"
    if not tid and not mname:
        raise ValueError("blacklist_target_required")
    if ttype == "contact" and tid.endswith("@chatroom"):
        ttype = "group"

    now = _utc_now()
    with atomic_transaction(conn):
        if tid and not mname:
            if ttype == "group":
                gr = conn.execute(
                    "SELECT title FROM conversations WHERE account_id = ? AND conversation_id = ? LIMIT 1",
                    (CLOUD_SHARED_ACCOUNT_ID, tid),
                ).fetchone()
                if gr and str(gr["title"] or "").strip():
                    mname = str(gr["title"]).strip()
            else:
                ct = conn.execute(
                    "SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id = ? LIMIT 1",
                    (CLOUD_SHARED_ACCOUNT_ID, tid),
                ).fetchone()
                if ct:
                    mname = (
                        str(ct["custom_remark"] or "").strip()
                        or str(ct["remark"] or "").strip()
                        or str(ct["nickname"] or "").strip()
                    )
                if not mname:
                    cr = conn.execute(
                        "SELECT remark, nickname FROM contact_collector_remarks WHERE contact_id = ? ORDER BY CASE WHEN TRIM(COALESCE(remark, '')) != '' THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
                        (tid,),
                    ).fetchone()
                    if cr:
                        mname = str(cr["remark"] or "").strip() or str(cr["nickname"] or "").strip()
        if tid:
            existing = conn.execute(
                """
                SELECT * FROM sync_blacklist
                WHERE target_type = ? AND target_id = ? AND scope_collector_wxid = ?
                LIMIT 1
                """,
                (ttype, tid, scope),
            ).fetchone()
        else:
            existing = conn.execute(
                """
                SELECT * FROM sync_blacklist
                WHERE target_type = ? AND target_id = '' AND match_name = ? AND scope_collector_wxid = ?
                LIMIT 1
                """,
                (ttype, mname, scope),
            ).fetchone()
        if existing is not None:
            entry_id = str(existing["entry_id"])
            conn.execute(
                """
                UPDATE sync_blacklist
                SET active = 1,
                    match_name = COALESCE(NULLIF(?, ''), match_name),
                    reason = COALESCE(NULLIF(?, ''), reason),
                    updated_by = ?,
                    updated_at = ?
                WHERE entry_id = ?
                """,
                (mname, reason.strip(), actor.strip(), now, entry_id),
            )
        else:
            entry_id = f"bl_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO sync_blacklist (
                    entry_id, target_type, target_id, match_name, scope_collector_wxid,
                    active, reason, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (entry_id, ttype, tid, mname, scope, reason.strip(), actor.strip(), now, now),
            )

        # Cancel any pending resync tasks for this re-blacklisted target
        if tid:
            conn.execute(
                "UPDATE collector_resync_tasks SET status = 'acked', acked_at = ? WHERE target_id = ? AND status = 'pending'",
                (now, tid),
            )
            if ttype == "contact":
                _purge_cloud_contact_records(conn, tid, now)
            else:
                _purge_cloud_group_records(conn, tid)

        ver = _bump_policy_version(conn, now)
        entry_row = conn.execute("SELECT * FROM sync_blacklist WHERE entry_id = ?", (entry_id,)).fetchone()
    return {"policy_version": ver, "entry": dict(entry_row)}


def register_collector_local_blacklist(
    conn: sqlite3.Connection,
    collector_wxid: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    now = _utc_now()
    added = 0
    with atomic_transaction(conn):
        for raw in items:
            ttype: Literal["contact", "group"] = "group" if str(raw.get("target_type") or "") == "group" else "contact"
            tid = str(raw.get("target_id") or "").strip()
            mname = str(raw.get("match_name") or "").strip()
            if not tid and not mname:
                continue
            if tid.endswith("@chatroom"):
                ttype = "group"
            scope = str(raw.get("scope_collector_wxid") or "*").strip() or "*"
            existing = conn.execute(
                """
                SELECT entry_id, active FROM sync_blacklist
                WHERE target_type = ? AND target_id = ? AND match_name = ? AND scope_collector_wxid IN ('*', ?)
                LIMIT 1
                """,
                (ttype, tid, mname, collector_wxid),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO sync_blacklist (
                        entry_id, target_type, target_id, match_name, scope_collector_wxid,
                        active, reason, updated_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, 'local_pre_register', ?, ?, ?)
                    """,
                    (f"bl_{uuid.uuid4().hex[:12]}", ttype, tid, mname, scope, collector_wxid, now, now),
                )
                added += 1
            elif not existing["active"]:
                conn.execute(
                    "UPDATE sync_blacklist SET active = 1, updated_by = ?, updated_at = ? WHERE entry_id = ?",
                    (collector_wxid, now, existing["entry_id"]),
                )
                added += 1
        if added > 0:
            _bump_policy_version(conn, now)
    snap = get_collector_policy_snapshot(conn, collector_wxid)
    return {"registered_count": added, **snap}


def remove_from_cloud_blacklist(
    conn: sqlite3.Connection,
    entry_id: str,
    *,
    actor: str = "",
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    with atomic_transaction(conn):
        row = conn.execute("SELECT * FROM sync_blacklist WHERE entry_id = ?", (entry_id,)).fetchone()
        if row is None:
            raise KeyError("blacklist_entry_not_found")
        tid = str(row["target_id"] or "").strip()
        ttype = str(row["target_type"])
        mname = str(row["match_name"] or "").strip()
        scope = str(row["scope_collector_wxid"] or "*")
        if actor_user_id is not None and scope != "*":
            uid_clean = actor_user_id.strip()
            own_cols = _user_owned_collector_wxids(conn, uid_clean) if uid_clean else []
            allowed_personal = {f"user:{uid_clean}", *own_cols} if uid_clean else set()
            if scope not in allowed_personal:
                raise PermissionError("forbidden_other_member_blacklist")
            sc_list = sorted(allowed_personal)
            sc_ph = ",".join("?" for _ in sc_list)
            if tid:
                conn.execute(
                    f"UPDATE sync_blacklist SET active = 0, updated_by = ?, updated_at = ? WHERE target_type = ? AND target_id = ? AND scope_collector_wxid IN ({sc_ph})",
                    [actor.strip(), now, ttype, tid, *sc_list],
                )
            else:
                conn.execute(
                    f"UPDATE sync_blacklist SET active = 0, updated_by = ?, updated_at = ? WHERE target_type = ? AND target_id = '' AND match_name = ? AND scope_collector_wxid IN ({sc_ph})",
                    [actor.strip(), now, ttype, mname, *sc_list],
                )
        else:
            conn.execute(
                "UPDATE sync_blacklist SET active = 0, updated_by = ?, updated_at = ? WHERE entry_id = ?",
                (actor.strip(), now, entry_id),
            )

        if tid and ttype == "contact":
            has_active_global = conn.execute(
                "SELECT 1 FROM sync_blacklist WHERE target_type = 'contact' AND target_id = ? AND scope_collector_wxid = '*' AND active = 1 LIMIT 1",
                (tid,),
            ).fetchone()
            if has_active_global is None:
                conn.execute(
                    "DELETE FROM purged_contacts WHERE account_id = ? AND contact_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, tid),
                )

        resync_created = 0
        if tid:
            if scope == "*":
                col_wxids = [
                    str(r["collector_wxid"])
                    for r in conn.execute("SELECT collector_wxid FROM collector_accounts WHERE enabled = 1").fetchall()
                ]
            elif actor_user_id is not None:
                uid_clean = actor_user_id.strip()
                col_wxids = [
                    cwx
                    for cwx in _user_owned_collector_wxids(conn, uid_clean)
                    if conn.execute(
                        "SELECT 1 FROM collector_accounts WHERE collector_wxid = ? AND enabled = 1",
                        (cwx,),
                    ).fetchone()
                ]
            elif scope.startswith("user:"):
                uid_part = scope[len("user:") :].strip()
                col_wxids = [
                    cwx
                    for cwx in _user_owned_collector_wxids(conn, uid_part)
                    if conn.execute(
                        "SELECT 1 FROM collector_accounts WHERE collector_wxid = ? AND enabled = 1",
                        (cwx,),
                    ).fetchone()
                ]
            else:
                col_wxids = [
                    str(r["collector_wxid"])
                    for r in conn.execute(
                        "SELECT collector_wxid FROM collector_accounts WHERE collector_wxid = ? AND enabled = 1",
                        (scope,),
                    ).fetchall()
                ]
            for cwx in col_wxids:
                dup = conn.execute(
                    """
                    SELECT 1 FROM collector_resync_tasks
                    WHERE collector_wxid = ? AND target_id = ? AND status = 'pending'
                    """,
                    (cwx, tid),
                ).fetchone()
                if dup is None:
                    conn.execute(
                        """
                        INSERT INTO collector_resync_tasks (task_id, collector_wxid, target_type, target_id, status, created_at)
                        VALUES (?, ?, ?, ?, 'pending', ?)
                        """,
                        (f"rsy_{uuid.uuid4().hex[:12]}", cwx, ttype, tid, now),
                    )
                    resync_created += 1

        ver = _bump_policy_version(conn, now)
    return {"ok": True, "policy_version": ver, "resync_tasks_created": resync_created}


def ack_collector_resync_tasks(
    conn: sqlite3.Connection,
    collector_wxid: str,
    task_ids: list[str],
) -> int:
    clean_ids = [str(t).strip() for t in (task_ids or []) if str(t).strip()]
    if not clean_ids:
        return 0
    now = _utc_now()
    ph = ",".join("?" for _ in clean_ids)
    with atomic_transaction(conn):
        cur = conn.execute(
            f"""
            UPDATE collector_resync_tasks
            SET status = 'acked', acked_at = ?
            WHERE collector_wxid = ? AND status = 'pending' AND task_id IN ({ph})
            """,
            [now, collector_wxid, *clean_ids],
        )
    return int(cur.rowcount or 0)


def list_cloud_blacklist(conn: sqlite3.Connection) -> dict[str, Any]:
    ver_row = conn.execute(
        "SELECT int_value FROM cloud_meta WHERE meta_key = 'blacklist_policy_version'"
    ).fetchone()
    policy_version = int(ver_row["int_value"]) if ver_row else 1
    rows = conn.execute(
        """
        SELECT b.*,
               (
                   SELECT COUNT(*) FROM collector_resync_tasks r
                   WHERE r.target_id = b.target_id AND b.target_id != '' AND r.status = 'pending'
               ) AS pending_resync_count
        FROM sync_blacklist b
        WHERE b.scope_collector_wxid NOT LIKE 'user:%'
        ORDER BY b.active DESC, b.updated_at DESC
        """
    ).fetchall()
    return {
        "policy_version": policy_version,
        "items": [dict(r) for r in rows],
    }



def purge_contact_for_user_collectors(
    conn: sqlite3.Connection,
    *,
    contact_id: str,
    collector_wxids: list[str],
    actor: str = "",
) -> dict[str, Any]:
    """Self-service personal contact blacklist & purge for a non-admin team member:
    1. Blacklists `contact_id` on all of this user's bound `collector_wxids` so it never re-syncs from their WeChat.
    2. Physically deletes this user's `priv:<my_wxid>:<contact_id>` private chats and remarks.
    3. If NO other collector still holds private chats, remarks, or group messages for `contact_id`,
       runs full `_purge_cloud_contact_records` to remove the orphan contact & any solo shell company.
    """
    cid = (contact_id or "").strip()
    if not cid or cid.endswith("@chatroom"):
        raise ValueError("invalid_contact_id")
    is_col = conn.execute("SELECT 1 FROM collector_accounts WHERE collector_wxid = ?", (cid,)).fetchone()
    if is_col is not None:
        raise ValueError("cannot_blacklist_collector_seat")

    now = _utc_now()
    clean_cols = [c.strip() for c in collector_wxids if c and c.strip()]
    if not clean_cols:
        raise ValueError("no_bound_collector")
    col_ph_init = ",".join("?" for _ in clean_cols)
    saved_label = ""
    rem_row = conn.execute(
        f"""
        SELECT remark, nickname FROM contact_collector_remarks
        WHERE collector_wxid IN ({col_ph_init}) AND contact_id = ?
        ORDER BY CASE WHEN TRIM(COALESCE(remark, '')) != '' THEN 0 ELSE 1 END, updated_at DESC
        LIMIT 1
        """,
        [*clean_cols, cid],
    ).fetchone()
    if rem_row is not None:
        saved_label = str(rem_row["remark"] or "").strip() or str(rem_row["nickname"] or "").strip()
    if not saved_label:
        ct_row = conn.execute(
            "SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id = ? LIMIT 1",
            (CLOUD_SHARED_ACCOUNT_ID, cid),
        ).fetchone()
        if ct_row is not None:
            saved_label = (
                str(ct_row["custom_remark"] or "").strip()
                or str(ct_row["remark"] or "").strip()
                or str(ct_row["nickname"] or "").strip()
            )

    with atomic_transaction(conn):
        for col_wxid in clean_cols:
            existing = conn.execute(
                """
                SELECT entry_id FROM sync_blacklist
                WHERE target_type = 'contact' AND target_id = ? AND scope_collector_wxid = ?
                LIMIT 1
                """,
                (cid, col_wxid),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "UPDATE sync_blacklist SET active = 1, updated_by = ?, updated_at = ? WHERE entry_id = ?",
                    (actor.strip(), now, str(existing["entry_id"])),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO sync_blacklist (
                        entry_id, target_type, target_id, match_name, scope_collector_wxid,
                        active, reason, updated_by, created_at, updated_at
                    ) VALUES (?, 'contact', ?, ?, ?, 1, 'self_directory_purge', ?, ?, ?)
                    """,
                    (f"bl_{uuid.uuid4().hex[:12]}", cid, saved_label, col_wxid, actor.strip(), now, now),
                )
            conn.execute(
                "UPDATE collector_resync_tasks SET status = 'acked', acked_at = ? WHERE collector_wxid = ? AND target_id = ? AND status = 'pending'",
                (now, col_wxid, cid),
            )
            my_privs = [
                str(r["conversation_id"])
                for r in conn.execute(
                    """
                    SELECT conversation_id FROM conversations
                    WHERE account_id = ? AND kind = 'private'
                      AND (conversation_id = ? OR (collector_wxid = ? AND peer_contact_id = ?))
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, f"priv:{col_wxid}:{cid}", col_wxid, cid),
                ).fetchall()
            ]
            for pconv in my_privs:
                _wipe_conversation_rows(conn, CLOUD_SHARED_ACCOUNT_ID, pconv)
            conn.execute(
                "DELETE FROM contact_collector_remarks WHERE collector_wxid = ? AND contact_id = ?",
                (col_wxid, cid),
            )

        other_has_priv = conn.execute(
            "SELECT 1 FROM conversations WHERE account_id = ? AND kind = 'private' AND peer_contact_id = ? LIMIT 1",
            (CLOUD_SHARED_ACCOUNT_ID, cid),
        ).fetchone()
        other_has_rem = conn.execute(
            "SELECT 1 FROM contact_collector_remarks WHERE contact_id = ? LIMIT 1",
            (cid,),
        ).fetchone()
        other_has_grp_msg = conn.execute(
            "SELECT 1 FROM messages WHERE account_id = ? AND sender_id = ? LIMIT 1",
            (CLOUD_SHARED_ACCOUNT_ID, cid),
        ).fetchone()
        other_has_member = conn.execute(
            "SELECT 1 FROM members WHERE account_id = ? AND contact_id = ? LIMIT 1",
            (CLOUD_SHARED_ACCOUNT_ID, cid),
        ).fetchone()

        fully_purged = False
        if not other_has_priv and not other_has_rem and not other_has_grp_msg and not other_has_member:
            _purge_cloud_contact_records(conn, cid, now)
            fully_purged = True

        ver = _bump_policy_version(conn, now)
    return {"policy_version": ver, "contact_id": cid, "fully_purged": fully_purged}



def _clean_contact_label(raw_label: str | None, cid: str) -> str:
    s = (raw_label or "").strip()
    if not s:
        return ""
    c = (cid or "").strip()
    if not c:
        return s
    s_low = s.lower()
    c_low = c.lower()
    if s_low == c_low:
        return s
    for open_b, close_b in (("(", ")"), ("（", "）"), ("[", "]")):
        suf = f"{open_b}{c_low}{close_b}"
        if s_low.endswith(suf):
            trimmed = s[: len(s) - len(suf)].strip()
            if trimmed:
                return trimmed
    return s


def _escape_sql_like(term: str) -> str:
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _user_owned_collector_wxids(conn: sqlite3.Connection, user_id: str) -> list[str]:
    return [
        str(r["collector_wxid"])
        for r in conn.execute(
            "SELECT collector_wxid FROM collector_accounts WHERE owner_user_id = ? ORDER BY created_at ASC",
            (user_id,),
        ).fetchall()
        if r["collector_wxid"]
    ]


def list_personal_blacklist(conn: sqlite3.Connection, user_id: str) -> dict[str, Any]:
    uid = (user_id or "").strip()
    ver_row = conn.execute(
        "SELECT int_value FROM cloud_meta WHERE meta_key = 'blacklist_policy_version'"
    ).fetchone()
    policy_version = int(ver_row["int_value"]) if ver_row else 1
    if not uid:
        return {"policy_version": policy_version, "items": []}
    my_cols = _user_owned_collector_wxids(conn, uid)
    scopes = [f"user:{uid}", *my_cols]
    ph = ",".join("?" for _ in scopes)
    rows = conn.execute(
        f"""
        SELECT entry_id, target_type, target_id, match_name, scope_collector_wxid, active, reason, created_at, updated_at
        FROM sync_blacklist
        WHERE active = 1 AND scope_collector_wxid IN ({ph})
        ORDER BY updated_at DESC, created_at DESC
        """,
        scopes,
    ).fetchall()
    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    col_ph = ",".join("?" for _ in my_cols) if my_cols else ""
    for r in rows:
        d = dict(r)
        ttype = str(d.get("target_type") or "contact")
        tid = str(d.get("target_id") or "").strip()
        mname = str(d.get("match_name") or "").strip()
        key = (ttype, tid, mname.lower())
        if key in seen_keys:
            continue
        seen_keys.add(key)
        resolved_name = mname
        if not resolved_name and tid:
            if ttype == "group" or tid.endswith("@chatroom"):
                gr = conn.execute(
                    "SELECT title FROM conversations WHERE account_id = ? AND conversation_id = ? LIMIT 1",
                    (CLOUD_SHARED_ACCOUNT_ID, tid),
                ).fetchone()
                if gr and str(gr["title"] or "").strip():
                    resolved_name = str(gr["title"]).strip()
            else:
                if my_cols:
                    cr = conn.execute(
                        f"""
                        SELECT remark, nickname FROM contact_collector_remarks
                        WHERE collector_wxid IN ({col_ph}) AND contact_id = ?
                        ORDER BY CASE WHEN TRIM(COALESCE(remark, '')) != '' THEN 0 ELSE 1 END, updated_at DESC
                        LIMIT 1
                        """,
                        [*my_cols, tid],
                    ).fetchone()
                    if cr:
                        resolved_name = str(cr["remark"] or "").strip() or str(cr["nickname"] or "").strip()
                if not resolved_name:
                    ct = conn.execute(
                        "SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id = ? LIMIT 1",
                        (CLOUD_SHARED_ACCOUNT_ID, tid),
                    ).fetchone()
                    if ct:
                        resolved_name = (
                            str(ct["custom_remark"] or "").strip()
                            or str(ct["remark"] or "").strip()
                            or str(ct["nickname"] or "").strip()
                        )
        d["resolved_name"] = _clean_contact_label(resolved_name, tid)
        deduped.append(d)
    return {"policy_version": policy_version, "items": deduped}


_SYSTEM_PSEUDO_CONTACTS = frozenset(
    {
        "filehelper",
        "weixin",
        "fmessage",
        "medianote",
        "floatbottle",
        "newsapp",
        "qmessage",
        "tmessage",
    }
)


def search_personal_blacklist_candidates(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    target_type: Literal["contact", "group"] = "contact",
    q: str = "",
    limit: int = 25,
) -> dict[str, Any]:
    """Search contacts or WeChat groups belonging strictly to `user_id`'s bound collector WeChat account(s)
    by remark, custom_remark, nickname, group title, or wxid/chatroom ID using SQLite pushdown filtering.
    """
    uid = (user_id or "").strip()
    safe_limit = max(1, min(int(limit or 25), 50))
    if not uid:
        return {"items": []}
    my_cols = _user_owned_collector_wxids(conn, uid)
    if not my_cols:
        return {"items": []}

    ttype: Literal["contact", "group"] = "group" if target_type == "group" else "contact"
    q_raw = (q or "").strip()
    q_norm = q_raw.lower()
    like_pat = f"%{_escape_sql_like(q_raw)}%" if q_raw else ""
    scopes = [f"user:{uid}", *my_cols]
    sc_ph = ",".join("?" for _ in scopes)
    col_ph = ",".join("?" for _ in my_cols)

    active_bl_rows = conn.execute(
        f"""
        SELECT target_type, target_id, match_name
        FROM sync_blacklist
        WHERE active = 1 AND scope_collector_wxid IN ('*', {sc_ph})
        """,
        scopes,
    ).fetchall()
    blocked_ids: set[str] = set()
    blocked_names: set[str] = set()
    for br in active_bl_rows:
        if str(br["target_type"] or "contact") != ttype:
            continue
        btid = str(br["target_id"] or "").strip()
        bmname = str(br["match_name"] or "").strip().lower()
        if btid:
            blocked_ids.add(btid)
        elif bmname:
            blocked_names.add(bmname)

    if ttype == "group":
        grp_where_q = (
            "AND (COALESCE(conv.title, '') LIKE ? ESCAPE '!' OR conv.conversation_id LIKE ? ESCAPE '!')"
            if like_pat
            else ""
        )
        grp_params: list[Any] = [CLOUD_SHARED_ACCOUNT_ID, *my_cols, *my_cols]
        if like_pat:
            grp_params.extend([like_pat, like_pat])
        grp_rows = conn.execute(
            f"""
            SELECT DISTINCT conv.conversation_id, COALESCE(conv.title, '') AS title
            FROM conversations conv
            LEFT JOIN conversation_collectors cc
              ON cc.account_id = conv.account_id AND cc.conversation_id = conv.conversation_id
            WHERE conv.account_id = ?
              AND conv.kind = 'group'
              AND (cc.collector_wxid IN ({col_ph}) OR conv.collector_wxid IN ({col_ph}))
              {grp_where_q}
            LIMIT 200
            """,
            grp_params,
        ).fetchall()

        scored_groups: list[tuple[tuple[int, str], dict[str, Any]]] = []
        for gr in grp_rows:
            gid = str(gr["conversation_id"] or "").strip()
            if not gid or gid in blocked_ids:
                continue
            title = str(gr["title"] or "").strip()
            disp = title or gid
            if disp.lower() in blocked_names:
                continue
            if q_norm and q_norm not in disp.lower() and q_norm not in gid.lower():
                continue
            disp_low = disp.lower()
            rank = 0 if (q_norm and disp_low == q_norm) else (1 if (q_norm and disp_low.startswith(q_norm)) else (0 if title else 2))
            scored_groups.append(
                (
                    (rank, disp_low),
                    {
                        "target_type": "group",
                        "target_id": gid,
                        "display_name": disp,
                        "secondary_name": "",
                        "subtitle": gid,
                    },
                )
            )
        scored_groups.sort(key=lambda pair: pair[0])
        return {"items": [it for _, it in scored_groups[:safe_limit]]}

    seat_wxids = {
        str(r["collector_wxid"])
        for r in conn.execute("SELECT collector_wxid FROM collector_accounts").fetchall()
        if r["collector_wxid"]
    }

    where_like_sql = ""
    sql_params: list[Any] = [
        *my_cols,
        CLOUD_SHARED_ACCOUNT_ID,
        *my_cols,
        CLOUD_SHARED_ACCOUNT_ID,
        *my_cols,
        CLOUD_SHARED_ACCOUNT_ID,
    ]
    if like_pat:
        where_like_sql = """
          AND (
              agg.contact_id LIKE ? ESCAPE '!'
              OR agg.col_remark LIKE ? ESCAPE '!'
              OR agg.col_nickname LIKE ? ESCAPE '!'
              OR agg.priv_title LIKE ? ESCAPE '!'
              OR COALESCE(c.custom_remark, '') LIKE ? ESCAPE '!'
              OR COALESCE(c.remark, '') LIKE ? ESCAPE '!'
              OR COALESCE(c.nickname, '') LIKE ? ESCAPE '!'
          )
        """
        sql_params.extend([like_pat] * 7)

    sql_cap = 200 if like_pat else 120
    sql_params.append(sql_cap)

    matched_rows = conn.execute(
        f"""
        WITH raw_owned AS (
            SELECT
                contact_id,
                COALESCE(remark, '') AS col_remark,
                COALESCE(nickname, '') AS col_nickname,
                '' AS priv_title,
                0 AS has_private
            FROM contact_collector_remarks
            WHERE collector_wxid IN ({col_ph})
            UNION ALL
            SELECT
                CASE
                    WHEN COALESCE(peer_contact_id, '') != '' THEN peer_contact_id
                    WHEN conversation_id LIKE 'priv:%:%' THEN substr(conversation_id, instr(substr(conversation_id, 6), ':') + 6)
                    ELSE conversation_id
                END AS contact_id,
                '' AS col_remark,
                '' AS col_nickname,
                COALESCE(title, '') AS priv_title,
                1 AS has_private
            FROM conversations
            WHERE account_id = ? AND kind = 'private' AND collector_wxid IN ({col_ph})
            UNION ALL
            SELECT
                m.contact_id,
                '' AS col_remark,
                '' AS col_nickname,
                '' AS priv_title,
                0 AS has_private
            FROM members m
            JOIN conversation_collectors cc
              ON cc.account_id = m.account_id AND cc.conversation_id = m.conversation_id
            WHERE m.account_id = ? AND cc.collector_wxid IN ({col_ph})
        ),
        agg AS (
            SELECT
                contact_id,
                MAX(col_remark) AS col_remark,
                MAX(col_nickname) AS col_nickname,
                MAX(priv_title) AS priv_title,
                MAX(has_private) AS has_private
            FROM raw_owned
            WHERE COALESCE(contact_id, '') != ''
            GROUP BY contact_id
        )
        SELECT
            agg.contact_id,
            agg.col_remark,
            agg.col_nickname,
            agg.priv_title,
            agg.has_private,
            COALESCE(c.custom_remark, '') AS custom_remark,
            COALESCE(c.remark, '') AS c_remark,
            COALESCE(c.nickname, '') AS c_nickname,
            COALESCE(c.is_self, 0) AS is_self
        FROM agg
        LEFT JOIN contacts c
          ON c.account_id = ? AND c.contact_id = agg.contact_id
        WHERE COALESCE(c.is_self, 0) = 0
        {where_like_sql}
        ORDER BY agg.has_private DESC, (CASE WHEN agg.col_remark != '' OR COALESCE(c.remark, '') != '' THEN 0 ELSE 1 END) ASC
        LIMIT ?
        """,
        sql_params,
    ).fetchall()

    scored_contacts: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []
    for row in matched_rows:
        cid = str(row["contact_id"] or "").strip()
        if (
            not cid
            or cid.endswith("@chatroom")
            or cid in _SYSTEM_PSEUDO_CONTACTS
            or cid.startswith("gh_")
            or cid in seat_wxids
            or cid in blocked_ids
        ):
            continue

        col_rem = _clean_contact_label(str(row["col_remark"] or ""), cid)
        col_nick = _clean_contact_label(str(row["col_nickname"] or ""), cid)
        priv_title = _clean_contact_label(str(row["priv_title"] or ""), cid)
        if priv_title == cid:
            priv_title = ""
        c_custom = _clean_contact_label(str(row["custom_remark"] or ""), cid)
        c_rem = _clean_contact_label(str(row["c_remark"] or ""), cid)
        c_nick = _clean_contact_label(str(row["c_nickname"] or ""), cid)

        primary = col_rem or c_custom or priv_title or c_rem or col_nick or c_nick or cid
        if primary.lower() in blocked_names:
            continue

        secondary = ""
        for alt in (col_nick, c_nick, c_rem, c_custom, priv_title):
            if alt and alt != primary and alt != cid:
                secondary = alt
                break

        if q_norm:
            searchable_tokens = (
                primary.lower(),
                secondary.lower(),
                col_rem.lower(),
                col_nick.lower(),
                priv_title.lower(),
                c_custom.lower(),
                c_rem.lower(),
                c_nick.lower(),
                cid.lower(),
            )
            if not any(q_norm in tok for tok in searchable_tokens if tok):
                continue

        p_low = primary.lower()
        s_low = secondary.lower()
        if q_norm:
            if p_low == q_norm or s_low == q_norm or cid.lower() == q_norm:
                match_tier = 0
            elif p_low.startswith(q_norm) or s_low.startswith(q_norm):
                match_tier = 1
            else:
                match_tier = 2
        else:
            match_tier = 0 if (col_rem or c_custom or c_rem) else 1
        named_tier = 0 if p_low != cid.lower() else 1
        priv_tier = 0 if int(row["has_private"] or 0) > 0 else 1

        scored_contacts.append(
            (
                (match_tier, named_tier, priv_tier, p_low),
                {
                    "target_type": "contact",
                    "target_id": cid,
                    "display_name": primary,
                    "secondary_name": secondary,
                    "subtitle": cid,
                },
            )
        )

    scored_contacts.sort(key=lambda pair: pair[0])
    return {"items": [it for _, it in scored_contacts[:safe_limit]]}


def add_personal_blacklist_entry(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    target_type: Literal["contact", "group"],
    target_id: str = "",
    match_name: str = "",
    reason: str = "",
) -> dict[str, Any]:
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id_required")
    ttype: Literal["contact", "group"] = "group" if target_type == "group" else "contact"
    tid = (target_id or "").strip()
    mname = (match_name or "").strip()
    if not tid and not mname:
        raise ValueError("blacklist_target_required")
    if ttype == "contact" and tid.endswith("@chatroom"):
        ttype = "group"
    if tid and not tid.endswith("@chatroom"):
        is_col = conn.execute("SELECT 1 FROM collector_accounts WHERE collector_wxid = ?", (tid,)).fetchone()
        if is_col is not None:
            raise ValueError("cannot_blacklist_collector_seat")

    user_scope = f"user:{uid}"
    actor_tag = f"user:{uid}"
    now = _utc_now()
    my_cols = _user_owned_collector_wxids(conn, uid)

    with atomic_transaction(conn):
        existing = conn.execute(
            """
            SELECT * FROM sync_blacklist
            WHERE target_type = ? AND target_id = ? AND match_name = ? AND scope_collector_wxid = ?
            LIMIT 1
            """,
            (ttype, tid, mname, user_scope),
        ).fetchone()
        if existing is not None:
            entry_id = str(existing["entry_id"])
            conn.execute(
                """
                UPDATE sync_blacklist
                SET active = 1, reason = COALESCE(NULLIF(?, ''), reason), updated_by = ?, updated_at = ?
                WHERE entry_id = ?
                """,
                (reason.strip(), actor_tag, now, entry_id),
            )
        else:
            entry_id = f"bl_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO sync_blacklist (
                    entry_id, target_type, target_id, match_name, scope_collector_wxid,
                    active, reason, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (entry_id, ttype, tid, mname, user_scope, reason.strip(), actor_tag, now, now),
            )

        # Clean up ONLY this user's own uploaded private chats / exclusive groups matching tid or mname
        if my_cols:
            col_ph = ",".join("?" for _ in my_cols)
            if tid:
                conn.execute(
                    f"UPDATE collector_resync_tasks SET status = 'acked', acked_at = ? WHERE collector_wxid IN ({col_ph}) AND target_id = ? AND status = 'pending'",
                    [now, *my_cols, tid],
                )
            if ttype == "contact":
                matched_cids: set[str] = set()
                if tid:
                    matched_cids.add(tid)
                elif mname:
                    mlow = mname.lower()
                    for rr in conn.execute(
                        f"SELECT DISTINCT contact_id FROM contact_collector_remarks WHERE collector_wxid IN ({col_ph}) AND (lower(remark) = ? OR lower(nickname) = ?)",
                        [*my_cols, mlow, mlow],
                    ).fetchall():
                        if rr[0]:
                            matched_cids.add(str(rr[0]))
                for mcid in matched_cids:
                    for col_wxid in my_cols:
                        my_privs = [
                            str(r["conversation_id"])
                            for r in conn.execute(
                                """
                                SELECT conversation_id FROM conversations
                                WHERE account_id = ? AND kind = 'private'
                                  AND (conversation_id = ? OR (collector_wxid = ? AND peer_contact_id = ?))
                                """,
                                (CLOUD_SHARED_ACCOUNT_ID, f"priv:{col_wxid}:{mcid}", col_wxid, mcid),
                            ).fetchall()
                        ]
                        for pconv in my_privs:
                            _wipe_conversation_rows(conn, CLOUD_SHARED_ACCOUNT_ID, pconv)
                        conn.execute(
                            "DELETE FROM contact_collector_remarks WHERE collector_wxid = ? AND contact_id = ?",
                            (col_wxid, mcid),
                        )
                    other_has = (
                        conn.execute(
                            "SELECT 1 FROM conversations WHERE account_id = ? AND kind = 'private' AND peer_contact_id = ? LIMIT 1",
                            (CLOUD_SHARED_ACCOUNT_ID, mcid),
                        ).fetchone()
                        or conn.execute("SELECT 1 FROM contact_collector_remarks WHERE contact_id = ? LIMIT 1", (mcid,)).fetchone()
                        or conn.execute(
                            "SELECT 1 FROM messages WHERE account_id = ? AND sender_id = ? LIMIT 1",
                            (CLOUD_SHARED_ACCOUNT_ID, mcid),
                        ).fetchone()
                        or conn.execute(
                            "SELECT 1 FROM members WHERE account_id = ? AND contact_id = ? LIMIT 1",
                            (CLOUD_SHARED_ACCOUNT_ID, mcid),
                        ).fetchone()
                    )
                    if not other_has:
                        _purge_cloud_contact_records(conn, mcid, now)
            else:
                matched_gids: set[str] = set()
                if tid:
                    matched_gids.add(tid)
                elif mname:
                    mlow = mname.lower()
                    for gr in conn.execute(
                        f"""
                        SELECT DISTINCT conv.conversation_id
                        FROM conversations conv
                        JOIN conversation_collectors cc ON cc.account_id = conv.account_id AND cc.conversation_id = conv.conversation_id
                        WHERE conv.account_id = ? AND conv.kind = 'group' AND cc.collector_wxid IN ({col_ph}) AND lower(conv.title) = ?
                        """,
                        [CLOUD_SHARED_ACCOUNT_ID, *my_cols, mlow],
                    ).fetchall():
                        if gr[0]:
                            matched_gids.add(str(gr[0]))
                for mgid in matched_gids:
                    conn.execute(
                        f"DELETE FROM conversation_collectors WHERE account_id = ? AND conversation_id = ? AND collector_wxid IN ({col_ph})",
                        [CLOUD_SHARED_ACCOUNT_ID, mgid, *my_cols],
                    )
                    other_col = conn.execute(
                        "SELECT 1 FROM conversation_collectors WHERE account_id = ? AND conversation_id = ? LIMIT 1",
                        (CLOUD_SHARED_ACCOUNT_ID, mgid),
                    ).fetchone()
                    if not other_col:
                        _purge_cloud_group_records(conn, mgid)

        ver = _bump_policy_version(conn, now)
        entry_row = conn.execute("SELECT * FROM sync_blacklist WHERE entry_id = ?", (entry_id,)).fetchone()
    return {"policy_version": ver, "entry": dict(entry_row)}


def remove_personal_blacklist_entry(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    entry_id: str,
) -> dict[str, Any]:
    uid = (user_id or "").strip()
    my_cols = _user_owned_collector_wxids(conn, uid)
    allowed_scopes = {f"user:{uid}", *my_cols}
    now = _utc_now()
    with atomic_transaction(conn):
        row = conn.execute("SELECT * FROM sync_blacklist WHERE entry_id = ?", (entry_id,)).fetchone()
        if row is None:
            raise KeyError("blacklist_entry_not_found")
        scope = str(row["scope_collector_wxid"] or "")
        if scope not in allowed_scopes:
            raise PermissionError("forbidden_blacklist_entry")
        ttype = str(row["target_type"] or "contact")
        tid = str(row["target_id"] or "").strip()
        mname = str(row["match_name"] or "").strip()
        sc_list = sorted(allowed_scopes)
        sc_ph = ",".join("?" for _ in sc_list)
        if tid:
            conn.execute(
                f"""
                UPDATE sync_blacklist
                SET active = 0, updated_by = ?, updated_at = ?
                WHERE target_type = ? AND target_id = ? AND scope_collector_wxid IN ({sc_ph})
                """,
                [f"user:{uid}", now, ttype, tid, *sc_list],
            )
        else:
            conn.execute(
                f"""
                UPDATE sync_blacklist
                SET active = 0, updated_by = ?, updated_at = ?
                WHERE target_type = ? AND target_id = '' AND match_name = ? AND scope_collector_wxid IN ({sc_ph})
                """,
                [f"user:{uid}", now, ttype, mname, *sc_list],
            )
        if tid and ttype == "contact":
            has_active_global = conn.execute(
                "SELECT 1 FROM sync_blacklist WHERE target_type = 'contact' AND target_id = ? AND scope_collector_wxid = '*' AND active = 1 LIMIT 1",
                (tid,),
            ).fetchone()
            if has_active_global is None:
                conn.execute(
                    "DELETE FROM purged_contacts WHERE account_id = ? AND contact_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID, tid),
                )
        resync_created = 0
        if tid and my_cols:
            for cwx in my_cols:
                en = conn.execute(
                    "SELECT 1 FROM collector_accounts WHERE collector_wxid = ? AND enabled = 1",
                    (cwx,),
                ).fetchone()
                if not en:
                    continue
                dup = conn.execute(
                    "SELECT 1 FROM collector_resync_tasks WHERE collector_wxid = ? AND target_id = ? AND status = 'pending'",
                    (cwx, tid),
                ).fetchone()
                if dup is None:
                    conn.execute(
                        """
                        INSERT INTO collector_resync_tasks (task_id, collector_wxid, target_type, target_id, status, created_at)
                        VALUES (?, ?, ?, ?, 'pending', ?)
                        """,
                        (f"rsy_{uuid.uuid4().hex[:12]}", cwx, ttype, tid, now),
                    )
                    resync_created += 1
        ver = _bump_policy_version(conn, now)
    return {"ok": True, "policy_version": ver, "resync_tasks_created": resync_created}



def mask_private_wxid(target_id: str) -> str:
    tid = (target_id or "").strip()
    if not tid:
        return ""
    if tid.endswith("@chatroom"):
        prefix = tid[: -len("@chatroom")]
        if len(prefix) <= 4:
            return "***@chatroom"
        return f"{prefix[:2]}***{prefix[-2:]}@chatroom"
    if tid.lower().startswith("wxid_"):
        rest = tid[5:]
        if len(rest) <= 4:
            return "wxid_***"
        return f"{tid[:5]}{rest[:2]}***{rest[-2:]}"
    if len(tid) <= 4:
        return f"{tid[0]}***" if tid else "***"
    return f"{tid[:2]}***{tid[-2:]}"


def mask_private_label(text: str) -> str:
    s = (text or "").strip()
    if not s:
        return "已脱敏联系人"
    if s.lower().startswith("wxid_") or s.endswith("@chatroom"):
        return mask_private_wxid(s)
    if re.fullmatch(r"[A-Za-z0-9_.-]{8,}", s):
        return mask_private_wxid(s)
    if len(s) == 1:
        return "*"
    if len(s) == 2:
        return f"{s[0]}*"
    return f"{s[0]}**"


def contact_ids_on_collectors(
    conn: sqlite3.Connection,
    account_id: str,
    collector_wxids: set[str] | list[str],
) -> set[str]:
    cols = [c.strip() for c in collector_wxids if c and c.strip()]
    if not cols:
        return set()
    ph = ",".join("?" for _ in cols)
    owned: set[str] = set()
    for r in conn.execute(
        f"SELECT DISTINCT contact_id FROM contact_collector_remarks WHERE collector_wxid IN ({ph})",
        cols,
    ).fetchall():
        if r[0]:
            owned.add(str(r[0]))
    for r in conn.execute(
        f"SELECT DISTINCT peer_contact_id FROM conversations WHERE account_id = ? AND kind = 'private' AND peer_contact_id IS NOT NULL AND collector_wxid IN ({ph})",
        [account_id, *cols],
    ).fetchall():
        if r[0]:
            owned.add(str(r[0]))
    for r in conn.execute(
        f"""
        SELECT DISTINCT m.contact_id
        FROM conversation_collectors cc
        JOIN members m ON m.account_id = cc.account_id AND m.conversation_id = cc.conversation_id
        WHERE cc.account_id = ? AND cc.collector_wxid IN ({ph})
        """,
        [account_id, *cols],
    ).fetchall():
        if r[0]:
            owned.add(str(r[0]))
    try:
        for r in conn.execute(
            f"SELECT DISTINCT sender_id FROM messages WHERE account_id = ? AND sender_id IS NOT NULL AND ingested_by_wxid IN ({ph})",
            [account_id, *cols],
        ).fetchall():
            if r[0]:
                owned.add(str(r[0]))
    except sqlite3.OperationalError:
        pass
    return owned


def _resolve_blacklist_display_name(
    conn: sqlite3.Connection,
    *,
    target_type: str,
    target_id: str,
    match_name: str,
    collector_wxids: list[str] | None = None,
) -> str:
    resolved_name = (match_name or "").strip()
    tid = (target_id or "").strip()
    if not resolved_name and tid:
        if target_type == "group" or tid.endswith("@chatroom"):
            gr = conn.execute(
                "SELECT title FROM conversations WHERE account_id = ? AND conversation_id = ? LIMIT 1",
                (CLOUD_SHARED_ACCOUNT_ID, tid),
            ).fetchone()
            if gr and str(gr["title"] or "").strip():
                resolved_name = str(gr["title"]).strip()
        else:
            cols = [c for c in (collector_wxids or []) if c]
            if cols:
                cph = ",".join("?" for _ in cols)
                cr = conn.execute(
                    f"""
                    SELECT remark, nickname FROM contact_collector_remarks
                    WHERE collector_wxid IN ({cph}) AND contact_id = ?
                    ORDER BY CASE WHEN TRIM(COALESCE(remark, '')) != '' THEN 0 ELSE 1 END, updated_at DESC
                    LIMIT 1
                    """,
                    [*cols, tid],
                ).fetchone()
                if cr:
                    resolved_name = str(cr["remark"] or "").strip() or str(cr["nickname"] or "").strip()
            if not resolved_name:
                ct = conn.execute(
                    "SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id = ? LIMIT 1",
                    (CLOUD_SHARED_ACCOUNT_ID, tid),
                ).fetchone()
                if ct:
                    resolved_name = (
                        str(ct["custom_remark"] or "").strip()
                        or str(ct["remark"] or "").strip()
                        or str(ct["nickname"] or "").strip()
                    )
    return _clean_contact_label(resolved_name, tid)


def list_admin_blacklist_overview(
    conn: sqlite3.Connection,
    admin_user_id: str,
) -> dict[str, Any]:
    adm_uid = (admin_user_id or "").strip()
    ver_row = conn.execute(
        "SELECT int_value FROM cloud_meta WHERE meta_key = 'blacklist_policy_version'"
    ).fetchone()
    policy_version = int(ver_row["int_value"]) if ver_row else 1

    users_by_id: dict[str, dict[str, Any]] = {}
    for ur in conn.execute(
        "SELECT user_id, username, display_name, role, active FROM cloud_users"
    ).fetchall():
        users_by_id[str(ur["user_id"])] = dict(ur)

    cols_by_wxid: dict[str, dict[str, Any]] = {}
    cols_by_uid: dict[str, list[str]] = {}
    for cr in conn.execute(
        "SELECT collector_wxid, display_name, owner_user_id, enabled FROM collector_accounts ORDER BY created_at ASC"
    ).fetchall():
        cwx = str(cr["collector_wxid"])
        cols_by_wxid[cwx] = dict(cr)
        ouid = str(cr["owner_user_id"] or "").strip()
        if ouid:
            cols_by_uid.setdefault(ouid, []).append(cwx)

    rows = conn.execute(
        """
        SELECT b.*,
               (
                   SELECT COUNT(*) FROM collector_resync_tasks r
                   WHERE r.target_id = b.target_id AND b.target_id != '' AND r.status = 'pending'
               ) AS pending_resync_count
        FROM sync_blacklist b
        WHERE b.active = 1
        ORDER BY b.updated_at DESC, b.created_at DESC
        """
    ).fetchall()

    global_items: list[dict[str, Any]] = []
    grouped_raw: dict[str, dict[str, Any]] = {}

    for r in rows:
        d = dict(r)
        scope = str(d.get("scope_collector_wxid") or "*").strip() or "*"
        ttype = str(d.get("target_type") or "contact")
        tid = str(d.get("target_id") or "").strip()
        mname = str(d.get("match_name") or "").strip()

        if scope == "*":
            res_name = _resolve_blacklist_display_name(
                conn,
                target_type=ttype,
                target_id=tid,
                match_name=mname,
            )
            global_items.append(
                {
                    "entry_id": str(d["entry_id"]),
                    "target_type": ttype,
                    "target_id": tid,
                    "match_name": mname,
                    "resolved_name": res_name or tid or mname,
                    "reason": str(d.get("reason") or ""),
                    "updated_by": str(d.get("updated_by") or ""),
                    "updated_at": str(d.get("updated_at") or ""),
                    "pending_resync_count": int(d.get("pending_resync_count") or 0),
                    "masked": False,
                    "can_remove": True,
                }
            )
            continue

        owner_uid = ""
        if scope.startswith("user:"):
            cand_uid = scope[len("user:") :].strip()
            if cand_uid in users_by_id:
                owner_uid = cand_uid
        elif scope in cols_by_wxid:
            cand_uid = str(cols_by_wxid[scope].get("owner_user_id") or "").strip()
            if cand_uid in users_by_id:
                owner_uid = cand_uid

        if owner_uid:
            uinfo = users_by_id[owner_uid]
            acc_key = f"user:{owner_uid}"
            acc_name = str(uinfo.get("display_name") or uinfo.get("username") or owner_uid).strip()
            acc_username = str(uinfo.get("username") or "").strip()
            is_self = bool(adm_uid and owner_uid == adm_uid)
            seat_labels = [
                str(cols_by_wxid[cwx].get("display_name") or cwx)
                for cwx in cols_by_uid.get(owner_uid, [])
                if cwx in cols_by_wxid
            ]
            member_cols = cols_by_uid.get(owner_uid, [])
        else:
            acc_key = "former_or_unbound"
            acc_name = "历史/已解绑账号"
            acc_username = ""
            is_self = False
            seat_labels = []
            member_cols = []

        grp = grouped_raw.setdefault(
            acc_key,
            {
                "account_key": acc_key,
                "account_name": acc_name,
                "username": acc_username,
                "collector_labels": seat_labels,
                "is_self": is_self,
                "can_remove": is_self,
                "_seen_keys": set(),
                "items": [],
            },
        )
        dedup_key = (ttype, tid) if tid else (ttype, "", mname.lower())
        if dedup_key in grp["_seen_keys"]:
            continue
        grp["_seen_keys"].add(dedup_key)

        raw_res_name = _resolve_blacklist_display_name(
            conn,
            target_type=ttype,
            target_id=tid,
            match_name=mname,
            collector_wxids=member_cols,
        )
        if is_self:
            grp["items"].append(
                {
                    "entry_id": str(d["entry_id"]),
                    "target_type": ttype,
                    "target_id": tid,
                    "match_name": mname,
                    "resolved_name": raw_res_name or tid or mname,
                    "reason": str(d.get("reason") or ""),
                    "updated_at": str(d.get("updated_at") or ""),
                    "masked": False,
                    "can_remove": True,
                }
            )
        else:
            masked_lbl = mask_private_label(raw_res_name or mname or tid)
            masked_tid = mask_private_wxid(tid)
            grp["items"].append(
                {
                    "entry_id": str(d["entry_id"]),
                    "target_type": ttype,
                    "target_id": masked_tid,
                    "match_name": masked_lbl,
                    "resolved_name": masked_lbl,
                    "reason": "personal_privacy",
                    "updated_at": str(d.get("updated_at") or ""),
                    "masked": True,
                    "can_remove": False,
                }
            )

    account_groups: list[dict[str, Any]] = []
    for grp in grouped_raw.values():
        grp.pop("_seen_keys", None)
        grp["item_count"] = len(grp["items"])
        account_groups.append(grp)

    account_groups.sort(
        key=lambda g: (
            0 if g["is_self"] else (2 if g["account_key"] == "former_or_unbound" else 1),
            g["account_name"],
        )
    )
    return {
        "policy_version": policy_version,
        "global_items": global_items,
        "account_groups": account_groups,
    }
