"""Unified Asia/Shanghai (Beijing) date and timestamp helpers."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def beijing_today(now: datetime | None = None) -> date:
    """Return the current calendar date in Asia/Shanghai timezone."""
    if now is None:
        return datetime.now(SHANGHAI_TZ).date()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(SHANGHAI_TZ).date()


def beijing_day_str(iso_ts: str | None) -> str | None:
    """Convert an ISO-8601 timestamp string to Beijing YYYY-MM-DD, or None if invalid."""
    if not iso_ts or not isinstance(iso_ts, str):
        return None
    raw = iso_ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(SHANGHAI_TZ).date().isoformat()
