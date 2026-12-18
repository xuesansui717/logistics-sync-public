#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""八家货代物流单 → 公司 PostgreSQL 数据平台。

这是独立的数据库同步入口，不读写飞书，也不替换现有飞书定时任务。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from typing import Any

from logistics.config import PROVIDERS
from logistics.database import (
    DatabaseSyncResult,
    load_delivered_shipment_cache,
    prepare_database_records,
    sync_logistics_rows,
)
from sync_logistics_to_feishu import DEFAULT_DAYS, DEFAULT_PROVIDERS, fetch_all


def sync_database(
    providers: list[str],
    days: int,
    *,
    dry_run: bool = False,
) -> None:
    print(
        f"\n开始同步 货代 → PostgreSQL (最近 {days} 天) "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        file=sys.stderr,
    )
    database_rows: list[dict[str, Any]] = []
    try:
        delivered_shipments = load_delivered_shipment_cache(
            providers=providers,
            days=days,
        )
    except Exception as error:
        delivered_shipments = {}
        print(
            f"签收终态缓存不可用，回退完整详情抓取: {error}",
            file=sys.stderr,
        )
    active_rows = fetch_all(
        providers,
        days,
        captured_rows=database_rows,
        delivered_shipments=delivered_shipments,
    )
    print(
        f"抓取 {len(database_rows)} 条原始归一化记录，"
        f"其中有效记录 {len(active_rows)} 条",
        file=sys.stderr,
    )
    sync_database_rows(
        database_rows,
        providers=providers,
        days=days,
        dry_run=dry_run,
    )


def sync_database_rows(
    database_rows: list[dict[str, Any]],
    *,
    providers: list[str],
    days: int,
    dry_run: bool = False,
) -> DatabaseSyncResult | None:
    """把已抓取的完整货件快照写入数据库，不重复请求货代接口。"""
    if dry_run:
        prepared = prepare_database_records(database_rows)
        valid_fba = sum(1 for row in prepared if row["fba_no"])
        cancelled = sum(1 for row in prepared if row["is_cancelled"])
        tracking_with_time = sum(
            1 for row in prepared if row["latest_tracking_at"] is not None
        )
        print(
            json.dumps(
                {
                    "rows": len(prepared),
                    "valid_fba": valid_fba,
                    "cancelled": cancelled,
                    "tracking_with_event_time": tracking_with_time,
                    "tracking_without_event_time": sum(
                        1
                        for row in prepared
                        if row["latest_tracking"]
                        and row["latest_tracking_at"] is None
                    ),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        print("dry-run：未连接或写入数据库", file=sys.stderr)
        return None

    result = sync_logistics_rows(
        database_rows,
        providers=providers,
        days=days,
    )
    print(
        "数据库同步完成: "
        f"run={result.sync_run_id}, "
        f"读取={result.rows_read}, "
        f"新增原始={result.raw_inserted}, "
        f"明细更新={result.staging_upserted}, "
        f"事实更新={result.facts_upserted}, "
        f"跟踪号={result.tracking_numbers_upserted}, "
        f"轨迹事件={result.tracking_events_upserted}, "
        f"无效FBA={result.invalid_fba_rows}"
        + (
            f", 缺少来源账号丢弃={result.missing_account_rows}"
            if result.missing_account_rows
            else ""
        ),
        file=sys.stderr,
    )
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="八家货代物流单同步到 PostgreSQL")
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
    sync_database(providers, args.days, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
