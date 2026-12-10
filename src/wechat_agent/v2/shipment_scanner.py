"""Deterministic EU-FH shipment order scanner, single-intent auto-conversion, and 3-channel normalizer."""
from __future__ import annotations

import json
import re
import sqlite3
import uuid

from ..contacts.conversations import CONTACT_CONVERSATIONS_SQL, conversation_params
from ..source.contracts import ContactKey
from ..time_utils import beijing_day_str, beijing_today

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


def reconcile_single_unverified_intent(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    order_no: str,
    order_date: str,
) -> bool:
    """When a new EU-FH order arrives and the merchant has exactly 1 prior/same-day unverified intent,
    auto-convert it and withdraw any unconfirmed 'suggested' verify_intent todo.
    """
    rows = conn.execute(
        """
        SELECT entry_id, dedupe_key
        FROM merchant_demand_entries
        WHERE account_id = ?
          AND contact_id = ?
          AND order_status = 'unverified_intent'
          AND category = '备货意向'
          AND event_date <= ?
        """,
        (account_id, contact_id, order_date),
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
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status = 'suggested'
          AND dedupe_key = ?
        """,
        (account_id, contact_id, f"verify_intent:{target['dedupe_key']}"),
    )
    return True


def _advance_card_on_new_order(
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
        return False
    st = card["stage"]
    woken = False
    if st in {"暂缓", "无效"}:
        # Only wake a paused card if the new EU-FH order message is newer than when the card was paused
        if not msg_sent_at or (card["updated_at"] and msg_sent_at <= card["updated_at"]):
            return False
        woken = True
    conn.execute(
        """
        UPDATE merchant_cards
        SET stage = '备货中',
            stage_locked = 0,
            updated_at = COALESCE(?, updated_at)
        WHERE account_id = ? AND contact_id = ?
        """,
        (msg_sent_at, account_id, contact_id),
    )
    return woken


def backfill_merchant_shipments(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str | None = None,
) -> dict[str, int]:
    """Scan local SQLite messages chronologically and lock first-seen EU-FH batches."""
    if contact_id:
        merchant_ids = [contact_id]
    else:
        rows = conn.execute(
            """
            SELECT contact_id FROM contacts
            WHERE account_id = ? AND role = 'merchant' AND is_self = 0
            """,
            (account_id,),
        ).fetchall()
        merchant_ids = [r["contact_id"] for r in rows]

    orders_found = 0
    orders_inserted = 0
    merchants_woken = 0

    for cid in merchant_ids:
        key = ContactKey(account_id=account_id, contact_id=cid)
        conv_rows = conn.execute(
            CONTACT_CONVERSATIONS_SQL,
            conversation_params(key),
        ).fetchall()
        conv_ids = [r[0] for r in conv_rows]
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

        # Prevent cross-merchant attribution in shared multi-merchant groups
        shared_groups: set[str] = set()
        for conv_id in conv_ids:
            if conv_id.endswith("@chatroom"):
                m_cnt = conn.execute(
                    """
                    SELECT COUNT(DISTINCT s.contact_id)
                    FROM members s
                    JOIN contacts c
                      ON c.account_id = s.account_id AND c.contact_id = s.contact_id
                    WHERE s.account_id = ? AND s.conversation_id = ? AND c.role = 'merchant' AND c.is_self = 0
                    """,
                    (account_id, conv_id),
                ).fetchone()[0]
                if m_cnt >= 2:
                    shared_groups.add(conv_id)

        seen_for_merchant: set[str] = set()
        for msg in msg_rows:
            if msg["conversation_id"] in shared_groups and msg["sender_id"] != cid:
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
                summary = _compact_snippet(body, order_no)
                dedupe_key = f"order:{order_no}"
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
                        cid,
                        event_date,
                        summary,
                        json.dumps([msg_id], ensure_ascii=False),
                        dedupe_key,
                        order_no,
                        channel,
                    ),
                )
                if cur.rowcount > 0:
                    orders_inserted += 1
                    reconcile_single_unverified_intent(conn, account_id, cid, order_no, event_date)
                    if _advance_card_on_new_order(conn, account_id, cid, msg["sent_at"]):
                        merchants_woken += 1

    conn.commit()
    return {
        "merchants_scanned": len(merchant_ids),
        "orders_found": orders_found,
        "orders_inserted": orders_inserted,
        "merchants_woken": merchants_woken,
    }
