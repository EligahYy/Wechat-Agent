"""Pure 5-stage follow-up priority, action-inbox visibility, and status rules."""
from __future__ import annotations

from datetime import date, datetime, timezone
import sqlite3
from typing import Literal

from ..time_utils import beijing_today

Stage = Literal["新建联", "需求沟通", "报价促单", "已下单", "暂缓"]
STAGES: tuple[str, ...] = ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")
UNCONVERTED_STAGES: tuple[str, ...] = ("新建联", "需求沟通", "报价促单")
ACTIVE_STAGES: set[str] = {"新建联", "需求沟通", "报价促单", "已下单"}
VALID_STAGES: set[str] = set(STAGES)

_LEGACY_STAGE_ALIASES: dict[str, str] = {
    "新建联": "新建联",
    "待破冰": "新建联",
    "需求沟通": "需求沟通",
    "聊需求": "需求沟通",
    "报价促单": "报价促单",
    "询价中": "报价促单",
    "已报价": "报价促单",
    "方案对接": "报价促单",
    "待下单": "报价促单",
    "已下单": "已下单",
    "备货中": "已下单",
    "暂缓": "暂缓",
    "已暂缓": "暂缓",
    "无效": "暂缓",
}

FollowUpStatus = Literal["todo", "scheduled", "normal", "ordered", "archived"]


def normalize_stage(raw: str | None, *, default: str = "新建联") -> str:
    """Map any canonical or legacy 7-stage / UI alias string into the 5 canonical stages."""
    fallback = _LEGACY_STAGE_ALIASES.get((default or "").strip(), "新建联")
    if not raw:
        return fallback
    cleaned = raw.strip()
    return _LEGACY_STAGE_ALIASES.get(cleaned, fallback)


def clear_presales_ai_todos(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    *,
    preserve_verify_intent: bool = False,
) -> int:
    """Remove uncompleted AI/patrol/campaign presales todos while preserving manual todos and done/dismissed history."""
    extra_clause = (
        " AND COALESCE(dedupe_key, '') NOT LIKE 'verify_intent:%'"
        if preserve_verify_intent
        else ""
    )
    cur = conn.execute(
        f"""
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'{extra_clause}
        """,
        (account_id, contact_id),
    )
    return int(cur.rowcount or 0)


def clear_open_campaign_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int:
    """Remove uncompleted campaign:* price-card todos on a merchant."""
    cur = conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND COALESCE(dedupe_key, '') LIKE 'campaign:%'
        """,
        (account_id, contact_id),
    )
    return int(cur.rowcount or 0)


def clear_open_icebreak_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int:
    """Remove uncompleted AI icebreak:* / icebreak_followup:* todos once a merchant leaves '新建联'."""
    cur = conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND (
              COALESCE(dedupe_key, '') LIKE 'icebreak:%'
              OR COALESCE(dedupe_key, '') LIKE 'icebreak_followup:%'
          )
        """,
        (account_id, contact_id),
    )
    return int(cur.rowcount or 0)


