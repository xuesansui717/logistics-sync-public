from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from .track17_frontend import Track17FrontendClient


_UPS_TRACKING_RE = re.compile(r"^1Z[A-Z0-9]{16}$", re.I)
_TRACKING_SPLIT_RE = re.compile(r"[\n\r,;，；|]+")
_PROVIDER_DELIVERED_RE = re.compile(r"已签收|已递送|已送达|\bDELIVERED\b", re.I)
_DATE_TIME_RE = re.compile(
    r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})"
    r"(?:[ T](\d{1,2}):?(\d{2})?:?(\d{2})?)?"
)
_NON_PHYSICAL_STATUSES = {"", "InfoReceived", "NotFound"}
_STATUS_LABELS = {
    "InfoReceived": "标签已创建",
    "PickedUp": "已揽收",
    "InTransit": "运输中",
    "Departure": "已发出",
    "Arrival": "已到达",
    "AvailableForPickup": "待取件",
    "OutForDelivery": "派送中",
    "Delivered": "已递送",
    "Exception": "运输异常",
    "Returning": "退回中",
    "Returned": "已退回",
}


@dataclass(frozen=True)
class TailTrackingStats:
    candidates: int
    returned: int
    switchable: int
    failed: int
    cached: int = 0
    queried: int = 0
    deferred: int = 0


def enrich_rows_with_tail_tracking(
    rows: list[dict[str, Any]],
    *,
    client: Any | None = None,
    cache: Any | None = None,
    max_queries: int | None = None,
    query_policy: str = "all_due",
    now: float | None = None,
) -> TailTrackingStats:
    """给有效货代行附加尾程结果，不修改原 latest_tracking。"""
    number_rows: dict[str, list[dict[str, Any]]] = {}
    queryable_numbers: set[str] = set()
    row_numbers: list[tuple[dict[str, Any], list[str], str]] = []
    group_numbers: dict[str, list[str]] = {}
    for index, row in enumerate(rows):
        numbers = extract_ups_tracking_numbers(
            row.get("carrier_tracking_no")
        )
        if numbers:
            row["_tail_tracking_expected_numbers"] = numbers
        group_key = str(
            row.get("fba_no") or row.get("reference_no") or ""
        ).strip().upper() or f"__row_{index}"
        grouped = group_numbers.setdefault(group_key, [])
        for number in numbers:
            number_rows.setdefault(number, []).append(row)
            if number not in grouped:
                grouped.append(number)
        row_numbers.append((row, numbers, group_key))

    for row, numbers, group_key in row_numbers:
        provider_delivered = _provider_already_delivered(row)
        requires_box_confirmation = (
            provider_delivered and len(group_numbers[group_key]) > 1
        )
        for number in numbers:
            # 单箱仍可复用货代签收终态。多箱必须由 UPS 逐箱确认，
            # 避免货代提前按整票报签收后遗漏仍在途的箱件。
            # 已由 UPS 确认签收的箱号具有长期 TTL，不会重复请求。
            if not provider_delivered or requires_box_confirmation:
                queryable_numbers.add(number)
    numbers = list(number_rows)
    if not queryable_numbers and cache is None:
        return TailTrackingStats(0, 0, 0, 0)

    tracking_client = client or Track17FrontendClient()
    if cache is not None:
        return _enrich_with_cache(
            number_rows,
            queryable_numbers,
            tracking_client,
            cache,
            max_queries=max_queries,
            query_policy=query_policy,
            now=time.time() if now is None else now,
        )

    direct_numbers = [number for number in numbers if number in queryable_numbers]
    try:
        response = tracking_client.track_many(direct_numbers)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        for number in direct_numbers:
            linked_rows = number_rows[number]
            for row in linked_rows:
                row["_tail_tracking_lookup_failed"] = True
                row["_tail_tracking_error"] = error
        return TailTrackingStats(
            len(direct_numbers), 0, 0, len(direct_numbers)
        )

    returned = 0
    switchable = 0
    failed = 0
    by_number = {
        str(result.get("tracking_number") or "").upper(): result
        for result in response.results
    }
    for number in direct_numbers:
        linked_rows = number_rows[number]
        result = by_number.get(number)
        if result is None:
            failed += 1
            for row in linked_rows:
                row["_tail_tracking_lookup_failed"] = True
                row["_tail_tracking_error"] = "17TRACK 未返回该跟踪号"
            continue
        returned += 1
        if is_physical_tail_tracking(result):
            switchable += 1
        for row in linked_rows:
            row.setdefault("_tail_tracking_results", []).append(result)
    return TailTrackingStats(len(direct_numbers), returned, switchable, failed)


