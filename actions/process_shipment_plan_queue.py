#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
飞书多维表格「发货计划」队列 → 领星 createShipmentPlan（定时轮询触发）

运营在多维表格填好一行发货计划，把「状态」改成「待创建」；本脚本定时轮询，
把状态=待创建的行取出、逐行调用领星创建接口，成功写回批次号/计划编号，
失败写回错误信息。

状态机：待创建 -> 创建中 -> 已创建 / 创建失败
「创建中」是幂等保护：脚本先把行标记为创建中再调用接口，即使脚本执行中途
崩溃/超时，行会卡在创建中等人工检查，不会被下一轮误判成待创建重复提交。

这是写操作触发脚本，跟其它同步脚本不同——不要注册秒级/分钟级高频 cron，
建议几分钟到几十分钟一次即可；一行创建失败不影响其它行。

用法：
    python3 actions/process_shipment_plan_queue.py            # 正式处理待创建行
    python3 actions/process_shipment_plan_queue.py --dry-run  # 只打印待处理行，不提交
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import requests as _req

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lingxing_sdk import LingxingClient

# ── 配置 ──────────────────────────────────────────────────────────────────────

FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
PLAN_BASE_TOKEN = os.getenv("SHIPMENT_PLAN_BASE_TOKEN", "YOUR67b892a04d8ab1ada9673f4")
PLAN_TABLE_ID = os.getenv("SHIPMENT_PLAN_TABLE_ID", "tblfdf7dc06c2828")

STATUS_TODO = "待创建"
STATUS_PROCESSING = "创建中"
STATUS_DONE = "已创建"
STATUS_FAILED = "创建失败"

_BASE_PAGE_SIZE = 200

# ── 飞书 HTTP 客户端 ───────────────────────────────────────────────────────────

_FEISHU_BASE = "https://open.feishu.cn/open-apis"
_token_cache: dict[str, Any] = {"token": "", "expiry": 0.0}


def _feishu_token() -> str:
    if _token_cache["token"] and time.time() < _token_cache["expiry"] - 300:
        return _token_cache["token"]
    resp = _req.post(
        f"{_FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
        timeout=10,
    ).json()
    if resp.get("code") != 0:
        raise RuntimeError(f"飞书 token 获取失败: {resp}")
    _token_cache["token"] = resp["tenant_access_token"]
    _token_cache["expiry"] = time.time() + resp.get("expire", 7200)
    return _token_cache["token"]


def _fheaders() -> dict[str, str]:
    return {"Authorization": f"Bearer {_feishu_token()}", "Content-Type": "application/json"}


def _records_url(suffix: str = "") -> str:
    return f"{_FEISHU_BASE}/bitable/v1/apps/{PLAN_BASE_TOKEN}/tables/{PLAN_TABLE_ID}/records{suffix}"


def list_todo_records() -> list[dict[str, Any]]:
    """分页读取全表，返回「状态」=待创建 的记录（record_id + fields）。"""
    todo: list[dict[str, Any]] = []
    page_token = None
    while True:
        params: dict[str, Any] = {"page_size": _BASE_PAGE_SIZE}
        if page_token:
            params["page_token"] = page_token
        resp = _req.get(_records_url(), headers=_fheaders(), params=params, timeout=20).json()
        if resp.get("code") != 0:
            raise RuntimeError(f"多维表格读取失败: {resp}")
        data = resp.get("data", {})
        for item in data.get("items", []):
            fields = item.get("fields", {})
            if fields.get("状态") == STATUS_TODO:
                todo.append({"record_id": item["record_id"], "fields": fields})
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
    return todo


def update_record(record_id: str, fields: dict[str, Any]) -> None:
    resp = _req.put(
        _records_url(f"/{record_id}"),
        headers=_fheaders(),
        json={"fields": fields},
        timeout=15,
    ).json()
    if resp.get("code") != 0:
        raise RuntimeError(f"多维表格写入失败 record_id={record_id}: {resp}")


# ── 领星映射（店铺名/渠道下拉选项 → 接口所需 ID） ──────────────────────────────

def _s(v: Any) -> str:
    return "" if v is None else str(v)


async def build_seller_map(client: LingxingClient) -> dict[str, int]:
    """店铺名（下拉里的 name） → sid"""
    resp = await client.get("/erp/sc/data/seller/lists")
    if not resp.ok:
        raise RuntimeError(f"获取店铺列表失败: code={resp.code}, {resp.message}")
    return {s["name"]: int(s["sid"]) for s in (resp.data or [])}


async def build_channel_map(client: LingxingClient) -> dict[str, dict[str, Any]]:
    """物流渠道下拉标签（"物流商-渠道名"） → {provider_id, channel_id, method_id}"""
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        resp = await client.post("/erp/sc/data/local_inventory/channelList", body={"offset": offset, "length": 100})
        if not resp.ok:
            raise RuntimeError(f"获取物流渠道列表失败: code={resp.code}, {resp.message}")
        page = resp.data or []
        rows.extend(page)
        if len(page) < 100 or len(rows) >= (resp.total or 0):
            break
        offset += 100

    mapping: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("enabled") != 1:
            continue
        provider = r.get("provider") or {}
        label = f"{provider.get('logistics_provider_name', '')}-{r.get('channel_name', '')}"
        mapping[label] = {
            "provider_id": int(provider["id"]),
            "channel_id": int(r["id"]),
            "method_id": int(r["method_id"]) if _s(r.get("method_id")) not in ("", "0") else None,
        }
    return mapping


