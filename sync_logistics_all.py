#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""八家货代一次抓取，依次同步飞书和 PostgreSQL。

飞书只接收有效且具有 FBA 号的合并记录；数据库接收完整原始归一化记录，
包括取消单和缺 FBA 数据。两边写入都保持各自原有的幂等与轨迹防倒退规则。
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from typing import Any

from logistics.config import PROVIDERS
from logistics.alerts import send_alert
from logistics.tail_tracking import (
    enrich_rows_with_tail_tracking,
    extract_ups_tracking_numbers,
)
from logistics.remote_ups_tracking import RemoteUpsTrackingClient
from logistics.tail_tracking_cache import TailTrackingCache
from logistics.database import load_delivered_shipment_cache
from sync_logistics_to_database import sync_database_rows
from sync_logistics_to_feishu import (
    DEFAULT_DAYS,
    DEFAULT_PROVIDERS,
    fetch_all,
    sync_rows_to_feishu,
)


_DELIVERED_CACHE_MIN_DAYS = 90


def sync_all(
    providers: list[str],
    days: int,
    *,
    dry_run: bool = False,
) -> None:
    print(
        f"\n开始统一同步 货代 → 飞书 → PostgreSQL (最近 {days} 天) "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        file=sys.stderr,
    )
    database_rows: list[dict[str, Any]] = []
    provider_errors: list[str] = []
    try:
        delivered_shipments = load_delivered_shipment_cache(
            providers=providers,
            # 货代列表的日期口径和 DWD shipping_at 不完全一致。
            # 午间 30 天滚动抓取也可能返回更早发货、但近期有
            # 轨迹的货件；终态保护缓存必须至少覆盖 90 天，防止回退。
            days=max(days, _DELIVERED_CACHE_MIN_DAYS),
        )
        print(
            f"已加载签收终态缓存 {len(delivered_shipments)} 条",
            file=sys.stderr,
        )
    except Exception as error:
        # 缓存只是性能优化。数据库暂时不可读时回退到完整详情抓取，不能漏数。
        delivered_shipments = {}
        print(
            f"签收终态缓存不可用，回退完整详情抓取: {error}",
            file=sys.stderr,
        )
    active_rows = fetch_all(
        providers,
        days,
        captured_rows=database_rows,
        failures=provider_errors,
        delivered_shipments=delivered_shipments,
    )
    print(
        f"一次抓取完成: 原始归一化={len(database_rows)}, "
        f"飞书有效={len(active_rows)}",
        file=sys.stderr,
    )

    tail_enabled = os.getenv(
        "TAIL_TRACKING_ENABLED",
        os.getenv("TRACK17_TAIL_ENABLED", "false"),
    ).strip().lower() in {
        "1", "true", "yes", "on"
    }
    if tail_enabled:
        try:
            source = os.getenv("TAIL_TRACKING_SOURCE", "17track_frontend").strip()
            if source == "windows_ups":
                cache_path = os.getenv("TAIL_TRACKING_CACHE_PATH", "").strip()
                if not cache_path:
                    raise RuntimeError("TAIL_TRACKING_CACHE_PATH 未配置")
                client = RemoteUpsTrackingClient()
                query_policy = os.getenv(
                    "TAIL_TRACKING_QUERY_POLICY", "all_due"
                ).strip().lower()
                with TailTrackingCache(cache_path) as cache:
                    stats = enrich_rows_with_tail_tracking(
                        active_rows,
                        client=client,
                        cache=cache,
                        query_policy=query_policy,
                    )
            else:
                stats = enrich_rows_with_tail_tracking(active_rows)
            database_source = {
                "windows_ups": "ups_tail_windows",
                "17track_frontend": "17track_frontend",
            }.get(source, "17track_frontend")
            for row in active_rows:
                if row.get("_tail_tracking_results"):
                    row["_tail_tracking_source"] = database_source
            print(
                f"尾程增强({source}): "
                f"候选={stats.candidates}, 返回={stats.returned}, "
                f"缓存={stats.cached}, 本轮查询={stats.queried}, "
                f"进入尾程={stats.switchable}, 失败={stats.failed}, "
                f"延后={stats.deferred}, 策略={query_policy if source == 'windows_ups' else 'all_due'}",
                file=sys.stderr,
            )
            if source == "windows_ups" and client.last_failures:
                sample = client.last_failures[0]
                print(
                    "   UPS 单号失败样例: "
                    f"{sample.get('tracking_number', '')} "
                    f"{sample.get('error', '')}; "
                    f"熔断={client.last_stopped_early}",
                    file=sys.stderr,
                )
        except Exception as error:
            # 尾程增强是可选层，任何意外都不能阻止原货代数据写入飞书和数据库。
            for row in active_rows:
                if extract_ups_tracking_numbers(row.get("carrier_tracking_no")):
                    row["_tail_tracking_lookup_failed"] = True
            print(
                f"尾程增强失败，保留已有飞书轨迹: {error}",
                file=sys.stderr,
            )

    errors: list[str] = []
    errors.extend(f"货代抓取失败: {error}" for error in provider_errors)
    try:
        feishu_result = sync_rows_to_feishu(
            active_rows,
            dry_run=dry_run,
        )
        if feishu_result.failed_rows:
            errors.append(f"飞书失败 {feishu_result.failed_rows} 行")
    except Exception as error:
        errors.append(f"飞书同步失败: {error}")
        print(f"飞书同步失败，继续保存数据库原始数据: {error}", file=sys.stderr)

    try:
        sync_database_rows(
            database_rows,
            providers=providers,
            days=days,
            dry_run=dry_run,
        )
    except Exception as error:
        errors.append(f"数据库同步失败: {error}")
        print(f"数据库同步失败: {error}", file=sys.stderr)

    if errors:
        raise RuntimeError("; ".join(errors))
    print("统一同步完成", file=sys.stderr)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="八家货代一次抓取后同步飞书和 PostgreSQL"
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument(
        "--providers",
        default=",".join(DEFAULT_PROVIDERS),
        help="逗号分隔的货代代码",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    providers = [
        provider.strip()
        for provider in args.providers.split(",")
        if provider.strip()
    ]
    unknown = [provider for provider in providers if provider not in PROVIDERS]
    if unknown:
        raise SystemExit(
            f"未知货代: {unknown}，可选: {sorted(PROVIDERS)}"
        )
    try:
        sync_all(providers, args.days, dry_run=args.dry_run)
    except Exception as error:
        if not args.dry_run:
            send_alert(
                "统一同步失败",
                [
                    f"范围: 最近 {args.days} 天",
                    f"货代: {', '.join(providers)}",
                    f"错误: {error}",
                ],
            )
        raise


if __name__ == "__main__":
    main()
