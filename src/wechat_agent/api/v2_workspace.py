"""v2 极简工作台 API：转化漏斗 + 批量信号排序 + 跟进排期与流水 + 短连接 AI 刷新。"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import date, datetime, timezone
import json
import os
import shutil
from pathlib import Path
import httpx
import uuid
import logging
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..accounts import authorize_account
from ..contacts.classifier import classify_unknown_contacts_short_conn
from ..contacts.scope import decisions as scope_decisions
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..source.contracts import ContactKey
from ..source.probe import SourceConfig
from ..source.wechat_app import DEFAULT_WECHAT_APP_PATH, detect_macos_wechat_app
from ..source.wx_cli import Health as WxCliHealth, verified_identity_patch
from ..contacts.conversations import resolve_contact_conversations
from ..operations.worker import _source as _acquire_source
from ..source.adapter import SourceError
from ..source.coverage import QUARANTINABLE_MESSAGE_GAPS
from ..source.repository import archive_page, transaction as _repo_tx
from ..source.sync import _lease as _conversation_sync_lease
from ..v2.privacy_purge import (
    CONFIRM_PURGE_PHRASE,
    list_purged_contacts,
    load_purged_contact_ids,
    purge_contacts,
    restore_purged_contact,
)
from ..storage.db import open_existing_db
from ..time_utils import beijing_today
from ..v2.auto_patrol import admit_private_contacts, run_preshipment_patrol, seed_new_merchant_icebreaks
from ..v2.campaigns import DEFAULT_MIN_SILENT_DAYS, get_campaign_status, preview_or_launch_campaign_wave
from ..v2.auto_pipeline import (
    DEFAULT_AUTO_INTERVAL_MINUTES,
    MAX_AUTO_INTERVAL_MINUTES,
    MIN_AUTO_INTERVAL_MINUTES,
    MIN_MANUAL_SYNC_GAP_SECONDS,
    find_dirty_merchants,
)
from ..v2.company_links import (
    atomic_transaction,
    detach_contact_from_company_on_non_merchant,
    find_company_link_candidates,
    link_company_member,
    load_company_link_maps,
    load_company_members_detail,
    promote_company_primary,
    resolve_company_cluster_ids,
    resolve_primary_contact_id,
    unlink_company_member,
)
from ..v2.context_loader import _parse_iso, batch_merchant_signals, load_merchant_context
from ..v2.effective_comm import collect_effective_communications
from ..v2.follow_up_rules import (
    FollowUpStatus,
    UNCONVERTED_STAGES,
    clear_open_icebreak_todos,
    clear_open_verify_intent_todos,
    clear_presales_ai_todos,
    compute_follow_up_priority,
    compute_follow_up_status,
    effective_awaiting_reply as _effective_awaiting_reply,
    is_ordered_actionable,
    normalize_stage,
)
from ..v2.shipment_scanner import (
    advance_card_on_new_order,
    backfill_merchant_shipments,
    extract_eu_fh_orders,
    normalize_channel,
    reconcile_single_unverified_intent,
    withdraw_open_verify_intent_todos_if_clear,
)
from ..v2.summarizer import STAGES, Stage, refresh_merchant_card_short_conn

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v2", tags=["v2-workspace"])


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    raw = value.strip()[:10]
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _normalize_follow_up_date(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    parsed = _parse_iso_date(cleaned)
    if parsed is None:
        raise ValueError("下次跟进日期格式应为 YYYY-MM-DD")
    return parsed.isoformat()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _contact_exists(conn: sqlite3.Connection, account_id: str, contact_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM contacts WHERE account_id=? AND contact_id=? AND is_self=0",
        (account_id, contact_id),
    ).fetchone()
    return row is not None


class CardPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    stage: Stage | None = None

    @field_validator("stage", mode="before")
    @classmethod
    def _norm_stage(cls, v):
        return None if v is None else normalize_stage(str(v))
    stage_locked: bool | None = None
    goods_summary: str | None = Field(default=None, max_length=2000)
    route_quote: str | None = Field(default=None, max_length=2000)
    blocker: str | None = Field(default=None, max_length=2000)
    summary: str | None = Field(default=None, max_length=2000)
    manual_note: str | None = Field(default=None, max_length=8000)
    tracking_numbers: str | None = Field(default=None, max_length=2000)
    next_follow_up_at: str | None = Field(default=None, max_length=32)
    next_action: str | None = Field(default=None, max_length=500)


class FollowUpLogCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    note: str = Field(default="", max_length=2000)
    stage: Stage | None = None

    @field_validator("stage", mode="before")
    @classmethod
    def _norm_stage(cls, v):
        return None if v is None else normalize_stage(str(v))
    next_follow_up_at: str | None = Field(default=None, max_length=32)
    next_action: str | None = Field(default=None, max_length=500)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    force: bool = True


class BatchRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_ids: list[str] = Field(min_length=1, max_length=20)
    force: bool = False


class PipelineDigestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    classify_limit: int = Field(default=120, ge=0, le=500)
    refresh_limit: int = Field(default=15, ge=0, le=50)


DemandCategory = Literal[
    "发货批次", "备货意向",
    "备货计划", "询价报价", "渠道时效", "异常卡点", "合规资质", "发货单号", "其他",
]
DemandOrderStatus = Literal["ordered", "unverified_intent", "converted", "external", "cancelled"]
TodoStatus = Literal["suggested", "open", "done", "dismissed"]


class DemandEntryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    event_date: str | None = Field(default=None, max_length=32)
    category: DemandCategory = "备货意向"
    order_no: str = Field(default="", max_length=64)
    channel: str = Field(default="", max_length=16)
    summary: str = Field(min_length=1, max_length=500)


class DemandEntryResolve(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    action: Literal["convert", "external", "cancelled"]
    order_no: str = Field(default="", max_length=64)
    resolution_note: str = Field(default="", max_length=500)


class BackfillShipmentsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_id: str | None = Field(default=None, max_length=512)


class AutoTickRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    force: bool = False
    manual: bool = False


class AutoToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    enabled: bool


class AutoConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    enabled: bool | None = None
    interval_minutes: int | None = None


class TodoCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=200)
    due_date: str | None = Field(default=None, max_length=32)


class TodoPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    status: TodoStatus | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    due_date: str | None = Field(default=None, max_length=32)
    completion_note: str | None = Field(default=None, max_length=1000)
    next_todo_title: str | None = Field(default=None, max_length=200)
    next_due_date: str | None = Field(default=None, max_length=32)


class FollowUpLogPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    note: str | None = Field(default=None, max_length=1000)
    next_follow_up_at: str | None = Field(default=None, max_length=32)


class ContactRemarkPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    custom_remark: str | None = Field(default=None, max_length=120)
    contact_note: str | None = Field(default=None, max_length=2000)


class CompanyLinkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    member_contact_id: str = Field(min_length=1, max_length=512)
    role_label: str = Field(default="", max_length=40)


class CompanyPrimaryPromote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    new_primary_contact_id: str = Field(min_length=1, max_length=512)
    old_primary_role_label: str = Field(default="", max_length=40)



_MERCHANT_CARD_SELECT = """
    SELECT
        c.contact_id,
        c.role,
        c.role_version,
        c.role_locked,
        COALESCE(NULLIF(trim(c.custom_remark),''), NULLIF(trim(c.remark),''), NULLIF(trim(c.nickname),''), c.contact_id) AS display_name,
        c.custom_remark, c.contact_note,
        c.remark, c.nickname,
        mc.stage, mc.stage_locked, mc.goods_summary, mc.route_quote,
        mc.blocker, mc.summary, mc.evidence_msg_ids,
        mc.suggested_role, mc.role_reason,
        mc.manual_note, mc.tracking_numbers,
        mc.next_follow_up_at, mc.next_action, mc.last_followed_at,
        mc.last_analyzed_at, mc.updated_at
    FROM contacts c
    LEFT JOIN merchant_cards mc
      ON mc.account_id = c.account_id AND mc.contact_id = c.contact_id
