"""Same-company multi-contact linking helpers (1-hop star topology: primary merchant + linked members)."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid

from ..contacts.classifier import is_bot_name
from ..contacts.conversations import resolve_contact_conversations
from ..contacts.names import fallback_group_titles
from ..source.contracts import ContactKey
from .follow_up_rules import clear_presales_ai_todos, normalize_stage




@contextlib.contextmanager
def atomic_transaction(conn: sqlite3.Connection):
    """Run multi-table company mutations atomically (BEGIN IMMEDIATE at top level, SAVEPOINT if nested)."""
    if not conn.in_transaction:
        import time
        for attempt in range(8):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" not in msg and "busy" not in msg) or attempt == 7:
                    raise
                time.sleep(min(0.4, 0.04 * (attempt + 1)))
        try:
            yield
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    else:
        sp_name = f"sp_company_{uuid.uuid4().hex[:12]}"
        conn.execute(f"SAVEPOINT {sp_name}")
        try:
            yield
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            raise


def _merge_distinct_notes(*notes: str | None) -> str:
    parts: list[str] = []
    for raw in notes:
        cleaned = (raw or "").strip()
        if not cleaned:
            continue
        if any(cleaned in existing for existing in parts):
            continue
        parts = [existing for existing in parts if existing not in cleaned]
        parts.append(cleaned)
    return "\n".join(parts)


def load_company_link_maps(
    conn: sqlite3.Connection, account_id: str
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Return (member_to_primary, primary_to_members) for an account."""
    member_to_primary: dict[str, str] = {}
    primary_to_members: dict[str, list[str]] = {}
    rows = conn.execute(
        """
        SELECT member_contact_id, primary_contact_id
        FROM merchant_company_links
        WHERE account_id = ?
        ORDER BY created_at ASC, member_contact_id ASC
        """,
        (account_id,),
    ).fetchall()
    for r in rows:
        m_id = r["member_contact_id"]
        p_id = r["primary_contact_id"]
        member_to_primary[m_id] = p_id
        primary_to_members.setdefault(p_id, []).append(m_id)
    return member_to_primary, primary_to_members


def load_company_members_detail(
    conn: sqlite3.Connection, account_id: str
) -> dict[str, list[dict]]:
    """Return primary_contact_id -> list of linked member detail dicts."""
    rows = conn.execute(
        """
        SELECT
            cl.primary_contact_id,
            cl.member_contact_id,
            cl.role_label,
            COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), cl.member_contact_id) AS display_name,
            COALESCE(NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), cl.member_contact_id) AS copy_name
        FROM merchant_company_links cl
        JOIN contacts c
          ON c.account_id = cl.account_id AND c.contact_id = cl.member_contact_id
        WHERE cl.account_id = ?
        ORDER BY cl.created_at ASC, cl.member_contact_id ASC
        """,
        (account_id,),
    ).fetchall()
    by_primary: dict[str, list[dict]] = {}
    for r in rows:
        by_primary.setdefault(r["primary_contact_id"], []).append(
            {
                "contact_id": r["member_contact_id"],
                "display_name": r["display_name"],
                "copy_name": r["copy_name"],
                "role_label": r["role_label"] or "",
            }
        )
    return by_primary


def resolve_primary_contact_id(
    conn: sqlite3.Connection, account_id: str, contact_id: str
) -> str:
    row = conn.execute(
        """
        SELECT primary_contact_id
        FROM merchant_company_links
        WHERE account_id = ? AND member_contact_id = ?
        """,
        (account_id, contact_id),
    ).fetchone()
    return row["primary_contact_id"] if row else contact_id


def resolve_company_cluster_ids(
    conn: sqlite3.Connection, account_id: str, contact_id: str
) -> tuple[str, list[str]]:
    primary_id = resolve_primary_contact_id(conn, account_id, contact_id)
    members = [
        r[0]
        for r in conn.execute(
            """
            SELECT member_contact_id
            FROM merchant_company_links
            WHERE account_id = ? AND primary_contact_id = ?
            ORDER BY created_at ASC, member_contact_id ASC
            """,
            (account_id, primary_id),
        ).fetchall()
    ]
    return primary_id, [primary_id, *members]


