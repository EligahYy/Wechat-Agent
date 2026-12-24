"""Offline, whole-file SQLite promotion from a single-operator macOS `archive.sqlite3` into Cloud Server Edition (`cloud_shared`)."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import platform
import sqlite3
import tempfile
from typing import Any
from urllib.parse import quote, unquote

from ..storage.db import migrate, open_db, open_existing_db
from ..v2.company_links import atomic_transaction
from ..v2.memory_ledger import bootstrap_company_memory_doc, normalize_topic_key
from ..config import Settings
from ..v2.privacy_purge import CONFIRM_PURGE_PHRASE, purge_contacts
from .auth import ensure_cloud_bootstrap
from .regions import CLOUD_SHARED_ACCOUNT_ID, RegionCode


def default_local_edition_db_path() -> Path:
    if platform.system() == "Darwin":
        return Path.home() / "Library/Application Support/Wechat-Agent/archive.sqlite3"
    return Path.home() / ".local/share/Wechat-Agent/archive.sqlite3"


def _adapt_keys(conn: sqlite3.Connection, wxid: str) -> None:
    """Change keys in place, including historical FK rows. Leave raw source payloads untouched."""
    private = {r[0] for r in conn.execute("SELECT conversation_id FROM conversations WHERE kind='private'")}
    if any(cid.startswith("priv:") for cid in private):
        raise ValueError("already_scoped_archive")

    def conversation(cid):
        return f"priv:{wxid}:{cid}" if cid in private else cid

    def message(mid):
        if not isinstance(mid, str) or not mid.startswith("wx-cli:"):
            return mid
        peer, sep, sid = mid[7:].rpartition(":")
        if not sep:
            return mid
        peer = unquote(peer)
        key = conversation(peer) if peer in private else quote(peer, safe="")
        if sid.startswith("-") and sid[1:].isdigit():
            sid = str(int(sid) % (1 << 64))
        return f"wx-cli:{key}:{sid}"

    def evidence(value):
        if not value or "wx-cli:" not in value:
            return value
        refs = json.loads(value)
        if not isinstance(refs, list):
            return value
        return json.dumps([message(mid) for mid in refs], ensure_ascii=False)

    def memory(value):
        # Schema 43 may already have built this ledger from the local shipment/todo keys.
        if not value or "wx-cli:" not in value:
            return value

        def remap(obj):
            for key in ("evidence_msg_id", "name_evidence_msg_id"):
                if key in obj:
                    obj[key] = message(obj[key])
            return obj

        return json.dumps(json.loads(value, object_hook=remap), ensure_ascii=False)

    conn.create_function("cloud_memory", 1, memory)
    conn.create_function("cloud_conversation", 1, conversation)
    conn.create_function("cloud_message", 1, message)
    conn.create_function("cloud_evidence", 1, evidence)
    conn.execute("""UPDATE conversations SET collector_wxid=?,
                 peer_contact_id=CASE WHEN kind='private' THEN conversation_id END""", (wxid,))
    # One pass per account-scoped table. FK validation is deferred until all keys agree.
    columns = {
        "conversation_id": "cloud_conversation", "shared_conversation_id": "cloud_conversation",
        "message_id": "cloud_message", "reply_to": "cloud_message", "last_message_id": "cloud_message",
        "last_scanned_msg_id": "cloud_message", "last_analyzed_msg_id": "cloud_message",
        "name_evidence_msg_id": "cloud_message", "evidence_msg_id": "cloud_message",
        "evidence_msg_ids": "cloud_evidence", "memory_doc_json": "cloud_memory",
    }
    for table, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        if not table.isidentifier():
            continue
        names = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        if "account_id" not in names:
            continue
        sets = ["account_id=:shared"]
        if table == "messages":
            sets.append("ingested_by_wxid=:wxid")
        sets.extend(f"{col}={fn}({col})" for col, fn in columns.items() if col in names)
        conn.execute(f'UPDATE "{table}" SET {", ".join(sets)} WHERE account_id=:wxid',
                     {"shared": CLOUD_SHARED_ACCOUNT_ID, "wxid": wxid})


def _promote(conn: sqlite3.Connection, account: str, owner: str | None,
             region: RegionCode, settings: Settings | None) -> dict[str, Any]:
    rows = conn.execute("SELECT account_id, display_name FROM accounts").fetchall()
    if len(rows) != 1 or rows[0][0] == CLOUD_SHARED_ACCOUNT_ID:
        raise ValueError("expected_single_local_account")
    wxid, display = rows[0]
    if account and account != wxid:
        raise ValueError("source_account_mismatch")
    for table in ("cloud_users", "collector_accounts", "sync_blacklist"):
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError("expected_local_archive")
    purged = [r[0] for r in conn.execute("SELECT contact_id FROM purged_contacts WHERE account_id=?", (wxid,))]
    if purged:
        purge_contacts(conn, wxid, purged, confirm_phrase=CONFIRM_PURGE_PHRASE)
    tables = ("contacts", "conversations", "messages", "companies", "company_contacts", "company_shops",
              "company_shipments", "company_todos", "company_logs", "message_revisions", "conversation_watermarks")
    counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
    conn.execute("PRAGMA defer_foreign_keys=ON")
    _adapt_keys(conn, wxid)
    if settings:
        ensure_cloud_bootstrap(conn, settings)
        admin = conn.execute("SELECT user_id FROM cloud_users WHERE role='admin' AND active=1").fetchone()
        if not admin:
            raise ValueError("cloud_admin_required_for_base")
        owner = admin[0]
    elif owner:
        conn.execute("""INSERT INTO cloud_users(user_id,username,display_name,password_hash,active)
                        VALUES(?,?,?,'bootstrap_pending',0)""", (owner, owner, display or wxid))
    conn.execute("""INSERT INTO collector_accounts(collector_wxid,display_name,owner_user_id,default_region)
                    VALUES(?,?,?,?)""", (wxid, display or wxid, owner, region))
    conn.execute("""UPDATE contacts SET is_self=0,role='platform',role_locked=1
                    WHERE is_self=1 OR contact_id=?""", (wxid,))
    conn.execute("""INSERT INTO contact_collector_remarks(collector_wxid,contact_id,remark,nickname)
                    SELECT ?,contact_id,coalesce(remark,''),coalesce(nickname,'') FROM contacts""", (wxid,))
    conn.execute("""INSERT INTO conversation_collectors(account_id,conversation_id,collector_wxid)
                    SELECT account_id,conversation_id,? FROM conversations""", (wxid,))
    if purged:
        conn.execute("""INSERT INTO sync_blacklist(entry_id,target_type,target_id,scope_collector_wxid,reason)
                        SELECT 'bl_'||hex(randomblob(12)),'contact',contact_id,?,'单机版隔离对象'
                        FROM purged_contacts""", (f"user:{owner}" if owner else wxid,))
        conn.execute("UPDATE cloud_meta SET int_value=int_value+1 WHERE meta_key='blacklist_policy_version'")
    conn.execute("UPDATE companies SET owner_user_id=?,region=?", (owner,region))
    for table in ("company_contacts", "company_shops"):
        conn.execute(f"UPDATE {table} SET region=?", (region,))
    for tid, kind, title in conn.execute("SELECT todo_id,kind,title FROM company_todos WHERE topic_key=''"):
        conn.execute("UPDATE company_todos SET topic_key=? WHERE todo_id=?",
                     (normalize_topic_key("", fallback_kind=kind, fallback_title=title), tid))
    from ..v2.companies_service import repair_inverted_provider_ai_todos, repair_xml_polluted_contacts_and_messages

    repair_xml_polluted_contacts_and_messages(conn)
    repair_inverted_provider_ai_todos(conn)
    max_ing_seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(ingest_seq), 0) FROM messages WHERE account_id=?",
            (CLOUD_SHARED_ACCOUNT_ID,),
        ).fetchone()[0]
    )
    if max_ing_seq > 0:
        conn.execute(
            "UPDATE companies SET last_analyzed_ingest_seq=? WHERE account_id=? AND last_analyzed_at IS NOT NULL",
            (max_ing_seq, CLOUD_SHARED_ACCOUNT_ID),
        )
        conn.execute(
            """
            UPDATE conversation_watermarks
            SET last_scanned_ingest_seq = COALESCE(
                (
                    SELECT m.ingest_seq FROM messages m
                    WHERE m.account_id = conversation_watermarks.account_id
                      AND m.message_id = conversation_watermarks.last_scanned_msg_id
                ),
                0
            )
            WHERE account_id = ? AND last_scanned_msg_id IS NOT NULL
            """,
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
    empty_mem_coids = [r[0] for r in conn.execute("SELECT company_id FROM companies WHERE memory_doc_json='{}'").fetchall()]
    fast_bulk = len(empty_mem_coids) > 30
    for coid in empty_mem_coids:
        bootstrap_company_memory_doc(conn, CLOUD_SHARED_ACCOUNT_ID, coid, mine_history=not fast_bulk)
    counts["message_revisions"] = conn.execute(
        "SELECT count(*) FROM message_revisions WHERE account_id=?",
        (CLOUD_SHARED_ACCOUNT_ID,),
    ).fetchone()[0]
    for table, count in counts.items():
        if conn.execute(f"SELECT count(*) FROM {table} WHERE account_id=?", (CLOUD_SHARED_ACCOUNT_ID,)).fetchone()[0] != count:
            raise ValueError(f"base_count_mismatch:{table}")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("base_foreign_key_check_failed")
    # XML sanitization already ran above; skip destructive cross-region heuristic repairs on curated baseline.
    conn.execute("""INSERT OR REPLACE INTO cloud_meta(meta_key,int_value)
                    VALUES ('initial_local_seed_done',1),('startup_repairs_v215',1)""")
    return {"source_account_id": wxid, "blacklist_imported": len(purged),
            **{f"{key}_imported": count for key, count in counts.items()}}


def seed_cloud_from_local_sqlite(
    local_db_path: Path, cloud_db_path: Path, *, source_account_id: str = "",
    owner_user_id: str | None = None, region: RegionCode = "eu", settings: Settings | None = None,
) -> dict[str, Any]:
    """Publish one upgraded snapshot atomically. Never merge into or replace an existing file."""
    source = Path(local_db_path).expanduser()
    target = Path(cloud_db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if any(os.path.lexists(str(target) + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError("cloud_database_already_exists")
    if region not in ("eu", "us"):
        raise ValueError("invalid_base_region")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".base-") as tmp:
        snapshot = Path(tmp) / "archive.sqlite3"
        snapshot.touch(mode=0o600)
        with closing(open_existing_db(source, readonly=True)) as src, closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst)
        with closing(open_db(snapshot)) as conn:
            migrate(conn)
            acc_rows = conn.execute("SELECT account_id FROM accounts").fetchall()
            if len(acc_rows) == 1 and acc_rows[0][0] != CLOUD_SHARED_ACCOUNT_ID:
                pre_purged = [r[0] for r in conn.execute("SELECT contact_id FROM purged_contacts WHERE account_id=?", (acc_rows[0][0],))]
                if pre_purged:
                    purge_contacts(conn, acc_rows[0][0], pre_purged, confirm_phrase=CONFIRM_PURGE_PHRASE)
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                with atomic_transaction(conn):
                    result = _promote(conn, source_account_id, owner_user_id, region, settings)
            finally:
                conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("base_foreign_key_check_failed")
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("base_quick_check_failed")
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("snapshot_busy")
        os.link(snapshot, target)
    return result


def auto_seed_cloud_on_first_boot(
    cloud_db_path: Path, *, settings: Settings | None = None, data_dir: Path | None = None, region: str = "",
) -> dict[str, Any] | None:
    explicit = os.getenv("CRM_INIT_SEED_DB", "").strip()
    source = Path(explicit).expanduser() if explicit else (data_dir or cloud_db_path.parent) / "init_seed.sqlite3"
    if cloud_db_path.exists():
        if source.is_file() and source.samefile(cloud_db_path):
            raise ValueError("local_db_same_as_cloud_db")
        # Cloud and desktop can otherwise resolve to the same default data directory on macOS.
        # Detect a desktop archive before migrate() or bootstrap can write to it.
        with closing(open_existing_db(cloud_db_path, readonly=True)) as current:
            if current.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone():
                ids = {r[0] for r in current.execute("SELECT account_id FROM accounts")}
                if ids and CLOUD_SHARED_ACCOUNT_ID not in ids:
                    raise ValueError("单机库不能直接作为云端写入目录。请另设 WECHAT_AGENT_DATA_DIR，"
                                     "用 CRM_INIT_SEED_DB 指向原 archive.sqlite3。")
        return None
    if not explicit and not source.exists():
        return None
    if not explicit and source.with_suffix(".sqlite3.done").exists():
        raise FileExistsError("base_snapshot_already_used")
    stats = seed_cloud_from_local_sqlite(
        source, cloud_db_path, settings=settings, region=region or os.getenv("CRM_INIT_SEED_REGION") or "eu",
    )
    if not explicit:
        done = source.with_suffix(".sqlite3.done")
        source.rename(done)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed Cloud CRM SQLite from a local macOS archive.sqlite3")
    parser.add_argument(
        "--local-db",
        type=Path,
        default=default_local_edition_db_path(),
        help="Path to local archive.sqlite3 (defaults to ~/Library/Application Support/Wechat-Agent/archive.sqlite3 on macOS)",
    )
    parser.add_argument("--cloud-db", type=Path, required=True, help="Path to target cloud archive.sqlite3")
    parser.add_argument("--source-account", default="", help="Local WeChat wxid account_id to import (auto-detected if omitted)")
    parser.add_argument("--owner-user-id", default="", help="Target cloud user_id to assign imported companies")
    parser.add_argument("--region", choices=["eu", "us"], default="eu", help="Target region ('eu' or 'us')")
    args = parser.parse_args(argv)
    stats = seed_cloud_from_local_sqlite(
        args.local_db,
        args.cloud_db,
        source_account_id=args.source_account,
        owner_user_id=args.owner_user_id or None,
        region=args.region,
    )
    print(stats)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