"""


def _build_cards_for_contacts(
    conn: sqlite3.Connection,
    account_id: str,
    rows: list[sqlite3.Row],
    *,
    today: date | None = None,
) -> list[dict]:
    if not rows:
        return []
    signals = batch_merchant_signals(
        conn,
        account_id,
        {r["contact_id"] for r in rows},
    )

    all_ev_ids: list[str] = []
    seen_ev: set[str] = set()
    parsed_ev_by_cid: dict[str, list[str]] = {}
    for r in rows:
        cid = r["contact_id"]
        ids: list[str] = []
        if r["evidence_msg_ids"]:
            try:
                raw_ids = json.loads(r["evidence_msg_ids"])
                if isinstance(raw_ids, list):
                    ids = [mid for mid in raw_ids if isinstance(mid, str)]
            except (ValueError, TypeError):
                ids = []
        parsed_ev_by_cid[cid] = ids
        for mid in ids:
            if mid not in seen_ev:
                seen_ev.add(mid)
                all_ev_ids.append(mid)

    ev_rows_by_id: dict[str, sqlite3.Row] = {}
    for i in range(0, len(all_ev_ids), 400):
        chunk = all_ev_ids[i : i + 400]
        placeholders = ",".join("?" for _ in chunk)
        for er in conn.execute(
            f"""
            SELECT m.message_id, m.sent_at, m.sender_id, m.kind, m.body,
                   COALESCE(c.is_self, 0) AS is_self
            FROM messages m
            LEFT JOIN contacts c
              ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ?
              AND m.message_id IN ({placeholders})
              AND m.kind NOT IN ('system', 'revoke')
            """,
            [account_id, *chunk],
        ):
            ev_rows_by_id[er["message_id"]] = er

    today_date = today or beijing_today()

    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    members_detail_by_primary = load_company_members_detail(conn, account_id)
    cids = [r["contact_id"] for r in rows]
    owner_by_member: dict[str, str] = {}
    all_query_cids: list[str] = []
    for cid in cids:
        owner_by_member[cid] = cid
        all_query_cids.append(cid)
        for mid in primary_to_members.get(cid, []):
            owner_by_member[mid] = cid
            all_query_cids.append(mid)
    all_query_cids = list(dict.fromkeys(all_query_cids))

    todos_by_cid: dict[str, list[sqlite3.Row]] = {cid: [] for cid in cids}
    demand_count_by_cid: dict[str, int] = {cid: 0 for cid in cids}
    batch_count_by_cid: dict[str, int] = {cid: 0 for cid in cids}
    intent_count_by_cid: dict[str, int] = {cid: 0 for cid in cids}
    last_order_by_cid: dict[str, str | None] = {cid: None for cid in cids}
    orders_by_cid: dict[str, list[str]] = {cid: [] for cid in cids}
    for i in range(0, len(all_query_cids), 400):
        chunk = all_query_cids[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        for tr in conn.execute(
            f"""
            SELECT contact_id, todo_id, title, due_date, status, source, dedupe_key, created_at
            FROM merchant_todos
            WHERE account_id = ? AND contact_id IN ({ph}) AND status IN ('open', 'suggested')
            ORDER BY
                CASE status WHEN 'open' THEN 0 ELSE 1 END,
                CASE WHEN COALESCE(dedupe_key, '') LIKE 'campaign:%' THEN 1 ELSE 0 END,
                CASE WHEN due_date IS NULL OR due_date = '' THEN 0 ELSE 1 END,
                due_date ASC,
                created_at DESC
            """,
            [account_id, *chunk],
        ):
            owner_cid = owner_by_member.get(tr["contact_id"])
            if owner_cid in todos_by_cid:
                todos_by_cid[owner_cid].append(tr)
        for dr in conn.execute(
            f"""
            SELECT contact_id,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN order_status = 'ordered' THEN 1 ELSE 0 END) AS batch_cnt,
                   SUM(CASE WHEN order_status = 'unverified_intent' AND category = '备货意向' THEN 1 ELSE 0 END) AS intent_cnt,
                   MAX(CASE WHEN order_status = 'ordered' THEN event_date ELSE NULL END) AS last_order_date
            FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({ph})
            GROUP BY contact_id
            """,
            [account_id, *chunk],
        ):
            owner_cid = owner_by_member.get(dr["contact_id"])
            if owner_cid is None:
                continue
            demand_count_by_cid[owner_cid] = demand_count_by_cid.get(owner_cid, 0) + int(dr["cnt"] or 0)
            batch_count_by_cid[owner_cid] = batch_count_by_cid.get(owner_cid, 0) + int(dr["batch_cnt"] or 0)
            intent_count_by_cid[owner_cid] = intent_count_by_cid.get(owner_cid, 0) + int(dr["intent_cnt"] or 0)
            prev_last = last_order_by_cid.get(owner_cid)
            cur_last = dr["last_order_date"]
            if cur_last and (prev_last is None or cur_last > prev_last):
                last_order_by_cid[owner_cid] = cur_last
        for orow in conn.execute(
            f"""
            SELECT contact_id, order_no
            FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({ph}) AND order_no IS NOT NULL AND trim(order_no) != ''
            ORDER BY event_date DESC, created_at DESC
            """,
            [account_id, *chunk],
        ):
            owner_cid = owner_by_member.get(orow["contact_id"])
            val = (orow["order_no"] or "").strip()
            if owner_cid in orders_by_cid and val and val not in orders_by_cid[owner_cid]:
                orders_by_cid[owner_cid].append(val)

    cards: list[dict] = []
    for r in rows:
        cid = r["contact_id"]
        current_stage = normalize_stage(r["stage"])
        sig = signals.get(cid)
        last_msg_at = sig.last_message_at if sig else None
        raw_awaiting = sig.awaiting_reply if sig else False
        silent_hours = sig.silent_hours if sig else None
        effective_awaiting = _effective_awaiting_reply(
            awaiting_reply=raw_awaiting,
            last_message_at=last_msg_at,
            last_followed_at=r["last_followed_at"],
        )
        contact_todos = todos_by_cid.get(cid, [])
        open_todos = [t for t in contact_todos if t["status"] == "open"]
        suggested_todos = [t for t in contact_todos if t["status"] == "suggested"]
        manual_open_todos = [t for t in open_todos if t["source"] == "manual"]
        ai_open_todos = [t for t in open_todos if t["source"] == "ai"]
        manual_immediate_todos = [t for t in manual_open_todos if not (t["due_date"] or "").strip()]
        ai_immediate_todos = [t for t in ai_open_todos if not (t["due_date"] or "").strip()]
        open_due_dates = sorted(
            [t["due_date"] for t in open_todos if t["due_date"] and _parse_iso_date(t["due_date"]) is not None]
        )
        has_immediate_todo = bool(manual_immediate_todos or ai_immediate_todos)
        has_manual_immediate_todo = bool(manual_immediate_todos)
        effective_next_due = open_due_dates[0] if open_due_dates else r["next_follow_up_at"]
        parsed_effective_due = _parse_iso_date(effective_next_due)
        next_todo_due_date = (
            None
            if (has_immediate_todo and parsed_effective_due is not None and parsed_effective_due > today_date)
            else effective_next_due
        )
        next_todo_title = (
            open_todos[0]["title"]
            if open_todos
            else (suggested_todos[0]["title"] if suggested_todos else (r["next_action"] or ""))
        )

        priority, badge, sort_hours = compute_follow_up_priority(
            stage=current_stage,
            awaiting_reply=raw_awaiting,
            silent_hours=silent_hours,
            has_messages=last_msg_at is not None,
            next_follow_up_at=effective_next_due,
            last_followed_at=r["last_followed_at"],
            last_message_at=last_msg_at,
            today=today_date,
            open_todo_count=len(open_todos),
            has_immediate_todo=has_immediate_todo,
            has_manual_immediate_todo=has_manual_immediate_todo,
            suggested_todo_count=len(suggested_todos),
            unverified_intent_count=intent_count_by_cid.get(cid, 0),
            private_awaiting_reply=sig.private_awaiting_reply if sig else False,
            shipment_batch_count=batch_count_by_cid.get(cid, 0),
            last_order_date=last_order_by_cid.get(cid),
        )
        status = compute_follow_up_status(
            stage=current_stage,
            priority=priority,
            next_follow_up_at=effective_next_due,
            today=today_date,
        )
        ordered_actionable = is_ordered_actionable(
            stage=current_stage,
            next_follow_up_at=effective_next_due,
            has_immediate_todo=has_immediate_todo,
            today=today_date,
        )
        in_todo_inbox = (
            status in {"todo", "scheduled"}
            if current_stage in UNCONVERTED_STAGES
            else ordered_actionable
        )
        priv_awaiting_flag = sig.private_awaiting_reply if sig else False
        eff_priv_awaiting = _effective_awaiting_reply(
            awaiting_reply=priv_awaiting_flag,
            last_message_at=last_msg_at,
            last_followed_at=r["last_followed_at"],
        )
        has_due_today_or_overdue = parsed_effective_due is not None and parsed_effective_due <= today_date
        has_urgent_priv_reply = eff_priv_awaiting and (silent_hours if silent_hours is not None else 999999.0) <= 72.0
        campaign_only_todo = bool(
            current_stage in UNCONVERTED_STAGES
            and status == "todo"
            and not has_due_today_or_overdue
            and not has_manual_immediate_todo
            and not has_urgent_priv_reply
            and len(ai_immediate_todos) > 0
            and all((t["dedupe_key"] or "").startswith("campaign:") for t in ai_immediate_todos)
        )
        ev_ids = parsed_ev_by_cid[cid]
        cards.append({
            "contact_id": cid,
            "role": r["role"],
            "role_version": r["role_version"],
            "role_locked": bool(r["role_locked"]),
            "display_name": r["display_name"],
            "custom_remark": r["custom_remark"] or "",
            "contact_note": r["contact_note"] or r["manual_note"] or "",
            "copy_name": r["remark"] or r["nickname"] or cid,
            "linked_members": members_detail_by_primary.get(cid, []),
            "stage": current_stage,
            "stage_locked": bool(r["stage_locked"]),
            "goods_summary": r["goods_summary"] or "",
            "route_quote": r["route_quote"] or "",
            "blocker": r["blocker"] or "",
            "summary": r["summary"] or "",
            "evidence_msg_ids": ev_ids,
            "evidence_snippets": [
                {
                    "message_id": mid,
                    "sent_at": ev_rows_by_id[mid]["sent_at"],
                    "sender_label": (
                        "商家"
                        if ev_rows_by_id[mid]["sender_id"] == cid
                        else ("我方" if ev_rows_by_id[mid]["is_self"] else "其他")
                    ),
                    "text": (
                        (ev_rows_by_id[mid]["body"] or "").strip()
                        or f"[{ev_rows_by_id[mid]['kind']}消息]"
                    )[:120],
                }
                for mid in ev_ids
                if mid in ev_rows_by_id
            ],
            "suggested_role": "merchant" if (bool(r["role_locked"]) and r["role"] == "merchant") else (r["suggested_role"] or "merchant"),
            "role_reason": "" if (bool(r["role_locked"]) and r["role"] == "merchant") else (r["role_reason"] or ""),
            "manual_note": r["contact_note"] or r["manual_note"] or "",
            "tracking_numbers": ", ".join(
                dict.fromkeys(
                    [
                        *(tok.strip() for tok in (r["tracking_numbers"] or "").replace("，", ",").split(",") if tok.strip()),
                        *orders_by_cid.get(cid, []),
                    ]
                )
            ),
            "next_follow_up_at": effective_next_due,
            "next_action": next_todo_title,
            "open_todo_count": len(open_todos),
            "manual_open_todo_count": len(manual_open_todos),
            "manual_immediate_todo_count": len(manual_immediate_todos),
            "ai_open_todo_count": len(ai_open_todos),
            "ai_immediate_todo_count": len(ai_immediate_todos),
            "suggested_todo_count": len(suggested_todos),
            "next_todo_title": next_todo_title,
            "next_todo_due_date": next_todo_due_date,
            "demand_entry_count": demand_count_by_cid.get(cid, 0),
            "shipment_batch_count": batch_count_by_cid.get(cid, 0),
            "unverified_intent_count": intent_count_by_cid.get(cid, 0),
            "last_order_date": last_order_by_cid.get(cid),
            "last_followed_at": r["last_followed_at"],
            "last_message_at": last_msg_at,
            "awaiting_reply": effective_awaiting,
            "silent_hours": silent_hours,
            "follow_up_priority": priority,
            "follow_up_badge": badge,
            "follow_up_status": status,
            "in_todo_inbox": in_todo_inbox,
            "campaign_only_todo": campaign_only_todo,
            "last_analyzed_at": r["last_analyzed_at"],
            "_sort_hours": sort_hours,
        })
    return cards


def build_merchant_card_response(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    *,
    today: date | None = None,
) -> dict:
    """构建与 GET /api/v2/merchants 单项完全同构的完整商家卡片响应。"""
    primary_id = resolve_primary_contact_id(conn, account_id, contact_id)
    row = conn.execute(
        f"{_MERCHANT_CARD_SELECT} WHERE c.account_id = ? AND c.contact_id = ? AND c.is_self = 0",
        (account_id, primary_id),
    ).fetchone()
    if row is None:
        return {}
    card = _build_cards_for_contacts(conn, account_id, [row], today=today)[0]
    card.pop("_sort_hours", None)
    return card


@router.get("/merchants")
def list_v2_merchants(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    stage: str = Query(default="all"),
    q: str = Query(default="", max_length=256),
):
    """返回转化漏斗计数、四态跟进计数、今日必跟数与按优先级排序的业务商家列表。"""
    if getattr(request.app.state.settings, "is_cloud_mode", False):
        with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
            cols = conn.execute("SELECT COUNT(*) AS total, SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS active, MAX(last_push_at) AS last_push FROM collector_accounts").fetchone()
            total_c = int(cols["total"] or 0) if cols else 0
            active_c = int(cols["active"] or 0) if cols else 0
            last_push = cols["last_push"] if cols else None
        return {
            "status": "ready" if active_c > 0 else "unconfigured",
            "wechat_version": "",
            "wx_cli_reachable": active_c > 0,
            "wx_cli_version": "cloud-collector-v2",
            "identity_patch_verified": True,
            "configured": total_c > 0,
            "base_url": "cloud://collector-push",
            "bound_account_name": f"云端共享池（{active_c} 台工作微信采集端）",
            "last_sync_at": last_push,
            "headline": f"云端推送采集正常（已绑定 {active_c} 个工作微信）" if active_c > 0 else "待在「团队与采集」添加工作微信采集席位",
            "detail": "各成员 Mac 守护进程静默增量推送纯文本消息至云端共享池。",
            "fix_command": "",
        }

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)

        rows = conn.execute(
            f"""
            {_MERCHANT_CARD_SELECT}
            WHERE c.account_id = ? AND c.is_self = 0 AND c.identity_state = 'active' AND c.role = 'merchant'
            """,
            (account_id,),
        ).fetchall()

        member_to_primary, _ = load_company_link_maps(conn, account_id)
        decisions = scope_decisions(conn, account_id, contact_ids={r["contact_id"] for r in rows})
        included_rows = [
            r
            for r in rows
            if r["contact_id"] not in member_to_primary and decisions[r["contact_id"]].included
        ]
        all_cards = _build_cards_for_contacts(conn, account_id, included_rows)

        funnel_counts = {s: 0 for s in STAGES}
        status_counts = {
            "pending_confirm": 0,
            "todo": 0,
            "scheduled": 0,
            "unconverted": 0,
            "ordered": 0,
            "active": 0,
            "archived": 0,
        }
        due_count = 0
        items = []
        needle = q.strip().lower()

        for card in all_cards:
            current_stage = card["stage"]
            if current_stage in funnel_counts:
                funnel_counts[current_stage] += 1

            st = card["follow_up_status"]
            actionable_ordered = st == "ordered" and bool(card.get("in_todo_inbox"))
            if st == "archived":
                status_counts["archived"] += 1
            elif st == "ordered":
                status_counts["ordered"] += 1
                status_counts["active"] += 1
                if actionable_ordered:
                    status_counts["todo"] += 1
            else:
                status_counts["unconverted"] += 1
                status_counts["active"] += 1
                if st == "todo":
                    status_counts["todo"] += 1
                elif st == "scheduled":
                    status_counts["scheduled"] += 1

            if st == "todo" or actionable_ordered:
                due_count += 1

            if stage == "everything":
                pass
            elif stage == "due":
                if st != "todo" and not actionable_ordered:
                    continue
            elif stage == "unconverted":
                if current_stage not in UNCONVERTED_STAGES:
                    continue
            elif stage == "ordered":
                if current_stage != "已下单":
                    continue
            elif stage == "all":
                if st == "archived" and not needle:
                    continue
            elif current_stage != normalize_stage(stage):
                continue

            member_names = " ".join(
                f"{m.get('display_name', '')} {m.get('copy_name', '')} {m.get('role_label', '')}"
                for m in (card.get("linked_members") or [])
            ).lower()
            if needle and (
                needle not in (card["display_name"] or "").lower()
                and needle not in (card["copy_name"] or "").lower()
                and needle not in (card["manual_note"] or "").lower()
                and needle not in member_names
                and needle not in (card["goods_summary"] or "").lower()
                and needle not in (card["blocker"] or "").lower()
                and needle not in (card["next_action"] or "").lower()
                and needle not in (card["tracking_numbers"] or "").lower()
            ):
                continue

            items.append(card)

        items.sort(key=lambda x: (x["follow_up_priority"], x["_sort_hours"]))
        for item in items:
            item.pop("_sort_hours", None)
        return {
            "funnel_counts": funnel_counts,
            "status_counts": status_counts,
            "due_count": due_count,
            "campaign_summary": get_campaign_status(conn, account_id),
            "total": len(items),
            "items": items,
        }


@router.patch("/merchants/{contact_id}")
def patch_v2_merchant(request: Request, contact_id: str, body: CardPatch):
    """人工编辑阶段（默认加锁防 AI 覆盖）、排期、下一步动作、备注或单号；阶段变化自动记流水。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            return JSONResponse(status_code=404, content={"code": "contact_not_found", "message": "联系人不存在"})
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
        contact_id = primary_id
        try:
            normalized_date = _normalize_follow_up_date(body.next_follow_up_at) if body.next_follow_up_at is not None else None
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"code": "invalid_follow_up_date", "message": str(exc)})

        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = _utc_now()

        prev_stage = normalize_stage(existing["stage"]) if existing else "新建联"
        requested_stage = normalize_stage(body.stage) if body.stage is not None else None
        stage = requested_stage if requested_stage is not None else prev_stage
        stage_locked = (
            int(body.stage_locked)
            if body.stage_locked is not None
            else (1 if body.stage is not None else (existing["stage_locked"] if existing else 0))
        )

        def pick(field: str) -> str:
            val = getattr(body, field)
            if val is not None:
                return val.strip()
            return existing[field] if existing else ""

        next_follow_up_at = normalized_date if body.next_follow_up_at is not None else (existing["next_follow_up_at"] if existing else None)
        anchored_msg_id = existing["last_analyzed_msg_id"] if existing else None
        if body.stage is not None and stage_locked:
            ctx_snap = load_merchant_context(
                conn,
                ContactKey(account_id=body.account_id, contact_id=contact_id),
                limit=5,
            )
            if ctx_snap.last_message_id:
                anchored_msg_id = ctx_snap.last_message_id

        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked,
                goods_summary, route_quote, blocker, summary,
                manual_note, tracking_numbers,
                last_analyzed_msg_id,
                next_follow_up_at, next_action, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, contact_id) DO UPDATE SET
                stage = excluded.stage,
                stage_locked = excluded.stage_locked,
                goods_summary = excluded.goods_summary,
                route_quote = excluded.route_quote,
                blocker = excluded.blocker,
                summary = excluded.summary,
                manual_note = excluded.manual_note,
                tracking_numbers = excluded.tracking_numbers,
                last_analyzed_msg_id = COALESCE(excluded.last_analyzed_msg_id, merchant_cards.last_analyzed_msg_id),
                next_follow_up_at = excluded.next_follow_up_at,
                next_action = excluded.next_action,
                updated_at = excluded.updated_at
            """,
            (
                body.account_id, contact_id, stage, stage_locked,
                pick("goods_summary"), pick("route_quote"), pick("blocker"), pick("summary"),
                pick("manual_note"), pick("tracking_numbers"),
                anchored_msg_id,
                next_follow_up_at, pick("next_action"), now,
            ),
        )

        if body.manual_note is not None:
            conn.execute(
                "UPDATE contacts SET contact_note = ? WHERE account_id = ? AND contact_id = ?",
                (body.manual_note.strip(), body.account_id, contact_id),
            )

        if stage in {"已下单", "暂缓"}:
            for cid in cluster_ids:
                clear_presales_ai_todos(conn, body.account_id, cid, preserve_verify_intent=(stage == "已下单"))
        else:
            if stage != "新建联":
                for cid in cluster_ids:
                    clear_open_icebreak_todos(conn, body.account_id, cid)
            if stage not in {"报价促单", "已下单"}:
                for cid in cluster_ids:
                    clear_open_verify_intent_todos(conn, body.account_id, cid)

        if requested_stage is not None and requested_stage != prev_stage:
            conn.execute(
                """
                INSERT INTO follow_up_logs (
                    account_id, contact_id, action_type,
                    stage_before, stage_after, note, next_follow_up_at, created_at
                ) VALUES (?, ?, 'stage_change', ?, ?, '', ?, ?)
                """,
                (body.account_id, contact_id, prev_stage, stage, next_follow_up_at, now),
            )

        conn.commit()
        return build_merchant_card_response(conn, body.account_id, contact_id)


@router.get("/merchants/{contact_id}/logs")
def list_follow_up_logs(
    request: Request,
    contact_id: str,
    account_id: str = Query(min_length=1, max_length=512),
    limit: int = Query(default=30, ge=1, le=100),
):
    """查询单个商家（含同公司关联成员）的跟进与阶段变更历史流水。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        _, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        rows = conn.execute(
            f"""
            SELECT id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at
            FROM follow_up_logs
            WHERE account_id = ? AND contact_id IN ({ph})
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            [account_id, *cluster_ids, limit],
        ).fetchall()
        return {"items": [dict(r) for r in rows]}


def _reconcile_card_schedule_from_logs(
    conn: sqlite3.Connection,
    account_id: str,
    primary_id: str,
    cluster_ids: list[str],
    *,
    previous_log_due: str | None,
    was_latest_log: bool,
) -> None:
    ph = ",".join("?" for _ in cluster_ids)
    latest_log = conn.execute(
        f"""
        SELECT id, next_follow_up_at, created_at
        FROM follow_up_logs
        WHERE account_id = ? AND contact_id IN ({ph})
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [account_id, *cluster_ids],
    ).fetchone()
    card_row = conn.execute(
        "SELECT next_follow_up_at, last_followed_at FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
        (account_id, primary_id),
    ).fetchone()
    if card_row is None:
        return
    if was_latest_log or card_row["next_follow_up_at"] == previous_log_due:
        synced_due = latest_log["next_follow_up_at"] if latest_log else None
        latest_done_todo = conn.execute(
            f"""
            SELECT MAX(completed_at) FROM merchant_todos
            WHERE account_id = ? AND contact_id IN ({ph}) AND status = 'done'
            """,
            [account_id, *cluster_ids],
        ).fetchone()[0]
        candidates = [ts for ts in (latest_log["created_at"] if latest_log else None, latest_done_todo) if ts]
        synced_last_followed = max(candidates) if candidates else None
        conn.execute(
            """
            UPDATE merchant_cards
            SET next_follow_up_at = ?,
                last_followed_at = ?
            WHERE account_id = ? AND contact_id = ?
            """,
            (synced_due, synced_last_followed, account_id, primary_id),
        )