def resolve_cluster_conversations(
    conn: sqlite3.Connection, account_id: str, cluster_ids: list[str]
) -> set[str]:
    rooms: set[str] = set()
    for cid in cluster_ids:
        rooms |= resolve_contact_conversations(conn, ContactKey(account_id=account_id, contact_id=cid))
    return rooms


def link_company_member(
    conn: sqlite3.Connection,
    account_id: str,
    target_primary_id: str,
    raw_member_id: str,
    *,
    role_label: str = "",
    now: str,
) -> str:
    """Link raw_member_id under target_primary_id (flattening star topology, clearing duplicate AI todos,
    and promoting primary card to '备货中' if any linked member already ordered).
    """
    primary_id = resolve_primary_contact_id(conn, account_id, target_primary_id)
    if primary_id == raw_member_id:
        raise ValueError("不能将联系人关联到自己名下")

    # If raw_member_id was itself a primary of other members, re-point those members to primary_id
    conn.execute(
        """
        UPDATE merchant_company_links
        SET primary_contact_id = ?
        WHERE account_id = ?
          AND primary_contact_id = ?
          AND member_contact_id != ?
        """,
        (primary_id, account_id, raw_member_id, primary_id),
    )

    conn.execute(
        """
        INSERT INTO merchant_company_links (
            account_id, member_contact_id, primary_contact_id, role_label, created_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(account_id, member_contact_id) DO UPDATE SET
            primary_contact_id = excluded.primary_contact_id,
            role_label = excluded.role_label
        """,
        (account_id, raw_member_id, primary_id, (role_label or "").strip()[:40], now),
    )

    # Ensure linked contacts are classified as merchant & unblocked in business scope
    conn.execute(
        """
        UPDATE contacts
        SET role = 'merchant',
            role_version = role_version + 1
        WHERE account_id = ?
          AND contact_id IN (?, ?)
          AND is_self = 0
          AND role != 'merchant'
        """,
        (account_id, primary_id, raw_member_id),
    )
    conn.execute(
        """
        UPDATE business_scope_overrides
        SET included = 1,
            version = version + 1,
            updated_at = ?
        WHERE account_id = ? AND contact_id IN (?, ?) AND included = 0
        """,
        (now, account_id, primary_id, raw_member_id),
    )

    _, cluster_ids = resolve_company_cluster_ids(conn, account_id, primary_id)
    secondary_ids = [cid for cid in cluster_ids if cid != primary_id]
    for sec_id in secondary_ids:
        clear_presales_ai_todos(conn, account_id, sec_id)

    placeholders = ",".join("?" for _ in cluster_ids)
    has_ordered_stage = conn.execute(
        f"""
        SELECT 1 FROM merchant_cards
        WHERE account_id = ? AND contact_id IN ({placeholders}) AND stage = '已下单'
        LIMIT 1
        """,
        [account_id, *cluster_ids],
    ).fetchone()
    has_ordered_batch = conn.execute(
        f"""
        SELECT 1 FROM merchant_demand_entries
        WHERE account_id = ? AND contact_id IN ({placeholders})
          AND order_status = 'ordered' AND order_no != ''
        LIMIT 1
        """,
        [account_id, *cluster_ids],
    ).fetchone()

    primary_card = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
        (account_id, primary_id),
    ).fetchone()
    member_card = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
        (account_id, raw_member_id),
    ).fetchone()

    def _merge_field(field: str) -> str:
        pv = (primary_card[field] if primary_card and primary_card[field] is not None else "").strip()
        mv = (member_card[field] if member_card and member_card[field] is not None else "").strip()
        return pv or mv

    merged_note = _merge_distinct_notes(
        primary_card["manual_note"] if primary_card else "",
        member_card["manual_note"] if member_card else "",
    )

    conn.execute(
        """
        INSERT INTO merchant_cards (
            account_id, contact_id, stage, stage_locked,
            goods_summary, route_quote, blocker, summary, manual_note,
            analysis_version, updated_at
        ) VALUES (?, ?, '新建联', 0, ?, ?, ?, ?, ?, 2, ?)
        ON CONFLICT(account_id, contact_id) DO UPDATE SET
            goods_summary = excluded.goods_summary,
            route_quote = excluded.route_quote,
            blocker = excluded.blocker,
            summary = excluded.summary,
            manual_note = excluded.manual_note,
            updated_at = excluded.updated_at
        """,
        (
            account_id,
            primary_id,
            _merge_field("goods_summary"),
            _merge_field("route_quote"),
            _merge_field("blocker"),
            _merge_field("summary"),
            merged_note,
            now,
        ),
    )

    current_primary_stage = normalize_stage(primary_card["stage"] if primary_card else None)
    if (has_ordered_stage or has_ordered_batch) and current_primary_stage != "暂缓":
        conn.execute(
            """
            UPDATE merchant_cards
            SET stage = '已下单',
                stage_locked = 0,
                updated_at = ?
            WHERE account_id = ? AND contact_id = ?
            """,
            (now, account_id, primary_id),
        )
        clear_presales_ai_todos(conn, account_id, primary_id, preserve_verify_intent=True)

    return primary_id


