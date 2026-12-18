from __future__ import annotations

import os
from typing import Any

from ..config import ProviderConfig
from ..errors import LogisticsApiError
from ..utils.crypto import chhto_signed_headers, encode_mix_char
from ..utils.dates import format_timestamp
from ..utils.text import clean_value, to_number
from .base import BaseProvider, remove_empty_values


class ChhtoProvider(BaseProvider):
    def login(self, username: str | None = None, password: str | None = None) -> str:
        username, password = self.require_credentials(username, password)
        body = {
            "userNo": username,
            "password": encode_mix_char(password),
            "companyNo": os.getenv("CHHTO_COMPANY_NO", ""),
            "domain": os.getenv("CHHTO_DOMAIN", self.config.app_base_url or "https://vip.chhto.com"),
        }
        response = self._request("POST", self.config.login_path, body, auth=False)
        token = response.get("body", {}).get("token")
        if not token:
            raise LogisticsApiError("登录成功但未返回 token", response)
        self.token = token
        return token

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", self.config.shipment_list_path, params, auth=True)

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        body = response.get("body")
        if isinstance(body, list):
            return body
        if isinstance(body, dict):
            rows = body.get("records") or body.get("rows") or body.get("list") or body.get("data") or body.get("result") or []
            return rows if isinstance(rows, list) else []
        return []

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        reference_no = clean_value(row.get("referenceno"))
        last_scan_ts = format_timestamp(row.get("lastScanDatetime"))
        last_remark = clean_value(row.get("lastRemark")) or clean_value(
            row.get("lastScanStatusNameAndTime") or row.get("lastScanStatusName")
        )
        if last_scan_ts and last_remark:
            latest_tracking = f"{last_scan_ts}  {last_remark}"
        else:
            latest_tracking = last_remark or last_scan_ts
        return {
            "raw_id": clean_value(row.get("id")),
            "shipment_no": clean_value(row.get("jobno")),
            "customer_no": reference_no or clean_value(row.get("fbaNo")),
            "fba_no": reference_no,
            "reference_no": reference_no,
            "carrier_tracking_no": clean_value(row.get("jobno")),
            "service_channel": clean_value(row.get("hubInName") or row.get("hubOutName") or row.get("hubInCode")),
            "status": clean_value(row.get("orderStateName")),
            "latest_tracking": latest_tracking,
            "depot": clean_value(row.get("withStation") or row.get("sdStation")),
            "warehouse_code": clean_value(row.get("reWarehouseCode")),
            "warehouse_name": clean_value(row.get("reCompany") or row.get("reName")),
            "country": clean_value(row.get("destName") or row.get("destCode")),
            "postal_code": clean_value(row.get("reZip")),
            "pieces": to_number(row.get("pcs")),
            "actual_weight": to_number(row.get("actual") or row.get("puActual") or row.get("weig")),
            "chargeable_weight": to_number(row.get("chargeableWeig") or row.get("costWeig") or row.get("puWeig")),
            "volume_cbm": to_number(row.get("puVolume") or row.get("chargeVolume") or row.get("vol")),
            "amount": to_number(row.get("unReceiptCharge")),
            "currency": clean_value(row.get("decValueCur")),
            "created_at": format_timestamp(row.get("createDatetime")),
            "received_at": format_timestamp(row.get("receiptDate")),
            "picked_at": format_timestamp(row.get("kcDatetime")),
            "expected_arrival_at": clean_value(row.get("expectedArrivalDatetime")),
            "delivered_at": "",
        }

    def normalize_rows(self, rows: list[dict[str, Any]], include_raw: bool = False) -> list[dict[str, Any]]:
        """重写以处理一行多个 FBA 号（逗号分隔）→ 拆成多行。"""
        result = []
        for row in rows:
            base = self.normalize_row(row)
            if include_raw:
                base["raw"] = row
            base = self.with_base_fields(base)
            fba = base.get("fba_no") or ""
            # 检测逗号分隔的多个 FBA 号
            fba_list = [f.strip() for f in fba.replace("，", ",").split(",") if f.strip()]
            if len(fba_list) <= 1:
                result.append(base)
            else:
                # 拆成多行，每行共享同一个跟踪单号（兜底用 jobno）
                for fba_item in fba_list:
                    item = dict(base)
                    item["fba_no"] = fba_item
                    item["customer_no"] = fba_item
                    item["reference_no"] = fba_item
                    result.append(item)
        return result

    def get_order_detail(self, manifest_id: str) -> dict[str, Any]:
        import urllib.parse as _up
        qs = _up.urlencode({"manifestId": manifest_id})
        params = {"manifestId": manifest_id}
        headers = self.form_headers(auth=False)
        headers.update({
            "locale": os.getenv("CHHTO_LOCALE", "zhCN"),
            "timeZone": os.getenv("CHHTO_TIMEZONE", "Asia/Shanghai | UTC+08:00"),
        })
        stat_id = os.getenv("CHHTO_STAT_ID")
        if stat_id:
            headers["hyeCurrentStatId"] = stat_id
        headers.update(chhto_signed_headers(params, self.token))
        base = self.config.base_url.rstrip("/")
        raw = self.http.open_with_retries("GET", f"{base}/dedicateline/order/manage/detail?{qs}", None, headers)
        import json as _json
        return _json.loads(raw.decode("utf-8"))

    def enrich_rows_with_tracking(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """从详情接口的 manifestChildList 取各箱转运单号，多个换行拼接；无则兜底 jobno。"""
        import time as _time
        for i, row in enumerate(rows):
            raw_id = row.get("raw_id", "")
            if not raw_id:
                continue
            if i > 0:
                _time.sleep(0.3)
            try:
                detail = self.get_order_detail(raw_id)
                body = detail.get("body") or {}
                # 优先从 manifestChildList 取 UPS/FedEx 格式的转运单号
                child_list = body.get("manifestChildList") or []
                nos = list(dict.fromkeys(
                    str(c["childJobno"]) for c in child_list
                    if c.get("childJobno") and str(c["childJobno"]).strip()
                ))
                # 兜底：从 receiptList.refnoChild 取
                if not nos:
                    receipt_list = body.get("receiptList") or []
                    nos = list(dict.fromkeys(
                        str(r["refnoChild"]) for r in receipt_list
                        if r.get("refnoChild") and str(r["refnoChild"]).strip()
                    ))
                # 再兜底：用顶层 refno
                if not nos and body.get("refno"):
                    nos = [str(body["refno"])]
                if nos:
                    row["carrier_tracking_no"] = "\n".join(nos)
                # 最终兜底：保留原来的 jobno，不覆盖
            except Exception:
                pass
        return rows

    def _request(self, method: str, path: str, body: dict[str, Any] | None, auth: bool) -> dict[str, Any]:
        if auth:
            self.require_token()
        body = remove_empty_values(body or {})
        headers = self.form_headers(auth=False)
        headers.update(
            {
                "locale": os.getenv("CHHTO_LOCALE", "zhCN"),
                "timeZone": os.getenv("CHHTO_TIMEZONE", "Asia/Shanghai | UTC+08:00"),
            }
        )
        stat_id = os.getenv("CHHTO_STAT_ID")
        if stat_id:
            headers["hyeCurrentStatId"] = stat_id
        headers.update(chhto_signed_headers(body, self.token if auth else None))
        response = self.form_request_json(method, path, body, headers)
        if response.get("result_code") != 0:
            raise LogisticsApiError(
                response.get("solution") or response.get("message") or "接口返回失败",
                response,
            )
        return response


def format_list_response(response: dict[str, Any], raw: bool, preview: int) -> dict[str, Any]:
    body = response.get("body")
    if isinstance(body, list):
        rows = body
    elif isinstance(body, dict):
        rows = body.get("records") or body.get("rows") or body.get("list") or body.get("data") or body.get("result") or []
        if not isinstance(rows, list):
            rows = []
    else:
        rows = []
    pagination = {}
    if isinstance(body, dict):
        pagination = {
            key: body.get(key)
            for key in ("total", "pages", "current", "currentPage", "pageSize", "size")
            if key in body
        }
    return {
        "result_code": response.get("result_code"),
        "message": response.get("message"),
        "solution": response.get("solution"),
        "pagination": pagination,
        "rows": rows if raw else rows[:preview],
    }


def create_provider(config: ProviderConfig) -> ChhtoProvider:
    return ChhtoProvider(config)
