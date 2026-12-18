#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
领星 FBA 货件列表 → 飞书多维表格同步

读取多维表格里已有的 FBA 号，反查领星货件详情，回填 5 个字段：
货件状态 / 开始送达时间 / 结束送达时间 / 领星跟踪编号 / 收发差异。
不新增记录，只更新表里已存在 FBA 号对应的行。

用法:
    python3 sync_fba_shipments_to_base.py            # 正式写入
    python3 sync_fba_shipments_to_base.py --dry-run  # 只打印统计，不写入
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests as _req

from lingxing_sdk import LingxingClient

# ── 配置 ──────────────────────────────────────────────────────────────────────

FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
FBA_BASE_TOKEN = os.getenv("FBA_SHIPMENT_BASE_TOKEN", "YOUR4a5d4b0071f1a86be7232fe")
FBA_TABLE_ID = os.getenv("FBA_SHIPMENT_TABLE_ID", "tblffc2209e312b5")

FIELD_FBA_NO = "FBA号"
FIELD_STATUS = "货件状态"
FIELD_START = "开始送达时间"
FIELD_END = "结束送达时间"
FIELD_TRACKING = "领星跟踪编号"
FIELD_SHIPMENT_DIFFERENCE = "收发差异"

_LX_QUERY_DATE_RANGE = ("2020-01-01", "2030-01-01")  # 传 shipment_id 精确查询时不受日期过滤影响，固定宽范围即可
_LX_SHIPMENT_ID_MAX_LEN = 950  # shipment_id 参数实测按拼接后字符串长度限制（约1000上限），留余量按长度分块而非按个数
_BASE_PAGE_SIZE = 500
_BASE_BATCH_UPDATE_CHUNK = 200  # bitable batch_update 单批最多 200 条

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


def _feishu_request(method: str, url: str, *, retries: int = 4, timeout: int = 30, **kwargs) -> dict[str, Any]:
    """带重试的飞书请求；容忍读超时/限流/空响应，退避后重试，token 失效自动刷新。"""
    last_err = ""
    for attempt in range(retries):
        try:
            r = _req.request(method, url, headers=_fheaders(), timeout=timeout, **kwargs)
            try:
                resp = r.json()
            except ValueError:
                last_err = f"非JSON响应 HTTP {r.status_code}: {r.text[:200]!r}"
                resp = {}
            code = resp.get("code")
            if code == 0:
                return resp
            if code in (99991663, 99991661):  # token 失效 → 强制刷新后重试
                _token_cache["token"] = ""
            last_err = f"code={code} {resp.get('msg', '')}".strip() or last_err
        except _req.RequestException as exc:
            last_err = f"请求异常: {exc}"
        if attempt < retries - 1:
            time.sleep(min(0.8 * (2 ** attempt), 8.0))
    raise RuntimeError(f"飞书请求失败（重试 {retries} 次）: {last_err}")


def _bitable_records_url(suffix: str = "") -> str:
    return f"{_FEISHU_BASE}/bitable/v1/apps/{FBA_BASE_TOKEN}/tables/{FBA_TABLE_ID}/records{suffix}"


def list_all_records() -> dict[str, str]:
    """返回 FBA号 → record_id 映射，翻页读取全表。"""
    mapping: dict[str, str] = {}
    page_token = None
    while True:
        params: dict[str, Any] = {"page_size": _BASE_PAGE_SIZE}
        if page_token:
            params["page_token"] = page_token
        resp = _feishu_request("GET", _bitable_records_url(), params=params, timeout=30)
        data = resp.get("data", {})
        for item in data.get("items", []):
            fba = item.get("fields", {}).get(FIELD_FBA_NO)
            if isinstance(fba, list):  # text 字段有时以 [{"text":...}] 形式返回
                fba = "".join(seg.get("text", "") for seg in fba if isinstance(seg, dict))
            fba = (fba or "").strip()
            if fba:
                mapping[fba] = item["record_id"]
        print(f"   已读取 {len(mapping)} 条", file=sys.stderr)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
    return mapping