def _reattribute_member_demand_entries_on_unlink(
    conn: sqlite3.Connection,
    account_id: str,
    primary_id: str,
    remaining_cluster_ids: list[str],
    member_id: str,
) -> None:
    """Re-attribute AI demand/order entries stored under primary_id whose source message actually belongs to member_id."""
    rem_rooms = resolve_cluster_conversations(conn, account_id, remaining_cluster_ids)
    mem_rooms = resolve_contact_conversations(conn, ContactKey(account_id=account_id, contact_id=member_id))
    exclusive_mem_groups = {r for r in mem_rooms if r.endswith("@chatroom") and r not in rem_rooms}

    rows = conn.execute(
        """
        SELECT entry_id, dedupe_key, order_no, evidence_msg_ids
        FROM merchant_demand_entries
        WHERE account_id = ? AND contact_id = ? AND source = 'ai'
        """,
        (account_id, primary_id),
    ).fetchall()

    for r in rows:
        try:
            ev_ids = json.loads(r["evidence_msg_ids"] or "[]")
        except (ValueError, TypeError):
            ev_ids = []
        if not ev_ids or not isinstance(ev_ids, list):
            continue
        first_mid = ev_ids[0]
        if not isinstance(first_mid, str) or not first_mid:
            continue
        msg = conn.execute(
            "SELECT conversation_id, sender_id FROM messages WHERE account_id = ? AND message_id = ?",
            (account_id, first_mid),
        ).fetchone()
        if not msg:
            continue
        belongs_to_member = (
            msg["conversation_id"] == member_id
            or msg["sender_id"] == member_id
            or msg["conversation_id"] in exclusive_mem_groups
        )
        if not belongs_to_member:
            continue

        conflict = conn.execute(
            """
            SELECT entry_id FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id = ?
              AND (dedupe_key = ? OR (? != '' AND order_no = ?))
            LIMIT 1
            """,
            (account_id, member_id, r["dedupe_key"], r["order_no"] or "", r["order_no"] or ""),
        ).fetchone()
        if conflict:
            conn.execute("DELETE FROM merchant_demand_entries WHERE entry_id = ?", (r["entry_id"],))
        else:
            conn.execute(
                "UPDATE merchant_demand_entries SET contact_id = ? WHERE entry_id = ?",
                (member_id, r["entry_id"]),
            )