@router.patch("/merchants/{contact_id}/logs/{log_id}")
def update_follow_up_log(request: Request, contact_id: str, log_id: int, body: FollowUpLogPatch):
    """手动调整跟进记录说明与下次跟进时间，并同步主卡下次跟进排期。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        existing = conn.execute(
            f"SELECT * FROM follow_up_logs WHERE account_id = ? AND contact_id IN ({ph}) AND id = ?",
            [body.account_id, *cluster_ids, log_id],
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="跟进记录不存在")

        latest_before = conn.execute(
            f"SELECT id FROM follow_up_logs WHERE account_id = ? AND contact_id IN ({ph}) ORDER BY created_at DESC, id DESC LIMIT 1",
            [body.account_id, *cluster_ids],
        ).fetchone()
        was_latest = bool(latest_before and latest_before["id"] == log_id)

        next_note = body.note.strip() if body.note is not None else existing["note"]
        if "next_follow_up_at" in body.model_fields_set:
            try:
                next_due = _normalize_follow_up_date(body.next_follow_up_at)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        else:
            next_due = existing["next_follow_up_at"]

        conn.execute(
            "UPDATE follow_up_logs SET note = ?, next_follow_up_at = ? WHERE id = ?",
            (next_note, next_due, log_id),
        )
        if "next_follow_up_at" in body.model_fields_set:
            _reconcile_card_schedule_from_logs(
                conn,
                body.account_id,
                primary_id,
                cluster_ids,
                previous_log_due=existing["next_follow_up_at"],
                was_latest_log=was_latest,
            )
        conn.commit()
        updated = conn.execute(
            "SELECT id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at FROM follow_up_logs WHERE id = ?",
            (log_id,),
        ).fetchone()
        return {
            "log": dict(updated),
            "card": build_merchant_card_response(conn, body.account_id, primary_id),
        }


@router.delete("/merchants/{contact_id}/logs/{log_id}")
def delete_follow_up_log(
    request: Request,
    contact_id: str,
    log_id: int,
    account_id: str = Query(..., min_length=1),
):
    """手动删除单条跟进记录流水，并回退/清理主卡排期。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        existing = conn.execute(
            f"SELECT id, next_follow_up_at FROM follow_up_logs WHERE account_id = ? AND contact_id IN ({ph}) AND id = ?",
            [account_id, *cluster_ids, log_id],
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="跟进记录不存在")
        latest_before = conn.execute(
            f"SELECT id FROM follow_up_logs WHERE account_id = ? AND contact_id IN ({ph}) ORDER BY created_at DESC, id DESC LIMIT 1",
            [account_id, *cluster_ids],
        ).fetchone()
        was_latest = bool(latest_before and latest_before["id"] == log_id)

        conn.execute("DELETE FROM follow_up_logs WHERE id = ?", (log_id,))
        _reconcile_card_schedule_from_logs(
            conn,
            account_id,
            primary_id,
            cluster_ids,
            previous_log_due=existing["next_follow_up_at"],
            was_latest_log=was_latest,
        )
        conn.commit()
        return {
            "deleted": log_id,
            "card": build_merchant_card_response(conn, account_id, primary_id),
        }


@router.post("/merchants/{contact_id}/follow-up")
def create_follow_up_log(request: Request, contact_id: str, body: FollowUpLogCreate):
    """完成一次跟进打卡：记录结果、可选推进阶段、设定下次跟进时间与下一步动作。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            return JSONResponse(status_code=404, content={"code": "contact_not_found", "message": "联系人不存在"})
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
        contact_id = primary_id
        try:
            normalized_date = _normalize_follow_up_date(body.next_follow_up_at) if body.next_follow_up_at is not None else None
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"code": "invalid_follow_up_date", "message": str(exc)})

        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = _utc_now()

        prev_stage = normalize_stage(existing["stage"]) if existing else "新建联"
        next_stage = body.stage if body.stage is not None else prev_stage
        stage_locked = 1 if body.stage is not None else (existing["stage_locked"] if existing else 0)
        next_follow_up_at = normalized_date if body.next_follow_up_at is not None else (existing["next_follow_up_at"] if existing else None)
        next_action = (
            body.next_action.strip()
            if body.next_action is not None
            else (existing["next_action"] if existing else "")
        )
        note = body.note.strip()

        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked,
                next_follow_up_at, next_action, last_followed_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, contact_id) DO UPDATE SET
                stage = excluded.stage,
                stage_locked = excluded.stage_locked,
                next_follow_up_at = excluded.next_follow_up_at,
                next_action = excluded.next_action,
                last_followed_at = excluded.last_followed_at,
                updated_at = excluded.updated_at
            """,
            (
                body.account_id, contact_id, next_stage, stage_locked,
                next_follow_up_at, next_action, now, now,
            ),
        )

        if next_stage in {"已下单", "暂缓"}:
            for cid in cluster_ids:
                clear_presales_ai_todos(conn, body.account_id, cid, preserve_verify_intent=(next_stage == "已下单"))
        else:
            if next_stage != "新建联":
                for cid in cluster_ids:
                    clear_open_icebreak_todos(conn, body.account_id, cid)
            if next_stage not in {"报价促单", "已下单"}:
                for cid in cluster_ids:
                    clear_open_verify_intent_todos(conn, body.account_id, cid)

        cursor = conn.execute(
            """
            INSERT INTO follow_up_logs (
                account_id, contact_id, action_type,
                stage_before, stage_after, note, next_follow_up_at, created_at
            ) VALUES (?, ?, 'check_in', ?, ?, ?, ?, ?)
            """,
            (body.account_id, contact_id, prev_stage, next_stage, note, next_follow_up_at, now),
        )
        log_id = cursor.lastrowid
        conn.commit()

        log_row = conn.execute(
            """
            SELECT id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at
            FROM follow_up_logs WHERE id = ?
            """,
            (log_id,),
        ).fetchone()
        return {
            "card": build_merchant_card_response(conn, body.account_id, contact_id),
            "log": dict(log_row),
        }


async def _try_sync_merchant_cluster_messages(
    app,
    account_id: str,
    primary_id: str,
    cluster_ids: list[str],
) -> None:
    """单卡刷新前轻量增量拉取该商家及同公司成员关联会话的本机 wx-cli 新消息并扫描单号；离线静默降级。"""
    if getattr(app.state.settings, "is_cloud_mode", False):
        return
    db_path = app.state.database_path
    try:
        with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            purged_ids = load_purged_contact_ids(conn, account_id)
            conv_ids: set[str] = set()
            for cid in cluster_ids:
                if cid in purged_ids:
                    continue
                if not cid.endswith("@chatroom"):
                    conv_ids.add(cid)
                conv_ids |= resolve_contact_conversations(conn, ContactKey(account_id=account_id, contact_id=cid))
            conv_ids -= purged_ids
        if not conv_ids:
            return

        async with _acquire_source(app.state.services, account_id) as source:
            refresh_fn = getattr(source, "refresh_metadata", None)
            if callable(refresh_fn):
                await refresh_fn()
            report = await source.check()
            if report.status != "passed" or report.facts.get("sender_provenance_verified") is False:
                return

            changed = 0
            recoverable = set(QUARANTINABLE_MESSAGE_GAPS)
            with closing(open_existing_db(db_path)) as conn:
                for conv_id in sorted(conv_ids):
                    try:
                        with _repo_tx(conn):
                            conn.execute(
                                "INSERT INTO conversations(account_id, conversation_id, kind) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                                (account_id, conv_id, "group" if conv_id.endswith("@chatroom") else "private"),
                            )
                        async with _conversation_sync_lease(conn, account_id, conv_id) as owner:
                            saved = conn.execute(
                                "SELECT cursor, complete, gaps_json FROM sync_cursors WHERE account_id=? AND conversation_id=?",
                                (account_id, conv_id),
                            ).fetchone()
                            saved_cursor = saved[0] if saved else None
                            retry_missing_id = bool(saved and "source_message_id_unavailable" in json.loads(saved[2]))
                            cursor = None if (saved and saved[1]) or retry_missing_id else saved_cursor
                            for _ in range(25):
                                page = await source.messages(conv_id, cursor, 200)
                                blocking = set(page.gaps) - recoverable
                                delta = archive_page(
                                    conn,
                                    page,
                                    expected_cursor=saved_cursor,
                                    start_cursor=saved_cursor if blocking else cursor,
                                    lease_owner=owner,
                                )
                                changed += delta.inserted + delta.revised
                                saved_cursor = saved_cursor if blocking else page.next_cursor
                                if blocking or page.complete or page.next_cursor is None:
                                    break
                                cursor = page.next_cursor
                    except (SourceError, sqlite3.Error):
                        continue
                if changed > 0:
                    backfill_merchant_shipments(conn, account_id, primary_id)
    except Exception:
        logger.debug("targeted merchant pre-refresh wx-cli sync skipped", exc_info=True)


@router.post("/merchants/{contact_id}/refresh")
async def refresh_v2_merchant(request: Request, contact_id: str, body: RefreshRequest):
    """单次 LLM 调用刷新单个商家的促单卡片（先轻量增量同步本机微信新消息，短连接，不阻塞并发）。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            return JSONResponse(status_code=404, content={"code": "contact_not_found", "message": "联系人不存在"})
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
    await _try_sync_merchant_cluster_messages(request.app, body.account_id, primary_id, cluster_ids)
    creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
    try:
        await refresh_merchant_card_short_conn(
            db_path, ContactKey(account_id=body.account_id, contact_id=primary_id), creds, force=body.force
        )
        with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            return build_merchant_card_response(conn, body.account_id, primary_id)
    except ModelCallError as exc:
        logger.warning("refresh_v2_merchant failed (%s): %s", exc.code, exc)
        return JSONResponse(status_code=502, content={"code": exc.code, "message": str(exc)})
    except Exception as exc:
        logger.exception("refresh_v2_merchant unexpected error")
        return JSONResponse(status_code=500, content={"code": "internal_error", "message": str(exc)})


@router.post("/merchants/refresh-batch")
async def refresh_v2_merchants_batch(request: Request, body: BatchRefreshRequest):
    """并发（上限 3 路）刷新最多 20 个商家卡片，单个失败不阻塞其余商家。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
    creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
    targets = list(dict.fromkeys(body.contact_ids))
    sem = asyncio.Semaphore(3)
    updated: list[str] = []
    failed: list[dict[str, str]] = []

    async def _run_one(cid: str) -> None:
        async with sem:
            try:
                await refresh_merchant_card_short_conn(
                    db_path, ContactKey(account_id=body.account_id, contact_id=cid), creds, force=body.force
                )
                updated.append(cid)
            except ModelCallError as exc:
                failed.append({"contact_id": cid, "reason": f"{exc.code}: {exc}"})
            except Exception as exc:
                logger.exception("batch refresh error for %s", cid)
                failed.append({"contact_id": cid, "reason": f"internal_error: {exc}"})

    await asyncio.gather(*(_run_one(cid) for cid in targets))
    return {"updated": updated, "failed": failed}


