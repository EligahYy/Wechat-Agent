"""Pure 5-bucket follow-up priority and status rules aligned with the direct-open todo lifecycle and independent ordered pool."""
from __future__ import annotations

from datetime import date, datetime, timezone
import sqlite3
from typing import Literal

from ..time_utils import beijing_today

FollowUpStatus = Literal["todo", "scheduled", "normal", "ordered", "archived"]
UNCONVERTED_STAGES: tuple[str, ...] = ("待破冰", "需求沟通", "询价中", "方案对接")


def clear_presales_ai_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int:
    """Remove uncompleted AI/patrol presales todos while preserving manual todos and done/dismissed history."""
    cur = conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
        """,
        (account_id, contact_id),
    )
    return int(cur.rowcount or 0)


def clear_open_icebreak_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int:
    """Remove uncompleted AI icebreak:* todos once a merchant leaves '待破冰'."""
    cur = conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'icebreak:%'
        """,
        (account_id, contact_id),
    )
    return int(cur.rowcount or 0)


def clear_open_verify_intent_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int:
    """Remove uncompleted AI verify_intent:* todos when a merchant is outside ('询价中', '方案对接')."""
    cur = conn.execute(
        """
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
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
    h = silent_hours if silent_hours is not None else 999999.0
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)

    # 1. 暂缓（含兼容历史「无效」）：默认静默归档，仅手动恢复或出新 EU-FH 单唤醒
    if stage in {"暂缓", "无效"}:
        return (5, "已暂缓", h)

    # 2. 已下单（数据库枚举「备货中」）：独立低频复购池，不混入售前待跟进队列
    if stage == "备货中":
        if (due_date is not None and due_date <= today_date) or has_immediate_todo:
            return (2, "复购待跟进", -5000.0)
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

    # 3. P0（未转化商家待跟进 todo）：逾期 -> 今日 -> 人工尽快待办 -> 72h私聊待回 -> 纯AI尽快待办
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
    return (4, "待破冰", h)


def compute_follow_up_status(
    *,
    stage: str,
    priority: int,
    next_follow_up_at: str | None = None,
    today: date | None = None,
) -> FollowUpStatus:
    """将商家映射为前端五态跟进桶：todo / scheduled / normal / ordered / archived。"""
    if stage in {"暂缓", "无效"}:
        return "archived"
    if stage == "备货中":
        return "ordered"
    if priority == 0:
        return "todo"
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)
    if due_date is not None and due_date > today_date:
        return "scheduled"
    return "normal"