def _reconcile_stage_after_split(
    conn: sqlite3.Connection,
    account_id: str,
    cluster_ids: list[str],
    primary_id: str,
    *,
    now: str,
) -> None:
    """If an unlocked card was auto-promoted to '备货中' only via a now-unlinked member's order, revert to active stage."""
    ph = ",".join("?" for _ in cluster_ids)
    has_order = conn.execute(
        f"""
        SELECT 1 FROM merchant_demand_entries
        WHERE account_id = ? AND contact_id IN ({ph})
          AND order_status = 'ordered' AND order_no != ''
        LIMIT 1
        """,
        [account_id, *cluster_ids],
    ).fetchone()
    card = conn.execute(
        "SELECT stage, stage_locked, goods_summary, route_quote FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
        (account_id, primary_id),
    ).fetchone()
    if card is None:
        conn.execute(
            """
            INSERT INTO merchant_cards (account_id, contact_id, stage, stage_locked, analysis_version, updated_at)
            VALUES (?, ?, ?, 0, 2, ?)
            """,
            (account_id, primary_id, "已下单" if has_order else "新建联", now),
        )
        return
    if has_order and normalize_stage(card["stage"]) not in {"已下单", "暂缓"}:
        conn.execute(
            "UPDATE merchant_cards SET stage = '已下单', stage_locked = 0, updated_at = ? WHERE account_id = ? AND contact_id = ?",
            (now, account_id, primary_id),
        )
        clear_presales_ai_todos(conn, account_id, primary_id, preserve_verify_intent=True)
    elif not has_order and normalize_stage(card["stage"]) == "已下单" and not int(card["stage_locked"] or 0):
        fallback_stage = (
            "报价促单"
            if (card["route_quote"] or "").strip()
            else ("需求沟通" if (card["goods_summary"] or "").strip() else "新建联")
        )
        conn.execute(
            "UPDATE merchant_cards SET stage = ?, updated_at = ? WHERE account_id = ? AND contact_id = ?",
            (fallback_stage, now, account_id, primary_id),
        )


def unlink_company_member(
    conn: sqlite3.Connection,
    account_id: str,
    target_primary_id: str,
    member_id: str,
    *,
    now: str | None = None,
) -> bool:
    primary_id = resolve_primary_contact_id(conn, account_id, target_primary_id)
    cur = conn.execute(
        """
        DELETE FROM merchant_company_links
        WHERE account_id = ? AND primary_contact_id = ? AND member_contact_id = ?
        """,
        (account_id, primary_id, member_id),
    )
    if int(cur.rowcount or 0) == 0:
        return False

    ts = now or conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')").fetchone()[0]
    _, remaining_cluster = resolve_company_cluster_ids(conn, account_id, primary_id)
    _reattribute_member_demand_entries_on_unlink(
        conn, account_id, primary_id, remaining_cluster, member_id
    )
    _reconcile_stage_after_split(conn, account_id, remaining_cluster, primary_id, now=ts)
    _reconcile_stage_after_split(conn, account_id, [member_id], member_id, now=ts)
    return True




