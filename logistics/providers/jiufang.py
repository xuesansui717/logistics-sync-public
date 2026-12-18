from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

from ..config import ProviderConfig
from ..errors import LogisticsApiError
from ..utils.dates import format_timestamp
from ..utils.text import clean_value, first_match, to_number, unique_values
from .base import BaseProvider


# 九方箱号形如 FBA19ZPG1H91U000001；运单参考号漏填时，箱号是唯一
# 能还原 FBA 号的字段（2026-12-09 ZX2612CB66 / FBA19ZPG1H91 实测）。
_BOX_FBA_RE = re.compile(r"^(FBA[A-Z0-9]+?)(?:U\d+)?$", re.I)

_STATUS_LABELS = {
    2: "待提货",
    30: "已入库",
    40: "已出库",
    60: "已报关",
    70: "已放行",
    80: "待离港",
    90: "待到港",
    95: "待卸柜",
    100: "待申报",
    110: "待清关放行",
    115: "待提柜",
    120: "待到仓",
    125: "待还柜",
    130: "待转运",
    140: "待签收",
}


class JiufangProvider(BaseProvider):
    """九方通逊专线运单接口（跃志有维科技）。"""

    _PRE_LOGIN_PATH = "/sso-api/sign/login/get"
    _SUB_WAYBILL_PATH = "/prod-api/seaair/waybills/querySubWaybill"
    _WAYBILL_STATE_PATH = "/prod-api/seaair/waybills/initWaybillState"

    def _headers(self, *, auth: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "Accept-Language": "zh-CN",
            "Platform-Request-Id": "1",
            "User-Agent": self.http.policy.user_agent,
            "Origin": self.config.app_url("/"),
            "Referer": self.config.app_url(self.config.referer_path),
        }
        if auth:
            # 九方前端使用原始 access token，不添加 Bearer 前缀。
            headers["Authorization"] = self.require_token()
        return headers

    def _post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        auth: bool,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        url = self.config.url(path)
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        response = self.http.request_json(
            "POST", url, payload, self._headers(auth=auth)
        )
        code = response.get("code")
        if code not in (None, 0, "0", 200, "200"):
            raise LogisticsApiError(
                response.get("message") or response.get("msg") or "九方接口返回失败",
                response,
            )
        return response

    def login(self, username: str | None = None, password: str | None = None) -> str:
        username, password = self.require_credentials(username, password)
        prelogin = self._post(
            self._PRE_LOGIN_PATH,
            {"_allow_anonymous": True, "remember_me": True},
            auth=False,
        )
        state = (prelogin.get("data") or {}).get("state")
        if not state:
            raise LogisticsApiError("九方登录前置接口未返回 state", prelogin)
        response = self._post(
            self.config.login_path,
            {
                "username": username,
                "password": password,
                "authType": "normal",
                "state": state,
                "mobile": None,
                "otpCaptcha": None,
                "remeberMe": False,
                "flag": 1,
                "countryName": "中国",
            },
            auth=False,
        )
        token = (response.get("data") or {}).get("token")
        if not token:
            raise LogisticsApiError("九方登录成功但未返回 access token", response)
        self.token = str(token)
        return self.token

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._post(self.config.shipment_list_path, params, auth=True)

    def get_shipment_detail(self, shipment_id: str) -> dict[str, Any]:
        value = str(shipment_id)
        return self._post(
            self.config.shipment_view_path,
            {"id": value, "waybillId": value},
            auth=True,
            query={"id": value, "waybillId": value},
        )

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        rows = response.get("datas")
        if isinstance(rows, list):
            return rows
        data = response.get("data")
        if isinstance(data, dict) and isinstance(data.get("datas"), list):
            return data["datas"]
        return []

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        reference = clean_value(row.get("referenceNo"))
        fba_no = first_match(reference, r"\bFBA[A-Z0-9]+\b") or reference
        status_value = row.get("status")
        try:
            status_code = int(status_value) if status_value is not None else None
        except (TypeError, ValueError):
            status_code = None
        status = clean_value(row.get("statusName")) or _STATUS_LABELS.get(status_code, clean_value(status_value))
        service_channel = self._service_channel(row)
        tracking = self._tracking_numbers_from_row(row)
        # 九方页面的“待到港”节点对应 arrivalPortTime；estimatedArrivalTime
        # 是船期预估日，可能比页面节点早一天，不能优先写入飞书到港时间。
        expected = clean_value(
            row.get("arrivalPortTime")
            or row.get("estimatedArrivalTime")
            or row.get("estimatedDeliveryTime")
        )
        return {
            "raw_id": clean_value(row.get("id")),
            "shipment_no": clean_value(row.get("waybillNo")),
            "customer_no": fba_no,
            "fba_no": fba_no,
            "reference_no": fba_no,
            "carrier_tracking_no": tracking or clean_value(row.get("waybillNo")),
            "service_channel": service_channel,
            "status": status,
            "latest_tracking": clean_value(
                row.get("endTrajectory") or row.get("editTrackRemark") or row.get("trackRemark")
            ),
            "depot": clean_value(row.get("storageLocation")),
            "warehouse_code": first_match(
                clean_value(row.get("warehouseCode") or row.get("warehouseName")),
                r"\b[A-Z]{3,4}\d\b",
            ),
            "warehouse_name": clean_value(row.get("warehouseCompanyName") or row.get("warehouseName")),
            "country": clean_value(row.get("countryName") or row.get("destinationCountry")),
            "postal_code": clean_value(row.get("dispatchZipCode")),
            "pieces": to_number(row.get("customerTotalPackages") or row.get("serviceTotalPackages")),
            "actual_weight": to_number(row.get("customerActualWeight")),
            "chargeable_weight": to_number(row.get("customerChargedWeight")),
            "volume_cbm": to_number(row.get("customerVolume")),
            "amount": to_number(row.get("customerFee")),
            "currency": clean_value(row.get("currency")),
            "created_at": format_timestamp(row.get("cdate") or row.get("deliveryTime")),
            "received_at": format_timestamp(row.get("inStockTime")),
            "picked_at": format_timestamp(row.get("pickedUpDate") or row.get("pickUpGoodsAntipateTime")),
            "expected_arrival_at": expected,
            "delivered_at": format_timestamp(row.get("actualSignTime") or row.get("signTime")),
        }

    def enrich_rows_with_tracking(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """详情补齐多箱跟踪号，并用已完成的状态节点形成可读轨迹。"""
        for row in rows:
            raw_id = clean_value(row.get("raw_id"))
            if not raw_id:
                continue
            try:
                detail = self.get_shipment_detail(raw_id)
                data = detail.get("data") or {}
                waybill = data.get("waybill") or {}
                if isinstance(waybill, dict):
                    detail_row = self.normalize_row(waybill)
                    for key, value in detail_row.items():
                        if value not in (None, "", [], {}):
                            row[key] = value

                sub_response = self._post(
                    self._SUB_WAYBILL_PATH,
                    {"id": raw_id, "waybillId": raw_id},
                    auth=True,
                    query={"id": raw_id, "waybillId": raw_id},
                )
                sub_rows = sub_response.get("data") or []
                numbers: list[str] = []
                box_fbas: list[str] = []
                if isinstance(sub_rows, list):
                    for sub in sub_rows:
                        if isinstance(sub, dict):
                            numbers.extend(
                                value
                                for value in (
                                    sub.get("trackNumber"),
                                    sub.get("trackNumber2"),
                                    sub.get("trackNumber3"),
                                )
                                if value
                            )
                            box_match = _BOX_FBA_RE.match(
                                clean_value(sub.get("boxNo")).strip().upper()
                            )
                            if box_match:
                                box_fbas.append(box_match.group(1))
                # 九方客服偶尔只填箱号、不填运单参考号（referenceNo 为空），
                # 列表页因此拿不到 FBA，整票会在 group_by_fba 被当成“无 FBA”
                # 丢弃。这里用箱号补回唯一的 FBA；多 FBA 合单不猜，保持原样。
                recovered = unique_values(box_fbas)
                if not clean_value(row.get("fba_no")) and len(recovered) == 1:
                    row["fba_no"] = recovered[0]
                    row["customer_no"] = recovered[0]
                    row["reference_no"] = recovered[0]
                numbers = unique_values(numbers)
                if numbers:
                    row["carrier_tracking_no"] = "\n".join(numbers)
                elif not clean_value(row.get("carrier_tracking_no")):
                    row["carrier_tracking_no"] = clean_value(row.get("shipment_no"))

                state_response = self._post(
                    self._WAYBILL_STATE_PATH,
                    {"id": raw_id, "waybillId": raw_id},
                    auth=True,
                    query={"id": raw_id, "waybillId": raw_id},
                )
                states = state_response.get("data") or []
                dated_states = [
                    state
                    for state in states
                    if isinstance(state, dict)
                    and state.get("operationDateTime")
                ]
                if dated_states:
                    # 页面会把尚未完成但已有预计日期的节点（如“待到港”）
                    # 也展示为当前最新轨迹，不能只取 state=true 的节点。
                    latest = max(
                        dated_states,
                        key=lambda state: format_timestamp(state.get("operationDateTime")),
                    )
                    timestamp = format_timestamp(latest.get("operationDateTime"))
                    content = clean_value(latest.get("content"))
                    row["latest_tracking"] = f"{timestamp}  {content}" if timestamp and content else timestamp or content
                    if latest.get("state") is True and re.search(r"签收|送达|派送完成", content):
                        row["delivered_at"] = timestamp
            except Exception:
                # 详情失败时保留列表页已经拿到的字段；下一轮继续补齐。
                continue
        return rows

    @staticmethod
    def _tracking_numbers_from_row(row: dict[str, Any]) -> str:
        values = [
            row.get("trackNumber"),
            row.get("trackNumber2"),
            row.get("trackNumber3"),
            row.get("endTrackingNumber"),
        ]
        return "\n".join(unique_values(str(value) for value in values if value))

    @staticmethod
    def _service_channel(row: dict[str, Any]) -> str:
        direct = clean_value(
            row.get("inStockChannelName")
            or row.get("channelName")
            or row.get("servicesName")
            or row.get("channelRemark")
        )
        if direct:
            return direct
        remark = clean_value(row.get("sysRemark"))
        match = re.search(r"渠道：([^,，<]+)", remark)
        return match.group(1).strip() if match else ""


def create_provider(config: ProviderConfig) -> JiufangProvider:
    return JiufangProvider(config)
