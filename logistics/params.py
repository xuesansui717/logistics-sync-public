from __future__ import annotations

import argparse
from typing import Any

from .config import ProviderConfig
from .utils.dates import beijing_day_range_text, beijing_day_range_ts


def build_list_params(args: argparse.Namespace, provider: ProviderConfig) -> dict[str, Any]:
    if provider.kind == "chhto":
        return build_chhto_list_params(args)
    if provider.kind == "itdida":
        return build_itdida_list_params(args)
    if provider.kind == "hengyuan":
        return build_hengyuan_list_params(args)
    if provider.kind == "jiufang":
        return build_jiufang_list_params(args)
    return build_parcelos_list_params(args)


def build_parcelos_list_params(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {
        "timeLimit": 0,
        "page": args.page,
        "pageSize": args.page_size,
        "activeTab": args.active_tab,
        "isActiveTab": args.active_tab,
        "scenes": 0,
    }
    if args.created_range:
        start, end = args.created_range.split(":", 1)
        params["created_daterange"] = beijing_day_range_ts(start, end)
    if args.delivered_range:
        start, end = args.delivered_range.split(":", 1)
        params["delivered_daterange"] = beijing_day_range_ts(start, end)
    if args.picking_range:
        start, end = args.picking_range.split(":", 1)
        params["picking_daterange"] = beijing_day_range_ts(start, end)
    if args.keywords:
        params["keywords"] = args.keywords
    if args.service:
        params["service"] = args.service
    return params


def build_chhto_list_params(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {
        "orderState": args.order_state or "",
        "hubInIds": args.hub_in_ids or "",
        "destIds": args.dest_ids or "",
        "no": args.no or "",
        "nos": args.nos or "",
        "pageSize": args.page_size,
        "currentPage": args.page,
        "sorts": args.sorts or "",
    }
    date_range = args.created_range or args.date_range
    if date_range:
        start, end = date_range.split(":", 1)
        params["startDate"], params["endDate"] = beijing_day_range_text(start, end)
    else:
        params["startDate"] = args.start_date or ""
        params["endDate"] = args.end_date or ""
    return params


def build_itdida_list_params(args: argparse.Namespace) -> dict[str, Any]:
    business_type = args.business_type
    if business_type is None:
        business_type = 0
    return {
        "page": args.page,
        "pageSize": args.page_size,
        "businessType": business_type,
        "status": args.order_state or args.status or "all",
    }


def build_hengyuan_list_params(args: argparse.Namespace) -> dict[str, Any]:
    # 珩远不支持服务端日期过滤，直接拉全量，由调用方在客户端按日期筛选
    return {
        "page": args.page,
        "limit": args.page_size,
        "search.border.status": "",
    }


def build_jiufang_list_params(args: argparse.Namespace) -> dict[str, Any]:
    """九方专线运单列表的分页和创建时间参数。"""
    params: dict[str, Any] = {
        "currentPage": args.page,
        "pageSize": args.page_size,
        "fromPlatform": True,
    }
    if args.created_range:
        start, end = args.created_range.split(":", 1)
        params["createStartTime"], params["createEndTime"] = beijing_day_range_text(start, end)
    if args.keywords:
        params["referenceNo"] = args.keywords
    if args.service:
        params["inStockChannel"] = args.service
    return params
