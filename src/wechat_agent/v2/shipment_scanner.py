"""Deterministic EU-FH shipment order scanner, single-intent auto-conversion, and 3-channel normalizer."""
from __future__ import annotations

import json
import re
import sqlite3
import uuid

from ..time_utils import beijing_day_str, beijing_today
from ..contacts.conversations import resolve_contact_conversations
from ..source.contracts import ContactKey
from .company_links import (
    load_company_link_maps,
    resolve_cluster_conversations,
    resolve_company_cluster_ids,
)
from .follow_up_rules import clear_presales_ai_todos, normalize_stage, parse_iso_dt

VALID_CHANNELS: tuple[str, ...] = ("海运", "班列", "卡航")
VALID_CHANNEL_SET: set[str] = set(VALID_CHANNELS)

EU_FH_RE = re.compile(r"EU-FH[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", re.IGNORECASE)

_SEA_RE = re.compile(r"(?:海运|海派|海卡|整柜|拼箱|美森|以星|盐田|船期)")
_RAIL_RE = re.compile(r"(?:班列|铁路|铁派|火车|中欧)")
_TRUCK_RE = re.compile(r"(?:卡航|卡派|陆运)")


def extract_eu_fh_orders(text: str) -> list[str]:
    """Extract unique EU-FH platform shipment order numbers in appearance order."""
    if not text:
        return []
    seen: set[str] = set()
    orders: list[str] = []
    for match in EU_FH_RE.finditer(text):
        order_no = match.group(0).upper()
        if order_no not in seen:
            seen.add(order_no)
            orders.append(order_no)
    return orders


def normalize_channel(text: str) -> str:
    """Normalize any channel wording into the 3 platform head-haul channels."""
    raw = (text or "").strip()
    if not raw:
        return ""
    if raw in VALID_CHANNEL_SET:
        return raw
    if _SEA_RE.search(raw):
        return "海运"
    if _RAIL_RE.search(raw):
        return "班列"
    if _TRUCK_RE.search(raw):
        return "卡航"
    return ""


def _compact_snippet(body: str, order_no: str) -> str:
    cleaned = re.sub(r"\s+", " ", (body or "").strip())
    if not cleaned:
        return f"平台发货批次 {order_no}"
    return cleaned[:80]


def withdraw_open_verify_intent_todos_if_clear(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
) -> int:
    """Delete active AI verify_intent:* todos when the merchant company has 0 unverified_intent entries left."""
    _, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
    ph = ",".join("?" for _ in cluster_ids)
    remaining = conn.execute(
        f"""
        SELECT 1
        FROM merchant_demand_entries
        WHERE account_id = ?
          AND contact_id IN ({ph})
          AND order_status = 'unverified_intent'
          AND category = '备货意向'
        LIMIT 1
        """,
        [account_id, *cluster_ids],
    ).fetchone()
    if remaining is not None:
        return 0
    cur = conn.execute(
        f"""
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id IN ({ph})
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
        """,
        [account_id, *cluster_ids],
    )
    return int(cur.rowcount or 0)


def reconcile_single_unverified_intent(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    order_no: str,
    order_date: str,
) -> bool:
    """When a new EU-FH order arrives and the merchant company has exactly 1 prior/same-day unverified intent,
    auto-convert it and withdraw any active AI verify_intent todo.
    """
    primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
    ph = ",".join("?" for _ in cluster_ids)
    rows = conn.execute(
        f"""
        SELECT entry_id, dedupe_key
        FROM merchant_demand_entries
        WHERE account_id = ?
          AND contact_id IN ({ph})
          AND order_status = 'unverified_intent'
          AND category = '备货意向'
          AND event_date <= ?
        """,
        [account_id, *cluster_ids, order_date],
    ).fetchall()
    if len(rows) != 1:
        return False
    target = rows[0]
    conn.execute(
        """
        UPDATE merchant_demand_entries
        SET order_status = 'converted',
            resolution_note = ?
        WHERE entry_id = ?
        """,
        (f"已自动关联平台单 {order_no}", target["entry_id"]),
    )
    conn.execute(
        f"""
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id IN ({ph})
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND dedupe_key = ?
        """,
        [account_id, *cluster_ids, f"verify_intent:{target['dedupe_key']}"],
    )
    withdraw_open_verify_intent_todos_if_clear(conn, account_id, primary_id)
    return True


