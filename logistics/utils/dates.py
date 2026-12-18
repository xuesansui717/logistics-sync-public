from __future__ import annotations

from datetime import datetime, time as datetime_time
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None


def beijing_day_range_ts(start_date: str, end_date: str) -> list[int]:
    tz = ZoneInfo("Asia/Shanghai") if ZoneInfo else None
    start = datetime.combine(datetime.strptime(start_date, "%Y-%m-%d").date(), datetime_time.min)
    end = datetime.combine(datetime.strptime(end_date, "%Y-%m-%d").date(), datetime_time.max)
    if tz:
        start = start.replace(tzinfo=tz)
        end = end.replace(tzinfo=tz)
    return [int(start.timestamp()), int(end.timestamp())]


def beijing_day_range_text(start_date: str, end_date: str) -> tuple[str, str]:
    return f"{start_date} 00:00:00", f"{end_date} 23:59:59"


def format_timestamp(value: Any) -> str:
    if value in (None, "", 0, "0"):
        return ""
    if isinstance(value, str) and not value.isdigit():
        return value
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return "" if value is None else str(value)
    if timestamp > 10_000_000_000:
        timestamp /= 1000
    tz = ZoneInfo("Asia/Shanghai") if ZoneInfo else None
    return datetime.fromtimestamp(timestamp, tz=tz).strftime("%Y-%m-%d %H:%M:%S")