def promote_company_primary(
    conn: sqlite3.Connection,
    account_id: str,
    current_contact_id: str,
    new_primary_id: str,
    *,
    old_primary_role_label: str | None = None,
    now: str,
) -> str:
    """Promote a linked company member to be the primary card, losslessly migrating
    stage, card summary fields, open/history todos, follow-up logs, and star-topology links.
    """
    old_primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, current_contact_id)
    if new_primary_id == old_primary_id:
        return new_primary_id
    if new_primary_id not in cluster_ids:
        raise ValueError("该联系人尚未关联在当前同公司名下")

    # 1. Re-point star-topology links so new_primary_id is hub and old_primary_id becomes a member
    conn.execute(
        """
        DELETE FROM merchant_company_links
        WHERE account_id = ? AND primary_contact_id = ? AND member_contact_id = ?
        """,
        (account_id, old_primary_id, new_primary_id),
    )
    conn.execute(
        """
        UPDATE merchant_company_links
        SET primary_contact_id = ?
        WHERE account_id = ? AND primary_contact_id = ? AND member_contact_id != ?
        """,
        (new_primary_id, account_id, old_primary_id, new_primary_id),
    )
    demoted_role_label = (old_primary_role_label or "").strip()[:40]
    conn.execute(
        """
        INSERT INTO merchant_company_links (
            account_id, member_contact_id, primary_contact_id, role_label, created_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(account_id, member_contact_id) DO UPDATE SET
            primary_contact_id = excluded.primary_contact_id,
            role_label = CASE
                WHEN excluded.role_label != '' THEN excluded.role_label
                ELSE merchant_company_links.role_label
            END
        """,
        (account_id, old_primary_id, new_primary_id, demoted_role_label, now),
    )

    # 2. Ensure new_primary_id is active merchant & unblocked in business scope
    conn.execute(
        """
        UPDATE contacts
        SET role = 'merchant',
            role_version = role_version + 1
        WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND role != 'merchant'
        """,
        (account_id, new_primary_id),
    )
    conn.execute(
        """
        UPDATE business_scope_overrides
        SET included = 1,
            version = version + 1,
            updated_at = ?
        WHERE account_id = ? AND contact_id = ? AND included = 0
        """,
        (now, account_id, new_primary_id),
    )

    # 3. Losslessly carry over merchant_cards stage & progress fields from old_primary_id -> new_primary_id
    old_card = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
        (account_id, old_primary_id),
    ).fetchone()
    new_card = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
        (account_id, new_primary_id),
    ).fetchone()

    placeholders = ",".join("?" for _ in cluster_ids)
    has_ordered_batch = conn.execute(
        f"""
        SELECT 1 FROM merchant_demand_entries
        WHERE account_id = ? AND contact_id IN ({placeholders})
          AND order_status = 'ordered' AND order_no != ''
        LIMIT 1
        """,
        [account_id, *cluster_ids],
    ).fetchone()

    old_stage = normalize_stage(old_card["stage"] if old_card else None)
    new_stage = normalize_stage(new_card["stage"] if new_card else None)
    if old_stage == "暂缓":
        merged_stage = "暂缓"
        merged_locked = 1
    elif has_ordered_batch or old_stage == "已下单" or new_stage == "已下单":
        merged_stage = "已下单"
        merged_locked = 0
    else:
        merged_stage = old_stage
        merged_locked = int(old_card["stage_locked"]) if old_card else 0

    def _pick(field: str, default: str = "") -> str:
        ov = (old_card[field] if old_card and old_card[field] is not None else "").strip()
        nv = (new_card[field] if new_card and new_card[field] is not None else "").strip()
        return ov or nv or default

    old_ev = old_card["evidence_msg_ids"] if old_card and old_card["evidence_msg_ids"] not in (None, "", "[]") else None
    new_ev = new_card["evidence_msg_ids"] if new_card and new_card["evidence_msg_ids"] not in (None, "", "[]") else None
    merged_ev = old_ev or new_ev or "[]"

    old_next_due = old_card["next_follow_up_at"] if old_card else None
    new_next_due = new_card["next_follow_up_at"] if new_card else None
    merged_next_due = old_next_due or new_next_due

    old_followed = old_card["last_followed_at"] if old_card else None
    new_followed = new_card["last_followed_at"] if new_card else None
    if old_followed and new_followed:
        merged_followed = max(old_followed, new_followed)
    else:
        merged_followed = old_followed or new_followed

    new_contact_note_row = conn.execute(
        "SELECT contact_note FROM contacts WHERE account_id = ? AND contact_id = ?",
        (account_id, new_primary_id),
    ).fetchone()
    own_note = (new_contact_note_row["contact_note"] if new_contact_note_row else "") or ""
    merged_manual_note = _merge_distinct_notes(
        old_card["manual_note"] if old_card else "",
        own_note,
        new_card["manual_note"] if new_card else "",
    )

    conn.execute(
        """
        INSERT INTO merchant_cards (
            account_id, contact_id, stage, stage_locked,
            goods_summary, route_quote, blocker, summary, evidence_msg_ids,
            manual_note, tracking_numbers,
            next_follow_up_at, next_action, last_followed_at,
            analysis_version, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, ?)
        ON CONFLICT(account_id, contact_id) DO UPDATE SET
            stage = excluded.stage,
            stage_locked = excluded.stage_locked,
            goods_summary = excluded.goods_summary,
            route_quote = excluded.route_quote,
            blocker = excluded.blocker,
            summary = excluded.summary,
            evidence_msg_ids = excluded.evidence_msg_ids,
            manual_note = excluded.manual_note,
            tracking_numbers = excluded.tracking_numbers,
            next_follow_up_at = excluded.next_follow_up_at,
            next_action = excluded.next_action,
            last_followed_at = excluded.last_followed_at,
            updated_at = excluded.updated_at
        """,
        (
            account_id,
            new_primary_id,
            merged_stage,
            merged_locked,
            _pick("goods_summary"),
            _pick("route_quote"),
            _pick("blocker"),
            _pick("summary"),
            merged_ev,
            merged_manual_note,
            _pick("tracking_numbers"),
            merged_next_due,
            _pick("next_action"),
            merged_followed,
            now,
        ),
    )
    if merged_manual_note:
        conn.execute(
            "UPDATE contacts SET contact_note = ? WHERE account_id = ? AND contact_id = ?",
            (merged_manual_note, account_id, new_primary_id),
        )

    # Clear migrated schedule/lock fields on demoted old_primary_id so a later unlink has no phantom schedule
    conn.execute(
        """
        UPDATE merchant_cards
        SET stage_locked = 0,
            next_follow_up_at = NULL,
            next_action = '',
            updated_at = ?
        WHERE account_id = ? AND contact_id = ?
        """,
        (now, account_id, old_primary_id),
    )

    # 4. Losslessly migrate merchant_todos from old_primary_id -> new_primary_id
    #    On dedupe_key collision, preserve manual/done/dismissed decisions over unedited open AI todos.
    conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND source = 'ai'
          AND status IN ('open', 'suggested')
          AND dedupe_key IS NOT NULL
          AND dedupe_key IN (
              SELECT dedupe_key
              FROM merchant_todos
              WHERE account_id = ?
                AND contact_id = ?
                AND dedupe_key IS NOT NULL
                AND (source = 'manual' OR status IN ('done', 'dismissed'))
          )
        """,
        (account_id, old_primary_id, account_id, new_primary_id),
    )
    conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND dedupe_key IS NOT NULL
          AND dedupe_key IN (
              SELECT dedupe_key
              FROM merchant_todos
              WHERE account_id = ?
                AND contact_id = ?
                AND dedupe_key IS NOT NULL
          )
        """,
        (account_id, new_primary_id, account_id, old_primary_id),
    )
    conn.execute(
        """
        UPDATE merchant_todos
        SET contact_id = ?,
            updated_at = ?
        WHERE account_id = ? AND contact_id = ?
        """,
        (new_primary_id, now, account_id, old_primary_id),
    )

    if merged_stage in {"已下单", "暂缓"}:
        clear_presales_ai_todos(conn, account_id, new_primary_id, preserve_verify_intent=(merged_stage == "已下单"))
    clear_presales_ai_todos(conn, account_id, old_primary_id)

    # 5. Losslessly migrate follow_up_logs from old_primary_id -> new_primary_id
    conn.execute(
        """
        UPDATE follow_up_logs
        SET contact_id = ?
        WHERE account_id = ? AND contact_id = ?
        """,
        (new_primary_id, account_id, old_primary_id),
    )

    return new_primary_id


