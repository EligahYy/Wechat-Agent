"""Pure 5-bucket follow-up priority and status rules aligned with the todo lifecycle."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Literal

from ..time_utils import beijing_today

FollowUpStatus = Literal["pending_confirm", "todo", "scheduled", "normal", "archived"]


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
    suggested_todo_count: int = 0,
    unverified_intent_count: int = 0,
    private_awaiting_reply: bool | None = None,
) -> tuple[int, str, float]:
    """返回 (优先级0~6越小越前, 展示标签, 同级排序键越小越前)。"""
    h = silent_hours if silent_hours is not None else 999999.0
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)

    raw_private = awaiting_reply if private_awaiting_reply is None else private_awaiting_reply
    eff_private_awaiting = effective_awaiting_reply(
        awaiting_reply=raw_private,
        last_message_at=last_message_at,
        last_followed_at=last_followed_at,
    )

    # 1. 暂缓（含兼容历史「无效」）：默认静默归档，仅手动恢复或出新 EU-FH 单唤醒
    if stage in {"暂缓", "无效"}:
        return (5, "已暂缓", h)

    # 3. P0（待跟进 todo）：已逾期或今日到期的排期/待办、无日期立即待办、或 72h 内私聊未回
    if due_date is not None and due_date <= today_date:
        overdue_days = (today_date - due_date).days
        if overdue_days > 0:
            return (0, f"已逾期 {overdue_days}天", -10000.0 - overdue_days)
        return (0, "今日待办", -5000.0)

    if has_immediate_todo:
        return (0, f"待办 {open_todo_count}项", -4000.0)

    if eff_private_awaiting and h <= 72:
        prefix = "私聊待回" if private_awaiting_reply is True else "待回复"
        return (0, f"{prefix} {fmt_days_or_hours(h)}", h)

    # 4. P1（待确认 pending_confirm）：严格仅当存在未确认的 AI/规则建议待办时才进入待确认
    if suggested_todo_count > 0:
        return (1, f"待确认 {suggested_todo_count}项", -200.0 + min(h, 999.0))

    # 5. P4（已排期 scheduled）：未来日期排期
    if due_date is not None and due_date > today_date:
        days_until = (due_date - today_date).days
        return (4, f"{days_until}天后跟进", float(days_until * 24))

    # 6. P3/P4（全部活跃 normal）：日常活跃或沉睡商家，不再凭群聊最后发言或沉默天数硬塞进待办队列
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
    """将商家映射为前端五态跟进桶：pending_confirm / todo / scheduled / normal / archived。"""
    if stage in {"暂缓", "无效"}:
        return "archived"
    if priority == 0:
        return "todo"
    if priority == 1:
        return "pending_confirm"
    today_date = today or beijing_today()
    due_date = parse_iso_date(next_follow_up_at)
    if due_date is not None and due_date > today_date:
        return "scheduled"
    return "normal"
