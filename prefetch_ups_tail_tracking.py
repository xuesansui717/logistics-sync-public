#!/usr/bin/python3
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from logistics.database import database_connection_settings
from logistics.remote_ups_tracking import RemoteUpsTrackingClient
from logistics.tail_tracking import (
    _provider_already_delivered,
    enrich_rows_with_tail_tracking,
    extract_ups_tracking_numbers,
)
from logistics.tail_tracking_cache import TailTrackingCache


SHANGHAI_TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class FullRefreshStats:
    total: int
    already_refreshed: int
    succeeded: int
    failed: int
    passes: int
    circuit_open: bool = False


def load_candidates(window_days: int) -> tuple[int, list[dict[str, Any]]]:
    """从 DWD 读取滚动窗口内全部 UPS 候选，不请求货代接口。"""
    try:
        import psycopg
    except ImportError as error:
        raise RuntimeError("缺少 psycopg，请先安装 requirements.txt") from error

    with psycopg.connect(**database_connection_settings()) as connection:
        run_row = connection.execute(
            """
            SELECT max(sync_run_id)
            FROM meta.sync_run
            WHERE job_code = %s AND status = %s
            """,
            ("logistics_shipment", "success"),
        ).fetchone()
        run_id = int(run_row[0] or 0)
        if not run_id:
            return 0, []
        cursor = connection.execute(
            """
            SELECT
                fact.provider_code AS provider,
                fact.provider_name,
                fact.fba_no,
                fact.reference_no,
                tracking.tracking_number AS carrier_tracking_no,
                fact.shipment_status AS status,
                fact.latest_tracking,
                fact.delivered_at,
                fact.received_at,
                fact.source_created_at AS created_at
            FROM dwd.fact_logistics_shipment AS fact
            JOIN dwd.fact_logistics_tracking_number AS tracking
              USING (logistics_fact_id)
            WHERE NOT fact.is_cancelled
              AND fact.fba_no ~ %s
              AND tracking.tracking_number ~* %s
              AND COALESCE(
                    fact.shipping_at,
                    fact.source_created_at,
                    fact.first_seen_at
                  ) >= now() - make_interval(days => %s)
            ORDER BY
                fact.latest_tracking_at DESC NULLS LAST,
                fact.received_at DESC NULLS LAST,
                fact.source_created_at DESC NULLS LAST,
                fact.fba_no,
                tracking.tracking_number
            """,
            (r"^FBA[A-Z0-9]+$", r"^1Z[A-Z0-9]{16}$", window_days),
        )
        columns = [column.name for column in cursor.description]
        rows = cursor.fetchall()
    return run_id, [dict(zip(columns, row)) for row in rows]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="从数据库读取候选，夜间低频预取 Windows UPS 尾程缓存"
    )
    parser.add_argument(
        "--max-queries",
        type=int,
        default=int(os.getenv("TAIL_PREFETCH_MAX_QUERIES", "100")),
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=int(os.getenv("TAIL_PREFETCH_WINDOW_DAYS", "90")),
    )
    parser.add_argument(
        "--full-refresh",
        action="store_true",
        help="忽略普通 TTL，刷新窗口内全部未签收 UPS 单号",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=int(os.getenv("TAIL_PREFETCH_BATCH_SIZE", "25")),
    )
    parser.add_argument(
        "--max-passes",
        type=int,
        default=int(os.getenv("TAIL_PREFETCH_MAX_PASSES", "3")),
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=float(os.getenv("TAIL_PREFETCH_RETRY_DELAY", "60")),
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def active_tracking_numbers(
    rows: list[dict[str, Any]],
    *,
    cache: TailTrackingCache | None = None,
) -> list[str]:
    """返回仍需 UPS 确认的单号，稳定去重。

    单箱可继续信任货代签收终态；多箱即使货代已报签收，也要保留尚未被
    UPS 缓存确认为 Delivered 的箱号，直到整票全部确认。
    """
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_numbers = extract_ups_tracking_numbers(row.get("carrier_tracking_no"))
        if not row_numbers:
            continue
        key = str(row.get("fba_no") or row.get("reference_no") or "").upper()
        if not key:
            key = f"__row_{id(row)}"
        group = grouped.setdefault(
            key,
            {"numbers": [], "provider_delivered": False},
        )
        group["provider_delivered"] = bool(
            group["provider_delivered"] or _provider_already_delivered(row)
        )
        for number in row_numbers:
            if number not in group["numbers"]:
                group["numbers"].append(number)

    all_numbers = [
        number
        for group in grouped.values()
        for number in group["numbers"]
    ]
    entries = cache.get_many(all_numbers) if cache is not None else {}
    active: list[str] = []
    for group in grouped.values():
        numbers = group["numbers"]
        if group["provider_delivered"] and len(numbers) == 1:
            continue
        for number in numbers:
            entry = entries.get(number)
            if (
                entry is not None
                and entry.result is not None
                and str(entry.result.get("status") or "") == "Delivered"
            ):
                continue
            if number not in active:
                active.append(number)
    return active


def summarize_candidates(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """统计仍在途的唯一 UPS 单号及其 FBA 数，不访问缓存或网络。"""
    numbers: set[str] = set()
    fbas: set[str] = set()
    for row in rows:
        if _provider_already_delivered(row):
            continue
        row_numbers = extract_ups_tracking_numbers(row.get("carrier_tracking_no"))
        if not row_numbers:
            continue
        numbers.update(row_numbers)
        fba = str(row.get("fba_no") or row.get("reference_no") or "").upper()
        if fba:
            fbas.add(fba)
    return len(numbers), len(fbas)


def refresh_all_tracking_numbers(
    numbers: list[str],
    *,
    client: Any,
    cache: TailTrackingCache,
    fresh_since: float,
    batch_size: int,
    max_passes: int,
    retry_delay: float,
    sleep: Any = time.sleep,
) -> FullRefreshStats:
    """分批刷新并立即落缓存；同日重启只重试尚未成功的单号。"""
    if batch_size < 1:
        raise ValueError("batch_size 必须大于 0")
    entries = cache.get_many(numbers)
    already_refreshed = {
        number
        for number, entry in entries.items()
        if entry.result is not None and entry.last_success_at >= fresh_since
    }
    pending = [number for number in numbers if number not in already_refreshed]
    succeeded: set[str] = set()
    passes = 0
    for pass_index in range(max(max_passes, 1)):
        if not pending:
            break
        passes = pass_index + 1
        next_pending: list[str] = []
        total_batches = (len(pending) + batch_size - 1) // batch_size
        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            batch_number = start // batch_size + 1
            error = ""
            returned: dict[str, dict[str, Any]] = {}
            try:
                response = client.track_many(batch)
                returned = {
                    str(result.get("tracking_number") or "").upper(): result
                    for result in response.results
                }
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            failure_messages = {
                str(item.get("tracking_number") or "").upper(): str(
                    item.get("error") or ""
                )
                for item in getattr(client, "last_failures", [])
            }
            circuit_open = bool(getattr(client, "last_stopped_early", False))
            batch_failed = 0
            for number in batch:
                result = returned.get(number)
                if result is not None:
                    cache.record_success(number, result)
                    succeeded.add(number)
                    continue
                failure_message = (
                    failure_messages.get(number)
                    or error
                    or "Windows UPS 未返回该单号"
                )
                # Windows 端熔断后没有真正请求剩余单号。不要把这些跳过项
                # 记成网络失败并施加 24 小时退避，否则日间增量同步也无法
                # 在 UPS 恢复后及时补查。
                if not failure_message.startswith("circuit_breaker:"):
                    cache.record_failure(number, failure_message)
                next_pending.append(number)
                batch_failed += 1
            print(
                f"全量刷新 第{passes}轮 {batch_number}/{total_batches}: "
                f"请求={len(batch)}, 成功={len(batch) - batch_failed}, "
                f"累计成功={len(succeeded)}, 待重试={len(next_pending)}",
                file=sys.stderr,
            )
            if circuit_open:
                # 一旦同一 Windows 批次连续失败，立即停止整个全量任务。
                # 旧实现还会继续其余批次和多轮重试，在 UPS 已拒绝访客会话
                # 时制造数百次 401，反而延长出口 IP 的风控时间。
                untouched = pending[start + len(batch) :]
                outstanding = list(dict.fromkeys(next_pending + untouched))
                print(
                    "检测到 Windows UPS 连续失败，已触发全局熔断；"
                    f"本轮立即停止，保留 {len(outstanding)} 条等待冷却后断点续跑",
                    file=sys.stderr,
                )
                return FullRefreshStats(
                    total=len(numbers),
                    already_refreshed=len(already_refreshed),
                    succeeded=len(succeeded),
                    failed=len(outstanding),
                    passes=passes,
                    circuit_open=True,
                )
        pending = list(dict.fromkeys(next_pending))
        if pending and passes < max(max_passes, 1) and retry_delay > 0:
            print(
                f"第{passes}轮后仍有 {len(pending)} 条失败，"
                f"{retry_delay:g} 秒后继续",
                file=sys.stderr,
            )
            sleep(retry_delay)
    return FullRefreshStats(
        total=len(numbers),
        already_refreshed=len(already_refreshed),
        succeeded=len(succeeded),
        failed=len(pending),
        passes=passes,
    )


def main() -> None:
    args = parse_args()
    run_id, rows = load_candidates(max(args.window_days, 1))
    candidate_numbers, candidate_fbas = summarize_candidates(rows)
    print(
        f"UPS 夜间预取: 数据库批次={run_id}, 窗口={args.window_days}天, "
        f"候选明细={len(rows)}, "
        f"在途唯一单号={candidate_numbers}, FBA={candidate_fbas}, "
        f"本轮额度={args.max_queries}",
        file=sys.stderr,
    )
    if args.dry_run or not rows:
        return

    cache_path = os.getenv("TAIL_TRACKING_CACHE_PATH", "").strip()
    if not cache_path:
        raise RuntimeError("TAIL_TRACKING_CACHE_PATH 未配置")
    client = RemoteUpsTrackingClient()
    with TailTrackingCache(cache_path) as cache:
        if args.full_refresh:
            numbers = active_tracking_numbers(rows, cache=cache)
            now = datetime.now(SHANGHAI_TZ)
            fresh_since = now.replace(
                hour=0, minute=0, second=0, microsecond=0
            ).timestamp()
            stats = refresh_all_tracking_numbers(
                numbers,
                client=client,
                cache=cache,
                fresh_since=fresh_since,
                batch_size=max(args.batch_size, 1),
                max_passes=max(args.max_passes, 1),
                retry_delay=max(args.retry_delay, 0),
            )
            print(
                "UPS 每日全量刷新完成: "
                f"总数={stats.total}, 今日已完成={stats.already_refreshed}, "
                f"本次成功={stats.succeeded}, 失败={stats.failed}, "
                f"轮次={stats.passes}, 熔断={stats.circuit_open}",
                file=sys.stderr,
            )
            if stats.failed:
                reason = "UPS 连续失败触发全局熔断" if stats.circuit_open else "仍有单号未成功"
                raise RuntimeError(
                    f"UPS 每日全量{reason}，剩余 {stats.failed} 条，"
                    "等待 systemd 冷却后重试"
                )
            return
        stats = enrich_rows_with_tail_tracking(
            rows,
            client=client,
            cache=cache,
            max_queries=max(args.max_queries, 0),
        )
    print(
        "UPS 夜间预取完成: "
        f"有效候选={stats.candidates}, 缓存可用={stats.returned}, "
        f"旧缓存={stats.cached}, 本轮查询={stats.queried}, "
        f"实体轨迹={stats.switchable}, 失败={stats.failed}, "
        f"延后={stats.deferred}",
        file=sys.stderr,
    )
    if client.last_failures:
        sample = client.last_failures[0]
        print(
            "UPS 夜间失败样例: "
            f"{sample.get('tracking_number', '')} "
            f"{sample.get('error', '')}; "
            f"熔断={client.last_stopped_early}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