def batch_update_records(record_patches: list[tuple[str, dict[str, Any]]]) -> int:
    if not record_patches:
        return 0
    updated = 0
    for i in range(0, len(record_patches), _BASE_BATCH_UPDATE_CHUNK):
        chunk = record_patches[i:i + _BASE_BATCH_UPDATE_CHUNK]
        body = {"records": [{"record_id": rid, "fields": fields} for rid, fields in chunk]}
        _feishu_request("POST", _bitable_records_url("/batch_update"), json=body, timeout=30)
        updated += len(chunk)
    return updated


# ── 值处理工具 ─────────────────────────────────────────────────────────────────

def _s(v: Any) -> str:
    return "" if v is None else str(v)


def _to_epoch_ms(date_str: str) -> int | None:
    """'2026-08-16' → 北京时间当天 00:00 的 epoch 毫秒"""
    date_str = _s(date_str).strip()[:10]
    if not date_str:
        return None
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone(timedelta(hours=8)))
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _tracking_numbers(row: dict[str, Any]) -> str:
    """跟踪编号：小包裹货件从 tracking_number_list 按箱去重取号；LTL 汽运零担无该字段，回退 PRO/BOL 号。"""
    numbers: list[str] = []
    seen: set[str] = set()
    for box in row.get("tracking_number_list") or []:
        num = _s(box.get("tracking_number")).strip()
        if num and num not in seen:
            seen.add(num)
            numbers.append(num)
    if numbers:
        return "\n".join(numbers)
    return _s(row.get("freight_bill_number")).strip() or _s(row.get("bill_of_lading_number")).strip()


def _quantity(value: Any) -> float:
    """将领星数量字段转成可计算的数字，空值按 0 处理。"""
    if value in (None, ""):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _shipment_difference(row: dict[str, Any]) -> int | float | None:
    """汇总领星明细中的收发差异：发货总数 - 收货总数。

    ``item_list`` 是 shipmentList 返回的货件商品明细。接口异常时不返回
    字段，保留飞书中已有的值，避免一次不完整响应把差异覆盖成 0。
    """
    items = row.get("item_list")
    if not isinstance(items, list):
        return None
    shipped = sum(_quantity(item.get("quantity_shipped")) for item in items if isinstance(item, dict))
    received = sum(_quantity(item.get("quantity_received")) for item in items if isinstance(item, dict))
    difference = shipped - received
    return int(difference) if difference.is_integer() else difference


# ── 领星 API 抓取 ──────────────────────────────────────────────────────────────

async def _fetch_all_sids(client: LingxingClient) -> list[str]:
    resp = await client.get("/erp/sc/data/seller/lists")
    if not resp.ok:
        raise RuntimeError(f"获取店铺列表失败: code={resp.code}, {resp.message}")
    return [str(s["sid"]) for s in (resp.data or [])]


def _chunk_by_length(ids: list[str], max_len: int) -> list[list[str]]:
    """按拼接后字符串长度分块（领星 shipment_id 参数按总字符数限制，不是按个数）。"""
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for sid in ids:
        added_len = len(sid) + (1 if current else 0)  # 逗号分隔符
        if current and current_len + added_len > max_len:
            chunks.append(current)
            current, current_len = [], 0
            added_len = len(sid)
        current.append(sid)
        current_len += added_len
    if current:
        chunks.append(current)
    return chunks


