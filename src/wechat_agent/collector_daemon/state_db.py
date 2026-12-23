"""Local SQLite cursor & cached blacklist store on each colleague's Mac collector."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class ConversationCursor:
    conversation_id: str
    last_offset: int
    last_sort_seq: int
    last_create_time: int
    last_server_id: int


class CollectorStateDB:
    """Lightweight SQLite store persisting per-conversation wx-cli offsets and cloud blacklist policy."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS collector_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_cursors (
                    conversation_id TEXT PRIMARY KEY,
                    last_offset INTEGER NOT NULL DEFAULT 0,
                    last_sort_seq INTEGER NOT NULL DEFAULT 0,
                    last_create_time INTEGER NOT NULL DEFAULT 0,
                    last_server_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cached_blacklist (
                    entry_id TEXT PRIMARY KEY,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL DEFAULT '',
                    match_name TEXT NOT NULL DEFAULT ''
                );
                """
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM collector_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO collector_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def get_cursor(self, conversation_id: str) -> ConversationCursor | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversation_cursors WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                return None
            return ConversationCursor(
                conversation_id=str(row["conversation_id"]),
                last_offset=int(row["last_offset"]),
                last_sort_seq=int(row["last_sort_seq"]),
                last_create_time=int(row["last_create_time"]),
                last_server_id=int(row["last_server_id"]) % (1 << 64),
            )

    def save_cursor(
        self,
        conversation_id: str,
        *,
        last_offset: int,
        last_sort_seq: int,
        last_create_time: int,
        last_server_id: int,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversation_cursors (
                    conversation_id, last_offset, last_sort_seq, last_create_time, last_server_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    last_offset = excluded.last_offset,
                    last_sort_seq = excluded.last_sort_seq,
                    last_create_time = excluded.last_create_time,
                    last_server_id = excluded.last_server_id,
                    updated_at = excluded.updated_at
                """,
                (
                    conversation_id,
                    int(last_offset),
                    int(last_sort_seq),
                    int(last_create_time),
                    # Preserve all 64 bits in existing SQLite INTEGER columns.
                    last_server_id if last_server_id < 1 << 63 else last_server_id - (1 << 64),
                    now,
                ),
            )

    def start_resync(self, task_id: str, target: str) -> None:
        """Reset only once. Retries after network or acknowledgement errors resume saved pages."""
        with self._connect() as conn:
            first = conn.execute(
                "INSERT OR IGNORE INTO collector_meta(key,value) VALUES(?,?)",
                (f"resync:{task_id}", target),
            ).rowcount
            if first:
                if target == "*":
                    conn.execute("DELETE FROM conversation_cursors")
                else:
                    conn.execute("DELETE FROM conversation_cursors WHERE conversation_id=?", (target,))

    def reset_conversation_cursor(self, target_id: str) -> None:
        tid = (target_id or "").strip()
        if not tid:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM conversation_cursors WHERE conversation_id = ?", (tid,))

    def reset_all_cursors(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM conversation_cursors")

    def replace_blacklist(self, policy_version: int, entries: list[dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM cached_blacklist")
            for idx, item in enumerate(entries or []):
                eid = str(item.get("entry_id") or f"bl_{idx}")
                ttype = "group" if str(item.get("target_type") or "") == "group" else "contact"
                tid = str(item.get("target_id") or "").strip()
                mname = str(item.get("match_name") or "").strip()
                conn.execute(
                    """
                    INSERT INTO cached_blacklist (entry_id, target_type, target_id, match_name)
                    VALUES (?, ?, ?, ?)
                    """,
                    (eid, ttype, tid, mname),
                )
            conn.execute(
                """
                INSERT INTO collector_meta (key, value) VALUES ('policy_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(int(policy_version)),),
            )

    def load_blacklist_sets(self) -> tuple[set[str], set[str], set[str]]:
        contacts: set[str] = set()
        groups: set[str] = set()
        names: set[str] = set()
        with self._connect() as conn:
            for row in conn.execute("SELECT target_type, target_id, match_name FROM cached_blacklist"):
                tid = str(row["target_id"] or "").strip()
                mname = str(row["match_name"] or "").strip().lower()
                if tid:
                    if row["target_type"] == "group":
                        groups.add(tid)
                    else:
                        contacts.add(tid)
                elif mname:
                    names.add(mname)
        return contacts, groups, names