def detach_contact_from_company_on_non_merchant(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    *,
    excluding_non_merchant_ids: set[str] | None = None,
    now: str | None = None,
) -> str | None:
    """When a contact is reclassified away from 'merchant', detach it from merchant_company_links.
    If it was a primary contact with remaining active 'merchant' members, promote the first remaining
    merchant member to primary first so linked company members are never orphaned.
    Returns the promoted surviving primary_contact_id if promotion occurred, else None.
    """
    ts = now or conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')").fetchone()[0]
    excluded = set(excluding_non_merchant_ids or ())
    excluded.add(contact_id)

    as_member = conn.execute(
        "SELECT primary_contact_id FROM merchant_company_links WHERE account_id = ? AND member_contact_id = ?",
        (account_id, contact_id),
    ).fetchone()
    if as_member:
        unlink_company_member(conn, account_id, as_member["primary_contact_id"], contact_id, now=ts)
        return None

    member_rows = conn.execute(
        """
        SELECT cl.member_contact_id, c.role, c.identity_state
        FROM merchant_company_links cl
        JOIN contacts c
          ON c.account_id = cl.account_id AND c.contact_id = cl.member_contact_id
        WHERE cl.account_id = ? AND cl.primary_contact_id = ?
        ORDER BY cl.created_at ASC, cl.member_contact_id ASC
        """,
        (account_id, contact_id),
    ).fetchall()
    if not member_rows:
        return None

    surviving_merchant_id: str | None = None
    for mr in member_rows:
        mid = mr["member_contact_id"]
        if mid not in excluded and mr["role"] == "merchant" and mr["identity_state"] == "active":
            surviving_merchant_id = mid
            break

    if surviving_merchant_id:
        promote_company_primary(conn, account_id, contact_id, surviving_merchant_id, now=ts)
        unlink_company_member(conn, account_id, surviving_merchant_id, contact_id, now=ts)
        return surviving_merchant_id

    for mr in member_rows:
        unlink_company_member(conn, account_id, contact_id, mr["member_contact_id"], now=ts)
    return None