async def fetch_shipments_by_ids(client: LingxingClient, sids: list[str], shipment_ids: list[str], on_rows) -> int:
    """按 shipment_id 分块查询领星，每查完一个 chunk 立即回调 on_rows(rows)，不在内存累积原始行。

    流式处理避免把 7000+ 条含 tracking_number_list 的原始行全攒内存里（历史 OOM 根因）。
    返回累计命中的行数。
    """
    chunks = _chunk_by_length(shipment_ids, _LX_SHIPMENT_ID_MAX_LEN)
    total = len(shipment_ids)
    done = 0
    hit = 0
    for chunk in chunks:
        body = {
            "sid": ",".join(sids),
            "start_date": _LX_QUERY_DATE_RANGE[0],
            "end_date": _LX_QUERY_DATE_RANGE[1],
            "offset": 0,
            "length": len(chunk),
            "shipment_id": ",".join(chunk),
        }
        resp = await client.post("/erp/sc/data/fba_report/shipmentList", body=body)
        if not resp.ok:
            raise RuntimeError(f"查询领星货件失败: code={resp.code}, {resp.message}")
        rows = (resp.data or {}).get("list") or []
        hit += on_rows(rows)  # 回调转 patch 并按批写回，原始 rows 用完即弃
        done += len(chunk)
        print(f"   已查询 {done}/{total}，命中 {hit}", file=sys.stderr)
    return hit


# ── 主流程 ─────────────────────────────────────────────────────────────────────

def build_patch(row: dict[str, Any]) -> dict[str, Any]:
    patch = {
        FIELD_STATUS: _s(row.get("shipment_status")).strip(),
        FIELD_START: _to_epoch_ms(row.get("sta_delivery_start_date")),
        FIELD_END: _to_epoch_ms(row.get("sta_delivery_end_date")),
        FIELD_TRACKING: _tracking_numbers(row),
    }
    difference = _shipment_difference(row)
    if difference is not None:
        patch[FIELD_SHIPMENT_DIFFERENCE] = difference
    return patch


def sync(dry_run: bool) -> None:
    print(f"\n开始同步 领星FBA货件 → 飞书多维表格  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", file=sys.stderr)

    print("读取多维表格现有 FBA 号...", file=sys.stderr)
    fba_to_record = list_all_records()
    total_fba = len(fba_to_record)
    print(f"表中共 {total_fba} 个 FBA 号", file=sys.stderr)

    # 流式：每查回一个 chunk 立即转 5 字段 patch，攒够一批写回飞书并释放，避免全量原始行驻留内存
    pending: list[tuple[str, dict[str, Any]]] = []
    dry_samples: list[tuple[str, dict[str, Any]]] = []
    stats = {"matched": 0, "updated": 0}

    def _flush(force: bool = False) -> None:
        if dry_run:
            return
        if force or len(pending) >= _BASE_BATCH_UPDATE_CHUNK:
            stats["updated"] += batch_update_records(pending)
            pending.clear()

    def on_rows(rows: list[dict[str, Any]]) -> int:
        hit = 0
        for row in rows:
            fba = _s(row.get("shipment_id")).strip()
            if not fba:
                continue
            record_id = fba_to_record.get(fba)
            if not record_id:
                continue
            hit += 1
            stats["matched"] += 1
            patch = build_patch(row)
            if dry_run:
                if len(dry_samples) < 5:
                    dry_samples.append((record_id, patch))
            else:
                pending.append((record_id, patch))
                _flush()
        return hit

    async def _run():
        client = LingxingClient()
        try:
            sids = await _fetch_all_sids(client)
            print(f"共 {len(sids)} 个店铺", file=sys.stderr)
            return await fetch_shipments_by_ids(client, sids, list(fba_to_record.keys()), on_rows)
        finally:
            await client.close()

    asyncio.run(_run())
    _flush(force=True)

    matched = stats["matched"]
    print(f"领星命中 {matched}/{total_fba} 个 FBA 号", file=sys.stderr)
    unmatched = total_fba - matched
    if unmatched:
        print(f"未命中（领星查不到）{unmatched} 个，跳过不改动", file=sys.stderr)

    if dry_run:
        import json
        for record_id, fields in dry_samples:
            print(json.dumps({"record_id": record_id, "fields": fields}, ensure_ascii=False), file=sys.stderr)
        print(f"dry-run，共 {matched} 条待更新", file=sys.stderr)
        return

    print(f"完成: 更新 {stats['updated']} 条", file=sys.stderr)


def main() -> None:
    dry_run = "--dry-run" in sys.argv[1:]
    sync(dry_run)


if __name__ == "__main__":
    main()
