"""Same-company multi-contact linking helpers (1-hop star topology: primary merchant + linked members)."""
from __future__ import annotations

import sqlite3

from ..contacts.classifier import is_bot_name
from ..contacts.conversations import resolve_contact_conversations
from ..contacts.names import fallback_group_titles
from ..source.contracts import ContactKey
from .follow_up_rules import clear_presales_ai_todos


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

    # Ensure linked contacts are classified as merchant so group context treats them as customer team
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

    _, cluster_ids = resolve_company_cluster_ids(conn, account_id, primary_id)
    secondary_ids = [cid for cid in cluster_ids if cid != primary_id]
    for sec_id in secondary_ids:
        clear_presales_ai_todos(conn, account_id, sec_id)

    placeholders = ",".join("?" for _ in cluster_ids)
    has_ordered_stage = conn.execute(
        f"""
        SELECT 1 FROM merchant_cards
        WHERE account_id = ? AND contact_id IN ({placeholders}) AND stage = '备货中'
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

    conn.execute(
        """
        INSERT INTO merchant_cards (account_id, contact_id, stage, stage_locked, analysis_version, updated_at)
        VALUES (?, ?, '待破冰', 0, 2, ?)
        ON CONFLICT(account_id, contact_id) DO NOTHING
        """,
        (account_id, primary_id, now),
    )

    if has_ordered_stage or has_ordered_batch:
        conn.execute(
            """
            UPDATE merchant_cards
            SET stage = '备货中',
                stage_locked = 0,
                updated_at = ?
            WHERE account_id = ? AND contact_id = ?
            """,
            (now, account_id, primary_id),
        )
        clear_presales_ai_todos(conn, account_id, primary_id)

    return primary_id


def unlink_company_member(
    conn: sqlite3.Connection,
    account_id: str,
    target_primary_id: str,
    member_id: str,
) -> bool:
    primary_id = resolve_primary_contact_id(conn, account_id, target_primary_id)
    cur = conn.execute(
        """
        DELETE FROM merchant_company_links
        WHERE account_id = ? AND primary_contact_id = ? AND member_contact_id = ?
        """,
        (account_id, primary_id, member_id),
    )
    return int(cur.rowcount or 0) > 0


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