@router.post("/pipeline/sync-digest")
async def run_sync_digest_pipeline(request: Request, body: PipelineDigestRequest):
    """增量编排：先跑 0-Token 新好友破冰/单号回溯/超时巡检，再跑 0发言过滤识人与脏商家并发刷新。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        from ..v2.rolling_engine import seed_offline_company_signals
        seed_offline_company_signals(conn, body.account_id)
        backfill_merchant_shipments(conn, body.account_id)
        run_preshipment_patrol(conn, body.account_id)

    creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()

    if body.classify_limit > 0:
        role_scan = await classify_unknown_contacts_short_conn(
            db_path, body.account_id, creds, limit=body.classify_limit, skip_zero_messages=True, require_direct_communication=False
        )
    else:
        role_scan = {
            "scanned": 0,
            "rule_updated": 0,
            "ai_updated": 0,
            "auto_excluded": 0,
            "skipped": 0,
            "failed_batches": 0,
            "remaining": 0,
        }

    if role_scan.get("ai_updated", 0) > 0:
        with closing(open_existing_db(db_path)) as conn:
            backfill_merchant_shipments(conn, body.account_id)

    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        all_dirty = find_dirty_merchants(conn, body.account_id)

    targets = all_dirty[: body.refresh_limit] if body.refresh_limit > 0 else []
    cards_remaining = max(0, len(all_dirty) - len(targets))
    sem = asyncio.Semaphore(3)
    updated_ids: list[str] = []
    failed: list[dict[str, str]] = []

    async def _run_one(cid: str) -> None:
        async with sem:
            try:
                await refresh_merchant_card_short_conn(
                    db_path, ContactKey(account_id=body.account_id, contact_id=cid), creds, force=False
                )
                updated_ids.append(cid)
            except ModelCallError as exc:
                failed.append({"contact_id": cid, "reason": f"{exc.code}: {exc}"})
            except Exception as exc:
                logger.exception("pipeline digest refresh error for %s", cid)
                failed.append({"contact_id": cid, "reason": f"internal_error: {exc}"})

    if targets:
        await asyncio.gather(*(_run_one(cid) for cid in targets))
    if targets or role_scan.get("new_merchant_ids"):
        with closing(open_existing_db(db_path)) as conn:
            seed_new_merchant_icebreaks(conn, body.account_id, role_scan.get("new_merchant_ids") or [])
            run_preshipment_patrol(conn, body.account_id)

    return {
        "role_scan": role_scan,
        "cards_refreshed": len(updated_ids),
        "cards_skipped": 0,
        "cards_remaining": cards_remaining,
        "updated_contact_ids": updated_ids,
        "failed": failed,
    }


def _fallback_auto_status() -> dict:
    return {
        "enabled": True,
        "interval_minutes": DEFAULT_AUTO_INTERVAL_MINUTES,
        "min_interval_minutes": MIN_AUTO_INTERVAL_MINUTES,
        "manual_cooldown_seconds": int(MIN_MANUAL_SYNC_GAP_SECONDS),
        "manual_cooldown_remaining_seconds": 0,
        "throttled": False,
        "running": False,
        "phase": "idle",
        "progress_text": "",
        "completed_seq": 0,
        "last_completed_at": None,
        "last_note": "coordinator_unavailable",
        "last_summary": {},
    }


@router.post("/pipeline/auto-tick")
async def trigger_auto_pipeline_tick(request: Request, body: AutoTickRequest):
    """打开工作台自动唤醒，或点击「立即同步 / 立即整理」（manual=True，带 30 秒最快防抖上限）触发单飞流水线。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
    coord = getattr(request.app.state, "auto_pipeline", None)
    if coord is None:
        return _fallback_auto_status()
    if request.app.state.settings.run_mode == "cloud" and not body.manual:
        return coord.status_snapshot(body.account_id)
    return coord.trigger_tick(body.account_id, force=body.force, manual=body.manual)


@router.post("/pipeline/auto-toggle")
async def toggle_auto_pipeline(request: Request, body: AutoToggleRequest):
    """一键启动或暂停工作台全自动同步 / 云端 AI 自动整理流水线（云端模式仅管理员可操作）。"""
    if request.app.state.settings.run_mode == "cloud":
        from ..cloud.auth import resolve_request_cloud_user

        cu = resolve_request_cloud_user(request)
        if cu is None or cu.role != "admin":
            return JSONResponse(
                status_code=403,
                content={"code": "forbidden_admin_only", "message": "仅管理员可开启或暂停云端 AI 自动整理", "details": {}},
            )
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
    coord = getattr(request.app.state, "auto_pipeline", None)
    if coord is None:
        snap = _fallback_auto_status()
        snap["enabled"] = body.enabled
        return snap
    return await coord.set_enabled(body.account_id, body.enabled)


@router.post("/pipeline/auto-config")
async def configure_auto_pipeline(request: Request, body: AutoConfigRequest):
    """配置后台自动同步 / 云端 AI 自动整理启停与触发间隔（云端模式仅管理员可操作）。"""
    if request.app.state.settings.run_mode == "cloud":
        from ..cloud.auth import resolve_request_cloud_user

        cu = resolve_request_cloud_user(request)
        if cu is None or cu.role != "admin":
            return JSONResponse(
                status_code=403,
                content={"code": "forbidden_admin_only", "message": "仅管理员可修改云端 AI 自动整理周期", "details": {}},
            )
    if body.interval_minutes is not None and not (
        MIN_AUTO_INTERVAL_MINUTES <= body.interval_minutes <= MAX_AUTO_INTERVAL_MINUTES
    ):
        raise HTTPException(
            status_code=422,
            detail=f"自动整理频率最快不能低于 {MIN_AUTO_INTERVAL_MINUTES} 分钟（可选 {MIN_AUTO_INTERVAL_MINUTES} ~ {MAX_AUTO_INTERVAL_MINUTES} 分钟）",
        )
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
    coord = getattr(request.app.state, "auto_pipeline", None)
    if coord is None:
        snap = _fallback_auto_status()
        if body.enabled is not None:
            snap["enabled"] = body.enabled
        if body.interval_minutes is not None:
            snap["interval_minutes"] = body.interval_minutes
        return snap
    return await coord.set_config(
        body.account_id,
        enabled=body.enabled,
        interval_minutes=body.interval_minutes,
    )


@router.get("/pipeline/auto-status")
def get_auto_pipeline_status(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
):
    """查询后台自动流水线当前启停状态、进度文案与 completed_seq。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
    coord = getattr(request.app.state, "auto_pipeline", None)
    if coord is None:
        return _fallback_auto_status()
    return coord.status_snapshot(account_id)


def _resolve_message_snippets(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    msg_ids: list[str],
) -> list[dict]:
    if not msg_ids:
        return []
    unique_ids = list(dict.fromkeys(mid for mid in msg_ids if mid))
    placeholders = ",".join("?" for _ in unique_ids)
    _, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
    cluster_set = set(cluster_ids)
    rows = conn.execute(
        f"""
        SELECT m.message_id, m.conversation_id, m.sent_at, m.sender_id, m.kind, m.body,
               COALESCE(c.is_self, 0) AS is_self
        FROM messages m
        LEFT JOIN contacts c
          ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE m.account_id = ?
          AND m.message_id IN ({placeholders})
          AND m.kind NOT IN ('system', 'revoke')
        """,
        [account_id, *unique_ids],
    ).fetchall()
    by_id = {r["message_id"]: r for r in rows}
    return [
        {
            "message_id": mid,
            "sent_at": by_id[mid]["sent_at"],
            "sender_label": (
                "商家"
                if by_id[mid]["sender_id"] in cluster_set
                else ("我方" if by_id[mid]["is_self"] else "其他")
            ),
            "text": ((by_id[mid]["body"] or "").strip() or f"[{by_id[mid]['kind']}消息]")[:120],
            "source_contact_id": (
                by_id[mid]["conversation_id"]
                if by_id[mid]["conversation_id"] in cluster_set
                else (by_id[mid]["sender_id"] if by_id[mid]["sender_id"] in cluster_set else contact_id)
            ),
        }
        for mid in unique_ids
        if mid in by_id
    ]


def _serialize_demand_entry(
    conn: sqlite3.Connection, account_id: str, contact_id: str, row: sqlite3.Row
) -> dict:
    try:
        ev_ids = json.loads(row["evidence_msg_ids"]) if row["evidence_msg_ids"] else []
        if not isinstance(ev_ids, list):
            ev_ids = []
    except (ValueError, TypeError):
        ev_ids = []
    return {
        "entry_id": row["entry_id"],
        "contact_id": row["contact_id"],
        "event_date": row["event_date"],
        "category": row["category"],
        "summary": row["summary"],
        "order_no": row["order_no"] or "",
        "channel": row["channel"] or "",
        "order_status": row["order_status"] or "ordered",
        "resolution_note": row["resolution_note"] or "",
        "source": row["source"],
        "evidence_msg_ids": ev_ids,
        "evidence_snippets": _resolve_message_snippets(conn, account_id, contact_id, ev_ids),
        "created_at": row["created_at"],
    }


def _serialize_todo(
    conn: sqlite3.Connection, account_id: str, contact_id: str, row: sqlite3.Row
) -> dict:
    ev_mid = row["evidence_msg_id"]
    snippets = _resolve_message_snippets(conn, account_id, contact_id, [ev_mid]) if ev_mid else []
    return {
        "todo_id": row["todo_id"],
        "contact_id": row["contact_id"],
        "title": row["title"],
        "due_date": row["due_date"],
        "status": row["status"],
        "source": row["source"],
        "evidence_msg_id": ev_mid,
        "evidence_snippet": snippets[0] if snippets else None,
        "completion_note": row["completion_note"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


@router.get("/merchants/{contact_id}/demand-entries")
def list_demand_entries(
    request: Request,
    contact_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        rows = conn.execute(
            f"""
            SELECT entry_id, contact_id, event_date, category, summary,
                   order_no, channel, order_status, resolution_note,
                   evidence_msg_ids, source, created_at
            FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({ph})
            ORDER BY event_date DESC, created_at DESC
            """,
            [account_id, *cluster_ids],
        ).fetchall()
        return {
            "items": [_serialize_demand_entry(conn, account_id, primary_id, r) for r in rows]
        }


@router.post("/merchants/{contact_id}/demand-entries")
def create_demand_entry(request: Request, contact_id: str, body: DemandEntryCreate):
    try:
        ev_date = _normalize_follow_up_date(body.event_date) or beijing_today().isoformat()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    summary = body.summary.strip()
    if not summary:
        raise HTTPException(status_code=422, detail="备货记录内容不能为空")
    raw_order = (body.order_no or "").strip()
    found_orders = extract_eu_fh_orders(raw_order) or extract_eu_fh_orders(summary)
    order_no = found_orders[0] if found_orders else raw_order.upper()
    channel = normalize_channel(body.channel or summary)
    if order_no:
        category = "发货批次"
        order_status = "ordered"
    else:
        category = "备货意向" if body.category in {"发货批次", "备货意向"} else body.category
        order_status = "unverified_intent"
    now = _utc_now()
    entry_id = f"de-{uuid.uuid4().hex[:12]}"
    dedupe_key = f"order:{order_no}" if order_no else f"manual|{entry_id}"
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            raise HTTPException(status_code=404, detail="联系人不存在")
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        if order_no:
            dup = conn.execute(
                f"SELECT entry_id FROM merchant_demand_entries WHERE account_id = ? AND contact_id IN ({ph}) AND order_no = ?",
                [body.account_id, *cluster_ids, order_no],
            ).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail=f"发货单号 {order_no} 已存在")
        conn.execute(
            """
            INSERT INTO merchant_demand_entries (
                entry_id, account_id, contact_id, event_date, category,
                summary, evidence_msg_ids, source, dedupe_key,
                order_no, channel, order_status, resolution_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, '[]', 'manual', ?, ?, ?, ?, '', ?)
            """,
            (
                entry_id, body.account_id, primary_id, ev_date, category,
                summary, dedupe_key, order_no, channel, order_status, now,
            ),
        )
        if order_no:
            reconcile_single_unverified_intent(conn, body.account_id, primary_id, order_no, ev_date)
            advance_card_on_new_order(conn, body.account_id, primary_id, now)
            for cid in cluster_ids:
                clear_presales_ai_todos(conn, body.account_id, cid, preserve_verify_intent=True)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM merchant_demand_entries WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        return {
            "entry": _serialize_demand_entry(conn, body.account_id, primary_id, row),
            "card": build_merchant_card_response(conn, body.account_id, primary_id),
        }


@router.patch("/merchants/{contact_id}/demand-entries/{entry_id}")
def resolve_demand_entry(
    request: Request, contact_id: str, entry_id: str, body: DemandEntryResolve
):
    note = (body.resolution_note or "").strip()
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        existing = conn.execute(
            f"SELECT * FROM merchant_demand_entries WHERE account_id = ? AND contact_id IN ({ph}) AND entry_id = ?",
            [body.account_id, *cluster_ids, entry_id],
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="备货记录不存在")

        if body.action == "convert":
            raw_order = (body.order_no or "").strip()
            found = extract_eu_fh_orders(raw_order)
            order_no = found[0] if found else raw_order.upper()
            if not order_no:
                raise HTTPException(status_code=422, detail="补录单号不能为空（如 EU-FH...）")
            conflict = conn.execute(
                f"SELECT entry_id FROM merchant_demand_entries WHERE account_id = ? AND contact_id IN ({ph}) AND order_no = ? AND entry_id != ?",
                [body.account_id, *cluster_ids, order_no, entry_id],
            ).fetchone()
            if conflict:
                res_note = f"已关联平台发货单 {order_no}" + (f"（{note}）" if note else "")
                conn.execute(
                    """
                    UPDATE merchant_demand_entries
                    SET order_status = 'converted', resolution_note = ?
                    WHERE entry_id = ?
                    """,
                    (res_note[:500], entry_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE merchant_demand_entries
                    SET category = '发货批次', order_no = ?, order_status = 'ordered', resolution_note = ?
                    WHERE entry_id = ?
                    """,
                    (order_no, note[:500], entry_id),
                )
        elif body.action == "external":
            conn.execute(
                """
                UPDATE merchant_demand_entries
                SET order_status = 'external', resolution_note = ?
                WHERE entry_id = ?
                """,
                ((note or "已走外部渠道")[:500], entry_id),
            )
        else:
            conn.execute(
                """
                UPDATE merchant_demand_entries
                SET order_status = 'cancelled', resolution_note = ?
                WHERE entry_id = ?
                """,
                ((note or "已取消备货")[:500], entry_id),
            )

        if body.action == "convert":
            advance_card_on_new_order(conn, body.account_id, primary_id, now)
            for cid in cluster_ids:
                clear_presales_ai_todos(conn, body.account_id, cid, preserve_verify_intent=True)

        entry_dk = (existing["dedupe_key"] or "").strip()
        if entry_dk:
            conn.execute(
                f"""
                DELETE FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({ph})
                  AND status IN ('open', 'suggested')
                  AND source = 'ai'
                  AND dedupe_key = ?
                """,
                [body.account_id, *cluster_ids, f"verify_intent:{entry_dk}"],
            )
        withdraw_open_verify_intent_todos_if_clear(conn, body.account_id, primary_id)
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM merchant_demand_entries WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        return {
            "entry": _serialize_demand_entry(conn, body.account_id, primary_id, updated),
            "card": build_merchant_card_response(conn, body.account_id, primary_id),
        }


