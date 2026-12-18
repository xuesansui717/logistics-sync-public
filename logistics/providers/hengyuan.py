from __future__ import annotations

import json
import sys
import time
import urllib.parse
from typing import Any

from ..config import ProviderConfig
from ..errors import LogisticsApiError
from ..utils.dates import format_timestamp
from ..utils.text import clean_value, first_match, to_number
from .base import BaseProvider


# 2026-11-04 实测：运单列表偶发在完整 JSON 后追加服务端错误对象，重试
# 1-2 次即可拿到干净响应。延迟不宜过长，避免拖慢翻页。
_LIST_RETRY_DELAYS = (1.5, 3.0)


class HengyuanProvider(BaseProvider):
    """珩远货代 (szhygj.t6soft.com) — session cookie 认证。"""

    def login(self, username: str | None = None, password: str | None = None) -> str:
        username, password = self.require_credentials(username, password)
        # 先访问登录页拿 JSESSIONID
        self.http.open_with_retries("GET", self.config.url("/clogon"), None,
                                    self._headers(auth=False))
        body = urllib.parse.urlencode({
            "usertype": "client",
            "userid": username,
            "password": password,
            "logontype": "userAccount",
            "pcinfo": '{"os":"mac"}',
        }).encode()
        raw = self.http.open_with_retries(
            "POST", self.config.url("/logon/checkLogon"), body,
            self._headers(auth=False, content_type="application/x-www-form-urlencoded"),
        )
        import json as _json
        resp = _json.loads(raw.decode("utf-8"))
        if resp.get("logonStatus") != "success":
            raise LogisticsApiError(resp.get("msg", "登录失败"), resp)
        # 认证靠 session cookie。把 cookie 头作为 token 保留，便于
        # 与手动通过图形验证后导出的 HENGYUAN_TOKEN 使用同一格式。
        self.token = self._session_cookie_header()
        if not self.token:
            raise LogisticsApiError("登录成功但未返回 session cookie", resp)
        return self.token

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        body = urllib.parse.urlencode(params).encode()
        headers = self._headers(
            auth=True,
            content_type="application/x-www-form-urlencoded; charset=UTF-8",
        )
        url = self.config.url(self.config.shipment_list_path)
        attempts = len(_LIST_RETRY_DELAYS) + 1
        for attempt in range(attempts):
            raw = self.http.open_with_retries("POST", url, body, headers)
            try:
                response = _parse_list_response(
                    raw,
                    tolerate_trailing=attempt == attempts - 1,
                )
            except json.JSONDecodeError as exc:
                if attempt < attempts - 1:
                    time.sleep(_LIST_RETRY_DELAYS[attempt])
                    continue
                raise LogisticsApiError(
                    f"珩远运单列表返回不是有效 JSON: {raw[:200]!r}"
                ) from exc
            code = str(response.get("code", "")).strip()
            if code not in ("", "0"):
                # 会话过期(1001)/服务端错误等仍返回 HTTP 200，必须显式报错，
                # 否则会被翻页逻辑当成“没有更多数据”，整家货代静默漏抓。
                raise LogisticsApiError(
                    f"珩远运单列表返回错误 code={code}: "
                    f"{response.get('msg') or response}"
                )
            return response
        raise AssertionError("unreachable")

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        data = response.get("data") or []
        return data if isinstance(data, list) else []

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        import re as _re
        raw_fba = clean_value(row.get("fbanumber") or row.get("customernumber1") or "")
        # 去掉 U000001-7 这类箱号后缀，提取标准 FBA 号
        fba_no = _re.sub(r'U\d+.*$', '', raw_fba).strip() or raw_fba
        track_info = clean_value(row.get("trackoutinfo") or "")
        track_time = clean_value(row.get("trackoutdate") or row.get("Internettime") or "")
        if track_info and track_time:
            latest_tracking = f"{track_time}  {track_info}"
        else:
            latest_tracking = track_info or track_time
        return {
            "raw_id": str(row.get("pkid", "")),
            "shipment_no": clean_value(row.get("waybillnumber")),
            "customer_no": fba_no,
            "fba_no": fba_no,
            "reference_no": fba_no,
            "carrier_tracking_no": clean_value(row.get("tracknumber") or row.get("showtracknumber") or row.get("waybillnumber") or ""),
            "service_channel": clean_value(row.get("channelid")),
            "status": clean_value(row.get("status")),
            "latest_tracking": latest_tracking,
            "depot": "",
            "warehouse_code": clean_value(row.get("fbawarehousecode") or first_match(fba_no, r"\b[A-Z]{3,4}\d\b") or ""),
            "warehouse_name": clean_value(row.get("consigneename") or ""),
            "country": clean_value(row.get("countrycode", "").split("-")[0] if row.get("countrycode") else ""),
            "postal_code": clean_value(row.get("consigneezipcode") or ""),
            "pieces": to_number(row.get("number")),
            "actual_weight": to_number(row.get("inweight")),
            "chargeable_weight": to_number(row.get("inmweight")),
            "volume_cbm": to_number(row.get("square")),
            "amount": "",
            "currency": "",
            "created_at": format_timestamp(row.get("shipdate") or row.get("Internettime")),
            "received_at": format_timestamp(row.get("receiptdate")),
            "picked_at": "",
            "expected_arrival_at": "",
            "delivered_at": "",
        }

    def get_order_track(self, pkid: str) -> str:
        """拉轨迹详情页 HTML。"""
        hdrs = self._headers(
            auth=True,
            referer=f"/admin/waybill/order/orderDetail?pkid={pkid}",
        )
        hdrs["Accept"] = "text/html, */*; q=0.01"
        raw = self.http.open_with_retries(
            "GET", self.config.url(f"/admin/waybill/order/orderTrack?pkid={pkid}"), None, hdrs
        )
        return raw.decode("utf-8", errors="replace")

    def enrich_rows_with_tracking(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """从 orderTrack 页面解析多个 UPS/FedEx 跟踪单号，无则兜底原 tracknumber。"""
        import re as _re, time as _time
        for i, row in enumerate(rows):
            raw_id = row.get("raw_id", "")
            if not raw_id:
                continue
            if i > 0:
                _time.sleep(0.3)
            try:
                html = self.get_order_track(raw_id)
                # 从 tracknum= 参数提取（最准确）
                nos = list(dict.fromkeys(_re.findall(r'tracknum=([A-Za-z0-9]+)', html)))
                # 兜底：直接匹配 1Z 格式（UPS）
                if not nos:
                    nos = list(dict.fromkeys(_re.findall(r'\b1Z[A-Z0-9]{16}\b', html)))
                if nos:
                    row["carrier_tracking_no"] = "\n".join(nos)
                # 最终兜底：保留原 tracknumber 不覆盖
            except Exception:
                pass
        return rows

    def _headers(self, auth: bool = False, content_type: str = "application/json",
                 referer: str = "/admin/waybill/order/tabList") -> dict[str, str]:
        headers = {
            "Content-Type": content_type,
            "Referer": self.config.url(referer),
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        }
        if auth and self.token:
            # HENGYUAN_TOKEN 存完整 Cookie 头；兼容旧的纯 JSESSIONID 值。
            headers["Cookie"] = (
                self.token if "=" in self.token else f"JSESSIONID={self.token}"
            )
        return headers

    def _session_cookie_header(self) -> str:
        return "; ".join(
            f"{cookie.name}={cookie.value}" for cookie in self.http.cookies
        )


def _parse_list_response(
    raw: bytes,
    *,
    tolerate_trailing: bool = False,
) -> dict[str, Any]:
    """解析珩远运单列表响应；偶发在完整 JSON 后追加服务端错误对象。

    2026-11-04 实测：正常第一页 39021 字节，尾部被追加了
    ``{"msg":"java.io.EOFException: 客户端中止连接。",...,"code":500}``，
    导致 json.loads 报 Extra data。调用方先重试；重试耗尽后保留第一段
    有效文档并打印尾部内容，避免整家货代漏抓。
    """
    text = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        if not tolerate_trailing:
            raise
        stripped = text.lstrip("\ufeff\r\n\t ")
        document, end = json.JSONDecoder().raw_decode(stripped)
        if not isinstance(document, dict):
            raise
        trailing = stripped[end:].strip()
        if trailing:
            print(
                "[hengyuan] 运单列表响应尾部附带错误信息（已忽略）: "
                f"{trailing[:200]}",
                file=sys.stderr,
            )
        parsed = document
    if not isinstance(parsed, dict):
        raise LogisticsApiError(f"珩远运单列表返回结构不正确: {text[:200]!r}")
    return parsed


def create_provider(config: ProviderConfig) -> HengyuanProvider:
    return HengyuanProvider(config)
