from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

from ..config import ProviderConfig
from ..errors import LogisticsApiError
from ..utils.text import (
    clean_value,
    first_match,
    is_confirmed_delivery_description,
    strip_html,
    to_number,
)
from .base import BaseProvider, remove_empty_values


_TS_RE = re.compile(r"\d{2,4}[-/]\d{1,2}[-/]\d{1,2}")

def _has_timestamp(text: str) -> bool:
    return bool(_TS_RE.search(text))


def _extract_vs(xml: str) -> str | None:
    m = re.search(r'<update id="j_id__v_0:javax\.faces\.ViewState:1"><!\[CDATA\[([^\]]+)\]\]></update>', xml)
    return m.group(1) if m else None


def _east_panel_content(xml: str) -> str | None:
    panel = re.search(r'<update id="eastPanel"><!\[CDATA\[(.*?)\]\]></update>', xml, re.S)
    return panel.group(1) if panel else None


def _normalize_customer_no(value: Any) -> str:
    return re.sub(r"\s+", "", clean_value(value)).upper()


def _extract_customer_order_number(content: str) -> str:
    """从 Unit details 汇总区提取 Customer order number（与列表页客户单号对应）。"""
    match = re.search(
        r'Customer order number[^<]*</label>\s*([^<]+)',
        content,
        re.I,
    )
    if match:
        return clean_value(html.unescape(match.group(1)))
    text = strip_html(html.unescape(content))
    match = re.search(r'Customer order number\s*[：:]\s*([^\s<]+)', text, re.I)
    return clean_value(match.group(1)) if match else ""


def _unit_tracking_column_indexes(content: str) -> tuple[int, int]:
    """按表头定位单件转单号 / 系统内部单号列；表头缺失时回退旧列号 12/13。"""
    headers = []
    for match in re.finditer(r'<th\b[^>]*>(.*?)</th>', content, re.S):
        text = strip_html(html.unescape(match.group(1)))
        headers.append(re.sub(r"\s+", " ", text).strip().lower())
    real_idx = next(
        (i for i, h in enumerate(headers) if "single piece transfer order number" in h),
        12,
    )
    system_idx = next(
        (i for i, h in enumerate(headers) if "tracking number created by system" in h),
        13,
    )
    return real_idx, system_idx


def parse_unit_details(xml: str) -> dict[str, Any]:
    """解析 Unit details 面板：客户单号 + 单件跟踪号。

    真实单件转单号（Single piece transfer order number）优先；新单在货代
    分配真实单号前该列为空，此时回退到系统内部单号（Tracking number
    created by system），避免跟踪号整列为空。
    """
    content = _east_panel_content(xml)
    if content is None:
        return {"present": False, "customer_no": "", "piece_tracking_nos": []}
    customer_no = _extract_customer_order_number(content)
    real_idx, system_idx = _unit_tracking_column_indexes(content)
    max_idx = max(real_idx, system_idx)
    real_nums: list[str] = []
    system_nums: list[str] = []
    for rh in re.findall(r'<tr[^>]*>(.*?)</tr>', content, re.S):
        cells = [
            clean_value(re.sub(r'<[^>]+>', '', cell))
            for cell in re.findall(r'<td[^>]*>(.*?)</td>', rh, re.S)
        ]
        if len(cells) <= max_idx:
            continue
        real = cells[real_idx]
        if real and real not in real_nums:
            real_nums.append(real)
        system = cells[system_idx]
        if system and system not in system_nums:
            system_nums.append(system)
    return {
        "present": True,
        "customer_no": customer_no,
        "piece_tracking_nos": real_nums or system_nums,
    }