@router.post("/merchants/{contact_id}/demand-entries/cleanup-legacy")
def cleanup_legacy_demand_entries(
    request: Request,
    contact_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        cur = conn.execute(
            f"""
            DELETE FROM merchant_demand_entries
            WHERE account_id = ?
              AND contact_id IN ({ph})
              AND source = 'ai'
              AND order_no = ''
              AND category NOT IN ('发货批次', '备货意向')
            """,
            [account_id, *cluster_ids],
        )
        conn.commit()
        return {
            "deleted_count": int(cur.rowcount or 0),
            "card": build_merchant_card_response(conn, account_id, primary_id),
        }


@router.post("/pipeline/backfill-shipments")
def run_backfill_shipments(request: Request, body: BackfillShipmentsRequest):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        return backfill_merchant_shipments(conn, body.account_id, body.contact_id)


@router.delete("/merchants/{contact_id}/demand-entries/{entry_id}")
def delete_demand_entry(
    request: Request,
    contact_id: str,
    entry_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        existing = conn.execute(
            f"SELECT dedupe_key FROM merchant_demand_entries WHERE account_id = ? AND contact_id IN ({ph}) AND entry_id = ?",
            [account_id, *cluster_ids, entry_id],
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="备货记录不存在")
        conn.execute(
            f"DELETE FROM merchant_demand_entries WHERE account_id = ? AND contact_id IN ({ph}) AND entry_id = ?",
            [account_id, *cluster_ids, entry_id],
        )
        entry_dk = (existing["dedupe_key"] or "").strip()
        if entry_dk:
            conn.execute(
                f"""
                DELETE FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({ph})
                  AND status IN ('open', 'suggested')
                  AND source = 'ai'
                  AND dedupe_key = ?
                """,
                [account_id, *cluster_ids, f"verify_intent:{entry_dk}"],
            )
        withdraw_open_verify_intent_todos_if_clear(conn, account_id, primary_id)
        conn.commit()
        return {
            "deleted": entry_id,
            "card": build_merchant_card_response(conn, account_id, primary_id),
        }


@router.get("/merchants/{contact_id}/todos")
def list_merchant_todos(
    request: Request,
    contact_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        rows = conn.execute(
            f"""
            SELECT todo_id, contact_id, title, due_date, status, source,
                   evidence_msg_id, completion_note, created_at, updated_at, completed_at
            FROM merchant_todos
            WHERE account_id = ? AND contact_id IN ({ph}) AND status != 'dismissed'
            ORDER BY
                CASE status WHEN 'suggested' THEN 0 WHEN 'open' THEN 1 ELSE 2 END,
                CASE WHEN status = 'done' THEN COALESCE(completed_at, updated_at) ELSE '' END DESC,
                CASE WHEN due_date IS NULL OR due_date = '' THEN 0 ELSE 1 END,
                due_date ASC,
                created_at DESC
            """,
            [account_id, *cluster_ids],
        ).fetchall()
        return {
            "items": [_serialize_todo(conn, account_id, primary_id, r) for r in rows]
        }


@router.post("/merchants/{contact_id}/todos")
def create_merchant_todo(request: Request, contact_id: str, body: TodoCreate):
    try:
        due_date = _normalize_follow_up_date(body.due_date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="待办内容不能为空")
    now = _utc_now()
    todo_id = f"td-{uuid.uuid4().hex[:12]}"
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            raise HTTPException(status_code=404, detail="联系人不存在")
        primary_id = resolve_primary_contact_id(conn, body.account_id, contact_id)
        conn.execute(
            """
            INSERT INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'open', 'manual', NULL, '', NULL, ?, ?)
            """,
            (todo_id, body.account_id, primary_id, title, due_date, now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM merchant_todos WHERE todo_id = ?", (todo_id,)).fetchone()
        return {
            "todo": _serialize_todo(conn, body.account_id, primary_id, row),
            "card": build_merchant_card_response(conn, body.account_id, primary_id),
        }


@router.patch("/merchants/{contact_id}/todos/{todo_id}")
def update_merchant_todo(request: Request, contact_id: str, todo_id: str, body: TodoPatch):
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        primary_id, cluster_ids = resolve_company_cluster_ids(conn, body.account_id, contact_id)
        ph = ",".join("?" for _ in cluster_ids)
        existing = conn.execute(
            f"SELECT * FROM merchant_todos WHERE account_id = ? AND contact_id IN ({ph}) AND todo_id = ?",
            [body.account_id, *cluster_ids, todo_id],
        ).fetchone()
        contact_id = primary_id
        if not existing:
            raise HTTPException(status_code=404, detail="待办不存在")

        next_status = body.status or existing["status"]
        next_title = body.title.strip() if body.title is not None else existing["title"]
        if not next_title:
            raise HTTPException(status_code=422, detail="待办内容不能为空")
        if "due_date" in body.model_fields_set:
            try:
                next_due = _normalize_follow_up_date(body.due_date)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        else:
            next_due = existing["due_date"]
        next_note = (
            body.completion_note.strip()
            if body.completion_note is not None
            else (existing["completion_note"] or "")
        )
        if "next_due_date" in body.model_fields_set:
            try:
                follow_up_due = _normalize_follow_up_date(body.next_due_date)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        else:
            follow_up_due = None
        follow_up_title = (body.next_todo_title or "").strip()

        edited_content = (
            (body.title is not None and next_title != existing["title"])
            or ("due_date" in body.model_fields_set and next_due != existing["due_date"])
        )
        next_source = (
            "manual"
            if (next_status == "open" and edited_content and existing["source"] == "ai")
            else existing["source"]
        )

        completed_at = existing["completed_at"]
        if next_status == "done" and existing["status"] != "done":
            completed_at = now
        elif next_status != "done":
            completed_at = None

        conn.execute(
            """
            UPDATE merchant_todos
            SET status = ?, title = ?, due_date = ?, source = ?, completion_note = ?,
                updated_at = ?, completed_at = ?
            WHERE account_id = ? AND todo_id = ?
            """,
            (
                next_status, next_title, next_due, next_source, next_note,
                now, completed_at,
                body.account_id, todo_id,
            ),
        )

        created_next_id: str | None = None
        if next_status == "done" and existing["status"] != "done":
            prev_card_row = conn.execute(
                "SELECT stage, next_follow_up_at FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
                (body.account_id, contact_id),
            ).fetchone()
            prev_card_due = prev_card_row["next_follow_up_at"] if prev_card_row else None
            parsed_prev_due = _parse_iso_date(prev_card_due)
            next_card_due = (
                follow_up_due
                if follow_up_due is not None
                else (
                    None
                    if (
                        (parsed_prev_due is not None and parsed_prev_due <= beijing_today())
                        or (prev_card_due and prev_card_due == existing["due_date"])
                    )
                    else prev_card_due
                )
            )
            conn.execute(
                """
                INSERT INTO merchant_cards (account_id, contact_id, next_follow_up_at, last_followed_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_id, contact_id) DO UPDATE SET
                    next_follow_up_at = excluded.next_follow_up_at,
                    last_followed_at = excluded.last_followed_at,
                    updated_at = excluded.updated_at
                """,
                (body.account_id, contact_id, next_card_due, now, now),
            )
            stage_row = prev_card_row
            cur_stage = normalize_stage(stage_row["stage"]) if stage_row and stage_row["stage"] else "新建联"
            log_note = f"{next_title}：{next_note}" if next_note else next_title
            conn.execute(
                """
                INSERT INTO follow_up_logs (
                    account_id, contact_id, action_type,
                    stage_before, stage_after, note, next_follow_up_at, created_at
                ) VALUES (?, ?, 'check_in', ?, ?, ?, ?, ?)
                """,
                (body.account_id, contact_id, cur_stage, cur_stage, log_note[:500], follow_up_due, now),
            )
            if follow_up_title or follow_up_due:
                created_next_id = f"td-{uuid.uuid4().hex[:12]}"
                resolved_next_title = follow_up_title or "跟进回访"
                conn.execute(
                    """
                    INSERT INTO merchant_todos (
                        todo_id, account_id, contact_id, title, due_date,
                        status, source, evidence_msg_id, completion_note, dedupe_key,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'open', 'manual', NULL, '', NULL, ?, ?)
                    """,
                    (
                        created_next_id,
                        body.account_id,
                        contact_id,
                        resolved_next_title[:200],
                        follow_up_due,
                        now,
                        now,
                    ),
                )

        conn.commit()
        updated = conn.execute("SELECT * FROM merchant_todos WHERE todo_id = ?", (todo_id,)).fetchone()
        resp = {
            "todo": _serialize_todo(conn, body.account_id, contact_id, updated),
            "card": build_merchant_card_response(conn, body.account_id, contact_id),
        }
        if created_next_id:
            next_row = conn.execute("SELECT * FROM merchant_todos WHERE todo_id = ?", (created_next_id,)).fetchone()
            if next_row:
                resp["next_todo"] = _serialize_todo(conn, body.account_id, contact_id, next_row)
        return resp


V2ContactRole = Literal["merchant", "provider", "platform", "unknown"]


class V2RoleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_ids: list[str] = Field(min_length=1, max_length=500)
    role: V2ContactRole


def _authorize_cloud_contact_mutation(
    conn: sqlite3.Connection,
    request: Request,
    account_id: str,
    contact_ids: list[str],
    *,
    allow_shared_cross_region: bool,
) -> None:
    if not getattr(request.app.state.settings, "is_cloud_mode", False):
        return
    from ..cloud.auth import require_cloud_user
    from ..operations.service import OperationError

    user = require_cloud_user(request)
    if user.role == "admin":
        return
    regs = [r for r in user.allowed_regions if r in ("eu", "us")] or ["eu"]
    rph = ",".join("?" for _ in regs)
    for cid in contact_ids:
        if not allow_shared_cross_region:
            in_other_region_co = conn.execute(
                f"""
                SELECT 1
                FROM company_contacts cc
                JOIN companies co ON co.account_id = cc.account_id AND co.company_id = cc.company_id
                WHERE cc.account_id = ? AND cc.contact_id = ? AND COALESCE(co.region, 'eu') NOT IN ({rph})
                LIMIT 1
                """,
                [account_id, cid, *regs],
            ).fetchone()
            if in_other_region_co is not None:
                raise OperationError("forbidden_company_access", 403)
        in_allowed_co = conn.execute(
            f"""
            SELECT 1
            FROM company_contacts cc
            JOIN companies co ON co.account_id = cc.account_id AND co.company_id = cc.company_id
            WHERE cc.account_id = ? AND cc.contact_id = ? AND COALESCE(co.region, 'eu') IN ({rph})
            LIMIT 1
            """,
            [account_id, cid, *regs],
        ).fetchone()
        if in_allowed_co is not None:
            continue
        in_allowed_col = conn.execute(
            f"""
            SELECT 1
            FROM collector_accounts ca
            WHERE (ca.owner_user_id = ? OR ca.default_region IN ({rph}))
              AND (
                EXISTS (SELECT 1 FROM contact_collector_remarks r WHERE r.collector_wxid = ca.collector_wxid AND r.contact_id = ?)
                OR EXISTS (SELECT 1 FROM conversations cv WHERE cv.account_id = ? AND cv.collector_wxid = ca.collector_wxid AND cv.peer_contact_id = ?)
                OR EXISTS (
                  SELECT 1 FROM conversation_collectors cc2
                  JOIN members m ON m.account_id = cc2.account_id AND m.conversation_id = cc2.conversation_id
                  WHERE cc2.account_id = ? AND cc2.collector_wxid = ca.collector_wxid AND m.contact_id = ?
                )
              )
            LIMIT 1
            """,
            [user.user_id, *regs, cid, account_id, cid, account_id, cid],
        ).fetchone()
        if in_allowed_col is None:
            raise OperationError("forbidden_company_access", 403)


@router.post("/contacts/roles")
def update_v2_contact_roles(request: Request, body: V2RoleUpdateRequest):
    """一键/批量修改或确认联系人身份并加锁（确认是商家时永久消除疑似非商家提示并解除范围屏蔽；改为非商家时清理未确认建议待办）。"""
    now = _utc_now()
    unique_ids = [cid for cid in dict.fromkeys(body.contact_ids) if cid]
    updated_ids: list[str] = []
    company_by_contact: dict[str, dict[str, str]] = {}

    promoted_primary_id: str | None = None
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        _authorize_cloud_contact_mutation(
            conn,
            request,
            body.account_id,
            unique_ids,
            allow_shared_cross_region=(body.role == "merchant"),
        )
        non_merchant_target_set = set(unique_ids) if body.role != "merchant" else set()
        with atomic_transaction(conn):
            for cid in unique_ids:
                cur = conn.execute(
                    """
                    UPDATE contacts
                    SET role = ?,
                        role_locked = 1,
                        role_source = 'manual',
                        role_reason = '',
                        role_classified_at = COALESCE(role_classified_at, ?),
                        role_version = role_version + 1
                    WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND identity_state = 'active'
                    """,
                    (body.role, now, body.account_id, cid),
                )
                if cur.rowcount == 0:
                    continue
                updated_ids.append(cid)

                if body.role == "merchant":
                    conn.execute(
                        """
                        UPDATE merchant_cards
                        SET suggested_role = 'merchant',
                            role_reason = '',
                            updated_at = ?
                        WHERE account_id = ? AND contact_id = ?
                        """,
                        (now, body.account_id, cid),
                    )
                    try:
                        conn.execute(
                            """
                            UPDATE companies
                            SET suspected_role = '', suspected_role_reason = '', updated_at = ?
                            WHERE account_id = ? AND company_id IN (
                                SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?
                            )
                            """,
                            (now, body.account_id, body.account_id, cid),
                        )
                    except sqlite3.OperationalError:
                        pass
                    conn.execute(
                        """
                        UPDATE business_scope_overrides
                        SET included = 1,
                            version = version + 1,
                            updated_at = ?
                        WHERE account_id = ? AND contact_id = ? AND included = 0
                        """,
                        (now, body.account_id, cid),
                    )
                    backfill_merchant_shipments(conn, body.account_id, cid, commit=False)
                    seed_new_merchant_icebreaks(conn, body.account_id, [cid], commit=False)
                    from ..v2.companies_service import ensure_seed_company_for_contact, upsert_single_ai_todo
                    from ..time_utils import beijing_today
                    seeded_coid = ensure_seed_company_for_contact(conn, body.account_id, cid, require_messages=False)
                    if seeded_coid:
                        co_nm_row = conn.execute(
                            "SELECT company_name FROM companies WHERE account_id = ? AND company_id = ?",
                            (body.account_id, seeded_coid),
                        ).fetchone()
                        company_by_contact[cid] = {
                            "company_id": seeded_coid,
                            "company_name": str(co_nm_row[0]) if co_nm_row else "",
                        }
                        has_open_td = conn.execute(
                            "SELECT 1 FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' LIMIT 1",
                            (body.account_id, seeded_coid),
                        ).fetchone()
                        if has_open_td is None:
                            upsert_single_ai_todo(
                                conn,
                                body.account_id,
                                seeded_coid,
                                title="破冰了解欧区头程备货计划与常走渠道",
                                kind="icebreak",
                                reason="手动标记商家，待首轮破冰触达",
                                due_date=beijing_today().isoformat(),
                                contact_id=cid,
                            )
                else:
                    from ..v2.companies_service import handle_purged_contact_in_companies
                    handle_purged_contact_in_companies(conn, body.account_id, cid, now=now)
                    promoted = detach_contact_from_company_on_non_merchant(
                        conn,
                        body.account_id,
                        cid,
                        excluding_non_merchant_ids=non_merchant_target_set,
                        now=now,
                    )
                    if promoted:
                        promoted_primary_id = promoted
                    clear_presales_ai_todos(conn, body.account_id, cid)

        single_card = None
        if len(updated_ids) == 1 and body.role == "merchant":
            primary_for_card = resolve_primary_contact_id(conn, body.account_id, updated_ids[0])
            single_card = build_merchant_card_response(conn, body.account_id, primary_for_card)
        promoted_card = (
            build_merchant_card_response(conn, body.account_id, promoted_primary_id)
            if promoted_primary_id
            else None
        )

    return {
        "updated_count": len(updated_ids),
        "updated_contact_ids": updated_ids,
        "role": body.role,
        "card": single_card,
        "promoted_primary_card": promoted_card,
        "company_by_contact": company_by_contact,
    }


@router.get("/contacts/directory")
def list_v2_contacts_directory(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    direct_only: bool = Query(default=True),
    q: str = Query(default="", max_length=256),
    scope: str = Query(default="mine", max_length=16),
    region: str | None = Query(default=None, max_length=16),
):
    """v2 联系人身份快捷维护名录：云端模式下默认仅看「我的微信」(scope=mine)，支持切换「本区全部」(scope=region)。"""
    needle = q.strip().lower()
    is_cloud = bool(getattr(request.app.state.settings, "is_cloud_mode", False))
    eff_scope = "mine" if (is_cloud and scope != "region") else "region"

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)

        col_map: dict[str, dict] = {}
        contact_collectors: dict[str, set[str]] = {}
        my_cols: set[str] = set()
        reg_cols: set[str] = set()
        my_collector_bound = True
        eff_region: str | None = None

        if is_cloud:
            from ..cloud.auth import require_cloud_user

            cu = require_cloud_user(request)
            reg_clean = (region or "").strip().lower()
            if reg_clean in ("eu", "us"):
                if cu.role != "admin" and reg_clean not in cu.allowed_regions:
                    raise HTTPException(status_code=403, detail="无权访问该大区联系人名录")
                eff_region = reg_clean
            else:
                eff_region = (cu.allowed_regions or ["eu"])[0]

            for cr in conn.execute(
                "SELECT collector_wxid, display_name, owner_user_id, default_region FROM collector_accounts WHERE enabled = 1"
            ).fetchall():
                cwx = str(cr["collector_wxid"])
                col_map[cwx] = dict(cr)
                if cr["owner_user_id"] == cu.user_id:
                    my_cols.add(cwx)
                if cr["default_region"] == eff_region:
                    reg_cols.add(cwx)
            my_collector_bound = len(my_cols) > 0

            for rr in conn.execute("SELECT collector_wxid, contact_id FROM contact_collector_remarks").fetchall():
                contact_collectors.setdefault(str(rr["contact_id"]), set()).add(str(rr["collector_wxid"]))
            for pr in conn.execute(
                "SELECT collector_wxid, peer_contact_id FROM conversations WHERE account_id = ? AND kind = 'private' AND collector_wxid != '' AND peer_contact_id IS NOT NULL",
                (account_id,),
            ).fetchall():
                contact_collectors.setdefault(str(pr["peer_contact_id"]), set()).add(str(pr["collector_wxid"]))
            for mr in conn.execute(
                """
                SELECT cc.collector_wxid, m.contact_id
                FROM conversation_collectors cc
                JOIN members m ON m.account_id = cc.account_id AND m.conversation_id = cc.conversation_id
                WHERE cc.account_id = ?
                """,
                (account_id,),
            ).fetchall():
                contact_collectors.setdefault(str(mr["contact_id"]), set()).add(str(mr["collector_wxid"]))
            try:
                for ir in conn.execute(
                    "SELECT DISTINCT ingested_by_wxid, sender_id FROM messages WHERE account_id = ? AND ingested_by_wxid != '' AND sender_id IS NOT NULL",
                    (account_id,),
                ).fetchall():
                    contact_collectors.setdefault(str(ir["sender_id"]), set()).add(str(ir["ingested_by_wxid"]))
            except sqlite3.OperationalError:
                pass

        from ..v2.companies_service import format_contact_alias_hint, load_contact_aliases_and_groups
        from ..v2.effective_comm import has_explicit_merchant_remark
        direct_profiles = collect_effective_communications(conn, account_id)
        aliases_by_cid, groups_by_cid = load_contact_aliases_and_groups(conn, account_id)
        member_to_primary, _ = load_company_link_maps(conn, account_id)

        co_cols_dir = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
        susp_sel = (
            "COALESCE(co.suspected_role, '') AS suspected_role, COALESCE(co.suspected_role_reason, '') AS suspected_role_reason"
            if "suspected_role" in co_cols_dir
            else "'' AS suspected_role, '' AS suspected_role_reason"
        )
        co_sql = f"SELECT cc.contact_id, co.company_id, co.company_name, COALESCE(co.region, 'eu') AS co_region, {susp_sel} FROM company_contacts cc JOIN companies co ON co.account_id = cc.account_id AND co.company_id = cc.company_id WHERE cc.account_id = ?"
        co_rows = conn.execute(co_sql, (account_id,)).fetchall()
        co_by_cid: dict[str, tuple[str, str]] = {}
        co_susp_by_cid: dict[str, tuple[str, str]] = {}
        co_regions_by_cid: dict[str, set[str]] = {}
        for cr in co_rows:
            cid_k = str(cr["contact_id"])
            creg = str(cr["co_region"] or "eu")
            co_regions_by_cid.setdefault(cid_k, set()).add(creg)
            if not eff_region or creg == eff_region or cid_k not in co_by_cid:
                co_by_cid[cid_k] = (str(cr["company_id"]), str(cr["company_name"]))
                if str(cr["suspected_role"] or "").strip():
                    co_susp_by_cid[cid_k] = (str(cr["suspected_role"]).strip(), str(cr["suspected_role_reason"] or "").strip())

        if is_cloud and eff_region:
            all_companies_opts = [
                {"company_id": r["company_id"], "company_name": r["company_name"], "stage": r["stage"]}
                for r in conn.execute(
                    "SELECT company_id, company_name, stage FROM companies WHERE account_id = ? AND region = ? ORDER BY updated_at DESC, company_name ASC",
                    (account_id, eff_region),
                ).fetchall()
            ]
        else:
            all_companies_opts = [
                {"company_id": r["company_id"], "company_name": r["company_name"], "stage": r["stage"]}
                for r in conn.execute(
                    "SELECT company_id, company_name, stage FROM companies WHERE account_id = ? ORDER BY updated_at DESC, company_name ASC",
                    (account_id,),
                ).fetchall()
            ]

        rows = conn.execute(
            """
            SELECT
                c.contact_id,
                c.role,
                c.role_version,
                c.role_locked,
                c.role_source,
                c.role_reason,
                COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name,
                c.custom_remark,
                c.contact_note,
                c.remark,
                c.nickname,
                mc.manual_note,
                mc.stage,
                mc.suggested_role AS mc_suggested_role,
                mc.role_reason AS mc_role_reason,
                mc.goods_summary,
                mc.summary AS mc_summary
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

        counts = {
            "all": 0,
            "merchant": 0,
            "provider": 0,
            "platform": 0,
            "unknown": 0,
            "suspected": 0,
        }
        items: list[dict] = []
        hidden_silent_count = 0

        all_operator_wxids = set(col_map.keys())
        for r in rows:
            cid = r["contact_id"]
            if is_cloud:
                if cid in all_operator_wxids:
                    continue
                c_cols = contact_collectors.get(cid, set())
                if eff_scope == "mine":
                    if not my_collector_bound or not (c_cols & my_cols):
                        continue
                else:
                    in_reg_co = eff_region in co_regions_by_cid.get(cid, set()) if eff_region else True
                    in_reg_col = bool(c_cols & reg_cols)
                    if col_map:
                        if not in_reg_co and not in_reg_col:
                            continue
                    elif eff_region and co_regions_by_cid.get(cid) and not in_reg_co:
                        continue
            role = r["role"] or "unknown"
            locked = bool(r["role_locked"])
            prof = direct_profiles.get(cid)
            has_direct = prof is not None

            is_bound_co = cid in co_by_cid
            is_explicit_merchant_name = has_explicit_merchant_remark(
                r["custom_remark"], r["remark"], r["nickname"]
            )
            if (
                not has_direct
                and role == "unknown"
                and not locked
                and not is_bound_co
                and not is_explicit_merchant_name
            ):
                hidden_silent_count += 1
                if direct_only:
                    continue

            co_susp_role, co_susp_reason = co_susp_by_cid.get(cid, ("", ""))
            eff_suggested = (
                "merchant"
                if (locked and role == "merchant")
                else (co_susp_role or r["mc_suggested_role"] or role)
            )
            eff_sug_reason = (
                ""
                if (locked and role == "merchant")
                else (co_susp_reason or r["mc_role_reason"] or "")
            )
            is_suspected = bool(role == "merchant" and not locked and eff_suggested != "merchant")

            preview = ""
            if prof and prof.preview_snippet:
                preview = prof.preview_snippet
            elif r["goods_summary"] or r["mc_summary"]:
                preview = (r["goods_summary"] or r["mc_summary"] or "").strip()
            elif r["role_reason"]:
                preview = r["role_reason"]

            counts["all"] += 1
            if role in counts:
                counts[role] += 1
            if is_suspected:
                counts["suspected"] += 1

            disp = r["display_name"]
            copy_nm = r["remark"] or r["nickname"] or cid
            c_note = r["contact_note"] or r["manual_note"] or ""
            primary_id = member_to_primary.get(cid)
            primary_disp = name_by_cid.get(primary_id, "") if primary_id else ""
            c_aliases = aliases_by_cid.get(cid, [])
            c_groups = groups_by_cid.get(cid, [])
            alias_hint_str = format_contact_alias_hint(c_aliases, exclude_names={disp, copy_nm, cid})
            search_aliases_str = " ".join(
                dict.fromkeys([*(v for _, v in c_aliases if v), *(gt for _, gt in c_groups if gt)])
            )
            if needle and (
                needle not in disp.lower()
                and needle not in copy_nm.lower()
                and needle not in c_note.lower()
                and needle not in primary_disp.lower()
                and needle not in (preview or "").lower()
                and needle not in (r["role_reason"] or "").lower()
                and needle not in (eff_sug_reason or "").lower()
                and needle not in search_aliases_str.lower()
            ):
                continue

            items.append(
                {
                    "contact_id": cid,
                    "display_name": disp,
                    "custom_remark": r["custom_remark"] or "",
                    "contact_note": c_note,
                    "copy_name": copy_nm,
                    "primary_contact_id": primary_id,
                    "primary_display_name": name_by_cid.get(primary_id, "") if primary_id else "",
                    "company_id": co_by_cid[cid][0] if cid in co_by_cid else None,
                    "company_name": co_by_cid[cid][1] if cid in co_by_cid else "",
                    "role": role,
                    "role_version": r["role_version"],
                    "role_locked": locked,
                    "role_source": r["role_source"] or "unknown",
                    "role_reason": r["role_reason"] or "",
                    "stage": r["stage"] if role == "merchant" else None,
                    "suggested_role": eff_suggested,
                    "suggested_reason": eff_sug_reason,
                    "is_suspected": is_suspected,
                    "has_direct_comm": has_direct,
                    "last_activity_at": prof.last_activity_at if prof and prof.last_activity_at else None,
                    "preview_snippet": preview[:120],
                    "alias_hint": alias_hint_str,
                    "search_aliases": search_aliases_str,
                    "is_on_my_collector": bool(contact_collectors.get(cid, set()) & my_cols) if is_cloud else True,
                    "collector_labels": [
                        str(col_map[wx]["display_name"] or wx)
                        for wx in sorted(contact_collectors.get(cid, set()))
                        if wx in col_map
                    ]
                    if is_cloud
                    else [],
                }
            )

        items.sort(
            key=lambda x: (
                bool(x["last_activity_at"]),
                x["last_activity_at"] or "",
                x["display_name"],
            ),
            reverse=True,
        )

        from ..contacts.classifier import _count_remaining as _count_pending_ai_cls

        pending_ai_cls = _count_pending_ai_cls(conn, account_id, skip_zero_messages=True)
        return {
            "scope": eff_scope,
            "my_collector_bound": my_collector_bound,
            "pending_ai_classify_count": pending_ai_cls,
            "counts": counts,
            "hidden_silent_count": hidden_silent_count,
            "companies": all_companies_opts,
            "total": len(items),
            "items": items,
        }



class V2ClassifyAutoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=120, ge=1, le=500)


@router.post("/contacts/classify-auto")
async def v2_classify_contacts_auto(request: Request, body: V2ClassifyAutoBody):
    from ..contacts.classifier import classify_unknown_contacts_short_conn
    from ..model.contracts import ModelCallError
    from ..model.credentials import CredentialStore

    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if bool(getattr(request.app.state.settings, "is_cloud_mode", False)):
            from ..cloud.auth import require_cloud_user
            require_cloud_user(request)
    creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
    try:
        return await classify_unknown_contacts_short_conn(
            db_path,
            body.account_id,
            creds,
            limit=body.limit,
            skip_zero_messages=True,
        )
    except ModelCallError as exc:
        return JSONResponse(status_code=502, content={"code": exc.code, "message": str(exc)})


@router.patch("/contacts/{contact_id}/remark")
def update_v2_contact_remark(request: Request, contact_id: str, body: ContactRemarkPatch):
    """为联系人创建或更新本地防覆盖备注名（custom_remark）与备注说明（contact_note）。"""
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        row = conn.execute(
            "SELECT contact_id, role, remark, nickname, custom_remark, contact_note FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0",
            (body.account_id, contact_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="联系人不存在")
        _authorize_cloud_contact_mutation(
            conn,
            request,
            body.account_id,
            [contact_id],
            allow_shared_cross_region=False,
        )

        next_custom = body.custom_remark.strip() if body.custom_remark is not None else (row["custom_remark"] or "")
        next_note = body.contact_note.strip() if body.contact_note is not None else (row["contact_note"] or "")

        conn.execute(
            "UPDATE contacts SET custom_remark = ?, contact_note = ? WHERE account_id = ? AND contact_id = ?",
            (next_custom, next_note, body.account_id, contact_id),
        )
        if body.contact_note is not None:
            conn.execute(
                """
                INSERT INTO merchant_cards (account_id, contact_id, manual_note, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id, contact_id) DO UPDATE SET
                    manual_note = excluded.manual_note,
                    updated_at = excluded.updated_at
                """,
                (body.account_id, contact_id, next_note, now),
            )
        disp = next_custom or (row["remark"] or "").strip() or (row["nickname"] or "").strip() or contact_id
        copy_nm = (row["remark"] or "").strip() or (row["nickname"] or "").strip() or contact_id
        synced_company_id: str | None = None
        synced_company_name: str | None = None
        bound_co = conn.execute(
            """
            SELECT co.company_id, co.company_name, COALESCE(co.name_confirmed, 0) AS name_confirmed,
                   (SELECT COUNT(*) FROM company_contacts cc2 WHERE cc2.account_id = co.account_id AND cc2.company_id = co.company_id) AS member_cnt
            FROM company_contacts cc
            JOIN companies co ON co.account_id = cc.account_id AND co.company_id = cc.company_id
            WHERE cc.account_id = ? AND cc.contact_id = ?
            """,
            (body.account_id, contact_id),
        ).fetchone()
        if bound_co is not None:
            synced_company_id = str(bound_co["company_id"])
            synced_company_name = str(bound_co["company_name"])
            if int(bound_co["name_confirmed"]) == 0 and int(bound_co["member_cnt"]) == 1 and disp != synced_company_name:
                conn.execute(
                    "UPDATE companies SET company_name = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (disp, now, body.account_id, synced_company_id),
                )
                synced_company_name = disp
        conn.commit()

        primary_for_card = resolve_primary_contact_id(conn, body.account_id, contact_id)
        primary_role_row = conn.execute(
            "SELECT role FROM contacts WHERE account_id = ? AND contact_id = ?",
            (body.account_id, primary_for_card),
        ).fetchone()
        card = (
            build_merchant_card_response(conn, body.account_id, primary_for_card)
            if (primary_role_row and primary_role_row["role"] == "merchant")
            else None
        )
        return {
            "contact_id": contact_id,
            "display_name": disp,
            "custom_remark": next_custom,
            "copy_name": copy_nm,
            "contact_note": next_note,
            "company_id": synced_company_id,
            "company_name": synced_company_name,
            "card": card,
        }


@router.get("/merchants/{contact_id}/company-candidates")
def list_company_link_candidates(
    request: Request,
    contact_id: str,
    account_id: str = Query(..., min_length=1),
    q: str = Query(default="", max_length=128),
):
    """查询可关联为同公司的候选联系人（优先推荐同微信群成员）。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        if not _contact_exists(conn, account_id, contact_id):
            raise HTTPException(status_code=404, detail="联系人不存在")
        return {
            "items": find_company_link_candidates(conn, account_id, contact_id, q=q)
        }


@router.post("/merchants/{contact_id}/company-links")
def create_company_link(request: Request, contact_id: str, body: CompanyLinkCreate):
    """原子事务：将同公司联系人归并到当前主卡名下，合并队列并共享已下单状态。"""
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            raise HTTPException(status_code=404, detail="主联系人不存在")
        if not _contact_exists(conn, body.account_id, body.member_contact_id):
            raise HTTPException(status_code=404, detail="待关联联系人不存在")
        try:
            with atomic_transaction(conn):
                primary_id = link_company_member(
                    conn,
                    body.account_id,
                    contact_id,
                    body.member_contact_id,
                    role_label=body.role_label,
                    now=now,
                )
                backfill_merchant_shipments(conn, body.account_id, primary_id, commit=False)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {
            "primary_contact_id": primary_id,
            "card": build_merchant_card_response(conn, body.account_id, primary_id),
        }


@router.post("/merchants/{contact_id}/company-primary")
def set_company_primary_contact(
    request: Request,
    contact_id: str,
    body: CompanyPrimaryPromote,
):
    """原子事务：将已关联的同公司成员一键设为主卡，无损迁移当前转化阶段、待办与跟进记录。"""
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            raise HTTPException(status_code=404, detail="当前主联系人不存在")
        if not _contact_exists(conn, body.account_id, body.new_primary_contact_id):
            raise HTTPException(status_code=404, detail="目标主联系人不存在")
        try:
            with atomic_transaction(conn):
                new_primary_id = promote_company_primary(
                    conn,
                    body.account_id,
                    contact_id,
                    body.new_primary_contact_id,
                    old_primary_role_label=body.old_primary_role_label,
                    now=now,
                )
                backfill_merchant_shipments(conn, body.account_id, new_primary_id, commit=False)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {
            "primary_contact_id": new_primary_id,
            "card": build_merchant_card_response(conn, body.account_id, new_primary_id),
        }


@router.delete("/merchants/{contact_id}/company-links/{member_contact_id}")
def delete_company_link(
    request: Request,
    contact_id: str,
    member_contact_id: str,
    account_id: str = Query(..., min_length=1),
):
    """原子事务：解除同公司关联，按消息来源回拆成员专属单据并重算双端阶段，恢复独立卡片。"""
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        with atomic_transaction(conn):
            primary_id = resolve_primary_contact_id(conn, account_id, contact_id)
            removed = unlink_company_member(conn, account_id, primary_id, member_contact_id, now=now)
            if not removed:
                raise HTTPException(status_code=404, detail="关联关系不存在")
            backfill_merchant_shipments(conn, account_id, member_contact_id, commit=False)
        return {
            "unlinked": member_contact_id,
            "card": build_merchant_card_response(conn, account_id, primary_id),
            "unlinked_card": build_merchant_card_response(conn, account_id, member_contact_id),
        }


class ContactsPurgeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_ids: list[str] = Field(min_length=1, max_length=500)
    confirm_phrase: str = Field(min_length=1, max_length=64)
    purge_scope: Literal["auto", "personal", "global"] = "auto"


@router.post("/contacts/purge")
def purge_v2_contacts(request: Request, body: ContactsPurgeBody):
    """强校验（需输入「确认永久移除」）：物理删除联系人私聊与档案，并永久拉黑不再纳入 wx-cli 采集范围。"""
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        try:
            if getattr(request.app.state.settings, "run_mode", "local") == "cloud":
                from ..cloud.auth import require_cloud_user
                from ..cloud.blacklist import (
                    add_to_cloud_blacklist,
                    contact_ids_on_collectors,
                    purge_contact_for_user_collectors,
                )

                cloud_u = require_cloud_user(request)
                if (body.confirm_phrase or "").strip() != CONFIRM_PURGE_PHRASE:
                    raise ValueError("confirm_phrase_mismatch")

                my_col_ids = [
                    str(r["collector_wxid"])
                    for r in conn.execute(
                        "SELECT collector_wxid FROM collector_accounts WHERE owner_user_id = ?",
                        (cloud_u.user_id,),
                    ).fetchall()
                    if r["collector_wxid"]
                ]
                my_contact_ids = (
                    contact_ids_on_collectors(conn, body.account_id, my_col_ids)
                    if my_col_ids
                    else set()
                )
                req_scope = body.purge_scope

                if cloud_u.role != "admin":
                    if req_scope == "global":
                        raise HTTPException(
                            status_code=403,
                            detail="forbidden_global_purge: 普通成员无权执行全局永久移除",
                        )
                    if not my_col_ids:
                        raise ValueError("no_bound_collector")
                    not_mine = [cid for cid in body.contact_ids if cid not in my_contact_ids]
                    if not_mine:
                        raise HTTPException(
                            status_code=403,
                            detail="forbidden_not_on_my_collector: 仅可永久移除本人已绑定微信采集到的联系人",
                        )
                    effective_scope: Literal["personal", "global"] = "personal"
                else:
                    if req_scope == "global":
                        effective_scope = "global"
                    elif req_scope == "personal":
                        if not my_col_ids:
                            raise ValueError("no_bound_collector")
                        not_mine = [cid for cid in body.contact_ids if cid not in my_contact_ids]
                        if not_mine:
                            raise HTTPException(
                                status_code=403,
                                detail="forbidden_not_on_my_collector: 所选联系人不在您本人绑定的微信上，请选择全局永久移除",
                            )
                        effective_scope = "personal"
                    else:
                        if my_col_ids and all(cid in my_contact_ids for cid in body.contact_ids):
                            effective_scope = "personal"
                        else:
                            effective_scope = "global"

                if effective_scope == "global":
                    for cid_item in body.contact_ids:
                        add_to_cloud_blacklist(
                            conn,
                            target_type="contact",
                            target_id=cid_item,
                            reason="directory_permanent_purge",
                            actor=cloud_u.display_name,
                        )
                else:
                    for cid_item in body.contact_ids:
                        purge_contact_for_user_collectors(
                            conn,
                            contact_id=cid_item,
                            collector_wxids=my_col_ids,
                            actor=cloud_u.display_name,
                        )
                result = {
                    "purged_count": len(body.contact_ids),
                    "purged_contact_ids": list(body.contact_ids),
                    "promoted_primary_ids": [],
                    "applied_scope": effective_scope,
                }
            else:
                result = purge_contacts(
                    conn,
                    body.account_id,
                    body.contact_ids,
                    confirm_phrase=body.confirm_phrase,
                    now=now,
                    data_dir=request.app.state.settings.data_dir,
                )
        except ValueError as exc:
            code = str(exc)
            if code == "confirm_phrase_mismatch":
                raise HTTPException(
                    status_code=422,
                    detail=f"确认口令不匹配，请输入「{CONFIRM_PURGE_PHRASE}」",
                ) from None
            if code == "no_bound_collector":
                raise HTTPException(
                    status_code=400,
                    detail="no_bound_collector: 当前账号尚未绑定工作微信采集席位，无法执行个人联系人移除",
                ) from None
            raise HTTPException(status_code=422, detail="所选目标不可执行永久移除（不能移除当前登录账号自身或群会话）") from None
        return result


@router.get("/contacts/purged")
def get_purged_contacts(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
):
    """查看当前账号已永久隔离的联系人黑名单（脱敏 ID 与移除时间），供防误删核查。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        items = list_purged_contacts(conn, account_id)
        return {"total": len(items), "items": items}


@router.delete("/contacts/purged/{contact_id}")
def delete_purged_contact(
    request: Request,
    contact_id: str,
    account_id: str = Query(min_length=1, max_length=512),
):
    """解除误删联系人的永久隔离黑名单，允许后续 wx-cli 同步重新采集该联系人。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        restored = restore_purged_contact(conn, account_id, contact_id)
        if not restored:
            raise HTTPException(status_code=404, detail="该联系人不在已永久隔离名单中")
        return {"restored": contact_id}


def _build_probe_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=2.0, trust_env=False)


def _resolve_latest_sync_at(conn: sqlite3.Connection, account_id: str) -> str | None:
    """跨 4 张真实同步状态表提取最近一次成功同步时间，并统一解析为 UTC 时间戳比较，
    避免 +08:00 与 Z 混存时 SQLite 字符串 MAX() 字典序误判导致「最近同步」卡死在旧时间。"""
    rows = conn.execute(
        """
        SELECT updated_at AS ts
        FROM operations
        WHERE account_id = ?
          AND state = 'succeeded'
          AND action IN ('sync', 'refresh_contacts', 'sync_and_organize')
        UNION ALL
        SELECT updated_at AS ts
        FROM sync_cursors
        WHERE account_id = ?
        UNION ALL
        SELECT finished_at AS ts
        FROM sync_attempts
        WHERE account_id = ?
          AND state = 'succeeded'
          AND finished_at IS NOT NULL
        UNION ALL
        SELECT observed_at AS ts
        FROM source_metadata_status
        WHERE account_id = ?
        """,
        (account_id, account_id, account_id, account_id),
    ).fetchall()

    best_dt: datetime | None = None
    fallback_raw: str | None = None
    for row in rows:
        raw = row["ts"] if row else None
        if not raw or not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        fallback_raw = text
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
            if best_dt is None or parsed > best_dt:
                best_dt = parsed
        except ValueError:
            continue

    if best_dt is not None:
        return best_dt.isoformat().replace("+00:00", "Z")
    return fallback_raw


def detect_local_ffmpeg() -> bool:
    """Check whether ffmpeg is installed on the host for wx-cli WXGF (HEVC) and voice transcoding."""
    custom = os.environ.get("FFMPEG_PATH", "").strip()
    candidates = [custom] if custom else []
    which_bin = shutil.which("ffmpeg")
    if which_bin:
        candidates.append(which_bin)
    candidates.extend(["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"])
    for item in candidates:
        if item and os.path.isfile(item) and os.access(item, os.X_OK):
            return True
    return False


def _resolve_best_iso_timestamp(values: list[str | None]) -> str | None:
    best_dt: datetime | None = None
    fallback_raw: str | None = None
    for raw in values:
        if not raw or not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        fallback_raw = text
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
            if best_dt is None or parsed > best_dt:
                best_dt = parsed
        except ValueError:
            continue
    if best_dt is not None:
        return best_dt.isoformat().replace("+00:00", "Z")
    return fallback_raw


def _build_cloud_source_status(
    conn: sqlite3.Connection,
    request: Request,
    account_id: str,
    bound_account_name: str,
    base_last_sync_at: str | None,
) -> dict:
    from ..cloud.auth import resolve_request_cloud_user
    from ..cloud.ingest import _apply_collector_diag, load_collector_diagnostics_map

    cu = resolve_request_cloud_user(request)
    try:
        diag_map = load_collector_diagnostics_map(conn)
        all_rows = [
            _apply_collector_diag(dict(r), diag_map)
            for r in conn.execute(
                """
                SELECT collector_wxid, display_name, owner_user_id, default_region,
                       status, active_wechat_wxid, wechat_version, collector_version,
                       last_heartbeat_at, last_push_at
                FROM collector_accounts
                WHERE enabled = 1
                ORDER BY created_at ASC
                """
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        all_rows = []

    is_admin = cu is None or cu.role == "admin"
    if is_admin:
        scoped_rows = all_rows
        mismatch_rows = [r for r in scoped_rows if r.get("status") == "account_mismatch"]
    else:
        own_rows = [r for r in all_rows if r.get("owner_user_id") == cu.user_id]
        mismatch_rows = [r for r in own_rows if r.get("status") == "account_mismatch"]
        allowed_regs = set(cu.allowed_regions or ["eu"])
        scoped_rows = own_rows if own_rows else [r for r in all_rows if r.get("default_region") in allowed_regs]

    ts_candidates: list[str | None] = [base_last_sync_at]
    for row in scoped_rows or all_rows:
        ts_candidates.append(row.get("last_push_at"))
        ts_candidates.append(row.get("last_heartbeat_at"))
    cloud_last_sync = _resolve_best_iso_timestamp(ts_candidates)

    configured = len(scoped_rows) > 0
    ready = False
    warning_level = "none"
    cli_version = ""
    wechat_ver = ""
    active_account_id = ""
    active_account_name = ""

    if not scoped_rows:
        message = (
            "暂未登记工作微信采集席位，可在「团队与采集」签发 Mac 采集器令牌"
            if is_admin
            else "暂未绑定工作微信采集席位，请联系管理员分配"
        )
    elif mismatch_rows:
        m = mismatch_rows[0]
        seat_name = str(m.get("display_name") or m.get("collector_wxid") or "").strip()
        expected_wxid = str(m.get("collector_wxid") or "").strip()
        actual_wxid = str(m.get("active_wechat_wxid") or "非绑定账号").strip()
        warning_level = "account_mismatch"
        active_account_id = actual_wxid
        active_account_name = seat_name
        wechat_ver = str(m.get("wechat_version") or "").strip()
        cli_version = str(m.get("collector_version") or "").strip()
        message = f"采集席位「{seat_name}」当前登录微信号（{actual_wxid}）与绑定工作号（{expected_wxid}）不一致，已自动熔断暂停推送"
    else:
        online_rows = [r for r in scoped_rows if r.get("status") == "online"]
        if online_rows:
            ready = True
            warning_level = "none"
            first_on = online_rows[0]
            cli_version = str(first_on.get("collector_version") or "cloud-collector").strip()
            wechat_ver = str(first_on.get("wechat_version") or "").strip()
            active_account_id = str(first_on.get("collector_wxid") or "").strip()
            active_account_name = (
                f"{len(online_rows)}/{len(scoped_rows)} 采集席位在线"
                if len(scoped_rows) > 1
                else str(first_on.get("display_name") or first_on.get("collector_wxid") or "").strip()
            )
            message = f"云端采集在线 · {len(online_rows)}/{len(scoped_rows)} 个工作微信席位正常推送"
        else:
            warning_level = "offline"
            wx_err_rows = [r for r in scoped_rows if r.get("status") == "wx_cli_error"]
            locked_rows = [r for r in scoped_rows if r.get("status") == "wechat_locked"]
            if wx_err_rows:
                warning_level = "incompatible"
                er = wx_err_rows[0]
                seat_name = str(er.get("display_name") or er.get("collector_wxid") or "").strip()
                err_txt = str(er.get("last_error") or "本机 wx-cli 未连接").strip()
                message = f"采集席位「{seat_name}」数据源异常：{err_txt}"
            elif locked_rows:
                lk = locked_rows[0]
                seat_name = str(lk.get("display_name") or lk.get("collector_wxid") or "").strip()
                message = f"采集席位「{seat_name}」桌面微信处于锁定或未登录状态，解锁后自动恢复推送"
            else:
                message = f"已登记 {len(scoped_rows)} 个工作微信席位，等待 Mac 采集端连接推送"

    return {
        "configured": configured,
        "base_url": "cloud://push",
        "reachable": True,
        "ready": ready,
        "warning_level": warning_level,
        "cli_version": cli_version,
        "active_account_id": active_account_id,
        "active_account_name": active_account_name,
        "wechat_installed": False,
        "wechat_version": wechat_ver,
        "wechat_is_app_store": None,
        "ffmpeg_available": False,
        "bound_account_id": account_id,
        "bound_account_name": bound_account_name or "云端共用工作池",
        "last_sync_at": cloud_last_sync,
        "message": message,
    }


@router.get("/source/status")
async def get_v2_source_status(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
):
    """只读探测本机微信版本与 wx-cli 服务兼容性状态（云端模式读取已注册采集器席位，绝不探测宿主机 127.0.0.1:9100）。"""
    is_cloud = bool(getattr(request.app.state.settings, "is_cloud_mode", False))
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        last_sync_at = _resolve_latest_sync_at(conn, account_id)
        self_row = conn.execute(
            """SELECT COALESCE(NULLIF(trim(nickname), ''), NULLIF(trim(remark), ''), '')
               FROM contacts
               WHERE account_id = ? AND (contact_id = ? OR is_self = 1)
               ORDER BY CASE WHEN contact_id = ? THEN 0 ELSE 1 END
               LIMIT 1""",
            (account_id, account_id, account_id),
        ).fetchone()
        acct_row = conn.execute(
            "SELECT COALESCE(NULLIF(trim(display_name), ''), '') FROM accounts WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        bound_account_name = (
            (self_row[0] if self_row and self_row[0] else "")
            or (acct_row[0] if acct_row and acct_row[0] else "")
        )
        if is_cloud:
            return _build_cloud_source_status(conn, request, account_id, bound_account_name, last_sync_at)

    wechat_info = detect_macos_wechat_app(DEFAULT_WECHAT_APP_PATH)
    wechat_ver = wechat_info["version"]
    ver_tag = f"（本机微信 v{wechat_ver}）" if wechat_ver else ""

    cfg_path = getattr(request.app.state.settings, "source_config", None)
    configured = False
    base_url = "http://127.0.0.1:9100"
    headers: dict[str, str] = {}
    config_error = ""

    if cfg_path is not None and Path(cfg_path).is_file():
        configured = True
        try:
            raw_cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
            parsed_cfg = SourceConfig.model_validate(raw_cfg)
            base_url = parsed_cfg.base_url
            if parsed_cfg.token_env:
                tok = os.environ.get(parsed_cfg.token_env, "").strip()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
        except Exception:
            config_error = "本地 source.json 配置无效，请检查 loopback 地址"

    if config_error:
        return {
            "configured": configured,
            "base_url": base_url,
            "reachable": False,
            "ready": False,
            "warning_level": "incompatible",
            "cli_version": "",
            "active_account_id": "",
            "active_account_name": "",
            "wechat_installed": wechat_info["installed"],
            "wechat_version": wechat_ver,
            "wechat_is_app_store": wechat_info["is_app_store"],
            "ffmpeg_available": detect_local_ffmpeg(),
            "bound_account_id": account_id,
            "bound_account_name": bound_account_name,
            "last_sync_at": last_sync_at,
            "message": config_error,
        }

    reachable = False
    ready = False
    warning_level = "offline"
    cli_version = ""
    active_account_id = ""
    active_account_name = ""
    message = "本机 wx-cli 未启动或端口未监听"
    try:
        async with _build_probe_http_client() as client:
            resp = await client.get(f"{base_url}/api/v1/health", headers=headers)
        if resp.status_code == 200:
            reachable = True
            payload = resp.json() if resp.content else {}
            if isinstance(payload, dict) and "cli_version" in payload and "current_account" in payload:
                try:
                    health = WxCliHealth.model_validate(payload)
                    cli_version = health.cli_version
                    active_account_id = health.current_account.wxid
                    active_account_name = (health.current_account.name or "").strip()
                    if active_account_id == account_id and active_account_name:
                        bound_account_name = active_account_name
                    if active_account_id and active_account_id != account_id:
                        ready = False
                        warning_level = "account_mismatch"
                        active_label = f"{active_account_name} · {active_account_id}" if active_account_name else active_account_id
                        message = f"本机当前登录微信号（{active_label}）与工作台绑定账号不一致，已暂停同步防串号"
                    elif not verified_identity_patch(health):
                        ready = False
                        warning_level = "incompatible"
                        message = f"当前 wx-cli（{cli_version}）缺少身份补丁，请重装 0.7.4+wechat-agent.2 补丁版"
                    elif health.metadata and health.metadata.refresh_state == "failed":
                        ready = False
                        warning_level = "incompatible"
                        message = f"检测到 wx-cli 读取微信数据库失败{ver_tag}，可能因微信版本升级导致暂不兼容，请检查或更新采集组件"
                    elif health.ready:
                        ready = True
                        warning_level = "none"
                        message = f"本机 wx-cli 在线，微信数据源就绪{ver_tag}"
                    elif health.metadata and health.metadata.refresh_state in {"stale", "running"}:
                        ready = True
                        warning_level = "none"
                        message = f"本机 wx-cli 在线，检测到微信新消息变动待同步{ver_tag}"
                    else:
                        ready = False
                        warning_level = "offline"
                        message = f"本机 wx-cli 已连接，但桌面微信尚未登录就绪{ver_tag}"
                except Exception:
                    cli_version = str(payload.get("cli_version") or "")
                    ready = False
                    warning_level = "incompatible"
                    message = f"本机 wx-cli 协议或补丁版本不兼容{ver_tag}，请更新 wx-cli 组件"
            else:
                ready = bool(isinstance(payload, dict) and payload.get("ready", payload.get("status") == "ok"))
                warning_level = "none" if ready else "offline"
                message = "本机 wx-cli 在线，微信数据源就绪" if ready else "本机 wx-cli 已连接，但微信尚未登录就绪"
        elif resp.status_code == 401:
            reachable = True
            ready = False
            warning_level = "incompatible"
            message = "本机 wx-cli 鉴权失败，请检查令牌配置"
        else:
            reachable = True
            ready = False
            warning_level = "incompatible" if resp.status_code >= 500 else "offline"
            message = f"本机 wx-cli 返回异常状态 ({resp.status_code}){ver_tag}，可能因微信版本升级导致读取异常"
    except httpx.TimeoutException:
        warning_level = "offline"
        message = "连接本机 wx-cli 超时（2秒），请确认服务已启动"
    except httpx.HTTPError:
        warning_level = "offline"
        message = "未检测到运行中的 wx-cli 服务，请先在本地启动 wx-cli"

    return {
        "configured": configured,
        "base_url": base_url,
        "reachable": reachable,
        "ready": ready,
        "warning_level": warning_level,
        "cli_version": cli_version,
        "active_account_id": active_account_id,
        "active_account_name": active_account_name,
        "wechat_installed": wechat_info["installed"],
        "wechat_version": wechat_ver,
        "wechat_is_app_store": wechat_info["is_app_store"],
        "ffmpeg_available": detect_local_ffmpeg(),
        "bound_account_id": account_id,
        "bound_account_name": bound_account_name,
        "last_sync_at": last_sync_at,
        "message": message,
    }


class CampaignWaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    title: str = Field(default="欧区头程最新价卡与船期", max_length=160)
    stages: list[str] | None = None
    min_silent_days: int = Field(default=DEFAULT_MIN_SILENT_DAYS, ge=0, le=365)
    preview_only: bool = False


@router.get("/campaigns/status")
def read_v2_campaign_status(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
):
    """读取最近一轮半月价卡触达进度、距今天数（>=15 天周期提醒）及默认可激活未转化人数。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        return get_campaign_status(conn, account_id)


@router.post("/campaigns/waves")
def create_or_preview_v2_campaign_wave(request: Request, body: CampaignWaveRequest):
    """预览或一键发起新一轮半月价卡/海报触达（自动替换上一轮未发完的残余价卡待办）。"""
    if not body.preview_only and not body.title.strip():
        raise HTTPException(status_code=422, detail="请填写本轮价卡或海报主题")
    if body.preview_only:
        with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
            return preview_or_launch_campaign_wave(
                conn,
                body.account_id,
                title=body.title,
                stages=body.stages,
                min_silent_days=body.min_silent_days,
                preview_only=True,
            )
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        return preview_or_launch_campaign_wave(
            conn,
            body.account_id,
            title=body.title,
            stages=body.stages,
            min_silent_days=body.min_silent_days,
            preview_only=False,
        )
