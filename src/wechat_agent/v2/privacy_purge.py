"""Permanent contact purge ('确认永久移除'): physical SQLite + FTS5 + attachment cache wipe and wx-cli blocklist."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from .company_links import atomic_transaction, detach_contact_from_company_on_non_merchant

CONFIRM_PURGE_PHRASE = "确认永久移除"

# Non-FK or loosely coupled tables carrying (account_id, contact_id) rows
_CONTACT_SCOPED_TABLES = (
    "merchant_todos",
    "follow_up_logs",
    "merchant_demand_entries",
    "merchant_cards",
    "business_scope_overrides",
    "business_scope_reviews",
    "business_scope_runs",
    "contact_name_evidence",
    "members",
    "context_snapshots",
    "model_calls",
    "contact_profiles",
    "profile_publications",
    "profile_revisions",
    "manual_profiles",
    "history_checkpoints",
    "history_runs",
    "analysis_items",
    "customer_fact_ledger",
    "fact_conflicts",
    "contact_conversation_exclusions",
    "agent_receipts",
    "agent_work",
    "agent_outcomes",
    "agent_runs",
    "agent_attempts",
    "agent_field_changes",
)

# Tables carrying (account_id, conversation_id) rows for private 1:1 conversations
_CONVERSATION_SCOPED_TABLES = (
    "source_issues",
    "sync_cursors",
    "sync_leases",
    "sync_attempts",
    "conversation_names",
    "contact_name_evidence",
    "members",
    "archive_changes",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def mask_contact_id(contact_id: str) -> str:
    """Return a privacy-masked identifier for UI display (e.g. wxid_ab***3456)."""
    raw = (contact_id or "").strip()
    if len(raw) <= 4:
        return f"{raw[:1]}***"
    if len(raw) <= 9:
        return f"{raw[:2]}***{raw[-2:]}"
    prefix_len = 7 if raw.startswith("wxid_") and len(raw) >= 12 else 4
    return f"{raw[:prefix_len]}***{raw[-4:]}"


def load_purged_contact_ids(conn: sqlite3.Connection, account_id: str) -> set[str]:
    """Return permanently purged contact_ids for account_id (empty set if table absent)."""
    if not account_id:
        return set()
    try:
        rows = conn.execute(
            "SELECT contact_id FROM purged_contacts WHERE account_id = ?",
            (account_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {row[0] for row in rows if row[0]}


def list_purged_contacts(conn: sqlite3.Connection, account_id: str) -> list[dict]:
    """Return purged blocklist entries sorted newest first with masked display IDs."""
    if not account_id:
        return []
    try:
        rows = conn.execute(
            """
            SELECT contact_id, purged_at
            FROM purged_contacts
            WHERE account_id = ?
            ORDER BY purged_at DESC, contact_id ASC
            """,
            (account_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "contact_id": row["contact_id"],
            "masked_id": mask_contact_id(row["contact_id"]),
            "purged_at": row["purged_at"],
        }
        for row in rows
        if row["contact_id"]
    ]


def restore_purged_contact(conn: sqlite3.Connection, account_id: str, contact_id: str) -> bool:
    """Remove a contact_id from purged_contacts so future wx-cli syncs may re-admit them."""
    cid = (contact_id or "").strip()
    if not account_id or not cid:
        return False
    with atomic_transaction(conn):
        cur = conn.execute(
            "DELETE FROM purged_contacts WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        )
    return bool(cur.rowcount and cur.rowcount > 0)


def _unlink_cached_attachments(data_dir: Path | None, stored_paths: list[str]) -> None:
    if data_dir is None or not stored_paths:
        return
    try:
        root = (Path(data_dir).resolve() / "attachments")
        if not root.is_dir():
            return
    except OSError:
        return
    for raw_path in set(stored_paths):
        if not raw_path:
            continue
        try:
            candidate = Path(raw_path)
            full = candidate if candidate.is_absolute() else (root / candidate)
            if full.is_symlink():
                continue
            resolved = full.resolve()
            resolved.relative_to(root)
            if resolved.is_file():
                resolved.unlink(missing_ok=True)
        except (OSError, ValueError):
            continue


def purge_contacts(
    conn: sqlite3.Connection,
    account_id: str,
    contact_ids: Sequence[str],
    *,
    confirm_phrase: str,
    now: str | None = None,
    data_dir: Path | None = None,
) -> dict:
    """Atomically erase private chats, FTS index entries, cards, cached attachments, and contact rows."""
    if (confirm_phrase or "").strip() != CONFIRM_PURGE_PHRASE:
        raise ValueError("confirm_phrase_mismatch")

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in contact_ids or ():
        cid = (raw or "").strip()
        if not cid or cid in seen:
            continue
        if cid == account_id or cid.endswith("@chatroom"):
            raise ValueError("invalid_purge_target")
        seen.add(cid)
        cleaned.append(cid)

    if not cleaned:
        raise ValueError("empty_purge_targets")

    ts = now or _utc_now()
    promoted_primary_ids: list[str] = []
    cached_attachment_paths: list[str] = []

    with atomic_transaction(conn):
        self_rows = conn.execute(
            f"SELECT contact_id FROM contacts WHERE account_id = ? AND is_self = 1 AND contact_id IN ({','.join('?' for _ in cleaned)})",
            (account_id, *cleaned),
        ).fetchall()
        if self_rows:
            raise ValueError("invalid_purge_target")

        tables = _existing_tables(conn)

        # Discover any additional FK tables referencing contacts or conversations dynamically
        dynamic_contact_fks: list[tuple[str, str]] = []
        dynamic_conv_fks: list[tuple[str, str]] = []
        for tbl in sorted(tables):
            if tbl in {"contacts", "conversations", "messages", "message_revisions", "attachments", "purged_contacts"}:
                continue
            cols = _table_columns(conn, tbl)
            if "account_id" not in cols:
                continue
            for fk in conn.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall():
                ref_table, from_col, to_col = fk[2], fk[3], fk[4]
                if ref_table == "contacts" and to_col == "contact_id" and from_col in cols:
                    dynamic_contact_fks.append((tbl, from_col))
                elif ref_table == "conversations" and to_col == "conversation_id" and from_col in cols:
                    dynamic_conv_fks.append((tbl, from_col))

        for cid in cleaned:
            # 1. Detach from company_contacts (Schema 39) & legacy merchant_company_links so surviving members promote cleanly
            if "companies" in tables and "company_contacts" in tables:
                from .companies_service import handle_purged_contact_in_companies
                promoted_co = handle_purged_contact_in_companies(conn, account_id, cid, now=ts)
                if promoted_co and promoted_co not in cleaned and promoted_co not in promoted_primary_ids:
                    promoted_primary_ids.append(promoted_co)
            if "merchant_company_links" in tables:
                promoted = detach_contact_from_company_on_non_merchant(conn, account_id, cid, now=ts)
                if promoted and promoted not in cleaned and promoted not in promoted_primary_ids:
                    promoted_primary_ids.append(promoted)

            # 2. Wipe private 1:1 conversation (conversation_id == cid) and all child rows + FTS5 entries
            if "messages" in tables:
                if "attachments" in tables:
                    for ar in conn.execute(
                        """
                        SELECT local_path FROM attachments
                        WHERE account_id = ?
                          AND local_path IS NOT NULL AND local_path != ''
                          AND message_id IN (
                              SELECT message_id FROM messages WHERE account_id = ? AND conversation_id = ?
                          )
                        """,
                        (account_id, account_id, cid),
                    ).fetchall():
                        cached_attachment_paths.append(ar[0])
                    conn.execute(
                        """
                        DELETE FROM attachments
                        WHERE account_id = ?
                          AND message_id IN (
                              SELECT message_id FROM messages WHERE account_id = ? AND conversation_id = ?
                          )
                        """,
                        (account_id, account_id, cid),
                    )
                if "message_revisions" in tables:
                    conn.execute(
                        """
                        DELETE FROM message_revisions
                        WHERE account_id = ?
                          AND message_id IN (
                              SELECT message_id FROM messages WHERE account_id = ? AND conversation_id = ?
                          )
                        """,
                        (account_id, account_id, cid),
                    )
                # Deleting from messages fires messages_search_delete to purge FTS5 index
                conn.execute(
                    "DELETE FROM messages WHERE account_id = ? AND conversation_id = ?",
                    (account_id, cid),
                )

            for conv_tbl in _CONVERSATION_SCOPED_TABLES:
                if conv_tbl in tables and "conversation_id" in _table_columns(conn, conv_tbl):
                    conn.execute(
                        f'DELETE FROM "{conv_tbl}" WHERE account_id = ? AND conversation_id = ?',
                        (account_id, cid),
                    )
            for conv_tbl, col in dynamic_conv_fks:
                conn.execute(
                    f'DELETE FROM "{conv_tbl}" WHERE account_id = ? AND "{col}" = ?',
                    (account_id, cid),
                )
            if "conversations" in tables:
                conn.execute(
                    "DELETE FROM conversations WHERE account_id = ? AND conversation_id = ? AND kind != 'group'",
                    (account_id, cid),
                )

            # 3. Physically delete any messages/revisions authored by this purged contact in shared group chats
            if "messages" in tables:
                authored_msg_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT message_id FROM messages WHERE account_id = ? AND sender_id = ?",
                        (account_id, cid),
                    ).fetchall()
                ]
                if authored_msg_ids:
                    ph = ",".join("?" for _ in authored_msg_ids)
                    if "attachments" in tables:
                        for ar in conn.execute(
                            f"SELECT local_path FROM attachments WHERE account_id = ? AND local_path IS NOT NULL AND local_path != '' AND message_id IN ({ph})",
                            (account_id, *authored_msg_ids),
                        ).fetchall():
                            cached_attachment_paths.append(ar[0])
                        conn.execute(
                            f"DELETE FROM attachments WHERE account_id = ? AND message_id IN ({ph})",
                            (account_id, *authored_msg_ids),
                        )
                    if "message_revisions" in tables:
                        conn.execute(
                            f"DELETE FROM message_revisions WHERE account_id = ? AND message_id IN ({ph})",
                            (account_id, *authored_msg_ids),
                        )
                    conn.execute(
                        f"DELETE FROM messages WHERE account_id = ? AND message_id IN ({ph})",
                        (account_id, *authored_msg_ids),
                    )
                    if "archive_changes" in tables:
                        conn.execute(
                            f"DELETE FROM archive_changes WHERE account_id = ? AND message_id IN ({ph})",
                            (account_id, *authored_msg_ids),
                        )
            if "message_revisions" in tables:
                conn.execute(
                    "DELETE FROM message_revisions WHERE account_id = ? AND sender_id = ?",
                    (account_id, cid),
                )

            # 4. Delete all remaining contact-scoped rows across V2 and legacy tables
            for c_tbl in _CONTACT_SCOPED_TABLES:
                if c_tbl in tables and "contact_id" in _table_columns(conn, c_tbl):
                    conn.execute(
                        f'DELETE FROM "{c_tbl}" WHERE account_id = ? AND contact_id = ?',
                        (account_id, cid),
                    )
            for c_tbl, col in dynamic_contact_fks:
                conn.execute(
                    f'DELETE FROM "{c_tbl}" WHERE account_id = ? AND "{col}" = ?',
                    (account_id, cid),
                )

            if "contacts" in tables:
                conn.execute(
                    "DELETE FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                    (account_id, cid),
                )

            # 5. Persist permanent tombstone so wx-cli sync & repository never pull or store this contact again
            conn.execute(
                """
                INSERT INTO purged_contacts(account_id, contact_id, purged_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id, contact_id) DO UPDATE SET purged_at = excluded.purged_at
                """,
                (account_id, cid, ts),
            )

    _unlink_cached_attachments(data_dir, cached_attachment_paths)
    return {
        "purged_count": len(cleaned),
        "purged_contact_ids": cleaned,
        "promoted_primary_ids": promoted_primary_ids,
    }