def _enrich_with_cache(
    number_rows: dict[str, list[dict[str, Any]]],
    queryable_numbers: set[str],
    tracking_client: Any,
    cache: Any,
    *,
    max_queries: int | None,
    query_policy: str,
    now: float,
) -> TailTrackingStats:
    numbers = list(number_rows)
    entries = cache.get_many(numbers)
    result_by_number = {
        number: entry.result
        for number, entry in entries.items()
        if entry.result is not None
    }
    cached_count = len(result_by_number)
    all_due = [
        number
        for number in numbers
        if number in queryable_numbers
        if number not in entries or entries[number].is_due(now)
    ]
    if query_policy == "all_due":
        due = all_due
    elif query_policy == "failed_today":
        day_start = datetime.fromtimestamp(now).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        due = [
            number
            for number in numbers
            if number in queryable_numbers
            if number in entries
            and entries[number].failure_count > 0
            and entries[number].last_attempt_at >= day_start
        ]
    elif query_policy == "none":
        due = []
    else:
        raise ValueError(f"未知UPS查询策略: {query_policy}")
    query_limit = (
        max_queries
        if max_queries is not None
        else int(os.getenv("TAIL_TRACKING_MAX_QUERIES_PER_RUN", "50"))
    )
    selected = _select_query_numbers(
        due,
        number_rows,
        entries,
        max(query_limit, 0),
        now,
    )
    query_error = ""
    fresh: dict[str, dict[str, Any]] = {}
    if selected:
        try:
            response = tracking_client.track_many(selected)
            fresh = {
                str(result.get("tracking_number") or "").upper(): result
                for result in response.results
            }
        except Exception as exc:
            query_error = f"{type(exc).__name__}: {exc}"

    failed_numbers: list[str] = []
    for number in selected:
        result = fresh.get(number)
        if result is None:
            failed_numbers.append(number)
            cache.record_failure(number, query_error or "UPS 未返回该单号")
            for row in number_rows[number]:
                row["_tail_tracking_refresh_failed"] = True
            continue
        cache.record_success(number, result)
        result_by_number[number] = result

    for number, linked_rows in number_rows.items():
        result = result_by_number.get(number)
        if result is None:
            continue
        for row in linked_rows:
            row.setdefault("_tail_tracking_results", []).append(result)

    # 只有一条尾程结果都没有时，才要求飞书保留旧 D/J。
    # 若已有缓存实体节点，即使其他箱号本轮延后，D 仍可继续展示。
    for number in queryable_numbers:
        linked_rows = number_rows[number]
        for row in linked_rows:
            if row.get("_tail_tracking_results"):
                continue
            row["_tail_tracking_lookup_failed"] = True
            row["_tail_tracking_error"] = (
                query_error or "UPS 本轮未查询或未返回该单号"
            )

    switchable = sum(
        1 for result in result_by_number.values() if is_physical_tail_tracking(result)
    )
    backoff_deferred = sum(
        1
        for number, entry in entries.items()
        if number in queryable_numbers
        and entry.result is None
        and number not in due
    )
    return TailTrackingStats(
        candidates=len(queryable_numbers),
        returned=len(result_by_number),
        switchable=switchable,
        failed=len(failed_numbers),
        cached=cached_count,
        queried=len(selected),
        deferred=max(len(due) - len(selected), 0) + backoff_deferred,
    )


def _select_query_numbers(
    due: list[str],
    number_rows: dict[str, list[dict[str, Any]]],
    entries: dict[str, Any],
    limit: int,
    now: float,
) -> list[str]:
    if limit <= 0:
        return []

    cached_fbas: set[str] = set()
    for number, entry in entries.items():
        if not entry.result or number not in number_rows:
            continue
        cached_fbas.update(_number_fbas(number, number_rows))
    hot_days = max(float(os.getenv("TAIL_TRACKING_HOT_DAYS", "2")), 0)
    hot_cutoff = (
        datetime.fromtimestamp(now) - timedelta(days=hot_days)
    ).strftime("%Y-%m-%dT%H:%M:%S")

    def sort_key(number: str) -> tuple[int, str]:
        entry = entries.get(number)
        newest = max(
            (_row_freshness(row) for row in number_rows[number]),
            default="",
        )
        fbas = _number_fbas(number, number_rows)
        is_new = entry is None
        unresolved = entry is None or entry.result is None
        if unresolved and newest >= hot_cutoff:
            # 当天/最近更新的多箱单要在同一轮尽量查完，
            # 不能被历史缓存刷新抢占额度。
            priority = 5
        elif unresolved and bool(fbas - cached_fbas):
            # 历史补录先覆盖没有任何缓存的 FBA。
            priority = 4
        elif entry and entry.result and is_physical_tail_tracking(entry.result):
            priority = 3
        elif is_new:
            priority = 2
        elif entry.result is None:
            priority = 1
        else:
            priority = 0
        return priority, newest

    ordered = sorted(due, key=sort_key, reverse=True)
    selected: list[str] = []
    covered_fbas: set[str] = set()
    for number in ordered:
        fbas = {
            str(row.get("fba_no") or row.get("reference_no") or "").upper()
            for row in number_rows[number]
        }
        fbas.discard("")
        if fbas and not fbas.isdisjoint(covered_fbas):
            continue
        selected.append(number)
        covered_fbas.update(fbas)
        if len(selected) >= limit:
            return selected
    for number in ordered:
        if number not in selected:
            selected.append(number)
            if len(selected) >= limit:
                break
    return selected


