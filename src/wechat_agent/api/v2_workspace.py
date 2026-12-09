"""v2 极简工作台 API：转化漏斗 + 跟进状态与排期 + 跟进流水 + AI 刷新。"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timezone
import json
import logging
import sqlite3

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..accounts import authorize_account
from ..contacts.scope import decisions as scope_decisions
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..source.contracts import ContactKey
from ..storage.db import open_existing_db
from ..v2.context_loader import load_merchant_context
from ..v2.summarizer import STAGES, Stage, refresh_merchant_card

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
        raise HTTPException(status_code=422, detail="下次跟进日期格式应为 YYYY-MM-DD")
    return parsed.isoformat()


def compute_follow_up_priority(
    *,
    stage: str,
    awaiting_reply: bool,
    silent_hours: float | None,
    has_messages: bool,
    next_follow_up_at: str | None = None,
    today: date | None = None,
) -> tuple[int, str, float]:
    """返回 (优先级0~6越小越前, 展示标签, 同级排序键越小越前)。"""
    h = silent_hours if silent_hours is not None else 999999.0
    today_date = today or datetime.now().date()
    due_date = _parse_iso_date(next_follow_up_at)

    # 1. 暂缓 / 无效 永远垫底，不被待回复或排期抢跑
    if stage == "无效":
        return (6, "无效", h)
    if stage == "暂缓":
        return (5, "暂缓", h)

    # 2. P0（最高优）：已逾期或今日到期的计划跟进
    if due_date is not None and due_date <= today_date:
        overdue_days = (today_date - due_date).days
        if overdue_days > 0:
            return (0, f"已逾期 {overdue_days}天", -10000.0 - overdue_days)
        return (0, "今日必跟", -5000.0)

    # 3. P0：72 小时内商家刚发消息等待我方回复
    if awaiting_reply and h <= 72:
        return (0, f"待回复 {_fmt_days_or_hours(h)}", h)

    # 4. 已排期到未来某天（且未收到新待回复消息）：自动延后出今日紧急队列
    if due_date is not None and due_date > today_date:
        days_until = (due_date - today_date).days
        return (4, f"{days_until}天后跟进", float(days_until * 24))

    # 5. P1：询价/方案对接黄金催单期（2~14天）
    if stage in {"询价中", "方案对接"} and 48 <= h <= 336:
        return (1, f"询价沉默 {int(h // 24)}天", h)

    # 6. P2：备货老客复购唤醒（14~45天）
    if stage == "备货中" and 336 <= h <= 1080:
        return (2, f"复购唤醒 {int(h // 24)}天", h)

    # 7. P3：30 天内有活跃互动的线索
    if has_messages and h <= 720:
        return (3, f"活跃 {_fmt_days_or_hours(h)}", h)

    # 8. P4：超过 30 天未互动的沉睡会话或无记录，统一沉底
    if has_messages:
        return (4, f"沉睡 {int(h // 24)}天", h)
    return (4, "待破冰", h)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _serialize_card_row(row: sqlite3.Row) -> dict:
    result = dict(row)
    raw_ev = result.get("evidence_msg_ids")
    if isinstance(raw_ev, str):
        result["evidence_msg_ids"] = json.loads(raw_ev)
    result["stage_locked"] = bool(result.get("stage_locked", 0))
    return result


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


class BatchRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_ids: list[str] = Field(min_length=1, max_length=20)


@router.get("/merchants")
def list_v2_merchants(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    stage: str = Query(default="all"),
    q: str = Query(default="", max_length=256),
):
    """返回转化漏斗计数、今日必跟数与按优先级排序的业务商家列表。"""
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)

        rows = conn.execute(
            """
            SELECT
                c.contact_id,
                c.role,
                c.role_version,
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
            WHERE c.account_id = ? AND c.is_self = 0 AND c.identity_state = 'active' AND c.role = 'merchant'
            """,
            (account_id,),
        ).fetchall()

        decisions = scope_decisions(conn, account_id, contact_ids={r["contact_id"] for r in rows})
        funnel_counts = {s: 0 for s in STAGES}
        due_count = 0
        items = []
        needle = q.strip().lower()
        today_date = datetime.now().date()

        for r in rows:
            cid = r["contact_id"]
            if not decisions[cid].included:
                continue
            current_stage = r["stage"] or "待破冰"
            if current_stage in funnel_counts:
                funnel_counts[current_stage] += 1

            key = ContactKey(account_id=account_id, contact_id=cid)
            ctx = load_merchant_context(conn, key, limit=1)
            priority, badge, sort_hours = compute_follow_up_priority(
                stage=current_stage,
                awaiting_reply=ctx.awaiting_reply,
                silent_hours=ctx.silent_hours,
                has_messages=bool(ctx.lines),
                next_follow_up_at=r["next_follow_up_at"],
                today=today_date,
            )

            if current_stage not in {"暂缓", "无效"} and priority == 0:
                due_count += 1

            if stage == "due":
                if current_stage in {"暂缓", "无效"} or priority != 0:
                    continue
            elif stage == "all":
                if current_stage in {"暂缓", "无效"} and not needle:
                    continue
            elif current_stage != stage:
                continue

            if needle and (
                needle not in (r["display_name"] or "").lower()
                and needle not in (r["goods_summary"] or "").lower()
                and needle not in (r["blocker"] or "").lower()
                and needle not in (r["next_action"] or "").lower()
            ):
                continue

            items.append({
                "contact_id": cid,
                "role": r["role"],
                "role_version": r["role_version"],
                "display_name": r["display_name"],
                "copy_name": r["remark"] or r["nickname"] or cid,
                "stage": current_stage,
                "stage_locked": bool(r["stage_locked"]),
                "goods_summary": r["goods_summary"] or "",
                "route_quote": r["route_quote"] or "",
                "blocker": r["blocker"] or "",
                "summary": r["summary"] or "",
                "evidence_msg_ids": json.loads(r["evidence_msg_ids"]) if r["evidence_msg_ids"] else [],
                "suggested_role": r["suggested_role"] or "merchant",
                "role_reason": r["role_reason"] or "",
                "manual_note": r["manual_note"] or "",
                "tracking_numbers": r["tracking_numbers"] or "",
                "next_follow_up_at": r["next_follow_up_at"],
                "next_action": r["next_action"] or "",
                "last_followed_at": r["last_followed_at"],
                "last_message_at": ctx.last_message_at,
                "awaiting_reply": ctx.awaiting_reply,
                "silent_hours": ctx.silent_hours,
                "follow_up_priority": priority,
                "follow_up_badge": badge,
                "last_analyzed_at": r["last_analyzed_at"],
                "_sort_hours": sort_hours,
            })

        items.sort(key=lambda x: (x["follow_up_priority"], x["_sort_hours"]))
        for item in items:
            item.pop("_sort_hours", None)
        return {
            "funnel_counts": funnel_counts,
            "due_count": due_count,
            "total": len(items),
            "items": items,
        }


@router.patch("/merchants/{contact_id}")
def patch_v2_merchant(request: Request, contact_id: str, body: CardPatch):
    """人工编辑阶段（默认加锁防 AI 覆盖）、排期、下一步动作、备注或单号；阶段变化自动记流水。"""
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = _utc_now()

        prev_stage = existing["stage"] if existing else "待破冰"
        stage = body.stage if body.stage is not None else prev_stage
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

        if body.next_follow_up_at is not None:
            next_follow_up_at = _normalize_follow_up_date(body.next_follow_up_at)
        else:
            next_follow_up_at = existing["next_follow_up_at"] if existing else None

        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked,
                goods_summary, route_quote, blocker, summary,
                manual_note, tracking_numbers,
                next_follow_up_at, next_action, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, contact_id) DO UPDATE SET
                stage = excluded.stage,
                stage_locked = excluded.stage_locked,
                goods_summary = excluded.goods_summary,
                route_quote = excluded.route_quote,
                blocker = excluded.blocker,
                summary = excluded.summary,
                manual_note = excluded.manual_note,
                tracking_numbers = excluded.tracking_numbers,
                next_follow_up_at = excluded.next_follow_up_at,
                next_action = excluded.next_action,
                updated_at = excluded.updated_at
            """,
            (
                body.account_id, contact_id, stage, stage_locked,
                pick("goods_summary"), pick("route_quote"), pick("blocker"), pick("summary"),
                pick("manual_note"), pick("tracking_numbers"),
                next_follow_up_at, pick("next_action"), now,
            ),
        )

        if body.stage is not None and body.stage != prev_stage:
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
        row = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        return _serialize_card_row(row)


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
        existing = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        now = _utc_now()

        prev_stage = existing["stage"] if existing else "待破冰"
        next_stage = body.stage if body.stage is not None else prev_stage
        stage_locked = 1 if body.stage is not None else (existing["stage_locked"] if existing else 0)

        if body.next_follow_up_at is not None:
            next_follow_up_at = _normalize_follow_up_date(body.next_follow_up_at)
        else:
            next_follow_up_at = existing["next_follow_up_at"] if existing else None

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

        card_row = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (body.account_id, contact_id),
        ).fetchone()
        log_row = conn.execute(
            """
            SELECT id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at
            FROM follow_up_logs WHERE id = ?
            """,
            (log_id,),
        ).fetchone()
        return {"card": _serialize_card_row(card_row), "log": dict(log_row)}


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
        logger.warning("refresh_v2_merchant failed (%s): %s", exc.code, exc)
        return JSONResponse(status_code=502, content={"code": exc.code, "message": str(exc)})
    except Exception as exc:
        logger.exception("refresh_v2_merchant unexpected error")
        return JSONResponse(status_code=500, content={"code": "internal_error", "message": str(exc)})


@router.post("/merchants/refresh-batch")
async def refresh_v2_merchants_batch(request: Request, body: BatchRefreshRequest):
    """串行刷新最多 20 个商家卡片，单个失败不阻塞其余商家。"""
    updated: list[str] = []
    failed: list[dict[str, str]] = []
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_account(conn, request.app.state.settings, request.app.state.services, body.account_id)
        creds = getattr(request.app.state.services, "credentials", None) or CredentialStore()
        for cid in dict.fromkeys(body.contact_ids):
            try:
                await refresh_merchant_card(
                    conn, ContactKey(account_id=body.account_id, contact_id=cid), creds
                )
                updated.append(cid)
            except ModelCallError as exc:
                failed.append({"contact_id": cid, "reason": f"{exc.code}: {exc}"})
    return {"updated": updated, "failed": failed}
