"""v2 极简工作台 API：漏斗计数 + 今日必催队列 + 单客户刷新 + 人工编辑 + 催单话术。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..accounts import authorize_account
from ..contacts.scope import decisions as scope_decisions
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..source.contracts import ContactKey
from ..storage.db import open_existing_db
from ..v2.context_loader import load_merchant_context
from ..v2.summarizer import STAGES, Stage, generate_follow_up_draft, refresh_merchant_card

router = APIRouter(prefix="/api/v2", tags=["v2-workspace"])


def compute_follow_up_priority(
    *,
    stage: str,
    awaiting_reply: bool,
    silent_hours: float | None,
    has_messages: bool,
) -> tuple[int, str]:
    """返回 (排序权重越小越优先, 展示标签)。"""
    if awaiting_reply:
        label = f"待回复 {int(silent_hours)}h" if silent_hours is not None and silent_hours >= 1 else "待回复"
        return (0, label)
    if stage in {"询价中", "方案对接"} and silent_hours is not None and 48 <= silent_hours <= 336:
        return (1, f"询价沉默 {int(silent_hours // 24)}天")
    if stage == "备货中" and silent_hours is not None and silent_hours >= 336:
        return (2, f"复购唤醒 {int(silent_hours // 24)}天")
    if stage in {"需求沟通", "询价中", "方案对接"} and has_messages:
        return (3, "跟进中")
    if stage == "暂缓":
        return (5, "暂缓")
    return (4, "待破冰" if not has_messages else "常规")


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


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    intent: str = Field(default="", max_length=200)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)


@router.get("/merchants")
def list_v2_merchants(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    stage: str = Query(default="all"),
    q: str = Query(default="", max_length=256),
):
    """返回转化漏斗计数与按今日必催优先级排序的业务商家列表。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)

        rows = conn.execute(
            """
            SELECT
                c.contact_id,
                COALESCE(NULLIF(trim(c.remark),''), NULLIF(trim(c.nickname),''), c.contact_id) AS display_name,
                c.remark, c.nickname,
                mc.stage, mc.stage_locked, mc.goods_summary, mc.route_quote,
                mc.blocker, mc.summary, mc.evidence_msg_ids,
                mc.manual_note, mc.tracking_numbers, mc.last_analyzed_at, mc.updated_at
            FROM contacts c
            LEFT JOIN merchant_cards mc
              ON mc.account_id = c.account_id AND mc.contact_id = c.contact_id
            WHERE c.account_id = ? AND c.is_self = 0 AND c.identity_state = 'active' AND c.role = 'merchant'
            """,
            (account_id,),
        ).fetchall()

        decisions = scope_decisions(conn, account_id, contact_ids={r["contact_id"] for r in rows})
        funnel_counts = {s: 0 for s in STAGES}
        items = []
        needle = q.strip().lower()

        for r in rows:
            cid = r["contact_id"]
            if not decisions[cid].included:
                continue
            current_stage = r["stage"] or "待破冰"
            if current_stage in funnel_counts:
                funnel_counts[current_stage] += 1

            if stage != "all" and current_stage != stage:
                continue
            if needle and needle not in (r["display_name"] or "").lower() and needle not in (r["goods_summary"] or "").lower() and needle not in (r["blocker"] or "").lower():
                continue

            key = ContactKey(account_id=account_id, contact_id=cid)
            ctx = load_merchant_context(conn, key, limit=1)
            priority, badge = compute_follow_up_priority(
                stage=current_stage,
                awaiting_reply=ctx.awaiting_reply,
                silent_hours=ctx.silent_hours,
                has_messages=bool(ctx.lines),
            )
            items.append({
                "contact_id": cid,
                "display_name": r["display_name"],
                "copy_name": r["remark"] or r["nickname"] or cid,
                "stage": current_stage,
                "stage_locked": bool(r["stage_locked"]),
                "goods_summary": r["goods_summary"] or "",
                "route_quote": r["route_quote"] or "",
                "blocker": r["blocker"] or "",
                "summary": r["summary"] or "",
                "evidence_msg_ids": json.loads(r["evidence_msg_ids"]) if r["evidence_msg_ids"] else [],
                "manual_note": r["manual_note"] or "",
                "tracking_numbers": r["tracking_numbers"] or "",
                "last_message_at": ctx.last_message_at,
                "awaiting_reply": ctx.awaiting_reply,
                "silent_hours": ctx.silent_hours,
                "follow_up_priority": priority,
                "follow_up_badge": badge,
                "last_analyzed_at": r["last_analyzed_at"],
            })

        items.sort(key=lambda x: (x["follow_up_priority"], -(x["silent_hours"] or 0.0)))
        return {"funnel_counts": funnel_counts, "total": len(items), "items": items}


@router.patch("/merchants/{contact_id}")
def patch_v2_merchant(request: Request, contact_id: str, body: CardPatch):
    """人工编辑阶段（默认加锁防 AI 覆盖）、备注或单号。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        stage = body.stage if body.stage is not None else (existing["stage"] if existing else "待破冰")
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

        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked,
                goods_summary, route_quote, blocker, summary,
                manual_note, tracking_numbers, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, contact_id) DO UPDATE SET
                stage = excluded.stage,
                stage_locked = excluded.stage_locked,
                goods_summary = excluded.goods_summary,
                route_quote = excluded.route_quote,
                blocker = excluded.blocker,
                summary = excluded.summary,
                manual_note = excluded.manual_note,
                tracking_numbers = excluded.tracking_numbers,
                updated_at = excluded.updated_at
            """,
            (
                body.account_id, contact_id, stage, stage_locked,
                pick("goods_summary"), pick("route_quote"), pick("blocker"), pick("summary"),
                pick("manual_note"), pick("tracking_numbers"), now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        result = dict(row)
        result["evidence_msg_ids"] = json.loads(result["evidence_msg_ids"])
        result["stage_locked"] = bool(result["stage_locked"])
        return result


@router.post("/merchants/{contact_id}/refresh")
async def refresh_v2_merchant(request: Request, contact_id: str, body: RefreshRequest):
    """单次 LLM 调用刷新单个商家的促单卡片。"""
    try:
        with closing(open_existing_db(request.app.state.database_path)) as conn:
            authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
            creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
            card = await refresh_merchant_card(
                conn, ContactKey(account_id=body.account_id, contact_id=contact_id), creds
            )
            if isinstance(card.get("evidence_msg_ids"), str):
                card["evidence_msg_ids"] = json.loads(card["evidence_msg_ids"])
            card["stage_locked"] = bool(card.get("stage_locked", 0))
            return card
    except ModelCallError as exc:
        return JSONResponse(status_code=502, content={"code": exc.code, "message": str(exc)})


@router.post("/merchants/{contact_id}/draft")
async def draft_v2_merchant(request: Request, contact_id: str, body: DraftRequest):
    """实时生成一条可直接复制发微信的催单话术（不写库）。"""
    try:
        with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
            authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
            creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
            return await generate_follow_up_draft(
                conn,
                ContactKey(account_id=body.account_id, contact_id=contact_id),
                creds,
                intent=body.intent,
            )
    except ModelCallError as exc:
        return JSONResponse(status_code=502, content={"code": exc.code, "message": str(exc)})
