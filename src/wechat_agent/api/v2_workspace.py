"""v2 极简工作台 API：转化漏斗 + 批量信号排序 + 跟进排期与流水 + 短连接 AI 刷新。"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import httpx
import uuid
import logging
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..accounts import authorize_account
from ..contacts.classifier import classify_unknown_contacts_short_conn
from ..contacts.scope import decisions as scope_decisions
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..source.contracts import ContactKey
from ..source.probe import SourceConfig
from ..storage.db import open_existing_db
from ..time_utils import beijing_today
from ..v2.auto_patrol import admit_private_contacts, run_preshipment_patrol, seed_new_merchant_icebreaks
from ..v2.auto_pipeline import find_dirty_merchants
from ..v2.context_loader import _parse_iso, batch_merchant_signals, load_merchant_context
from ..v2.direct_comm import collect_direct_communications
from ..v2.follow_up_rules import (
    FollowUpStatus,
    compute_follow_up_priority,
    compute_follow_up_status,
    effective_awaiting_reply as _effective_awaiting_reply,
)
from ..v2.shipment_scanner import backfill_merchant_shipments, extract_eu_fh_orders, normalize_channel
from ..v2.summarizer import STAGES, Stage, refresh_merchant_card_short_conn

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v2", tags=["v2-workspace"])


def _fmt_days_or_hours(hours: float | None) -> str:
    if hours is None:
        return ""
    if hours < 24:
        return f"{max(1, int(hours))}h"
    return f"{int(hours // 24)}天"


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


def _serialize_card_row(row: sqlite3.Row) -> dict:
    result = dict(row)
    raw_ev = result.get("evidence_msg_ids")
    if isinstance(raw_ev, str):
        result["evidence_msg_ids"] = json.loads(raw_ev)
    result["stage_locked"] = bool(result.get("stage_locked", 0))
    return result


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


class AutoToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    enabled: bool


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



_MERCHANT_CARD_SELECT = """
    SELECT
        c.contact_id,
        c.role,
        c.role_version,
        c.role_locked,
        COALESCE(NULLIF(trim(c.remark),''), NULLIF(trim(c.nickname),''), c.contact_id) AS display_name,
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

    cids = [r["contact_id"] for r in rows]
    todos_by_cid: dict[str, list[sqlite3.Row]] = {cid: [] for cid in cids}
    demand_count_by_cid: dict[str, int] = {cid: 0 for cid in cids}
    batch_count_by_cid: dict[str, int] = {cid: 0 for cid in cids}
    intent_count_by_cid: dict[str, int] = {cid: 0 for cid in cids}
    for i in range(0, len(cids), 400):
        chunk = cids[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        for tr in conn.execute(
            f"""
            SELECT contact_id, todo_id, title, due_date, status, source, created_at
            FROM merchant_todos
            WHERE account_id = ? AND contact_id IN ({ph}) AND status IN ('open', 'suggested')
            ORDER BY
                CASE status WHEN 'open' THEN 0 ELSE 1 END,
                CASE WHEN due_date IS NULL OR due_date = '' THEN 0 ELSE 1 END,
                due_date ASC,
                created_at DESC
            """,
            [account_id, *chunk],
        ):
            todos_by_cid[tr["contact_id"]].append(tr)
        for dr in conn.execute(
            f"""
            SELECT contact_id,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN order_status = 'ordered' THEN 1 ELSE 0 END) AS batch_cnt,
                   SUM(CASE WHEN order_status = 'unverified_intent' AND category = '备货意向' THEN 1 ELSE 0 END) AS intent_cnt
            FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({ph})
            GROUP BY contact_id
            """,
            [account_id, *chunk],
        ):
            demand_count_by_cid[dr["contact_id"]] = int(dr["cnt"] or 0)
            batch_count_by_cid[dr["contact_id"]] = int(dr["batch_cnt"] or 0)
            intent_count_by_cid[dr["contact_id"]] = int(dr["intent_cnt"] or 0)

    cards: list[dict] = []
    for r in rows:
        cid = r["contact_id"]
        current_stage = r["stage"] or "待破冰"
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
        open_due_dates = sorted(
            [t["due_date"] for t in open_todos if t["due_date"] and _parse_iso_date(t["due_date"]) is not None]
        )
        has_immediate_todo = any(not (t["due_date"] or "").strip() for t in open_todos)
        effective_next_due = open_due_dates[0] if open_due_dates else r["next_follow_up_at"]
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
            suggested_todo_count=len(suggested_todos),
            unverified_intent_count=intent_count_by_cid.get(cid, 0),
            private_awaiting_reply=sig.private_awaiting_reply if sig else False,
        )
        status = compute_follow_up_status(
            stage=current_stage,
            priority=priority,
            next_follow_up_at=effective_next_due,
            today=today_date,
        )
        ev_ids = parsed_ev_by_cid[cid]
        cards.append({
            "contact_id": cid,
            "role": r["role"],
            "role_version": r["role_version"],
            "role_locked": bool(r["role_locked"]),
            "display_name": r["display_name"],
            "copy_name": r["remark"] or r["nickname"] or cid,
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
            "manual_note": r["manual_note"] or "",
            "tracking_numbers": r["tracking_numbers"] or "",
            "next_follow_up_at": effective_next_due,
            "next_action": next_todo_title,
            "open_todo_count": len(open_todos),
            "suggested_todo_count": len(suggested_todos),
            "next_todo_title": next_todo_title,
            "next_todo_due_date": effective_next_due,
            "demand_entry_count": demand_count_by_cid.get(cid, 0),
            "shipment_batch_count": batch_count_by_cid.get(cid, 0),
            "unverified_intent_count": intent_count_by_cid.get(cid, 0),
            "last_followed_at": r["last_followed_at"],
            "last_message_at": last_msg_at,
            "awaiting_reply": effective_awaiting,
            "silent_hours": silent_hours,
            "follow_up_priority": priority,
            "follow_up_badge": badge,
            "follow_up_status": status,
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
    row = conn.execute(
        f"{_MERCHANT_CARD_SELECT} WHERE c.account_id = ? AND c.contact_id = ? AND c.is_self = 0",
        (account_id, contact_id),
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

        decisions = scope_decisions(conn, account_id, contact_ids={r["contact_id"] for r in rows})
        included_rows = [r for r in rows if decisions[r["contact_id"]].included]
        all_cards = _build_cards_for_contacts(conn, account_id, included_rows)

        funnel_counts = {s: 0 for s in STAGES}
        status_counts = {
            "pending_confirm": 0,
            "todo": 0,
            "scheduled": 0,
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
            if st == "archived":
                status_counts["archived"] += 1
            else:
                status_counts["active"] += 1
                if st == "todo":
                    status_counts["todo"] += 1
                elif st == "pending_confirm":
                    status_counts["pending_confirm"] += 1
                elif st == "scheduled":
                    status_counts["scheduled"] += 1

            if st == "todo":
                due_count += 1

            if stage == "everything":
                pass
            elif stage == "due":
                if st != "todo":
                    continue
            elif stage == "all":
                if st == "archived" and not needle:
                    continue
            elif current_stage != stage:
                continue

            if needle and (
                needle not in (card["display_name"] or "").lower()
                and needle not in (card["goods_summary"] or "").lower()
                and needle not in (card["blocker"] or "").lower()
                and needle not in (card["next_action"] or "").lower()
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
        try:
            normalized_date = _normalize_follow_up_date(body.next_follow_up_at) if body.next_follow_up_at is not None else None
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"code": "invalid_follow_up_date", "message": str(exc)})

        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = _utc_now()

        prev_stage = existing["stage"] if existing else "待破冰"
        requested_stage = "暂缓" if body.stage == "无效" else body.stage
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

        if stage == "暂缓":
            conn.execute(
                "DELETE FROM merchant_todos WHERE account_id=? AND contact_id=? AND status='suggested'",
                (body.account_id, contact_id),
            )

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
    """查询单个商家的跟进与阶段变更历史流水。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        rows = conn.execute(
            """
            SELECT id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at
            FROM follow_up_logs
            WHERE account_id = ? AND contact_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (account_id, contact_id, limit),
        ).fetchall()
        return {"items": [dict(r) for r in rows]}


@router.post("/merchants/{contact_id}/follow-up")
def create_follow_up_log(request: Request, contact_id: str, body: FollowUpLogCreate):
    """完成一次跟进打卡：记录结果、可选推进阶段、设定下次跟进时间与下一步动作。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            return JSONResponse(status_code=404, content={"code": "contact_not_found", "message": "联系人不存在"})
        try:
            normalized_date = _normalize_follow_up_date(body.next_follow_up_at) if body.next_follow_up_at is not None else None
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"code": "invalid_follow_up_date", "message": str(exc)})

        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = _utc_now()

        prev_stage = existing["stage"] if existing else "待破冰"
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


@router.post("/merchants/{contact_id}/refresh")
async def refresh_v2_merchant(request: Request, contact_id: str, body: RefreshRequest):
    """单次 LLM 调用刷新单个商家的促单卡片（短连接，不阻塞并发）。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        if not _contact_exists(conn, body.account_id, contact_id):
            return JSONResponse(status_code=404, content={"code": "contact_not_found", "message": "联系人不存在"})
    creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
    try:
        await refresh_merchant_card_short_conn(
            db_path, ContactKey(account_id=body.account_id, contact_id=contact_id), creds, force=body.force
        )
        with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            return build_merchant_card_response(conn, body.account_id, contact_id)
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


def _find_dirty_merchants(conn: sqlite3.Connection, account_id: str) -> list[str]:
    return find_dirty_merchants(conn, account_id)


@router.post("/pipeline/sync-digest")
async def run_sync_digest_pipeline(request: Request, body: PipelineDigestRequest):
    """增量编排：先跑 0-Token 新好友破冰/单号回溯/超时巡检，再跑 0发言过滤识人与脏商家并发刷新。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        admit_private_contacts(conn, body.account_id)
        backfill_merchant_shipments(conn, body.account_id)
        run_preshipment_patrol(conn, body.account_id)

    creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()

    if body.classify_limit > 0:
        role_scan = await classify_unknown_contacts_short_conn(
            db_path, body.account_id, creds, limit=body.classify_limit, require_direct_communication=True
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
        all_dirty = _find_dirty_merchants(conn, body.account_id)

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
    """打开工作台或前端唤醒时静默触发后台单飞增量同步与消化流水线。"""
    db_path = request.app.state.database_path
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
    coord = getattr(request.app.state, "auto_pipeline", None)
    if coord is None:
        return _fallback_auto_status()
    return coord.trigger_tick(body.account_id, force=body.force)


@router.post("/pipeline/auto-toggle")
async def toggle_auto_pipeline(request: Request, body: AutoToggleRequest):
    """一键启动或暂停工作台全自动同步与待办整理流水线。"""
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
    rows = conn.execute(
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
        [account_id, *unique_ids],
    ).fetchall()
    by_id = {r["message_id"]: r for r in rows}
    return [
        {
            "message_id": mid,
            "sent_at": by_id[mid]["sent_at"],
            "sender_label": (
                "商家"
                if by_id[mid]["sender_id"] == contact_id
                else ("我方" if by_id[mid]["is_self"] else "其他")
            ),
            "text": ((by_id[mid]["body"] or "").strip() or f"[{by_id[mid]['kind']}消息]")[:120],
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
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        rows = conn.execute(
            """
            SELECT entry_id, contact_id, event_date, category, summary,
                   order_no, channel, order_status, resolution_note,
                   evidence_msg_ids, source, created_at
            FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id = ?
            ORDER BY event_date DESC, created_at DESC
            """,
            (account_id, contact_id),
        ).fetchall()
        return {
            "items": [_serialize_demand_entry(conn, account_id, contact_id, r) for r in rows]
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
        if not _contact_exists(conn, body.account_id, contact_id):
            raise HTTPException(status_code=404, detail="联系人不存在")
        if order_no:
            dup = conn.execute(
                "SELECT entry_id FROM merchant_demand_entries WHERE account_id = ? AND contact_id = ? AND order_no = ?",
                (body.account_id, contact_id, order_no),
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
                entry_id, body.account_id, contact_id, ev_date, category,
                summary, dedupe_key, order_no, channel, order_status, now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM merchant_demand_entries WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        return {
            "entry": _serialize_demand_entry(conn, body.account_id, contact_id, row),
            "card": build_merchant_card_response(conn, body.account_id, contact_id),
        }


@router.patch("/merchants/{contact_id}/demand-entries/{entry_id}")
def resolve_demand_entry(
    request: Request, contact_id: str, entry_id: str, body: DemandEntryResolve
):
    note = (body.resolution_note or "").strip()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        existing = conn.execute(
            "SELECT * FROM merchant_demand_entries WHERE account_id = ? AND contact_id = ? AND entry_id = ?",
            (body.account_id, contact_id, entry_id),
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
                "SELECT entry_id FROM merchant_demand_entries WHERE account_id = ? AND contact_id = ? AND order_no = ? AND entry_id != ?",
                (body.account_id, contact_id, order_no, entry_id),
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

        conn.commit()
        updated = conn.execute(
            "SELECT * FROM merchant_demand_entries WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        return {
            "entry": _serialize_demand_entry(conn, body.account_id, contact_id, updated),
            "card": build_merchant_card_response(conn, body.account_id, contact_id),
        }


@router.post("/merchants/{contact_id}/demand-entries/cleanup-legacy")
def cleanup_legacy_demand_entries(
    request: Request,
    contact_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        cur = conn.execute(
            """
            DELETE FROM merchant_demand_entries
            WHERE account_id = ?
              AND contact_id = ?
              AND source = 'ai'
              AND order_no = ''
              AND category NOT IN ('发货批次', '备货意向')
            """,
            (account_id, contact_id),
        )
        conn.commit()
        return {
            "deleted_count": int(cur.rowcount or 0),
            "card": build_merchant_card_response(conn, account_id, contact_id),
        }


@router.post("/pipeline/backfill-shipments")
def run_backfill_shipments(request: Request, body: BackfillShipmentsRequest):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        return backfill_merchant_shipments(conn, body.account_id, body.contact_id)


@router.delete("/merchants/{contact_id}/demand-entries/{entry_id}")
def delete_demand_entry(
    request: Request,
    contact_id: str,
    entry_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        cur = conn.execute(
            "DELETE FROM merchant_demand_entries WHERE account_id = ? AND contact_id = ? AND entry_id = ?",
            (account_id, contact_id, entry_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="备货记录不存在")
        conn.commit()
        return {
            "deleted": entry_id,
            "card": build_merchant_card_response(conn, account_id, contact_id),
        }


@router.get("/merchants/{contact_id}/todos")
def list_merchant_todos(
    request: Request,
    contact_id: str,
    account_id: str = Query(..., min_length=1),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        rows = conn.execute(
            """
            SELECT todo_id, contact_id, title, due_date, status, source,
                   evidence_msg_id, completion_note, created_at, updated_at, completed_at
            FROM merchant_todos
            WHERE account_id = ? AND contact_id = ? AND status != 'dismissed'
            ORDER BY
                CASE status WHEN 'suggested' THEN 0 WHEN 'open' THEN 1 ELSE 2 END,
                CASE WHEN status = 'done' THEN COALESCE(completed_at, updated_at) ELSE '' END DESC,
                CASE WHEN due_date IS NULL OR due_date = '' THEN 0 ELSE 1 END,
                due_date ASC,
                created_at DESC
            """,
            (account_id, contact_id),
        ).fetchall()
        return {
            "items": [_serialize_todo(conn, account_id, contact_id, r) for r in rows]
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
        if not _contact_exists(conn, body.account_id, contact_id):
            raise HTTPException(status_code=404, detail="联系人不存在")
        conn.execute(
            """
            INSERT INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'open', 'manual', NULL, '', NULL, ?, ?)
            """,
            (todo_id, body.account_id, contact_id, title, due_date, now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM merchant_todos WHERE todo_id = ?", (todo_id,)).fetchone()
        return {
            "todo": _serialize_todo(conn, body.account_id, contact_id, row),
            "card": build_merchant_card_response(conn, body.account_id, contact_id),
        }


@router.patch("/merchants/{contact_id}/todos/{todo_id}")
def update_merchant_todo(request: Request, contact_id: str, todo_id: str, body: TodoPatch):
    now = _utc_now()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        existing = conn.execute(
            "SELECT * FROM merchant_todos WHERE account_id = ? AND contact_id = ? AND todo_id = ?",
            (body.account_id, contact_id, todo_id),
        ).fetchone()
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
        completed_at = existing["completed_at"]
        if next_status == "done" and existing["status"] != "done":
            completed_at = now
        elif next_status != "done":
            completed_at = None

        conn.execute(
            """
            UPDATE merchant_todos
            SET status = ?, title = ?, due_date = ?, completion_note = ?,
                updated_at = ?, completed_at = ?
            WHERE account_id = ? AND contact_id = ? AND todo_id = ?
            """,
            (
                next_status, next_title, next_due, next_note,
                now, completed_at,
                body.account_id, contact_id, todo_id,
            ),
        )

        if next_status == "done" and existing["status"] != "done":
            conn.execute(
                """
                INSERT INTO merchant_cards (account_id, contact_id, last_followed_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id, contact_id) DO UPDATE SET
                    last_followed_at = excluded.last_followed_at,
                    updated_at = excluded.updated_at
                """,
                (body.account_id, contact_id, now, now),
            )
            stage_row = conn.execute(
                "SELECT stage FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
                (body.account_id, contact_id),
            ).fetchone()
            cur_stage = stage_row["stage"] if stage_row and stage_row["stage"] else "待破冰"
            log_note = f"{next_title}：{next_note}" if next_note else next_title
            conn.execute(
                """
                INSERT INTO follow_up_logs (
                    account_id, contact_id, action_type,
                    stage_before, stage_after, note, next_follow_up_at, created_at
                ) VALUES (?, ?, 'check_in', ?, ?, ?, NULL, ?)
                """,
                (body.account_id, contact_id, cur_stage, cur_stage, log_note[:500], now),
            )

        conn.commit()
        updated = conn.execute("SELECT * FROM merchant_todos WHERE todo_id = ?", (todo_id,)).fetchone()
        return {
            "todo": _serialize_todo(conn, body.account_id, contact_id, updated),
            "card": build_merchant_card_response(conn, body.account_id, contact_id),
        }


V2ContactRole = Literal["merchant", "provider", "platform", "unknown"]


class V2RoleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_ids: list[str] = Field(min_length=1, max_length=500)
    role: V2ContactRole


@router.post("/contacts/roles")
def update_v2_contact_roles(request: Request, body: V2RoleUpdateRequest):
    """一键/批量修改或确认联系人身份并加锁（确认是商家时永久消除疑似非商家提示并解除范围屏蔽；改为非商家时清理未确认建议待办）。"""
    now = _utc_now()
    unique_ids = [cid for cid in dict.fromkeys(body.contact_ids) if cid]
    updated_ids: list[str] = []

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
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
            else:
                conn.execute(
                    """
                    DELETE FROM merchant_todos
                    WHERE account_id = ? AND contact_id = ? AND status = 'suggested'
                    """,
                    (body.account_id, cid),
                )

        conn.commit()
        single_card = None
        if len(updated_ids) == 1 and body.role == "merchant":
            single_card = build_merchant_card_response(conn, body.account_id, updated_ids[0])

    return {
        "updated_count": len(updated_ids),
        "updated_contact_ids": updated_ids,
        "role": body.role,
        "card": single_card,
    }


@router.get("/contacts/directory")
def list_v2_contacts_directory(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    direct_only: bool = Query(default=True),
    q: str = Query(default="", max_length=256),
):
    """v2 联系人身份快捷维护名录：默认仅展示有直接沟通或已归类业务身份的联系人，过滤大群零互动潜水路人。"""
    needle = q.strip().lower()
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)

        direct_profiles = collect_direct_communications(conn, account_id)

        rows = conn.execute(
            """
            SELECT
                c.contact_id,
                c.role,
                c.role_version,
                c.role_locked,
                c.role_source,
                c.role_reason,
                COALESCE(NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name,
                c.remark,
                c.nickname,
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

        counts = {
            "all": 0,
            "merchant": 0,
            "provider": 0,
            "platform": 0,
            "unknown": 0,
            "suspected": 0,
        }
        items: list[dict] = []

        for r in rows:
            cid = r["contact_id"]
            role = r["role"] or "unknown"
            locked = bool(r["role_locked"])
            prof = direct_profiles.get(cid)
            has_direct = prof is not None

            if direct_only and not has_direct and role == "unknown" and not locked:
                continue

            eff_suggested = (
                "merchant"
                if (locked and role == "merchant")
                else (r["mc_suggested_role"] or role)
            )
            eff_sug_reason = (
                ""
                if (locked and role == "merchant")
                else (r["mc_role_reason"] or "")
            )
            is_suspected = bool(role == "merchant" and not locked and eff_suggested != "merchant")

            preview = ""
            if prof and prof.interaction_snippets:
                preview = prof.interaction_snippets[-1]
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
            if needle and (
                needle not in disp.lower()
                and needle not in (preview or "").lower()
                and needle not in (r["role_reason"] or "").lower()
                and needle not in (eff_sug_reason or "").lower()
            ):
                continue

            items.append(
                {
                    "contact_id": cid,
                    "display_name": disp,
                    "copy_name": r["remark"] or r["nickname"] or cid,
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

        return {
            "counts": counts,
            "total": len(items),
            "items": items,
        }


@router.get("/source/status")
async def get_v2_source_status(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
):
    """只读探测本地 wx-cli 服务状态（2s 超时容错，离线返回 200 而非 500）。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)
        sync_row = conn.execute(
            """
            SELECT updated_at
            FROM operations
            WHERE account_id = ? AND state = 'succeeded'
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (account_id,),
        ).fetchone()
        last_sync_at = sync_row["updated_at"] if sync_row else None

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
            "bound_account_id": account_id,
            "last_sync_at": last_sync_at,
            "message": config_error,
        }

    reachable = False
    ready = False
    message = "本机 wx-cli 未启动或端口未监听"
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            resp = await client.get(f"{base_url}/api/v1/health", headers=headers)
        if resp.status_code == 200:
            reachable = True
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    ready = bool(payload.get("ready", payload.get("status") == "ok"))
                else:
                    ready = True
            except ValueError:
                ready = True
            message = "本机 wx-cli 在线，微信数据源就绪" if ready else "本机 wx-cli 已连接，但微信尚未登录就绪"
        elif resp.status_code == 401:
            reachable = True
            ready = False
            message = "本机 wx-cli 鉴权失败，请检查令牌配置"
        else:
            reachable = True
            ready = False
            message = f"本机 wx-cli 返回异常状态 ({resp.status_code})"
    except httpx.TimeoutException:
        message = "连接本机 wx-cli 超时（2秒），请确认服务已启动"
    except httpx.HTTPError:
        message = "未检测到运行中的 wx-cli 服务，请先在本地启动 wx-cli"

    return {
        "configured": configured,
        "base_url": base_url,
        "reachable": reachable,
        "ready": ready,
        "bound_account_id": account_id,
        "last_sync_at": last_sync_at,
        "message": message,
    }