def parse_tracking_entries(xml: str) -> list[tuple[str, str]]:
    """从 eastPanel tabChange 响应里提取轨迹条目，返回 [(datetime_str, desc), ...]，最新在前。"""
    content = _east_panel_content(xml)
    if content is None:
        return []
    tracks = re.search(r'<div id="tracks"[^>]*>(.*?)<div id="files"', content, re.S)
    if not tracks:
        return []

    entries: list[tuple[str, str]] = []
    for row_m in re.finditer(r'<tr\b[^>]*>(.*?)</tr>', tracks.group(1), re.S):
        cells = [re.sub(r'<[^>]+>', '', c).strip()
                 for c in re.findall(r'<td[^>]*>(.*?)</td>', row_m.group(1), re.S)]
        # 列顺序：[checkbox?] | 序号 | 日期 | 描述 | 地点 | ...
        # 找第一个看起来像日期的列（含 "-" 或 "/" 的 10+ 字符）
        date_idx = next((i for i, c in enumerate(cells) if len(c) >= 10 and ('-' in c or '/' in c) and re.match(r'\d', c)), None)
        if date_idx is None or date_idx + 1 >= len(cells):
            continue
        date_raw = cells[date_idx]
        desc_raw = cells[date_idx + 1]
        if not date_raw or not desc_raw:
            continue
        # 详情页日期是 YYYY-MM-DD，统一成 YYYY/MM/DD
        entries.append((date_raw[:10].replace("-", "/") + date_raw[10:], desc_raw))
    return entries