def _number_fbas(
    number: str,
    number_rows: dict[str, list[dict[str, Any]]],
) -> set[str]:
    result = {
        str(row.get("fba_no") or row.get("reference_no") or "").upper()
        for row in number_rows[number]
    }
    result.discard("")
    return result


def _row_freshness(row: dict[str, Any]) -> str:
    best = ""
    for key in ("latest_tracking", "received_at", "created_at"):
        match = _DATE_TIME_RE.search(str(row.get(key) or ""))
        if not match:
            continue
        year, month, day, hour, minute, second = match.groups()
        normalized = (
            f"{year}-{int(month):02d}-{int(day):02d}T"
            f"{int(hour or 0):02d}:{int(minute or 0):02d}:{int(second or 0):02d}"
        )
        best = max(best, normalized)
    return best


def _provider_already_delivered(row: dict[str, Any]) -> bool:
    if str(row.get("delivered_at") or "").strip():
        return True
    text = " ".join(
        str(row.get(key) or "") for key in ("status", "latest_tracking")
    )
    return bool(_PROVIDER_DELIVERED_RE.search(text))


def extract_ups_tracking_numbers(value: Any) -> list[str]:
    text = str(value or "")
    result: list[str] = []
    for part in _TRACKING_SPLIT_RE.split(text):
        number = part.strip().upper()
        if _UPS_TRACKING_RE.fullmatch(number) and number not in result:
            result.append(number)
    return result


def is_physical_tail_tracking(result: dict[str, Any]) -> bool:
    if not result.get("has_tracking"):
        return False
    status = str(result.get("status") or "")
    if status in _NON_PHYSICAL_STATUSES:
        return False
    event = result.get("latest_event") or {}
    event_stage = str(event.get("stage") or "")
    if event_stage == "InfoReceived":
        return False
    return bool(event.get("time_iso") or event.get("time_utc"))


def tail_tracking_for_rows(
    rows: Iterable[dict[str, Any]],
) -> tuple[str, bool]:
    row_list = list(rows)
    results = _unique_results(row_list)
    physical = [result for result in results if is_physical_tail_tracking(result)]
    if not physical:
        return "", False
    latest = max(physical, key=_event_sort_key)
    event = latest.get("latest_event") or {}
    time_text = _event_local_time(event)
    number = str(latest.get("tracking_number") or "")
    status = str(latest.get("status") or "")
    label = _STATUS_LABELS.get(status, status)
    location = str(event.get("location") or "").strip()
    total = len(results)
    expected = _unique_expected_numbers(row_list)
    if expected:
        total = max(total, len(expected))
    delivered = sum(
        1 for result in results if str(result.get("status") or "") == "Delivered"
    )
    if total > 1:
        description = f"UPS尾程：{delivered}/{total}箱已签收"
        if delivered == total:
            description += f"；最后签收箱：{number}"
        else:
            description += f"；最新箱：{number}；状态：{label}"
        if location:
            description += f"；地点：{location}"
    else:
        description = f"UPS {number} {label}"
    if total <= 1 and location:
        description += f" · {location}"
    return (
        f"{time_text}  {description}" if time_text else description,
        True,
    )


def tail_delivered_time_for_rows(
    rows: Iterable[dict[str, Any]],
) -> str:
    row_list = list(rows)
    results = _unique_results(row_list)
    expected = _unique_expected_numbers(row_list)
    by_number = {
        str(result.get("tracking_number") or "").upper(): result
        for result in results
    }
    if not results or (
        expected and any(number not in by_number for number in expected)
    ) or any(str(result.get("status") or "") != "Delivered" for result in results):
        return ""
    dates = [
        _event_local_time(result.get("latest_event") or {})[:10]
        for result in results
    ]
    return max((date for date in dates if date), default="")


def _unique_results(
    rows: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_number: dict[str, dict[str, Any]] = {}
    for row in rows:
        for result in row.get("_tail_tracking_results") or []:
            number = str(result.get("tracking_number") or "").upper()
            if number:
                by_number[number] = result
    return list(by_number.values())


def _unique_expected_numbers(rows: Iterable[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    for row in rows:
        for number in row.get("_tail_tracking_expected_numbers") or []:
            normalized = str(number or "").upper()
            if normalized and normalized not in result:
                result.append(normalized)
    return result


def _event_sort_key(result: dict[str, Any]) -> str:
    event = result.get("latest_event") or {}
    return str(event.get("time_utc") or event.get("time_iso") or "")


def _event_local_time(event: dict[str, Any]) -> str:
    raw = event.get("time_raw") or {}
    date = str(raw.get("date") or "").replace("-", "/")
    time_text = str(raw.get("time") or "")
    if date:
        return f"{date} {time_text}".strip()
    iso = str(event.get("time_iso") or "")
    if len(iso) >= 19:
        return iso[:19].replace("T", " ").replace("-", "/")
    return iso