def advance_card_on_new_order(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    msg_sent_at: str | None,
) -> bool:
    card = conn.execute(
        "SELECT stage, updated_at FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (account_id, contact_id),
    ).fetchone()
    if card is None:
        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked, summary, analysis_version, updated_at
            ) VALUES (?, ?, '已下单', 0, '已识别平台 EU-FH 发货单号，转入已下单低频复购跟进', 2, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))
            """,
            (account_id, contact_id, msg_sent_at),
        )
        clear_presales_ai_todos(conn, account_id, contact_id, preserve_verify_intent=True)
        return False
    st = card["stage"]
    woken = False
    if normalize_stage(st) == "暂缓":
        # Only wake a paused card if the new EU-FH order message is newer than when the card was paused (UTC instant safe)
        msg_dt = parse_iso_dt(msg_sent_at)
        paused_dt = parse_iso_dt(card["updated_at"])
        if msg_dt is None or (paused_dt is not None and msg_dt <= paused_dt):
            return False
        woken = True
    conn.execute(
        """
        UPDATE merchant_cards
        SET stage = '已下单',
            stage_locked = 0,
            updated_at = COALESCE(?, updated_at)
        WHERE account_id = ? AND contact_id = ?
        """,
        (msg_sent_at, account_id, contact_id),
    )
    clear_presales_ai_todos(conn, account_id, contact_id, preserve_verify_intent=True)
    return woken


def resolve_cluster_msg_owner(
    msg: sqlite3.Row,
    primary_id: str,
    cluster_ids: list[str],
    rooms_by_member: dict[str, set[str]],
) -> str:
    conv_id = msg["conversation_id"]
    sender_id = msg["sender_id"]
    cluster_set = set(cluster_ids)
    if conv_id in cluster_set:
        return conv_id
    if sender_id in cluster_set:
        return sender_id
    if conv_id not in rooms_by_member.get(primary_id, set()):
        for mid in cluster_ids:
            if mid != primary_id and conv_id in rooms_by_member.get(mid, set()):
                return mid
    return primary_id


def backfill_merchant_shipments(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str | None = None,
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Scan local SQLite messages chronologically and lock first-seen EU-FH batches."""
    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    if contact_id:
        merchant_ids = [member_to_primary.get(contact_id, contact_id)]
    else:
        rows = conn.execute(
            """
            SELECT contact_id FROM contacts
            WHERE account_id = ? AND role = 'merchant' AND is_self = 0
            """,
            (account_id,),
        ).fetchall()
        merchant_ids = list(
            dict.fromkeys(member_to_primary.get(r["contact_id"], r["contact_id"]) for r in rows)
        )

    orders_found = 0
    orders_inserted = 0
    merchants_woken = 0

    for cid in merchant_ids:
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        cluster_set = set(cluster_ids)
        rooms_by_member = {
            mid: resolve_contact_conversations(conn, ContactKey(account_id=account_id, contact_id=mid))
            for mid in cluster_ids
        }
        conv_ids = sorted(set().union(*rooms_by_member.values()) if rooms_by_member else set())
        if not conv_ids:
            continue
        placeholders = ",".join("?" for _ in conv_ids)
        msg_rows = conn.execute(
            f"""
            SELECT message_id, conversation_id, sender_id, sent_at, body
            FROM messages
            WHERE account_id = ?
              AND conversation_id IN ({placeholders})
              AND upper(body) LIKE '%EU-FH%'
            ORDER BY sent_at ASC, rowid ASC
            """,
            (account_id, *conv_ids),
        ).fetchall()

        # Prevent cross-company attribution in shared multi-company groups
        shared_groups: set[str] = set()
        for conv_id in conv_ids:
            if conv_id.endswith("@chatroom"):
                m_cnt = conn.execute(
                    """
                    SELECT COUNT(DISTINCT COALESCE(cl.primary_contact_id, s.contact_id))
                    FROM members s
                    JOIN contacts c
                      ON c.account_id = s.account_id AND c.contact_id = s.contact_id
                    LEFT JOIN merchant_company_links cl
                      ON cl.account_id = s.account_id AND cl.member_contact_id = s.contact_id
                    WHERE s.account_id = ? AND s.conversation_id = ? AND c.role = 'merchant' AND c.is_self = 0
                    """,
                    (account_id, conv_id),
                ).fetchone()[0]
                if m_cnt >= 2:
                    shared_groups.add(conv_id)

        c_ph = ",".join("?" for _ in cluster_ids)
        existing_orders = {
            r[0]
            for r in conn.execute(
                f"""
                SELECT order_no FROM merchant_demand_entries
                WHERE account_id = ? AND contact_id IN ({c_ph}) AND order_no != ''
                """,
                [account_id, *cluster_ids],
            ).fetchall()
        }

        seen_for_merchant: set[str] = set()
        for msg in msg_rows:
            if msg["conversation_id"] in shared_groups and msg["sender_id"] not in cluster_set:
                continue
            body = msg["body"] or ""
            found = extract_eu_fh_orders(body)
            if not found:
                continue
            event_date = beijing_day_str(msg["sent_at"]) or beijing_today().isoformat()
            channel = normalize_channel(body)
            msg_id = msg["message_id"]
            for order_no in found:
                if order_no in seen_for_merchant:
                    continue
                seen_for_merchant.add(order_no)
                orders_found += 1
                if order_no in existing_orders:
                    continue
                summary = _compact_snippet(body, order_no)
                dedupe_key = f"order:{order_no}"
                owner_cid = resolve_cluster_msg_owner(msg, cid, cluster_ids, rooms_by_member)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO merchant_demand_entries (
                        entry_id, account_id, contact_id, event_date, category, summary,
                        evidence_msg_ids, source, dedupe_key, order_no, channel,
                        order_status, resolution_note
                    ) VALUES (?, ?, ?, ?, '发货批次', ?, ?, 'ai', ?, ?, ?, 'ordered', '')
                    """,
                    (
                        f"de-{uuid.uuid4().hex[:12]}",
                        account_id,
                        owner_cid,
                        event_date,
                        summary,
                        json.dumps([msg_id], ensure_ascii=False),
                        dedupe_key,
                        order_no,
                        channel,
                    ),
                )
                if cur.rowcount > 0:
                    existing_orders.add(order_no)
                    orders_inserted += 1
                    reconcile_single_unverified_intent(conn, account_id, cid, order_no, event_date)
                    if advance_card_on_new_order(conn, account_id, cid, msg["sent_at"]):
                        merchants_woken += 1

    if commit:
        conn.commit()
    return {
        "merchants_scanned": len(merchant_ids),
        "orders_found": orders_found,
        "orders_inserted": orders_inserted,
        "merchants_woken": merchants_woken,
    }