class ZebraProvider(BaseProvider):
    def __init__(self, config: ProviderConfig, token: str | None = None):
        super().__init__(config, token)
        self._view_state: str = ""
        self._ajax_headers: dict[str, str] = {}
        self._last_target_path: str = "/keHuCaoZuo.xhtml"
        self._last_pagination_body: dict[str, str] = {}

    def login(self, username: str | None = None, password: str | None = None) -> str:
        username, password = self.require_credentials(username, password)
        response = self._request_json("POST", self.config.login_path, {"username": username, "password": password}, auth=False)
        token = response.get("data")
        if not token:
            raise LogisticsApiError("登录成功但未返回 token", response)
        self.token = token
        return token

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        token = self._ensure_token()
        business_type = str(params.get("businessType") if params.get("businessType") is not None else 0)
        status = str(params.get("status") or "")
        page = max(int(params.get("page") or 1), 1)
        page_size = max(int(params.get("pageSize") or 30), 1)

        query: dict[str, str] = {}
        if business_type:
            query["businessType"] = business_type
        if status and status != "all":
            query["status"] = status
        target_path = "/keHuCaoZuo.xhtml"
        if query:
            target_path = f"{target_path}?{urllib.parse.urlencode(query)}"
        self._last_target_path = target_path

        redirect_query = urllib.parse.urlencode({"access_token": token, "url": target_path})
        self.http.open_with_retries("GET", self.config.url(f"/zhanghao/redirect.xhtml?{redirect_query}"), None, self._headers(auth=False))
        page_raw = self.http.open_with_retries("GET", self.config.url(target_path), None, self._headers(auth=False, referer="/zhanghao/redirect.xhtml"))
        page_html = page_raw.decode("utf-8", errors="replace")
        self._view_state = extract_view_state(page_html)
        self._ajax_headers = self._headers(auth=False, referer=target_path, accept="application/xml, text/xml, */*; q=0.01")
        self._ajax_headers["Faces-Request"] = "partial/ajax"
        self._ajax_headers["X-Requested-With"] = "XMLHttpRequest"

        first = (page - 1) * page_size
        body = {
            "javax.faces.partial.ajax": "true",
            "javax.faces.source": "centerForm:centerTable",
            "javax.faces.partial.execute": "centerForm:centerTable",
            "javax.faces.partial.render": "centerForm:centerTable",
            "centerForm:centerTable": "centerForm:centerTable",
            "centerForm:centerTable_pagination": "true",
            "centerForm:centerTable_first": str(first),
            "centerForm:centerTable_rows": str(page_size),
            "centerForm:centerTable_skipChildren": "true",
            "centerForm:centerTable_encodeFeature": "true",
            "centerForm": "centerForm",
            "centerForm_SUBMIT": "1",
            "centerForm:centerTable_checkbox": "on",
            "javax.faces.ViewState": self._view_state,
        }
        payload = urllib.parse.urlencode(body).encode("utf-8")
        raw = self.http.open_with_retries("POST", self.config.url("/keHuCaoZuo.xhtml"), payload, self._ajax_headers)
        xml = raw.decode("utf-8", errors="replace")
        vs = _extract_vs(xml)
        if vs:
            self._view_state = vs
        # 保存分页 body（不含 ViewState），供 _refresh_vs 重新翻到当前页
        self._last_pagination_body = {k: v for k, v in body.items() if k != "javax.faces.ViewState"}
        rows = parse_table_rows(xml)
        return {
            "success": True,
            "provider": self.name,
            "data": {
                "page": page, "pageSize": page_size,
                "businessType": business_type, "status": status or "all",
                "rows": rows, "rowCount": len(rows),
            },
        }

    def _ensure_vs(self) -> str:
        """返回有效的 ViewState"""
        return self._view_state

    def _refresh_vs(self) -> None:
        """重新加载列表页并翻回当前分页，刷新过期的 ViewState。"""
        target_path = self._last_target_path
        page_raw = self.http.open_with_retries("GET", self.config.url(target_path), None, self._headers(auth=False, referer="/zhanghao/redirect.xhtml"))
        page_html = page_raw.decode("utf-8", errors="replace")
        self._view_state = extract_view_state(page_html)
        self._ajax_headers = self._headers(auth=False, referer=target_path, accept="application/xml, text/xml, */*; q=0.01")
        self._ajax_headers["Faces-Request"] = "partial/ajax"
        self._ajax_headers["X-Requested-With"] = "XMLHttpRequest"
        # 重新翻到当前页，让 row_id 在视图里可见
        if self._last_pagination_body:
            body = {**self._last_pagination_body, "javax.faces.ViewState": self._view_state}
            raw = self.http.open_with_retries("POST", self.config.url("/keHuCaoZuo.xhtml"),
                                              urllib.parse.urlencode(body).encode(), self._ajax_headers)
            xml = raw.decode("utf-8", errors="replace")
            vs = _extract_vs(xml)
            if vs:
                self._view_state = vs

    def _row_select_body(self, row_id: str) -> dict[str, str]:
        """构造 rowDblselect AJAX 请求体。

        2026-12-16 斑马新版前端双击行时，浏览器会先单击选中该行把 row_id
        写入隐藏域 centerForm:centerTable_selection，再发送 rowDblselect；
        只传 instantSelectedRowKey 时服务端首次生效、后续不再切换选中行。
        这里按浏览器实际请求同时带上隐藏域选择值，且不再发送旧版
        selectedRowKeys / partial.render 参数。
        """
        return {
            "javax.faces.partial.ajax": "true",
            "javax.faces.source": "centerForm:centerTable",
            "javax.faces.partial.execute": "centerForm:centerTable",
            "javax.faces.behavior.event": "rowDblselect",
            "javax.faces.partial.event": "rowDblselect",
            "centerForm:centerTable_instantSelectedRowKey": row_id,
            "centerForm:centerTable_selection": row_id,
            "centerForm:centerTable_checkbox": "on",
            "centerForm:centerTable_scrollState": "0,0",
            "centerForm": "centerForm",
            "centerForm_SUBMIT": "1",
        }

    def get_full_detail(
        self,
        row_id: str,
        expected_customer_no: str | None = None,
    ) -> dict[str, Any]:
        """一次调用获取单件跟踪号 + 轨迹条目（4次AJAX）。"""
        if not self._view_state or not self._ajax_headers:
            raise LogisticsApiError("请先调用 list_shipments 初始化会话状态")

        def _api(body: dict) -> str:
            body["javax.faces.ViewState"] = self._view_state
            raw = self.http.open_with_retries("POST", self.config.url("/keHuCaoZuo.xhtml"),
                                              urllib.parse.urlencode(body).encode(), self._ajax_headers)
            xml = raw.decode("utf-8", errors="replace")
            nvs = _extract_vs(xml)
            if nvs:
                self._view_state = nvs
            return xml

        def _tab(n: int) -> str:
            ids = ["jiBenTab", "j_id_az_0_4_0_1", "j_id_az_0_4_0_2",
                   "j_id_az_0_4_0_3", "tracks", "j_id_az_0_4_0_5"]
            return _api({
                "javax.faces.partial.ajax": "true", "javax.faces.source": "eastPanel",
                "javax.faces.partial.execute": "eastPanel", "javax.faces.partial.render": "eastPanel",
                "javax.faces.behavior.event": "tabChange", "javax.faces.partial.event": "tabChange",
                "eastPanel_newTab": f"eastPanel:{ids[n]}" if n < len(ids) else f"eastPanel:{n}",
                "eastPanel_tabindex": str(n), "eastPanel_activeIndex": str(n),
            })

        def _row_select() -> str:
            return _api(self._row_select_body(row_id))

        def _check_east(xml: str) -> None:
            """eastPanel 为空说明 ViewState 已失效，主动抛异常触发重试。"""
            if '<update id="eastPanel"' not in xml:
                raise LogisticsApiError("eastPanel 响应为空，ViewState 失效")

        # 1. 先取 Unit details 并校验归属，防止选行未生效时把上一行数据当成功
        _row_select()
        xml_unit = _tab(1)
        _check_east(xml_unit)
        unit = parse_unit_details(xml_unit)
        actual_customer_no = clean_value(unit.get("customer_no"))
        if expected_customer_no:
            if (
                not actual_customer_no
                or _normalize_customer_no(actual_customer_no)
                != _normalize_customer_no(expected_customer_no)
            ):
                raise LogisticsApiError(
                    "斑马详情行不匹配: "
                    f"期望 {expected_customer_no}, 实际 {actual_customer_no or '空'}"
                )

        # 2. 再次选择同一行 + tab4 = 轨迹（此时选中行已由步骤 1 校验）
        _row_select()
        xml_traj = _tab(4)
        _check_east(xml_traj)

        return {
            "entries": parse_tracking_entries(xml_traj),
            "piece_tracking_nos": unit.get("piece_tracking_nos", []),
            "customer_no": actual_customer_no,
        }

    def _parse_piece_tracking(self, xml: str) -> list[str]:
        """兼容旧调用：返回 Unit details 提取到的单件跟踪号。"""
        return parse_unit_details(xml).get("piece_tracking_nos", [])

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        rows = response.get("data", {}).get("rows") or []
        return rows if isinstance(rows, list) else []

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        customer_no = clean_value(row.get("keHuDanHao"))
        tracking_no = clean_value(row.get("zhuanDanHao") or row.get("seventeenNo"))
        raw_tracking = clean_value(row.get("clientZuiXinGuiJi"))
        received_at = clean_value(row.get("shouHuoShiJian"))

        latest_tracking = raw_tracking

        return {
            "raw_id": clean_value(row.get("id")),
            "shipment_no": tracking_no,
            "customer_no": customer_no,
            "fba_no": customer_no if customer_no.startswith("FBA") else "",
            "reference_no": customer_no,
            "carrier_tracking_no": tracking_no,
            "service_channel": clean_value(row.get("shouHuoQuDaoMingCheng")),
            "status": clean_value(row.get("caoZuoZhuangTai")),
            "latest_tracking": latest_tracking,
            "depot": clean_value(row.get("shop")),
            "warehouse_code": first_match(customer_no, r"\b[A-Z]{3,4}\d\b"),
            "warehouse_name": "",
            "country": clean_value(row.get("guoJiaEntity.zhongWenMingCheng")),
            "postal_code": "",
            "pieces": to_number(row.get("jianShu")),
            "actual_weight": to_number(row.get("shouHuoShiZhong")),
            "chargeable_weight": to_number(row.get("shouHuoJiFeiZhong") or row.get("yuBaoJiFeiZhong")),
            "volume_cbm": to_number(row.get("shouHuoSquareNumber")),
            "amount": "",
            "currency": "",
            "created_at": clean_value(row.get("chuangJianShiJian")),
            "received_at": received_at,
            "picked_at": "",
            "expected_arrival_at": "",
            "delivered_at": "",  # qianShouDays 是签收天数非日期，签收日从轨迹提取
        }

    def enrich_rows_with_tracking(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """为已归一化的行补充详情轨迹 + 单件跟踪号，一次 AJAX 周期拿到全部。"""
        valid = [r for r in rows if r.get("raw_id")]
        total = len(valid)
        done = 0
        succeeded = 0
        failed = 0
        for row in rows:
            raw_id = row.get("raw_id", "")
            if not raw_id:
                continue
            done += 1
            row.pop("_tracking_enrich_failed", None)
            row.pop("_tracking_enrich_error", None)
            for _attempt in range(2):
                try:
                    detail = self.get_full_detail(
                        raw_id,
                        expected_customer_no=row.get("customer_no") or row.get("fba_no") or "",
                    )
                    entries = detail.get("entries", [])
                    if entries:
                        ts, desc = entries[0]
                        row["latest_tracking"] = f"{ts}  {desc}" if desc else ts
                        for ts2, desc2 in entries:
                            if is_confirmed_delivery_description(desc2):
                                row["delivered_at"] = ts2
                                break
                    piece_nos = detail.get("piece_tracking_nos", [])
                    if piece_nos:
                        row["carrier_tracking_no"] = "\n".join(dict.fromkeys(piece_nos))
                    succeeded += 1
                    break
                except Exception as _e:
                    if _attempt == 0:
                        print(
                            f"   [zebra] 详情请求失败 {row.get('fba_no','')}: "
                            f"{type(_e).__name__}: {_e}；刷新会话后重试",
                            flush=True,
                        )
                        try:
                            self._refresh_vs()
                        except Exception as refresh_error:
                            print(
                                f"   [zebra] 刷新会话失败 {row.get('fba_no','')}: "
                                f"{type(refresh_error).__name__}: {refresh_error}",
                                flush=True,
                            )
                    else:
                        failed += 1
                        row["_tracking_enrich_failed"] = True
                        row["_tracking_enrich_error"] = (
                            f"{type(_e).__name__}: {_e}"
                        )[:1000]
                        print(
                            f"   [zebra] enrich 失败 {row.get('fba_no','')}: "
                            f"{type(_e).__name__}: {_e}",
                            flush=True,
                        )
            fba = row.get("fba_no") or row.get("raw_id", "")
            tracking = (row.get("latest_tracking") or "")[:60]
            nos = (row.get("carrier_tracking_no") or "").replace("\n", "|")[:40]
            print(f"   [zebra] {done}/{total} {fba}  轨迹: {tracking}  跟踪: {nos}", flush=True)
        print(
            f"   [zebra] 详情丰富完成: 成功={succeeded}, 失败={failed}",
            flush=True,
        )
        return rows

    def _ensure_token(self) -> str:
        if self.token:
            return self.token
        return self.login()

    def _headers(self, auth: bool = True, referer: str | None = None, accept: str = "application/json, text/plain, */*") -> dict[str, str]:
        headers = self.form_headers(auth=False, referer=referer, accept=accept)
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request_json(self, method: str, path: str, body: dict[str, Any] | None, auth: bool) -> dict[str, Any]:
        if auth:
            self.require_token()
        headers = self._headers(auth=auth)
        response = self.form_request_json(method, path, remove_empty_values(body or {}), headers)
        status_code = response.get("statusCode")
        success = response.get("success")
        if status_code not in (200, None) or success is False:
            raise LogisticsApiError(response.get("message") or response.get("data") or "接口返回失败", response)
        return response


def extract_view_state(page_html: str) -> str:
    match = re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"', page_html)
    if not match:
        raise LogisticsApiError("斑马页面未找到 javax.faces.ViewState")
    return html.unescape(match.group(1))


def parse_table_rows(xml_text: str) -> list[dict[str, Any]]:
    update_match = re.search(r'<update id="centerForm:centerTable"><!\[CDATA\[(.*?)\]\]></update>', xml_text, re.S)
    if not update_match:
        if "exceptionDialog" in xml_text:
            raise LogisticsApiError(f"斑马列表接口返回异常: {strip_html(xml_text)[:500]}")
        return []

    table_html = update_match.group(1)
    rows: list[dict[str, Any]] = []
    for row_match in re.finditer(r"<tr\b([^>]*)>(.*?)</tr>", table_html, re.S):
        attrs, row_html = row_match.groups()
        row: dict[str, Any] = {}
        id_match = re.search(r'data-rk="([^"]+)"', attrs)
        if id_match:
            row["id"] = html.unescape(id_match.group(1))

        index_match = re.search(r"<td[^>]*>\s*(\d+)\s*</td>", row_html)
        if index_match:
            row["index"] = int(index_match.group(1))

        for span_match in re.finditer(r"<span\b([^>]*)>(.*?)</span>", row_html, re.S):
            span_attrs, value_html = span_match.groups()
            field_match = re.search(r'field="([^"]+)"', span_attrs)
            if not field_match:
                continue
            field_name = html.unescape(field_match.group(1))
            row[field_name] = strip_html(html.unescape(value_html))
        if row:
            rows.append(row)
    return rows


def create_provider(config: ProviderConfig) -> ZebraProvider:
    return ZebraProvider(config)