def clear_open_verify_intent_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int:
    """Remove uncompleted AI verify_intent:* and quote_followup:* todos when a merchant is outside ('报价促单', '已下单')."""
    cur = conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND (
              COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
              OR COALESCE(dedupe_key, '') LIKE 'quote_followup:%'
          )
        """,
        (account_id, contact_id),
    )
    return int(cur.rowcount or 0)


def parse_iso_dt(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return None


def fmt_days_or_hours(hours: float) -> str:
    if hours < 1:
        return "刚刚"
    if hours < 24:
        return f"{int(round(hours))}h"
    return f"{int(hours // 24)}天"


def effective_awaiting_reply(
    *,
    awaiting_reply: bool,
    last_message_at: str | None,
    last_followed_at: str | None,
) -> bool:
    if not awaiting_reply:
        return False
    if not last_followed_at or not last_message_at:
        return True
    msg_dt = parse_iso_dt(last_message_at)
    fol_dt = parse_iso_dt(last_followed_at)
    if msg_dt is not None and fol_dt is not None and fol_dt >= msg_dt:
        return False
    return True


def is_ordered_actionable(
    *,
    stage: str,
    next_follow_up_at: str | None,
    has_immediate_todo: bool,
    has_due_48h_intent: bool = False,
    today: date | None = None,
) -> bool:
    """Return True iff an '已下单' merchant needs immediate operator attention in the unified 待跟进 inbox today.
    Future scheduled callbacks (due_date > today) stay quietly in the '已下单' pool until due.
    """
    if normalize_stage(stage) != "已下单":
        return False
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)
    if due_date is not None and due_date <= today_date:
        return True
    if has_immediate_todo or has_due_48h_intent:
        return True
    return False


def compute_follow_up_priority(
    *,
    stage: str,
    awaiting_reply: bool,
    silent_hours: float | None,
    has_messages: bool,
    next_follow_up_at: str | None = None,
    last_followed_at: str | None = None,
    last_message_at: str | None = None,
    today: date | None = None,
    open_todo_count: int = 0,
    has_immediate_todo: bool = False,
    has_manual_immediate_todo: bool | None = None,
    suggested_todo_count: int = 0,
    unverified_intent_count: int = 0,
    private_awaiting_reply: bool | None = None,
    shipment_batch_count: int = 0,
    last_order_date: str | None = None,
) -> tuple[int, str, float]:
    """返回 (优先级0~5越小越前, 展示标签, 同级排序键越小越前)。"""
    _ = suggested_todo_count
    norm_stage = normalize_stage(stage)
    h = silent_hours if silent_hours is not None else 999999.0
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)

    # 1. 暂缓：默认静默归档，仅手动恢复、主动发头程询价或出新 EU-FH 单唤醒
    if norm_stage == "暂缓":
        return (5, "已暂缓", h)

    # 2. 已下单：平时留在老客复购池；回访到期 / 即时待办 / 48h 新意向待办时带老客复购标识上浮
    if norm_stage == "已下单":
        if (due_date is not None and due_date <= today_date) or has_immediate_todo:
            return (2, "老客复购", -5000.0)
        if unverified_intent_count > 0:
            return (2, f"新意向 {unverified_intent_count}批未见单", -2000.0 - float(unverified_intent_count))
        if due_date is not None and due_date > today_date:
            days_until = (due_date - today_date).days
            return (3, f"{days_until}天后回访", float(days_until))
        parsed_last_order = parse_iso_date(last_order_date)
        if parsed_last_order is not None:
            days_since = max(0, (today_date - parsed_last_order).days)
            batch_suffix = f" · 共{shipment_batch_count}单" if shipment_batch_count > 0 else ""
            if days_since == 0:
                return (3, f"今日下单{batch_suffix}", 0.0)
            return (3, f"上次下单 {days_since}天前{batch_suffix}", -float(days_since))
        if shipment_batch_count > 0:
            return (3, f"已下单 · 共{shipment_batch_count}单", h)
        return (3, "已下单", h)

    raw_private = awaiting_reply if private_awaiting_reply is None else private_awaiting_reply
    eff_private_awaiting = effective_awaiting_reply(
        awaiting_reply=raw_private,
        last_message_at=last_message_at,
        last_followed_at=last_followed_at,
    )
    manual_immediate = (
        has_immediate_todo if has_manual_immediate_todo is None else bool(has_manual_immediate_todo)
    )

    # 3. P0（未转化商家待跟进 todo）：逾期 -> 今日 -> 人工尽快待办 -> 72h私聊待回 -> AI尽快待办
    if due_date is not None and due_date <= today_date:
        overdue_days = (today_date - due_date).days
        if overdue_days > 0:
            return (0, f"已逾期 {overdue_days}天", -10000.0 - overdue_days)
        return (0, "今日待办", -5000.0)

    if manual_immediate:
        return (0, f"待办 {open_todo_count}项", -4000.0)

    if eff_private_awaiting and h <= 72:
        prefix = "私聊待回" if private_awaiting_reply is True else "待回复"
        return (0, f"{prefix} {fmt_days_or_hours(h)}", -3000.0 + h)

    if has_immediate_todo:
        return (0, f"AI待办 {open_todo_count}项", -1000.0 + min(h, 999.0))

    # 4. P4（已排期 scheduled）：未来日期排期
    if due_date is not None and due_date > today_date:
        days_until = (due_date - today_date).days
        return (4, f"{days_until}天后跟进", float(days_until * 24))

    # 5. P3/P4（未转化商家日常活跃或沉睡 normal）
    if has_messages and h <= 720:
        return (3, f"活跃 {fmt_days_or_hours(h)}", h)

    if has_messages:
        return (4, f"沉睡 {int(h // 24)}天", h)
    return (4, "新建联", h)


def compute_follow_up_status(
    *,
    stage: str,
    priority: int,
    next_follow_up_at: str | None = None,
    today: date | None = None,
) -> FollowUpStatus:
    """将商家映射为五态资产/跟进桶：todo / scheduled / normal / ordered / archived。"""
    norm_stage = normalize_stage(stage)
    if norm_stage == "暂缓":
        return "archived"
    if norm_stage == "已下单":
        return "ordered"
    if priority == 0:
        return "todo"
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)
    if due_date is not None and due_date > today_date:
        return "scheduled"
    return "normal"
