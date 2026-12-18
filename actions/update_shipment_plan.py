#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
编辑 FBA 发货计划（领星 OpenAPI 写操作）

调用 /erp/sc/routing/storage/shipment/updateShipmentPlan，修改一条已存在的发货计划。
这是写操作，不是同步任务，不要接入 cron 自动触发。

用法：
    python3 actions/update_shipment_plan.py --json payload.json
    python3 actions/update_shipment_plan.py --json payload.json --yes   # 跳过确认直接提交
    python3 actions/update_shipment_plan.py --json payload.json --dry-run  # 只打印不提交

payload.json 结构（order_sn 必填，其余字段按需传，只传要改的字段）：
{
    "order_sn": "R221215003",
    "shipment_time": "2026-01-03",
    "logistics_provider_id": 1,
    "logistics_channel_id": 12,
    "shipment_plan_quantity": 6,
    "box_num": 2,
    "remark": "备注"
}
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lingxing_sdk import LingxingClient


def load_payload(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate_payload(payload: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not payload.get("order_sn"):
        errors.append("order_sn 必填")
    if len(payload) <= 1:
        errors.append("除 order_sn 外至少要传一个要修改的字段")
    return errors


def print_summary(payload: dict[str, Any]) -> None:
    print(f"发货计划单号: {payload.get('order_sn')}", file=sys.stderr)
    for k, v in payload.items():
        if k == "order_sn":
            continue
        print(f"  {k} -> {v}", file=sys.stderr)


async def update_shipment_plan(payload: dict[str, Any]) -> Any:
    client = LingxingClient()
    try:
        resp = await client.post("/erp/sc/routing/storage/shipment/updateShipmentPlan", body=payload)
        if not resp.ok:
            raise RuntimeError(f"编辑发货计划失败: code={resp.code}, {resp.message}, details={resp.error_details}")
        return resp.data
    finally:
        await client.close()


def main() -> None:
    args = sys.argv[1:]
    json_path = None
    dry_run = "--dry-run" in args
    skip_confirm = "--yes" in args
    for i, a in enumerate(args):
        if a == "--json" and i + 1 < len(args):
            json_path = args[i + 1]

    if not json_path:
        print("用法: python3 actions/update_shipment_plan.py --json payload.json [--yes] [--dry-run]", file=sys.stderr)
        sys.exit(1)

    payload = load_payload(json_path)
    errors = validate_payload(payload)
    if errors:
        print("payload 校验失败:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)

    print_summary(payload)

    if dry_run:
        print("dry-run，未提交", file=sys.stderr)
        return

    if not skip_confirm:
        confirm = input("以上修改将在领星真实生效，确认提交？(yes/no): ").strip().lower()
        if confirm not in ("yes", "y"):
            print("已取消", file=sys.stderr)
            return

    asyncio.run(update_shipment_plan(payload))
    print("编辑成功", file=sys.stderr)


if __name__ == "__main__":
    main()
