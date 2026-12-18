#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
创建 FBA 发货计划（领星 OpenAPI 写操作）

调用 /erp/sc/routing/storage/shipment/createShipmentPlan，在领星里真实创建一条
发货计划并占用库存分配。这是写操作，不是同步任务，不要接入 cron 自动触发。

用法（从 JSON 文件读取商品清单，避免命令行拼超长参数）：
    python3 actions/create_shipment_plan.py --json payload.json
    python3 actions/create_shipment_plan.py --json payload.json --yes   # 跳过确认直接提交
    python3 actions/create_shipment_plan.py --json payload.json --dry-run  # 只打印不提交

payload.json 结构：
{
    "remark": "批次备注",
    "product_list": [
        {
            "sid": 104,
            "packing_type": 1,
            "shipment_time": "2026-08-31",
            "msku": "KJGEK4395",
            "fnsku": "XXX40UMLRR",
            "shipment_plan_quantity": 2,
            "quantity_in_case": 1,
            "box_num": 2,
            "logistics_provider_id": 1,
            "logistics_channel_id": 10000405,
            "wid": 1,
            "remark": "商品备注",
            "purchase_plan_sn": "PO123"
        }
    ]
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

REQUIRED_PRODUCT_FIELDS = ("sid", "packing_type", "msku", "fnsku", "shipment_plan_quantity")


def load_payload(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate_payload(payload: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    products = payload.get("product_list")
    if not isinstance(products, list) or not products:
        errors.append("product_list 必须是非空数组")
        return errors
    for i, p in enumerate(products):
        for field in REQUIRED_PRODUCT_FIELDS:
            if field not in p or p[field] in (None, ""):
                errors.append(f"product_list[{i}] 缺少必填字段: {field}")
    return errors


def print_summary(payload: dict[str, Any]) -> None:
    print(f"备注: {payload.get('remark', '(无)')}", file=sys.stderr)
    print(f"商品数: {len(payload.get('product_list', []))}", file=sys.stderr)
    for i, p in enumerate(payload.get("product_list", [])):
        print(
            f"  [{i}] sid={p.get('sid')} msku={p.get('msku')} fnsku={p.get('fnsku')} "
            f"计划量={p.get('shipment_plan_quantity')} 箱数={p.get('box_num', '-')} "
            f"物流渠道={p.get('logistics_channel_id', '-')}",
            file=sys.stderr,
        )


async def create_shipment_plan(payload: dict[str, Any]) -> dict[str, Any]:
    client = LingxingClient()
    try:
        resp = await client.post("/erp/sc/routing/storage/shipment/createShipmentPlan", body=payload)
        if not resp.ok:
            raise RuntimeError(f"创建发货计划失败: code={resp.code}, {resp.message}, details={resp.error_details}")
        return resp.data or {}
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
        print("用法: python3 actions/create_shipment_plan.py --json payload.json [--yes] [--dry-run]", file=sys.stderr)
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
        confirm = input("以上信息将在领星创建真实发货计划，确认提交？(yes/no): ").strip().lower()
        if confirm not in ("yes", "y"):
            print("已取消", file=sys.stderr)
            return

    data = asyncio.run(create_shipment_plan(payload))
    print(f"创建成功: 批次号={data.get('seq')} 计划编号={data.get('order_sn')}", file=sys.stderr)


if __name__ == "__main__":
    main()
