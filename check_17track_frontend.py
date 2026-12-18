#!/usr/bin/python3
from __future__ import annotations

import argparse
import json
import os

from dotenv import load_dotenv

from logistics.track17_frontend import Track17FrontendClient


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="通过 17TRACK 公共前端查询物流轨迹（无需账号，不写数据库）"
    )
    parser.add_argument("tracking_numbers", nargs="+", help="一个或多个跟踪单号")
    parser.add_argument("--raw", action="store_true", help="输出完整轨迹节点")
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    client = Track17FrontendClient(
        timeout=float(os.getenv("TRACK17_FRONTEND_TIMEOUT", "30")),
        max_attempts=int(os.getenv("TRACK17_FRONTEND_MAX_ATTEMPTS", "3")),
        batch_size=int(os.getenv("TRACK17_FRONTEND_BATCH_SIZE", "40")),
        backoff_base=float(os.getenv("TRACK17_FRONTEND_BACKOFF_BASE", "1")),
    )
    response = client.track_many(args.tracking_numbers)
    results = response.results
    if not args.raw:
        results = [dict(result) for result in results]
        for result in results:
            result.pop("events", None)
    print(
        json.dumps(
            {
                "attempts": response.attempts,
                "batches": response.batches,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