# ── 行 → createShipmentPlan payload ───────────────────────────────────────────

_PACKING_TYPE_MAP = {"混装": 1, "原厂": 2}


def _epoch_ms_to_date_str(ms: Any) -> str:
    if not ms:
        return ""
    from datetime import datetime, timezone, timedelta
    dt = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc) + timedelta(hours=8)
    return dt.strftime("%Y-%m-%d")


def build_product_item(
    fields: dict[str, Any],
    seller_map: dict[str, int],
    channel_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """把一行多维表格字段转成 createShipmentPlan 的 product_list 单项，校验失败抛 ValueError。"""
    store_name = _s(fields.get("店铺")).strip()
    channel_label = _s(fields.get("物流渠道")).strip()
    msku = _s(fields.get("MSKU")).strip()
    fnsku = _s(fields.get("FNSKU")).strip()
    packing_name = _s(fields.get("包装类型")).strip()
    quantity = fields.get("计划发货量")

    if not store_name:
        raise ValueError("缺少「店铺」")
    if store_name not in seller_map:
        raise ValueError(f"店铺「{store_name}」在领星找不到对应 sid（可能是新店铺，需要先同步店铺映射）")
    if not msku:
        raise ValueError("缺少 MSKU")
    if not fnsku:
        raise ValueError("缺少 FNSKU")
    if packing_name not in _PACKING_TYPE_MAP:
        raise ValueError(f"「包装类型」必须是 混装/原厂，当前值：{packing_name!r}")
    if not quantity:
        raise ValueError("缺少「计划发货量」")

    item: dict[str, Any] = {
        "sid": seller_map[store_name],
        "packing_type": _PACKING_TYPE_MAP[packing_name],
        "msku": msku,
        "fnsku": fnsku,
        "shipment_plan_quantity": int(float(quantity)),
    }

    shipment_date = _epoch_ms_to_date_str(fields.get("发货时间"))
    if shipment_date:
        item["shipment_time"] = shipment_date

    if channel_label:
        if channel_label not in channel_map:
            raise ValueError(f"物流渠道「{channel_label}」在领星找不到对应渠道（可能已停用或改名，需要重新同步渠道选项）")
        ch = channel_map[channel_label]
        item["logistics_provider_id"] = ch["provider_id"]
        item["logistics_channel_id"] = ch["channel_id"]
        if ch["method_id"] is not None:
            item["method_id"] = ch["method_id"]

    box_num = fields.get("箱数")
    if box_num:
        item["box_num"] = int(float(box_num))
    quantity_in_case = fields.get("单箱数量")
    if quantity_in_case:
        item["quantity_in_case"] = int(float(quantity_in_case))
    remark = _s(fields.get("备注")).strip()
    if remark:
        item["remark"] = remark
    purchase_plan_sn = _s(fields.get("采购计划单号")).strip()
    if purchase_plan_sn:
        item["purchase_plan_sn"] = purchase_plan_sn

    return item


# ── 主流程 ─────────────────────────────────────────────────────────────────────

async def create_shipment_plan(client: LingxingClient, product_item: dict[str, Any]) -> dict[str, Any]:
    resp = await client.post(
        "/erp/sc/routing/storage/shipment/createShipmentPlan",
        body={"product_list": [product_item]},
    )
    if not resp.ok:
        raise RuntimeError(f"code={resp.code}, {resp.message}, details={resp.error_details}")
    return resp.data or {}


async def process(dry_run: bool) -> None:
    todo = list_todo_records()
    print(f"待创建行数: {len(todo)}", file=sys.stderr)
    if not todo:
        return

    client = LingxingClient()
    try:
        seller_map, channel_map = await asyncio.gather(
            build_seller_map(client), build_channel_map(client)
        )
        print(f"店铺映射 {len(seller_map)} 个，渠道映射 {len(channel_map)} 个", file=sys.stderr)

        for row in todo:
            record_id, fields = row["record_id"], row["fields"]
            msku = _s(fields.get("MSKU"))
            try:
                item = build_product_item(fields, seller_map, channel_map)
            except ValueError as e:
                print(f"  [{msku}] 校验失败: {e}", file=sys.stderr)
                if not dry_run:
                    update_record(record_id, {"状态": STATUS_FAILED, "错误信息": str(e)})
                continue

            if dry_run:
                print(f"  [{msku}] 将提交: {item}", file=sys.stderr)
                continue

            # 先标记「创建中」再提交，脚本中途崩溃时行会卡在创建中等人工检查，不会被下一轮重复提交
            update_record(record_id, {"状态": STATUS_PROCESSING})
            try:
                data = await create_shipment_plan(client, item)
                seq = data.get("seq", "")
                order_sn_list = data.get("order_sn") or []
                order_sn = order_sn_list[0] if order_sn_list else ""
                update_record(record_id, {"状态": STATUS_DONE, "批次号": seq, "计划编号": order_sn, "错误信息": ""})
                print(f"  [{msku}] 创建成功: 批次号={seq} 计划编号={order_sn}", file=sys.stderr)
            except Exception as e:
                update_record(record_id, {"状态": STATUS_FAILED, "错误信息": str(e)})
                print(f"  [{msku}] 创建失败: {e}", file=sys.stderr)
    finally:
        await client.close()


def main() -> None:
    dry_run = "--dry-run" in sys.argv[1:]
    asyncio.run(process(dry_run))


if __name__ == "__main__":
    main()