def find_company_link_candidates(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    *,
    q: str = "",
    limit: int = 20,
) -> list[dict]:
    """Return candidate contacts to link under contact_id's company, prioritizing co-members of shared groups."""
    primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
    cluster_set = set(cluster_ids)
    needle = (q or "").strip().lower()

    member_to_primary, _ = load_company_link_maps(conn, account_id)

    c_placeholders = ",".join("?" for _ in cluster_ids)
    group_rows = conn.execute(
        f"""
        SELECT DISTINCT conv.conversation_id, COALESCE(conv.title, '') AS title
        FROM members m
        JOIN conversations conv
          ON conv.account_id = m.account_id AND conv.conversation_id = m.conversation_id
        WHERE m.account_id = ?
          AND m.contact_id IN ({c_placeholders})
          AND conv.kind = 'group'
        """,
        [account_id, *cluster_ids],
    ).fetchall()

    shared_group_by_cid: dict[str, str] = {}
    if group_rows:
        g_ids = [r["conversation_id"] for r in group_rows]
        title_by_gid = {r["conversation_id"]: (r["title"] or "").strip() for r in group_rows}
        missing_gids = {gid for gid, t in title_by_gid.items() if not t}
        if missing_gids:
            fb = fallback_group_titles(conn, account_id, missing_gids)
            for gid, ft in fb.items():
                title_by_gid[gid] = ft
        g_placeholders = ",".join("?" for _ in g_ids)
        for mr in conn.execute(
            f"""
            SELECT conversation_id, contact_id
            FROM members
            WHERE account_id = ? AND conversation_id IN ({g_placeholders})
            """,
            [account_id, *g_ids],
        ):
            cid = mr["contact_id"]
            if cid in cluster_set:
                continue
            gtitle = title_by_gid.get(mr["conversation_id"]) or mr["conversation_id"]
            if cid not in shared_group_by_cid:
                shared_group_by_cid[cid] = gtitle

    rows = conn.execute(
        """
        SELECT
            c.contact_id,
            c.role,
            COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name,
            COALESCE(NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS copy_name,
            c.contact_note,
            mc.stage
        FROM contacts c
        LEFT JOIN merchant_cards mc
          ON mc.account_id = c.account_id AND mc.contact_id = c.contact_id
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
        """,
        (account_id,),
    ).fetchall()

    name_by_cid = {r["contact_id"]: r["display_name"] for r in rows}
    candidates: list[tuple[tuple[int, int, str], dict]] = []

    for r in rows:
        cid = r["contact_id"]
        if cid in cluster_set or cid == primary_id:
            continue
        disp = r["display_name"]
        if is_bot_name(disp):
            continue
        shared_group = shared_group_by_cid.get(cid)
        role = r["role"] or "unknown"

        # Without explicit search text, skip known providers/platform colleagues unless user searches for them
        if not needle and role in {"provider", "platform"}:
            continue
        if not needle and not shared_group and role != "merchant":
            continue

        if needle and (
            needle not in disp.lower()
            and needle not in (r["copy_name"] or "").lower()
            and needle not in (r["contact_note"] or "").lower()
            and needle not in (shared_group or "").lower()
        ):
            continue

        other_primary = member_to_primary.get(cid)
        sort_key = (
            0 if shared_group else 1,
            0 if role == "merchant" else 1,
            disp,
        )
        candidates.append(
            (
                sort_key,
                {
                    "contact_id": cid,
                    "display_name": disp,
                    "copy_name": r["copy_name"],
                    "role": role,
                    "stage": r["stage"] if role == "merchant" else None,
                    "shared_group_title": shared_group,
                    "linked_to_primary_id": other_primary,
                    "linked_to_primary_name": name_by_cid.get(other_primary, "") if other_primary else "",
                },
            )
        )

    candidates.sort(key=lambda x: x[0])
    return [item for _, item in candidates[:limit]]
