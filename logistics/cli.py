from __future__ import annotations

import argparse
import sys
from typing import Any

from .config import PROVIDERS, UNIFIED_FIELDS
from .detail import summarize_detail
from .errors import LogisticsApiError
from .exporters import print_json, write_csv
from .params import build_list_params
from .providers import get_provider
from .providers.chhto import format_list_response as format_chhto_list_response
from .providers.lfgjwl import extract_pagination, extract_tabs


def cmd_login(args: argparse.Namespace) -> None:
    provider = get_provider(args.provider)
    token = provider.login()
    print(token)


def cmd_list(args: argparse.Namespace) -> None:
    provider = get_provider(args.provider)
    provider.ensure_token()
    params = build_list_params(args, provider.config)
    response = provider.list_shipments(params)

    if provider.config.kind == "chhto":
        print_json(format_chhto_list_response(response, args.raw, args.preview))
        return

    rows = provider.extract_rows(response)
    if provider.config.kind == "itdida":
        output = {
            "success": response.get("success"),
            "provider": response.get("provider"),
            "page": response.get("data", {}).get("page"),
            "pageSize": response.get("data", {}).get("pageSize"),
            "businessType": response.get("data", {}).get("businessType"),
            "status": response.get("data", {}).get("status"),
            "rowCount": response.get("data", {}).get("rowCount"),
            "rows": rows if args.raw else rows[: args.preview],
        }
        print_json(output)
        return

    print_json(
        {
            "success": response.get("success"),
            "info": response.get("info"),
            "pagination": extract_pagination(response),
            "tabs": [
                {"label": item.get("label"), "key": item.get("key") or item.get("value") or item.get("name")}
                for item in extract_tabs(response)
            ],
            "rows": rows if args.raw else rows[: args.preview],
        }
    )


def cmd_compare(args: argparse.Namespace) -> None:
    provider_names = [name.strip() for name in args.providers.split(",") if name.strip()]
    results: list[dict[str, Any]] = []
    statuses = []
    for provider_name in provider_names:
        provider = get_provider(provider_name)
        try:
            provider.ensure_token()
            params = build_list_params(args, provider.config)
            response = provider.list_shipments(params)
            rows = provider.extract_rows(response)
            results.extend(provider.normalize_rows(rows, include_raw=args.include_raw))
            statuses.append({"provider": provider_name, "success": True, "rowCount": len(rows)})
        except LogisticsApiError as exc:
            statuses.append({"provider": provider_name, "success": False, "error": str(exc)})
            if args.fail_fast:
                raise

    fields = list(UNIFIED_FIELDS)
    if args.include_raw:
        fields.append("raw")
    if args.format == "csv":
        write_csv(results, fields)
        return
    print_json({"fields": fields, "providers": statuses, "rows": results})


def cmd_detail(args: argparse.Namespace) -> None:
    provider = get_provider(args.provider)
    response = provider.get_shipment_detail(args.id)
    print_json(response if args.raw else summarize_detail(response))


def add_common_list_args(parser: argparse.ArgumentParser, include_preview: bool = True) -> None:
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--page-size", type=int, default=30 if include_preview else 10)
    parser.add_argument("--active-tab", default="all")
    parser.add_argument("--created-range", help="创建时间 YYYY-MM-DD:YYYY-MM-DD")
    parser.add_argument("--date-range", help="长河 FBA 日期 YYYY-MM-DD:YYYY-MM-DD")
    parser.add_argument("--start-date", help="长河 FBA 开始时间，如 2026-06-02 00:00:00")
    parser.add_argument("--end-date", help="长河 FBA 结束时间，如 2026-06-30 23:59:59")
    parser.add_argument("--delivered-range", help="签收时间 YYYY-MM-DD:YYYY-MM-DD")
    parser.add_argument("--picking-range", help="拣货时间 YYYY-MM-DD:YYYY-MM-DD")
    parser.add_argument("--keywords", default="")
    parser.add_argument("--service", default="")
    parser.add_argument("--order-state", default="", help="长河 FBA 订单状态")
    parser.add_argument("--status", default="", help="斑马老页面状态，如 all/20/50/80/90/100")
    parser.add_argument("--business-type", type=int, help="斑马业务类型，默认 0=快递，2=专线")
    parser.add_argument("--hub-in-ids", default="", help="长河 FBA 入仓/揽收网点 ID")
    parser.add_argument("--dest-ids", default="", help="长河 FBA 目的地 ID")
    parser.add_argument("--no", default="", help="长河 FBA 单号/订单号")
    parser.add_argument("--nos", default="", help="长河 FBA 多单号")
    parser.add_argument("--sorts", default="", help="长河 FBA 排序参数")
    if include_preview:
        parser.add_argument("--preview", type=int, default=3)
        parser.add_argument("--raw", action="store_true", help="输出当前页完整 rows")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="物流商系统通用查询客户端")
    subparsers = parser.add_subparsers(dest="command", required=True)

    login_parser = subparsers.add_parser("login", help="账号密码登录并输出 token")
    login_parser.add_argument("--provider", default="lfgjwl", choices=sorted(PROVIDERS))
    login_parser.set_defaults(func=cmd_login)

    list_parser = subparsers.add_parser("list", help="查询运单列表")
    list_parser.add_argument("--provider", default="lfgjwl", choices=sorted(PROVIDERS))
    add_common_list_args(list_parser)
    list_parser.set_defaults(func=cmd_list)

    detail_parser = subparsers.add_parser("detail", help="根据列表 id 查询运单详情")
    detail_parser.add_argument("--provider", default="lfgjwl", choices=sorted(PROVIDERS))
    detail_parser.add_argument("--id", required=True)
    detail_parser.add_argument("--raw", action="store_true", help="输出接口原始 JSON")
    detail_parser.set_defaults(func=cmd_detail)

    compare_parser = subparsers.add_parser("compare", help="同时查询多个货代并输出统一字段")
    compare_parser.add_argument("--providers", default="lfgjwl,angtai,sxt,fangtuo,maichuang,chhto,zebra,hengyuan,jiufang", help="逗号分隔，如 lfgjwl,angtai,sxt,fangtuo,maichuang,chhto,zebra,hengyuan,jiufang")
    add_common_list_args(compare_parser, include_preview=False)
    compare_parser.add_argument("--format", choices=("json", "csv"), default="json")
    compare_parser.add_argument("--include-raw", action="store_true", help="附带每家原始行")
    compare_parser.add_argument("--fail-fast", action="store_true", help="任一货代失败时立即中断")
    compare_parser.set_defaults(func=cmd_compare)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
        return 0
    except LogisticsApiError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        if exc.response:
            print_json(exc.response)
        return 1
