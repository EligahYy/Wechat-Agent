"""Zero-Token deterministic pre-shipment patrol:
1) Admit pure new private-chat friends directly into merchant '待破冰' with an icebreak todo
   (strictly excluding 0-message metadata_candidate rooms and buyer/provider names);
2) Seed icebreak todos for newly classified direct-communication merchants (e.g. buyer-pulled docking groups)
   who remain in '待破冰' with 0 todos after initial summary;
3) 48h delayed verification todo for unresolved 'unverified_intent' (zero day-cutoff leaks);
4) 6h group freight-inquiry unanswered-by-provider timeout todo + auto-withdraw when answered.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
import uuid

from ..contacts.classifier import is_bot_name
from .company_links import load_company_link_maps
from .context_loader import POST_SHIPMENT_PROVIDER_NOISE_RE, is_closing_ack
from .direct_comm import collect_direct_communications
from .follow_up_rules import clear_presales_ai_todos

INTENT_VERIFY_DELAY_HOURS = 48.0
PROVIDER_TIMEOUT_HOURS = 6.0

NON_MERCHANT_NAME_RE = re.compile(
    r"(?:国际物流|货代|货运代理|报关行|清关行|供应链物流|海运庄家|空派庄家|专线物流|海外仓|船务|航运|买手|小二|官方运营|平台运营)",
    re.IGNORECASE,
)

GROUP_FREIGHT_INQUIRY_RE = re.compile(
    r"(?:什么价|价格|报价|多少钱|怎么收|运费|海运|班列|卡航|海派|海卡|铁派|铁路|时效|截单|舱位|仓位|渠道|怎么发|能走吗|可走)",
    re.IGNORECASE,
)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def admit_private_contacts(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now: datetime | None = None,
) -> dict:
    """0-Token admission of brand-new real private-chat friends (bare friend-verify or short greeting)
    into role='merchant', stage='待破冰', plus a deduplicated icebreak suggested todo.
    Contacts with buyer/provider names, docking-group discussions, or multi-message chats are deferred
    to LLM classification with full direct-communication context.
    """
    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)

    member_to_primary, _ = load_company_link_maps(conn, account_id)
    excluded = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    } | set(member_to_primary.keys())

    direct_profiles = collect_direct_communications(conn, account_id)
    if not direct_profiles:
        return {"admitted": 0, "contact_ids": []}

    rows = conn.execute(
        """
        SELECT
            c.contact_id,
            COALESCE(NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name
        FROM contacts c
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
          AND c.role = 'unknown'
          AND c.role_locked = 0
        """,
        (account_id,),
    ).fetchall()

    admitted_ids: list[str] = []
    for r in rows:
        cid = r["contact_id"]
        prof = direct_profiles.get(cid)
        if prof is None or not prof.has_real_private_chat or prof.has_group_direct_comm:
            continue
        name = r["display_name"]
        if cid in excluded or is_bot_name(name) or NON_MERCHANT_NAME_RE.search(name):
            continue

        # Defer to LLM if private chat already has substantive conversation (> 1 human msg or > 10 chars)
        if prof.private_human_msg_count >= 2:
            continue

        priv_msgs = [
            (m[0] or "").strip()
            for m in conn.execute(
                """
                SELECT m.body
                FROM messages m
                JOIN conversations conv
                  ON conv.account_id = m.account_id AND conv.conversation_id = m.conversation_id
                WHERE m.account_id = ?
                  AND conv.kind = 'private'
                  AND m.conversation_id IN (
                      SELECT ?
                      UNION
                      SELECT s.conversation_id
                      FROM members s
                      WHERE s.account_id = m.account_id AND s.contact_id = ?
                  )
                  AND m.kind NOT IN ('system', 'revoke')
                  AND trim(COALESCE(m.body, '')) != ''
                LIMIT 3
                """,
                (account_id, cid, cid),
            ).fetchall()
        ]
        if len(priv_msgs) >= 2:
            continue
        if len(priv_msgs) == 1 and (len(priv_msgs[0]) > 10 or GROUP_FREIGHT_INQUIRY_RE.search(priv_msgs[0])):
            continue

        conn.execute(
            """
            UPDATE contacts
            SET role = 'merchant',
                role_source = 'rule',
                role_reason = '私聊新好友待破冰',
                role_classified_at = ?,
                role_version = role_version + 1
            WHERE account_id = ? AND contact_id = ? AND role = 'unknown' AND role_locked = 0
            """,
            (now_str, account_id, cid),
        )
        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked, summary,
                analysis_version, updated_at
            ) VALUES (?, ?, '待破冰', 0, '新添加私聊好友，待破冰了解欧区头程需求', 2, ?)
            ON CONFLICT(account_id, contact_id) DO NOTHING
            """,
            (account_id, cid, now_str),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, '新好友破冰：了解欧区头程货品与目的国需求', NULL, 'open', 'ai', NULL, '', ?, ?, ?)
            """,
            (f"td-{uuid.uuid4().hex[:12]}", account_id, cid, f"icebreak:{cid}", now_str, now_str),
        )
        admitted_ids.append(cid)

    if admitted_ids:
        conn.commit()
    return {"admitted": len(admitted_ids), "contact_ids": admitted_ids}


def seed_new_merchant_icebreaks(
    conn: sqlite3.Connection,
    account_id: str,
    contact_ids: list[str] | set[str],
    *,
    now: datetime | None = None,
) -> dict:
    """Ensure newly classified direct-communication merchants (such as buyer-pulled docking groups)
    who are still in '待破冰' with 0 todos and 0 demand entries receive a deduplicated icebreak todo.
    """
    unique_cids = [cid for cid in dict.fromkeys(contact_ids) if cid]
    if not unique_cids:
        return {"seeded": 0, "contact_ids": []}

    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)

    excluded = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    }

    member_to_primary_seed, _ = load_company_link_maps(conn, account_id)
    seeded_ids: list[str] = []
    for cid in unique_cids:
        if cid in excluded or cid in member_to_primary_seed:
            continue
        c_row = conn.execute(
            """
            SELECT role, identity_state, is_self
            FROM contacts
            WHERE account_id = ? AND contact_id = ?
            """,
            (account_id, cid),
        ).fetchone()
        if not c_row or c_row["is_self"] or c_row["identity_state"] != "active" or c_row["role"] != "merchant":
            continue

        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked, summary,
                analysis_version, updated_at
            ) VALUES (?, ?, '待破冰', 0, '新建联客户（拉群/直接沟通），待破冰了解欧区头程需求', 2, ?)
            ON CONFLICT(account_id, contact_id) DO NOTHING
            """,
            (account_id, cid, now_str),
        )
        mc = conn.execute(
            "SELECT stage FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        ).fetchone()
        if not mc or mc["stage"] != "待破冰":
            continue

        has_todo = conn.execute(
            "SELECT 1 FROM merchant_todos WHERE account_id = ? AND contact_id = ? LIMIT 1",
            (account_id, cid),
        ).fetchone()
        if has_todo:
            continue

        has_demand = conn.execute(
            "SELECT 1 FROM merchant_demand_entries WHERE account_id = ? AND contact_id = ? LIMIT 1",
            (account_id, cid),
        ).fetchone()
        if has_demand:
            continue

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, '新客破冰：了解欧区头程货品与目的国需求', NULL, 'open', 'ai', NULL, '', ?, ?, ?)
            """,
            (f"td-{uuid.uuid4().hex[:12]}", account_id, cid, f"icebreak:{cid}", now_str, now_str),
        )
        if cur.rowcount > 0:
            seeded_ids.append(cid)

    if seeded_ids:
        conn.commit()
    return {"seeded": len(seeded_ids), "contact_ids": seeded_ids}


def run_preshipment_patrol(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Run 0-Token deterministic patrol (direct-to-open, skipping '备货中' / '暂缓' / '无效'):
    1) Merge 48h+ unverified_intent rows into at most 1 open verify_intent:* todo per merchant in ('询价中', '方案对接');
    2) Auto-withdraw open/suggested AI provider_timeout:* todos once answered;
    3) Create direct-open provider_timeout:* todos for group freight inquiries unanswered >= 6h.
    """
    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)

    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    for sec_id in member_to_primary:
        clear_presales_ai_todos(conn, account_id, sec_id)

    muted_or_ordered = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM merchant_cards WHERE account_id=? AND stage IN ('备货中', '暂缓', '无效')",
            (account_id,),
        )
    }
    excluded_scope = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    }
    skip_merchants = muted_or_ordered | excluded_scope

    # --- 1. 48h Unverified Intent Patrol (stage-scoped to '询价中'/'方案对接' on primary card, merged 1-per-company) ---
    intent_todos_created = 0
    intents = conn.execute(
        """
        SELECT d.entry_id,
               COALESCE(cl.primary_contact_id, d.contact_id) AS owner_cid,
               d.contact_id,
               d.event_date, d.summary, d.evidence_msg_ids, d.dedupe_key, d.created_at
        FROM merchant_demand_entries d
        LEFT JOIN merchant_company_links cl
          ON cl.account_id = d.account_id AND cl.member_contact_id = d.contact_id
        JOIN contacts c
          ON c.account_id = d.account_id AND c.contact_id = COALESCE(cl.primary_contact_id, d.contact_id)
        JOIN merchant_cards mc
          ON mc.account_id = d.account_id AND mc.contact_id = COALESCE(cl.primary_contact_id, d.contact_id)
        WHERE d.account_id = ?
          AND d.order_status = 'unverified_intent'
          AND d.category = '备货意向'
          AND mc.stage IN ('询价中', '方案对接')
          AND c.role = 'merchant' AND c.is_self = 0 AND c.identity_state = 'active'
        ORDER BY d.event_date DESC, d.created_at DESC, d.entry_id DESC
        """,
        (account_id,),
    ).fetchall()

    qualifying_by_cid: dict[str, list[tuple[sqlite3.Row, str | None]]] = {}
    for row in intents:
        cid = row["owner_cid"]
        if cid in skip_merchants:
            continue
        ev_ids: list[str] = []
        if row["evidence_msg_ids"]:
            try:
                parsed_ev = json.loads(row["evidence_msg_ids"])
                if isinstance(parsed_ev, list):
                    ev_ids = [x for x in parsed_ev if isinstance(x, str)]
            except (ValueError, TypeError):
                ev_ids = []

        anchor_dt: datetime | None = None
        if ev_ids:
            m_row = conn.execute(
                "SELECT sent_at FROM messages WHERE account_id=? AND message_id=?",
                (account_id, ev_ids[0]),
            ).fetchone()
            if m_row:
                anchor_dt = _parse_iso(m_row["sent_at"])
        if anchor_dt is None:
            anchor_dt = _parse_iso(row["created_at"]) or _parse_iso(f"{row['event_date']}T00:00:00Z")
        if anchor_dt is None:
            continue

        age_hours = (ref_now - anchor_dt).total_seconds() / 3600.0
        if age_hours < INTENT_VERIFY_DELAY_HOURS:
            continue

        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        has_later_order = conn.execute(
            f"""
            SELECT 1 FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({c_ph})
              AND order_status = 'ordered' AND order_no != ''
              AND event_date >= ?
            LIMIT 1
            """,
            [account_id, *cluster_ids, row["event_date"]],
        ).fetchone()
        if has_later_order:
            continue

        qualifying_by_cid.setdefault(cid, []).append((row, ev_ids[0] if ev_ids else None))

    intent_todos_cleaned = 0
    if qualifying_by_cid:
        q_placeholders = ",".join("?" for _ in qualifying_by_cid)
        cur_clean = conn.execute(
            f"""
            DELETE FROM merchant_todos
            WHERE account_id = ?
              AND status IN ('open', 'suggested')
              AND source = 'ai'
              AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
              AND contact_id NOT IN ({q_placeholders})
            """,
            [account_id, *qualifying_by_cid.keys()],
        )
        intent_todos_cleaned += int(cur_clean.rowcount or 0)
    else:
        cur_clean = conn.execute(
            """
            DELETE FROM merchant_todos
            WHERE account_id = ?
              AND status IN ('open', 'suggested')
              AND source = 'ai'
              AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
            """,
            (account_id,),
        )
        intent_todos_cleaned += int(cur_clean.rowcount or 0)

    for cid, group in qualifying_by_cid.items():
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        latest_row, latest_ev_id = group[0]
        target_key = f"verify_intent:{latest_row['dedupe_key']}"
        summary_clean = (latest_row["summary"] or "").strip()
        if len(group) == 1:
            merged_title = f"核实平台未下单：{summary_clean[:35]}"
        else:
            merged_title = f"核实平台未下单（共{len(group)}批）：{summary_clean[:30]}"

        existing_vi = conn.execute(
            f"""
            SELECT todo_id, title, status, source, dedupe_key
            FROM merchant_todos
            WHERE account_id = ?
              AND contact_id IN ({c_ph})
              AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
            ORDER BY created_at DESC, todo_id DESC
            """,
            [account_id, *cluster_ids],
        ).fetchall()
        active_vi = [r for r in existing_vi if r["status"] in {"open", "suggested"} and r["source"] == "ai"]

        dismissed_mids = {
            r[0]
            for r in conn.execute(
                f"""
                SELECT evidence_msg_id
                FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({c_ph})
                  AND evidence_msg_id IS NOT NULL
                  AND (status IN ('dismissed', 'done') OR (status = 'open' AND source = 'manual'))
                """,
                [account_id, *cluster_ids],
            ).fetchall()
        }
        if (latest_ev_id and latest_ev_id in dismissed_mids) or any(
            r["dedupe_key"] == target_key and (r["status"] in {"done", "dismissed"} or r["source"] == "manual")
            for r in existing_vi
        ):
            for stale in active_vi:
                conn.execute("DELETE FROM merchant_todos WHERE todo_id = ?", (stale["todo_id"],))
                intent_todos_cleaned += 1
            continue
        if active_vi:
            keep = active_vi[0]
            for extra in active_vi[1:]:
                conn.execute("DELETE FROM merchant_todos WHERE todo_id = ?", (extra["todo_id"],))
            if keep["dedupe_key"] != target_key or keep["title"] != merged_title or keep["status"] != "open":
                key_changed = keep["dedupe_key"] != target_key
                conn.execute(
                    """
                    UPDATE merchant_todos
                    SET title = ?, status = 'open', evidence_msg_id = ?, dedupe_key = ?, updated_at = ?
                    WHERE todo_id = ?
                    """,
                    (merged_title, latest_ev_id, target_key, now_str, keep["todo_id"]),
                )
                if key_changed:
                    intent_todos_created += 1
        else:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO merchant_todos (
                    todo_id, account_id, contact_id, title, due_date,
                    status, source, evidence_msg_id, completion_note, dedupe_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    f"td-{uuid.uuid4().hex[:12]}",
                    account_id,
                    cid,
                    merged_title,
                    latest_ev_id,
                    target_key,
                    now_str,
                    now_str,
                ),
            )
            if cur.rowcount > 0:
                intent_todos_created += 1

    # --- 2. Auto-withdraw answered open/suggested AI provider_timeout:* todos ---
    responder_ids: set[str] = set()
    bot_ids: set[str] = set()
    active_merchants: set[str] = set()
    for r in conn.execute(
        """
        SELECT contact_id, is_self, role, identity_state,
               COALESCE(NULLIF(trim(remark),''), NULLIF(trim(nickname),''), '') AS display_name
        FROM contacts
        WHERE account_id = ?
        """,
        (account_id,),
    ):
        cid = r["contact_id"]
        if r["is_self"]:
            responder_ids.add(cid)
        elif is_bot_name(r["display_name"]):
            bot_ids.add(cid)
        elif r["role"] in {"provider", "platform"}:
            responder_ids.add(cid)
        elif (
            r["role"] == "merchant"
            and r["identity_state"] == "active"
            and cid not in skip_merchants
            and cid not in member_to_primary
        ):
            active_merchants.add(cid)

    provider_timeout_todos_withdrawn = 0
    existing_timeouts = conn.execute(
        """
        SELECT todo_id, contact_id, evidence_msg_id
        FROM merchant_todos
        WHERE account_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'provider_timeout:%'
        """,
        (account_id,),
    ).fetchall()

    for td in existing_timeouts:
        ev_mid = td["evidence_msg_id"]
        if not ev_mid:
            continue
        q_msg = conn.execute(
            "SELECT conversation_id, sent_at FROM messages WHERE account_id=? AND message_id=?",
            (account_id, ev_mid),
        ).fetchone()
        if not q_msg:
            continue
        replies = conn.execute(
            """
            SELECT sender_id, body
            FROM messages
            WHERE account_id = ?
              AND conversation_id = ?
              AND sent_at > ?
              AND kind NOT IN ('system', 'revoke')
            """,
            (account_id, q_msg["conversation_id"], q_msg["sent_at"]),
        ).fetchall()
        answered = any(
            (rep["sender_id"] in responder_ids)
            and (rep["sender_id"] not in bot_ids)
            and not POST_SHIPMENT_PROVIDER_NOISE_RE.search(rep["body"] or "")
            for rep in replies
        )
        if answered:
            conn.execute(
                "DELETE FROM merchant_todos WHERE todo_id = ? AND status IN ('open', 'suggested') AND source = 'ai'",
                (td["todo_id"],),
            )
            provider_timeout_todos_withdrawn += 1

    # --- 3. 6h Group Freight Inquiry Unanswered Patrol ---
    provider_timeout_todos_created = 0
    group_rows = conn.execute(
        """
        SELECT s.conversation_id, s.contact_id
        FROM members s
        JOIN conversations conv
          ON conv.account_id = s.account_id AND conv.conversation_id = s.conversation_id
        WHERE s.account_id = ? AND conv.kind = 'group'
        """,
        (account_id,),
    ).fetchall()

    groups_by_merchant: dict[str, list[str]] = {}
    for gr in group_rows:
        owner_cid = member_to_primary.get(gr["contact_id"], gr["contact_id"])
        if owner_cid in active_merchants:
            rooms = groups_by_merchant.setdefault(owner_cid, [])
            if gr["conversation_id"] not in rooms:
                rooms.append(gr["conversation_id"])

    for cid, room_ids in groups_by_merchant.items():
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        for room_id in room_ids:
            last_m = conn.execute(
                f"""
                SELECT message_id, sent_at, body
                FROM messages
                WHERE account_id = ?
                  AND conversation_id = ?
                  AND sender_id IN ({c_ph})
                  AND kind IN ('text', 'quote')
                  AND trim(COALESCE(body, '')) != ''
                ORDER BY sent_at DESC, message_id DESC
                LIMIT 1
                """,
                [account_id, room_id, *cluster_ids],
            ).fetchone()
            if not last_m:
                continue
            body = (last_m["body"] or "").strip()
            if is_closing_ack(body) or not GROUP_FREIGHT_INQUIRY_RE.search(body):
                continue
            sent_dt = _parse_iso(last_m["sent_at"])
            if sent_dt is None:
                continue
            elapsed_h = (ref_now - sent_dt).total_seconds() / 3600.0
            if elapsed_h < PROVIDER_TIMEOUT_HOURS:
                continue

            after_rows = conn.execute(
                """
                SELECT sender_id, body
                FROM messages
                WHERE account_id = ?
                  AND conversation_id = ?
                  AND sent_at > ?
                  AND kind NOT IN ('system', 'revoke')
                """,
                (account_id, room_id, last_m["sent_at"]),
            ).fetchall()
            answered = any(
                (ar["sender_id"] in responder_ids)
                and (ar["sender_id"] not in bot_ids)
                and not POST_SHIPMENT_PROVIDER_NOISE_RE.search(ar["body"] or "")
                for ar in after_rows
            )
            if answered:
                continue

            timeout_key = f"provider_timeout:{last_m['message_id']}"
            already_tracked = conn.execute(
                f"""
                SELECT 1
                FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({c_ph})
                  AND (
                      dedupe_key = ?
                      OR (
                          evidence_msg_id = ?
                          AND (status IN ('dismissed', 'done') OR (status = 'open' AND source = 'manual'))
                      )
                  )
                LIMIT 1
                """,
                [account_id, *cluster_ids, timeout_key, last_m["message_id"]],
            ).fetchone()
            if already_tracked:
                continue

            snippet = re.sub(r"\s+", " ", body)[:30]
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO merchant_todos (
                    todo_id, account_id, contact_id, title, due_date,
                    status, source, evidence_msg_id, completion_note, dedupe_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    f"td-{uuid.uuid4().hex[:12]}",
                    account_id,
                    cid,
                    f"催服务商响应：{snippet}",
                    last_m["message_id"],
                    timeout_key,
                    now_str,
                    now_str,
                ),
            )
            if cur.rowcount > 0:
                provider_timeout_todos_created += 1

    conn.commit()
    return {
        "intent_todos_created": intent_todos_created,
        "provider_timeout_todos_created": provider_timeout_todos_created,
        "provider_timeout_todos_withdrawn": provider_timeout_todos_withdrawn,
    }
