from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class TailTrackingCacheEntry:
    tracking_number: str
    result: dict[str, Any] | None
    status: str
    last_success_at: float
    next_refresh_at: float
    last_attempt_at: float
    next_attempt_at: float
    failure_count: int
    last_error: str

    def is_due(self, now: float) -> bool:
        if self.next_attempt_at > now:
            return False
        if self.result is None:
            return True
        return self.next_refresh_at <= now


class TailTrackingCache:
    """持久化 UPS 尾程最新结果和失败退避状态。"""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        in_transit_ttl_hours: float | None = None,
        info_ttl_hours: float | None = None,
        failure_retry_hours: float | None = None,
        clock: Any = time.time,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.in_transit_ttl = 3600 * (
            in_transit_ttl_hours
            if in_transit_ttl_hours is not None
            else float(os.getenv("TAIL_TRACKING_IN_TRANSIT_TTL_HOURS", "24"))
        )
        self.info_ttl = 3600 * (
            info_ttl_hours
            if info_ttl_hours is not None
            else float(os.getenv("TAIL_TRACKING_INFO_TTL_HOURS", "24"))
        )
        self.failure_retry = 3600 * (
            failure_retry_hours
            if failure_retry_hours is not None
            else float(os.getenv("TAIL_TRACKING_FAILURE_RETRY_HOURS", "6"))
        )
        self._clock = clock
        self._connection = sqlite3.connect(self.path, timeout=30)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tail_tracking_cache (
                tracking_number TEXT PRIMARY KEY,
                result_json TEXT,
                status TEXT NOT NULL DEFAULT '',
                last_success_at REAL NOT NULL DEFAULT 0,
                next_refresh_at REAL NOT NULL DEFAULT 0,
                last_attempt_at REAL NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL DEFAULT 0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._connection.commit()

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "TailTrackingCache":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def get_many(
        self,
        tracking_numbers: Iterable[str],
    ) -> dict[str, TailTrackingCacheEntry]:
        numbers = list(dict.fromkeys(_number(value) for value in tracking_numbers))
        if not numbers:
            return {}
        result: dict[str, TailTrackingCacheEntry] = {}
        for start in range(0, len(numbers), 500):
            batch = numbers[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self._connection.execute(
                f"SELECT * FROM tail_tracking_cache "
                f"WHERE tracking_number IN ({placeholders})",
                batch,
            ).fetchall()
            for row in rows:
                parsed: dict[str, Any] | None = None
                raw = str(row["result_json"] or "")
                if raw:
                    try:
                        value = json.loads(raw)
                        if isinstance(value, dict):
                            parsed = value
                    except json.JSONDecodeError:
                        parsed = None
                entry = TailTrackingCacheEntry(
                    tracking_number=str(row["tracking_number"]),
                    result=parsed,
                    status=str(row["status"] or ""),
                    last_success_at=float(row["last_success_at"] or 0),
                    next_refresh_at=float(row["next_refresh_at"] or 0),
                    last_attempt_at=float(row["last_attempt_at"] or 0),
                    next_attempt_at=float(row["next_attempt_at"] or 0),
                    failure_count=int(row["failure_count"] or 0),
                    last_error=str(row["last_error"] or ""),
                )
                result[entry.tracking_number] = entry
        return result

    def record_success(
        self,
        tracking_number: str,
        result: dict[str, Any],
    ) -> None:
        now = float(self._clock())
        number = _number(tracking_number)
        status = str(result.get("status") or "")
        if status == "Delivered":
            ttl = 3600 * 24 * 365 * 10
        elif status in {"InfoReceived", "NotFound", ""}:
            ttl = self.info_ttl
        else:
            ttl = self.in_transit_ttl
        self._connection.execute(
            """
            INSERT INTO tail_tracking_cache (
                tracking_number, result_json, status, last_success_at,
                next_refresh_at, last_attempt_at, next_attempt_at,
                failure_count, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, '')
            ON CONFLICT (tracking_number) DO UPDATE SET
                result_json = excluded.result_json,
                status = excluded.status,
                last_success_at = excluded.last_success_at,
                next_refresh_at = excluded.next_refresh_at,
                last_attempt_at = excluded.last_attempt_at,
                next_attempt_at = 0,
                failure_count = 0,
                last_error = ''
            """,
            (
                number,
                json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                status,
                now,
                now + ttl,
                now,
            ),
        )
        self._connection.commit()

    def record_failure(self, tracking_number: str, error: str) -> None:
        now = float(self._clock())
        number = _number(tracking_number)
        row = self._connection.execute(
            "SELECT failure_count FROM tail_tracking_cache WHERE tracking_number = ?",
            (number,),
        ).fetchone()
        failure_count = int(row["failure_count"] or 0) + 1 if row else 1
        delay = min(self.failure_retry * (2 ** min(failure_count - 1, 3)), 86400)
        self._connection.execute(
            """
            INSERT INTO tail_tracking_cache (
                tracking_number, last_attempt_at, next_attempt_at,
                failure_count, last_error
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (tracking_number) DO UPDATE SET
                last_attempt_at = excluded.last_attempt_at,
                next_attempt_at = excluded.next_attempt_at,
                failure_count = excluded.failure_count,
                last_error = excluded.last_error
            """,
            (number, now, now + delay, failure_count, str(error)[-1000:]),
        )
        self._connection.commit()


def _number(value: Any) -> str:
    return str(value or "").strip().upper()
