"""Account-wide activity derivation: authors and direct relationships, never group heat."""
from datetime import datetime, timezone
import hashlib
import json

# In-process cache keyed by (db_file, account_id) -> (generation, activity_dict).
# Only used for file-backed SQLite databases (never ':memory:').
_ACTIVITY_CACHE: dict[tuple[str, str], tuple[str, dict]] = {}


def instant(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError, TypeError, AttributeError):
        return None


def _db_file_key(conn) -> str:
    try:
        for row in conn.execute("PRAGMA database_list"):
            if row[1] == "main":
                return row[2] or ""
    except Exception:
        return ""
    return ""


def _compute_generation(conn, account, self_ids, rooms, members):
    msg_summary = conn.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(revision), 0),
               COALESCE(MIN(message_id), ''), COALESCE(MAX(message_id), ''),
               COALESCE(MAX(sent_at), '')
        FROM messages
        WHERE account_id = ?
        """,
        (account,),
    ).fetchone()
    coverage = [
        tuple(row)
        for row in conn.execute(
            "SELECT conversation_id,complete,gaps_json FROM sync_cursors WHERE account_id=? ORDER BY conversation_id",
            (account,),
        )
    ]
    issues = [
        tuple(row)
        for row in conn.execute(
            "SELECT conversation_id,code,resolved FROM source_issues WHERE account_id=? ORDER BY conversation_id,code,resolved",
            (account,),
        )
    ]
    payload = [
        "v2",
        list(msg_summary) if msg_summary else [0, 0, "", "", ""],
        sorted((room, sorted(ids)) for room, ids in members.items()),
        sorted(rooms.items()),
        coverage,
        issues,
        sorted(self_ids),
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def derive_activity(conn, account):
    people = {
        row["contact_id"]: dict(row)
        for row in conn.execute("SELECT * FROM contacts WHERE account_id=?", (account,))
    }
    self_ids = {key for key, row in people.items() if row["is_self"]} | {account}
    rooms = {
        row["conversation_id"]: row["kind"]
        for row in conn.execute("SELECT conversation_id,kind FROM conversations WHERE account_id=?", (account,))
    }
    members: dict[str, set[str]] = {}
    for row in conn.execute("SELECT conversation_id,contact_id FROM members WHERE account_id=?", (account,)):
        members.setdefault(row[0], set()).add(row[1])

    generation = _compute_generation(conn, account, self_ids, rooms, members)
    db_file = _db_file_key(conn)
    if db_file:
        cached = _ACTIVITY_CACHE.get((db_file, account))
        if cached and cached[0] == generation:
            return people, cached[1], generation

    saved = conn.execute(
        "SELECT generation FROM scope_activity_generation WHERE account_id=?",
        (account,),
    ).fetchone()
    if saved and saved[0] == generation:
        activity = {
            row["contact_id"]: json.loads(row["value_json"])
            for row in conn.execute("SELECT contact_id, value_json FROM contact_activity WHERE account_id=?", (account,))
        }
        if db_file:
            _ACTIVITY_CACHE[(db_file, account)] = (generation, activity)
        return people, activity, generation

    rows = conn.execute(
        """
        SELECT message_id, conversation_id, sender_id, sent_at, reply_to, revision, kind
        FROM messages
        WHERE account_id = ? AND kind NOT IN ('system', 'revoke')
        """,
        (account,),
    ).fetchall()

    activity = {key: {"private": [], "direct": [], "group": []} for key in people}
    originals = {row[0]: row for row in rows}
    private_peer_by_room: dict[str, str] = {}
    for room, kind in rooms.items():
        if kind == "private":
            peers = members.get(room, set()) - self_ids
            if len(peers) == 1:
                private_peer_by_room[room] = next(iter(peers))

    for row in rows:
        mid, room, sender, sent_at, reply_to, revision, _kind = row
        if instant(sent_at) is None:
            continue
        kind = rooms.get(room)
        evidence = {
            "message_id": mid,
            "revision": revision,
            "sent_at": sent_at,
            "conversation_id": room,
        }
        if kind == "private":
            peer = private_peer_by_room.get(room)
            if peer and (sender == peer or sender in self_ids) and peer in activity:
                activity[peer]["private"].append(evidence)
        elif kind == "group":
            if sender in activity and sender not in self_ids:
                activity[sender]["group"].append(evidence)
            if reply_to:
                original = originals.get(reply_to)
                if not original or original[1] != room:
                    continue
                target = original[2]
                peer = target if sender in self_ids else sender if target in self_ids else None
                if peer in activity and peer not in self_ids:
                    activity[peer]["direct"].append(evidence)

    if db_file:
        _ACTIVITY_CACHE[(db_file, account)] = (generation, activity)
    return people, activity, generation


def refresh_activity(conn, account):
    from ..source.repository import transaction

    people, activity, generation = derive_activity(conn, account)
    saved = conn.execute(
        "SELECT generation FROM scope_activity_generation WHERE account_id=?",
        (account,),
    ).fetchone()
    if saved and saved[0] == generation:
        existing_cnt = conn.execute(
            "SELECT COUNT(*) FROM contact_activity WHERE account_id=?",
            (account,),
        ).fetchone()[0]
        if existing_cnt == len(activity):
            return

    rows_to_write = [(account, key, generation, json.dumps(value)) for key, value in activity.items()]

    def _apply_writes() -> None:
        live_cids = {
            r[0]
            for r in conn.execute(
                "SELECT contact_id FROM contacts WHERE account_id=?",
                (account,),
            ).fetchall()
        }
        safe_rows = [row for row in rows_to_write if row[1] in live_cids]
        conn.execute("DELETE FROM contact_activity WHERE account_id=?", (account,))
        if safe_rows:
            conn.executemany(
                "INSERT INTO contact_activity(account_id,contact_id,generation,value_json) VALUES(?,?,?,?)",
                safe_rows,
            )
        conn.execute(
            "INSERT INTO scope_activity_generation(account_id,generation) VALUES(?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET generation=excluded.generation",
            (account, generation),
        )

    if conn.in_transaction:
        _apply_writes()
    else:
        with transaction(conn):
            _apply_writes()
