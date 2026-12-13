"""Bi-weekly price-card / shipping-poster batch campaign activation engine (Method 1)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
import uuid

from ..contacts.scope import decisions as scope_decisions
from .company_links import load_company_link_maps
from .follow_up_rules import UNCONVERTED_STAGES, normalize_stage, parse_iso_date, parse_iso_dt

CAMPAIGN_CYCLE_DAYS = 15
DEFAULT_MIN_SILENT_DAYS = 10


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _select_eligible_unconverted_merchants(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    stages: list[str],
    min_silent_days: int,
    ref_now: datetime,
) -> list[str]:
    valid_stages = [
        s
        for s in dict.fromkeys(normalize_stage(raw) for raw in stages if (raw or "").strip())
        if s in UNCONVERTED_STAGES
    ]
    if not valid_stages:
        return []
    valid_stage_set = set(valid_stages)

    rows = conn.execute(
        """
        SELECT c.contact_id, mc.stage, mc.last_followed_at, mc.updated_at, mc.next_follow_up_at
        FROM contacts c
        LEFT JOIN merchant_cards mc
          ON mc.account_id = c.account_id AND mc.contact_id = c.contact_id
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
          AND c.role = 'merchant'
        ORDER BY COALESCE(mc.updated_at, '') ASC, c.contact_id ASC
        """,
        (account_id,),
    ).fetchall()
    if not rows:
        return []

    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    decisions = scope_decisions(conn, account_id, contact_ids={r["contact_id"] for r in rows})

    primary_candidates: list[sqlite3.Row] = []
    all_cluster_members: list[str] = []
    for r in rows:
        cid = r["contact_id"]
        if cid in member_to_primary or not decisions[cid].included:
            continue
        if normalize_stage(r["stage"]) not in valid_stage_set:
            continue
        primary_candidates.append(r)
        all_cluster_members.append(cid)
        all_cluster_members.extend(primary_to_members.get(cid, []))

    if not primary_candidates:
        return []

    latest_inbound_by_sender: dict[str, str] = {}
    open_non_campaign_owners: set[str] = set()
    dedup_members = list(dict.fromkeys(all_cluster_members))
    for i in range(0, len(dedup_members), 400):
        chunk = dedup_members[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        for sid, max_ts in conn.execute(
            f"""
            SELECT sender_id, MAX(sent_at)
            FROM messages
            WHERE account_id = ?
              AND sender_id IN ({ph})
              AND kind NOT IN ('system', 'revoke')
            GROUP BY sender_id
            """,
            [account_id, *chunk],
        ):
            if sid and max_ts:
                latest_inbound_by_sender[sid] = max_ts

        for (td_cid,) in conn.execute(
            f"""
            SELECT DISTINCT contact_id
            FROM merchant_todos
            WHERE account_id = ?
              AND contact_id IN ({ph})
              AND status IN ('open', 'suggested')
              AND COALESCE(dedupe_key, '') NOT LIKE 'campaign:%'
            """,
            [account_id, *chunk],
        ):
            if td_cid:
                open_non_campaign_owners.add(member_to_primary.get(td_cid, td_cid))

    threshold_days = max(0, int(min_silent_days))
    eligible: list[str] = []
    for r in primary_candidates:
        cid = r["contact_id"]
        if cid in open_non_campaign_owners:
            continue
        if parse_iso_date(r["next_follow_up_at"]) is not None:
            continue
        if threshold_days > 0:
            cluster_ids = [cid, *primary_to_members.get(cid, [])]
            timestamps = [
                ts
                for ts in [r["last_followed_at"], *(latest_inbound_by_sender.get(m) for m in cluster_ids)]
                if ts
            ]
            if not timestamps and r["updated_at"]:
                timestamps = [r["updated_at"]]
            if timestamps:
                parsed_dts = [dt for ts in timestamps if (dt := parse_iso_dt(ts)) is not None]
                if parsed_dts:
                    latest_touch = max(parsed_dts)
                    elapsed_days = (ref_now - latest_touch).total_seconds() / 86400.0
                    if elapsed_days < float(threshold_days):
                        continue
        eligible.append(cid)
    return eligible


def get_campaign_status(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now: datetime | None = None,
) -> dict:
    """Read-only summary of latest price-card campaign wave, completion counts, and 15-day due indicator."""
    ref_now = now or datetime.now(timezone.utc)
    wave = conn.execute(
        """
        SELECT wave_id, title, created_at, target_count, min_silent_days
        FROM campaign_waves
        WHERE account_id = ?
        ORDER BY created_at DESC, rowid DESC
        LIMIT 1
        """,
        (account_id,),
    ).fetchone()

    default_eligible = len(
        _select_eligible_unconverted_merchants(
            conn,
            account_id,
            stages=list(UNCONVERTED_STAGES),
            min_silent_days=DEFAULT_MIN_SILENT_DAYS,
            ref_now=ref_now,
        )
    )

    if wave is None:
        return {
            "wave_id": None,
            "title": "",
            "created_at": None,
            "days_since_last_wave": None,
            "cycle_due": False,
            "open_count": 0,
            "done_count": 0,
            "target_count": 0,
            "default_eligible_count": default_eligible,
        }

    wid = wave["wave_id"]
    prefix = f"campaign:{wid}:%"
    counts_row = conn.execute(
        """
        SELECT
            SUM(CASE WHEN status IN ('open', 'suggested') THEN 1 ELSE 0 END) AS open_cnt,
            SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_cnt
        FROM merchant_todos
        WHERE account_id = ? AND COALESCE(dedupe_key, '') LIKE ?
        """,
        (account_id, prefix),
    ).fetchone()
    open_cnt = int(counts_row["open_cnt"] or 0) if counts_row else 0
    done_cnt = int(counts_row["done_cnt"] or 0) if counts_row else 0

    created_dt = parse_iso_dt(wave["created_at"])
    days_since: int | None = None
    if created_dt is not None:
        days_since = max(0, int((ref_now - created_dt).total_seconds() // 86400))

    return {
        "wave_id": wid,
        "title": wave["title"] or "",
        "created_at": wave["created_at"],
        "days_since_last_wave": days_since,
        "cycle_due": bool(days_since is not None and days_since >= CAMPAIGN_CYCLE_DAYS),
        "open_count": open_cnt,
        "done_count": done_cnt,
        "target_count": int(wave["target_count"] or 0),
        "default_eligible_count": default_eligible,
    }


def preview_or_launch_campaign_wave(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    title: str,
    stages: list[str] | None = None,
    min_silent_days: int = DEFAULT_MIN_SILENT_DAYS,
    preview_only: bool = False,
    now: datetime | None = None,
) -> dict:
    """Preview eligible unconverted merchants or launch a fresh price-card wave (replacing uncompleted old wave todos)."""
    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)
    raw_stages = list(UNCONVERTED_STAGES) if stages is None else stages
    valid_stages = [
        s
        for s in dict.fromkeys(normalize_stage(raw) for raw in raw_stages if (raw or "").strip())
        if s in UNCONVERTED_STAGES
    ]
    clamped_days = max(0, min(365, int(min_silent_days)))
    cleaned_title = (title or "").strip() or "欧区头程最新价卡与船期"

    eligible_cids = _select_eligible_unconverted_merchants(
        conn,
        account_id,
        stages=valid_stages,
        min_silent_days=clamped_days,
        ref_now=ref_now,
    )

    if preview_only:
        return {
            "preview_only": True,
            "wave_id": None,
            "title": cleaned_title,
            "stages": valid_stages,
            "min_silent_days": clamped_days,
            "target_count": len(eligible_cids),
            "contact_ids": eligible_cids,
            "summary": get_campaign_status(conn, account_id, now=ref_now),
        }

    wave_id = f"wv-{uuid.uuid4().hex[:10]}"
    todo_title = f"价卡触达：{cleaned_title}"[:200]

    # Replace uncompleted open/suggested campaign:* todos from previous waves so old price cards never stack
    conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND status IN ('open', 'suggested')
          AND COALESCE(dedupe_key, '') LIKE 'campaign:%'
        """,
        (account_id,),
    )

    conn.execute(
        """
        INSERT INTO campaign_waves (
            wave_id, account_id, title, stages_json, min_silent_days, target_count, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            wave_id,
            account_id,
            cleaned_title,
            json.dumps(valid_stages, ensure_ascii=False),
            clamped_days,
            len(eligible_cids),
            now_str,
        ),
    )

    for cid in eligible_cids:
        conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, NULL, 'open', 'ai', NULL, '', ?, ?, ?)
            """,
            (
                f"td-{uuid.uuid4().hex[:12]}",
                account_id,
                cid,
                todo_title,
                f"campaign:{wave_id}:{cid}",
                now_str,
                now_str,
            ),
        )

    conn.commit()
    return {
        "preview_only": False,
        "wave_id": wave_id,
        "title": cleaned_title,
        "stages": valid_stages,
        "min_silent_days": clamped_days,
        "target_count": len(eligible_cids),
        "contact_ids": eligible_cids,
        "summary": get_campaign_status(conn, account_id, now=ref_now),
    }
