from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

from ..config import ProviderConfig
from ..errors import LogisticsApiError
from ..utils.dates import format_timestamp
from ..utils.text import (
    clean_value,
    extract_tracking_number,
    first_match,
    first_value,
    html_lines,
    html_text,
    split_amount_currency,
    to_number,
    unique_values,
)
from .base import BaseProvider


def extract_detail_tracking_numbers(detail: dict[str, Any]) -> list[str]:
    """兼容 WOS 详情中新旧两种多箱跟踪号结构。"""
    data = detail.get("data", {})
    text = json.dumps(data, ensure_ascii=False)
    numbers: list[str] = [
        urllib.parse.unquote(value)
        for value in re.findall(
            r"tracknum(?:bers)?=([A-Za-z0-9-]+)",
            text,
            re.I,
        )
    ]

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key.lower() in {
                    "outer_carrier",
                    "outer_carrier_code",
                    "carrier_tracking_no",
                    "tracking_no",
                    "tracking_number",
                } and not isinstance(child, (dict, list)):
                    extracted = extract_tracking_number(child)
                    if extracted:
                        numbers.extend(extracted.splitlines())
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(data)
    return unique_values(numbers)


class LfgjwlProvider(BaseProvider):
    def login(self, username: str | None = None, password: str | None = None) -> str:
        username, password = self.require_credentials(username, password)
        response = self.post_json(self.config.login_path, {"username": username, "password": password}, auth=False)
        token = response.get("data", {}).get("token")
        if not token:
            raise LogisticsApiError("登录成功但未返回 token", response)
        self.token = token
        return token

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.post_json(self.config.shipment_list_path, params)

    def get_shipment_detail(self, shipment_id: str) -> dict[str, Any]:
        query = urllib.parse.urlencode({"id": shipment_id})
        return self.get_json(f"{self.config.shipment_view_path}?{query}")

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        return extract_shipment_rows(response)

    def _fill_latest_tracking_from_traces(self, row: dict[str, Any]) -> None:
        """部分租户（如深鑫通）列表接口的 last_tracking 恒为空，轨迹在
        /shipment/view_tracking 接口里；取事件流最新一条补回 latest_tracking。"""
        raw_id = row.get("raw_id", "")
        if not raw_id:
            return
        try:
            query = urllib.parse.urlencode({"id": raw_id})
            response = self.get_json(f"{self.config.shipment_view_path}_tracking?{query}")
            for event in response.get("data") or []:
                title = clean_value(event.get("title"))
                info = clean_value(event.get("info"))
                if title and info:
                    row["latest_tracking"] = f"{title} {info}"
                    return
        except Exception:
            # 轨迹接口失败不置 enrich 失败标记，仅保持空轨迹
            pass

    def enrich_rows_with_tracking(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """为已归一化的行补充详情里的全部跟踪单号（各箱子独立跟踪号），换行拼接。并发请求加速。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def fetch(row: dict[str, Any]) -> None:
            raw_id = row.get("raw_id", "")
            if not raw_id:
                return
            try:
                detail = self.get_shipment_detail(raw_id)
                numbers = extract_detail_tracking_numbers(detail)
                if numbers:
                    row["carrier_tracking_no"] = "\n".join(dict.fromkeys(numbers))
            except Exception:
                # 详情失败时列表页只有粗粒度状态/系统单号，标记后由飞书同步
                # 跳过 D/F/H，避免把历史真实箱号覆盖成系统单号。
                row["_tracking_enrich_failed"] = True
            if not row.get("latest_tracking"):
                self._fill_latest_tracking_from_traces(row)

        valid = [r for r in rows if r.get("raw_id")]
        with ThreadPoolExecutor(max_workers=5) as ex:
            futures = {ex.submit(fetch, r): r for r in valid}
            for f in as_completed(futures):
                pass
        return rows

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        shipment_lines = html_lines(row.get("shipment_id"))
        country_lines = html_lines(row.get("to_address_country"))
        latest_tracking = " | ".join(html_lines(row.get("last_tracking")))
        declaration_value, currency = split_amount_currency(row.get("declaration_value"))
        fba_no = first_match(" ".join(shipment_lines), r"\bFBA[A-Z0-9]+\b")
        warehouse_name = html_text(row.get("to_address_name"))
        # 方拓等提供独立仓号字段 to_warehouse_code；其余家从 name 正则抠取
        warehouse_code = clean_value(row.get("to_warehouse_code")) or first_match(
            warehouse_name, r"\b[A-Z]{3,4}\d\b"
        )
        return {
            "raw_id": clean_value(row.get("id")),
            "shipment_no": clean_value(row.get("shipment_number") or first_value(shipment_lines)),
            "customer_no": fba_no,
            "fba_no": fba_no,
            "reference_no": fba_no,
            # 承运商号优先；列表还没返回真实尾程号时先用货代系统单号兜底，
            # 详情 enrich 成功后会用全部箱件跟踪号覆盖。
            "carrier_tracking_no": (
                extract_tracking_number(row.get("outer_carrier"))
                or clean_value(row.get("shipment_number") or first_value(shipment_lines))
            ),
            "service_channel": clean_value(row.get("service")),
            "status": "",
            "latest_tracking": latest_tracking,
            "depot": clean_value(row.get("depot_id")),
            "warehouse_code": warehouse_code,
            "warehouse_name": warehouse_name,
            "country": first_value(country_lines),
            "postal_code": country_lines[1] if len(country_lines) > 1 else "",
            "pieces": "",
            "actual_weight": to_number(row.get("actual_weight")),
            "chargeable_weight": to_number(row.get("chargeable_weight")),
            "volume_cbm": "",
            "amount": to_number(row.get("sell_charge_amount")),
            "currency": currency or ("USD" if declaration_value else ""),
            "created_at": format_timestamp(row.get("created")),
            "received_at": "",
            "picked_at": format_timestamp(row.get("picking_time")),
            "expected_arrival_at": clean_value(row.get("expected_arrived_time")),
            "delivered_at": format_timestamp(row.get("delivered_time")),
        }


def extract_shipment_table(response: dict[str, Any]) -> dict[str, Any]:
    return response.get("data", {}).get("components", {}).get("gridView", {}).get("table", {})


def extract_shipment_rows(response: dict[str, Any]) -> list[dict[str, Any]]:
    table = extract_shipment_table(response)
    return table.get("dataSource") or []


def extract_pagination(response: dict[str, Any]) -> dict[str, Any]:
    table = extract_shipment_table(response)
    return table.get("pagination") or {}


def extract_tabs(response: dict[str, Any]) -> list[dict[str, Any]]:
    tabs = response.get("data", {}).get("components", {}).get("gridView", {}).get("tabs", {}).get("items")
    return tabs or []


def create_provider(config: ProviderConfig) -> LfgjwlProvider:
    return LfgjwlProvider(config)
