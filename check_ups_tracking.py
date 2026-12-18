#!/usr/bin/python3
from __future__ import annotations

import argparse
import json
import os
import random
import time
from typing import Any

from dotenv import load_dotenv

from logistics.ups_tracking import UpsWebTrackingClient, summarize_tracking_detail


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="通过 UPS 官网匿名访客会话测试跟踪单号轨迹（不写数据库）"
    )
    parser.add_argument("tracking_numbers", nargs="+", help="一个或多个 UPS 跟踪单号")
    parser.add_argument("--raw", action="store_true", help="输出完整活动列表")
    parser.add_argument(
        "--sequential",
        action="store_true",
        help="逐个单号建立访客会话，单号失败不中断整批",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="兼容参数：使用固定间隔秒数；设置后覆盖随机区间",
    )
    legacy_delay = os.getenv("UPS_TRACKING_REQUEST_DELAY", "").strip()
    parser.add_argument(
        "--delay-min",
        type=float,
        default=float(
            os.getenv("UPS_TRACKING_REQUEST_DELAY_MIN", legacy_delay or "3")
        ),
        help="逐个查询时随机间隔的最小秒数",
    )
    parser.add_argument(
        "--delay-max",
        type=float,
        default=float(
            os.getenv("UPS_TRACKING_REQUEST_DELAY_MAX", legacy_delay or "5")
        ),
        help="逐个查询时随机间隔的最大秒数",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    client = UpsWebTrackingClient(
        timeout=float(os.getenv("UPS_TRACKING_TIMEOUT", "30")),
        max_attempts=int(os.getenv("UPS_TRACKING_MAX_ATTEMPTS", "3")),
        backoff_base=float(os.getenv("UPS_TRACKING_BACKOFF_BASE", "1")),
    )
    if args.sequential:
        delay_min = args.delay if args.delay is not None else args.delay_min
        delay_max = args.delay if args.delay is not None else args.delay_max
        payload = _track_sequential(
            client,
            args.tracking_numbers,
            delay_min,
            delay_max,
        )
    else:
        response = client.track_many(args.tracking_numbers)
        payload = {
            "attempts": response.attempts,
            "transport": response.transport,
            "tracked_date_time": response.tracked_date_time,
            "results": [
                summarize_tracking_detail(detail) for detail in response.details
            ],
            "failures": [],
            "stopped_early": False,
        }
    results = payload["results"]
    if not args.raw:
        for result in results:
            result.pop("activities", None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _track_sequential(
    client: UpsWebTrackingClient,
    tracking_numbers: list[str],
    delay_min: float,
    delay_max: float | None = None,
) -> dict[str, Any]:
    delay_max = delay_min if delay_max is None else delay_max
    if delay_min < 0 or delay_max < delay_min:
        raise ValueError("查询间隔必须满足 0 <= delay_min <= delay_max")
    max_consecutive_failures = max(
        int(os.getenv("UPS_TRACKING_MAX_CONSECUTIVE_FAILURES", "3")),
        1,
    )
    results: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    attempts = 0
    transports: list[str] = []
    tracked_date_time = ""
    consecutive_failures = 0
    stopped_early = False

    for index, number in enumerate(tracking_numbers):
        try:
            response = client.track(number)
            attempts += response.attempts
            transports.append(response.transport)
            tracked_date_time = response.tracked_date_time or tracked_date_time
            results.extend(
                summarize_tracking_detail(detail) for detail in response.details
            )
            consecutive_failures = 0
        except Exception as exc:
            attempts += client.max_attempts
            failures.append(
                {
                    "tracking_number": number.upper(),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            consecutive_failures += 1
            if consecutive_failures >= max_consecutive_failures:
                for skipped in tracking_numbers[index + 1 :]:
                    failures.append(
                        {
                            "tracking_number": skipped.upper(),
                            "error": "circuit_breaker: 连续失败达上限，本轮延后",
                        }
                    )
                stopped_early = True
                break
        if index < len(tracking_numbers) - 1 and delay_max > 0:
            time.sleep(random.uniform(delay_min, delay_max))

    return {
        "attempts": attempts,
        "transport": ",".join(dict.fromkeys(transports)) or "http",
        "tracked_date_time": tracked_date_time,
        "results": results,
        "failures": failures,
        "stopped_early": stopped_early,
    }


if __name__ == "__main__":
    main()
