from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from ..errors import LogisticsApiError
from ..utils.dates import format_timestamp
from ..utils.text import clean_value
from .base import BaseProvider

AGL_BASE_URL = "https://www.agl.amazon.com"
AGL_SHIPMENTS_URL = f"{AGL_BASE_URL}/shipments"
AGL_DETAIL_URL = f"{AGL_BASE_URL}/freight-puma/shipment/{{booking_id}}/details"

# AGL 的轨迹节点是里程碑事件，不是 UPS/FedEx 的逐条扫描。
# 事件码来自 AGL 前端 bundle 和实际订舱详情，标签按运营看板习惯写中文。
_EVENT_LABELS = {
    "EVENT_308": "集装箱状态更新",
    "EVENT_500": "全量进港",
    "EVENT_501": "已离港",
    "EVENT_502": "运输中",
    "EVENT_507": "目的港已放行",
    "EVENT_509": "已抵达卸货港",
    "EVENT_510": "卸货港海关放行",
    "EVENT_511": "已送达",
    "EVENT_513": "起运港已报关放行",
    "EVENT_514": "已提柜",
    "EVENT_516": "已交付",
    "EVENT_517": "派送中",
    "EVENT_518": "已送达",
    "EVENT_525": "已提柜",
    "EVENT_526": "已还柜",
    "EVENT_532": "已订舱",
    "EVENT_539": "已到港",
    "EVENT_540": "已到港",
    "EVENT_551": "已接收预订",
    "EVENT_552": "已订舱",
    "EVENT_553": "已收货至 CFS",
    "EVENT_560": "已收货至 CFS",
    "EVENT_561": "已到达目的地机场",
    "EVENT_563": "已送达",
    "EVENT_566": "卸货港已报关",
    "EVENT_567": "派送中",
    "EVENT_568": "已抵达卸货港",
    "EVENT_569": "派送中",
    "EVENT_570": "派送中",
    "EVENT_571": "已订舱",
    "EVENT_572": "已取消",
    "EVENT_573": "已送达",
    "EVENT_602": "派送中",
}

_DELIVERED_EVENTS = {
    "EVENT_511",
    "EVENT_516",
    "EVENT_518",
    "EVENT_563",
    "EVENT_573",
}

_OCEAN_ARRIVAL_EVENTS = {"EVENT_509", "EVENT_540", "EVENT_568"}
_AIR_ARRIVAL_EVENTS = {"EVENT_561"}

_FBA_RE = re.compile(r"FBA[A-Z0-9]+", re.I)
_PREFETCH_MARKER = "window.shipmentDetailPreFetchedData = "


class AglProvider(BaseProvider):
    """AGL（Amazon Global Logistics）浏览器登录态 provider。

    AGL 没有对第三方开放的公开 API。这里复用 Playwright 保存的 Amazon
    登录态：浏览器只用来打开货件列表并截获列表 XHR，订舱详情则通过同一
    cookie context 的 HTTP 请求读取服务端预渲染的
    ``window.shipmentDetailPreFetchedData``。全程只读，不提交任何业务操作。
    """

    def login(self, username: str | None = None, password: str | None = None) -> str:
        raise LogisticsApiError(
            "AGL 使用浏览器登录态，不在这里自动登录。"
            "请在本地运行 python3 agl_login.py 刷新登录态后同步到服务器。"
        )

    def ensure_token(self) -> None:
        state_path = self.storage_state_path()
        if not state_path.is_file():
            raise LogisticsApiError(
                f"AGL 登录态不存在: {state_path}。"
                "请在本地运行 python3 agl_login.py 生成后再上传到服务器。"
            )
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LogisticsApiError(f"AGL 登录态文件无法读取: {state_path}") from exc
        if not state.get("cookies"):
            raise LogisticsApiError(f"AGL 登录态文件没有 cookies: {state_path}")
        self.token = "browser-storage-state"

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        # AGL 一次返回全部订舱，由 fetch_all 在客户端按发货日期过滤。
        # 防止 normalize 后行数超过 PAGE_SIZE 时 fetch_all 翻到第 2 页重复拉取。
        if int(params.get("page") or 1) > 1:
            return {"rows": []}

        self.ensure_token()
        state_path = self.storage_state_path()
        timeout = float(os.getenv("AGL_PAGE_TIMEOUT", "90"))
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - 由部署环境决定
            raise LogisticsApiError(
                "AGL 需要 playwright，请先安装 requirements.txt"
            ) from exc

        rows: list[dict[str, Any]] = []
        detail_failures = 0
        with sync_playwright() as playwright:
            launch_options = _browser_launch_options()
            browser = playwright.chromium.launch(**launch_options)
            context = browser.new_context(
                storage_state=str(state_path),
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1500, "height": 1200},
            )
            try:
                page = context.new_page()
                captured: list[Any] = []

                def capture(request: Any) -> None:
                    if "/api/get-bookings?" in request.url:
                        captured.append(request)

                page.on("request", capture)
                # DNS 偶发空应答会让 goto 立刻 ERR_NAME_NOT_RESOLVED（2026-11-27），
                # 重试几次通常即可恢复，不让整轮 AGL 抓取失败。
                for goto_attempt in range(1, 4):
                    try:
                        page.goto(
                            AGL_SHIPMENTS_URL,
                            wait_until="domcontentloaded",
                            timeout=int(timeout * 1000),
                        )
                        break
                    except Exception as exc:  # noqa: BLE001 - Playwright 异常类型不稳定
                        if goto_attempt >= 3:
                            raise
                        print(
                            f"   [agl] 打开货件页失败（{goto_attempt}/3），5 秒后重试: "
                            f"{str(exc).splitlines()[0][:120]}",
                            file=__import__("sys").stderr,
                        )
                        page.wait_for_timeout(5000)
                _select_agl_account(page)

                deadline = time.monotonic() + timeout
                while not captured and time.monotonic() < deadline:
                    if _looks_logged_out(page):
                        raise LogisticsApiError(
                            "AGL 登录态已失效，请重新运行 python3 agl_login.py "
                            "并上传 storage state。"
                        )
                    page.wait_for_timeout(500)

                if not captured:
                    raise LogisticsApiError(
                        "AGL 货件列表接口未返回，可能是登录态失效或页面结构变化。"
                    )

                bookings = _fetch_bookings(context, captured[-1], timeout)
                detail_days = int(os.getenv("AGL_DETAIL_WINDOW_DAYS", "120"))
                bookings = _filter_bookings_by_age(
                    bookings, detail_days, label="[agl]"
                )
                print(
                    f"   [agl] 订舱取详情 {len(bookings)} 票"
                    f"（{detail_days} 天窗口，较小日期不取详情）",
                    file=__import__("sys").stderr,
                )
                for booking in bookings:
                    booking_id = clean_value(booking.get("bookingId"))
                    if not booking_id:
                        continue
                    try:
                        prefetched = _fetch_booking_detail(
                            context, booking_id, timeout
                        )
                    except Exception as exc:
                        detail_failures += 1
                        print(
                            f"   [agl] {booking_id} 详情获取失败: {exc}",
                            file=__import__("sys").stderr,
                        )
                        continue
                    rows.extend(build_booking_rows(booking, prefetched))

                if detail_failures and not rows:
                    raise LogisticsApiError(
                        f"AGL 全部 {detail_failures} 票详情获取失败，"
                        "登录态可能已失效。"
                    )
            finally:
                context.close()
                browser.close()
        return {"rows": rows}

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        rows = response.get("rows") or []
        return rows if isinstance(rows, list) else []

    def enrich_rows_with_tracking(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # 列表接口已经和详情一起拉完，不需要二次补跟踪号。
        return rows

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return normalize_agl_row(row)

    def storage_state_candidates(self) -> list[Path]:
        """按优先级返回登录态路径。

        生产上 shared/.env 可能被本地 .env 整份覆盖，从而带上
        /Users/... 这类本机路径；文件不存在时回退到 shared/ 下的固定位置。
        """
        project_root = Path(__file__).resolve().parents[2]
        candidates: list[Path] = []
        raw = os.getenv("AGL_STORAGE_STATE", "").strip()
        if raw:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = project_root / path
            candidates.append(path)
        default_path = project_root / ".agl" / "agl_storage_state.json"
        if default_path not in candidates:
            candidates.append(default_path)
        shared_path = Path("/opt/logistics-sync-db/shared/agl_storage_state.json")
        if shared_path not in candidates:
            candidates.append(shared_path)
        return candidates

    def storage_state_path(self) -> Path:
        candidates = self.storage_state_candidates()
        for path in candidates:
            if path.is_file():
                return path
        return candidates[0]


def normalize_agl_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "raw_id": clean_value(row.get("raw_id")),
        "shipment_no": clean_value(row.get("booking_id")),
        "customer_no": clean_value(row.get("fba_no")),
        "fba_no": clean_value(row.get("fba_no")),
        "reference_no": clean_value(row.get("fba_no")),
        # 用户选择用 AGL 订舱号作为飞书 F 列跟踪单号。
        "carrier_tracking_no": clean_value(row.get("booking_id")),
        "service_channel": clean_value(row.get("service_channel")),
        "status": clean_value(row.get("status")),
        "latest_tracking": clean_value(row.get("latest_tracking")),
        "depot": clean_value(row.get("depot")),
        "warehouse_code": clean_value(row.get("warehouse_code")),
        "warehouse_name": clean_value(row.get("warehouse_name")),
        "country": clean_value(row.get("country")),
        "postal_code": "",
        "pieces": row.get("pieces") or "",
        "actual_weight": row.get("actual_weight") or "",
        "chargeable_weight": "",
        "volume_cbm": row.get("volume_cbm") or "",
        "amount": row.get("amount") or "",
        "currency": clean_value(row.get("currency")),
        "created_at": clean_value(row.get("created_at")),
        "received_at": clean_value(row.get("received_at")),
        "picked_at": "",
        "expected_arrival_at": clean_value(row.get("expected_arrival_at")),
        "delivered_at": clean_value(row.get("delivered_at")),
    }


def build_booking_rows(
    booking: dict[str, Any], prefetched: dict[str, Any]
) -> list[dict[str, Any]]:
    """把一个 AGL 订舱展开成每个 FBA 一行（同一票可能包含多个 FBA）。"""
    booking_id = clean_value(booking.get("bookingId"))
    if not booking_id:
        return []

    cargo_by_fba = _cargo_by_fba(prefetched)
    if not cargo_by_fba:
        return []

    inner_booking = (
        (prefetched.get("booking") or {}).get("data", {}).get("booking") or {}
    )
    if isinstance(inner_booking, dict) and inner_booking:
        # 详情里的 booking 字段更完整；列表里的 trackingDetails 仍以列表为准。
        booking_data = dict(inner_booking)
        for key in ("trackingDetails", "bookingStatus", "eventCode"):
            if booking.get(key) is not None:
                booking_data[key] = booking.get(key)
    else:
        booking_data = booking

    shipment_details = booking_data.get("shipmentDetails") or {}
    stops = booking_data.get("stops") or []
    fc = _stop_id(stops, "FC")
    pol = _stop_id(stops, "POL")
    destination_country = _stop_id(stops, "DST_COUNTRY")

    tracking_details = booking_data.get("trackingDetails") or {}
    current_code = clean_value(tracking_details.get("eventCode")) or clean_value(
        booking_data.get("eventCode")
    )
    events = _tracking_events(prefetched)
    current_ts = _as_int(tracking_details.get("eventDate")) or _latest_event_ts(
        events, {current_code}
    )
    if not current_ts:
        current_ts = (
            _as_int(booking_data.get("submitStatusUpdateTime"))
            or _as_int(booking_data.get("lastModifiedTime"))
        )
    # AGL 列表的 trackingDetails 是“订单阶段”，会卡在 已抵达卸货港(509) 之后不再推进，
    # 而清关/提柜/派送这些节点只在柜级事件流里。不向前看就会让人以为轨迹“回退”。
    current_code, current_ts = _latest_milestone(events, current_code, current_ts)
    arrival_events = _arrival_events(shipment_details.get("transMode"))
    arrival_ts = _latest_event_ts(events, arrival_events)
    if current_code in arrival_events and current_ts:
        arrival_ts = max(arrival_ts or 0, current_ts)
    delivered_ts = _latest_event_ts(events, _DELIVERED_EVENTS)
    if current_code in _DELIVERED_EVENTS and current_ts:
        delivered_ts = max(delivered_ts or 0, current_ts)

    promise = (prefetched.get("promise") or {}).get("data", {}).get("promise") or {}
    eta_ts = (
        arrival_ts
        or _as_int(promise.get("updatedEstimatedDeliveryDate"))
        or _as_int(promise.get("originalEstimatedDeliveryDate"))
        or _as_int(shipment_details.get("estimatedDeliveryDate"))
    )

    service_channel = _service_channel(
        shipment_details.get("transMode"),
        shipment_details.get("shipmentType"),
        shipment_details.get("speedMode"),
    )
    amount, currency = _quotation(prefetched)
    created_at = format_timestamp(booking_data.get("submitTime"))
    received_at = format_timestamp(shipment_details.get("cargoReadyDate"))
    location = _event_location(events, current_code, current_ts)
    status_label = _event_label(current_code)
    latest_tracking = _tracking_text(current_code, current_ts, location)

    rows: list[dict[str, Any]] = []
    for fba_no, cargo in cargo_by_fba.items():
        rows.append(
            {
                "raw_id": f"{booking_id}:{fba_no}",
                "booking_id": booking_id,
                "fba_no": fba_no,
                "service_channel": service_channel,
                "status": status_label,
                "latest_tracking": latest_tracking,
                "depot": pol,
                "warehouse_code": fc,
                "warehouse_name": f"Amazon {fc}" if fc else "",
                "country": destination_country,
                "pieces": cargo.get("pieces") or "",
                "actual_weight": cargo.get("weight") or "",
                "volume_cbm": cargo.get("volume") or "",
                "amount": amount,
                "currency": currency,
                "created_at": created_at,
                "received_at": received_at,
                "expected_arrival_at": _date_text(eta_ts),
                "delivered_at": _date_text(delivered_ts),
            }
        )
    return rows


def _cargo_by_fba(prefetched: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """从详情里的 cargo 明细按 FBA 聚合件数/重量/体积。

    ``providedCargoInfo`` 是逐 SKU 的，同一个 FBA 会重复出现很多次；
    cargoAccountInfo 是该 FBA 的总量，重复项不能累加。
    """
    cargos = (prefetched.get("cargos") or {}).get("data", {}).get("cargos") or {}
    container = cargos.get("providedCargoInfos") or {}
    if isinstance(container, dict):
        infos = container.get("providedCargoInfo") or []
    elif isinstance(container, list):
        infos = container
    else:
        infos = []

    output: dict[str, dict[str, Any]] = {}
    for item in infos:
        if not isinstance(item, dict):
            continue
        fba_no = _normalize_fba(item.get("fbaNo"))
        if not fba_no:
            continue
        record = output.setdefault(
            fba_no,
            {"pieces": "", "weight": "", "volume": "", "units": 0.0},
        )
        account = item.get("cargoAccountInfo") or {}
        for key in ("pieces", "weight", "volume"):
            value = _measurement_value(account.get(key))
            if value and not record[key]:
                record[key] = value
        units = _measurement_value(item.get("units"))
        if units:
            try:
                record["units"] += float(units)
            except (TypeError, ValueError):
                pass

    # 部分订舱 cargo 还没回传，但 boxes 里已经有 FBA 号；至少要能把行写出来，
    # 同时用箱子 measurements/packages 补件数、重量、体积。
    for box in _walk_boxes(
        (prefetched.get("booking") or {})
        .get("data", {})
        .get("booking", {})
        .get("boxes")
        or []
    ):
        box_data = box.get("box") or {}
        fba_no = _normalize_fba(box_data.get("fbaShipmentNo"))
        if not fba_no:
            continue
        record = output.setdefault(
            fba_no,
            {"pieces": "", "weight": "", "volume": "", "units": 0.0},
        )
        packages = box_data.get("packages") or []
        if packages and not record["pieces"]:
            total = 0.0
            for package in packages:
                value = _measurement_value(package)
                try:
                    total += float(value)
                except (TypeError, ValueError):
                    continue
            if total:
                record["pieces"] = int(total) if total.is_integer() else total
        for measurement in box_data.get("measurements") or []:
            if not isinstance(measurement, dict):
                continue
            key = clean_value(measurement.get("key")).upper()
            value = _measurement_value(measurement.get("value"))
            field = {"WEIGHT": "weight", "VOLUME": "volume"}.get(key)
            if field and value and not record[field]:
                record[field] = value

    for record in output.values():
        for key in ("pieces", "weight", "volume"):
            if record[key]:
                record[key] = _number_or_text(record[key])
    return output


def _tracking_events(prefetched: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = (
        (prefetched.get("shipTrack") or {})
        .get("data", {})
        .get("shiptrack", {})
        .get("trackingNodeList")
        or []
    )
    events: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        event = node.get("event") or {}
        code = clean_value(event.get("eventCode"))
        ts = _as_int(event.get("eventDate"))
        if not code or not ts:
            continue
        location = event.get("eventLocation") or {}
        key = (
            code,
            ts,
            clean_value(location.get("countryCode")),
            clean_value(location.get("city")),
            clean_value(location.get("state")),
        )
        if key in seen:
            continue
        seen.add(key)
        events.append(
            {
                "code": code,
                "ts": ts,
                "location": location,
                "entity_type": clean_value(node.get("entityType")),
                "equipment_number": clean_value(node.get("equipmentNumber")),
                "status": clean_value(event.get("status")),
                "data_source": clean_value(event.get("dataSource")),
            }
        )
    return events


def _arrival_events(trans_mode: Any) -> set[str]:
    mode = clean_value(trans_mode).upper()
    if mode == "AIR":
        return _AIR_ARRIVAL_EVENTS
    if mode == "OCEAN":
        return _OCEAN_ARRIVAL_EVENTS
    return _OCEAN_ARRIVAL_EVENTS | _AIR_ARRIVAL_EVENTS


def _latest_event_ts(events: list[dict[str, Any]], codes: set[str]) -> int:
    return max(
        (
            int(event["ts"])
            for event in events
            if event.get("code") in codes and event.get("ts")
        ),
        default=0,
    )


# 集装箱状态更新（船司 EDI 每天重复推送）不代表业务节点，一律不作为里程碑
_MILESTONE_NOISE_CODES = {"EVENT_308"}


def _latest_milestone(
    events: list[dict[str, Any]],
    fallback_code: str | None,
    fallback_ts: int | None,
    *,
    now_ms: int | None = None,
) -> tuple[str | None, int | None]:
    """选 D 列要展示的里程碑，防止“看起来轨迹回退”。

    AGL 列表接口的 ``trackingDetails`` 是**订单阶段**，货件到了目的港后就不再推进
    （2026-11-17 实测：某订舱阶段停在 EVENT_509 已抵达卸货港，而柜级事件流里
    11-12 已有 510 卸货港海关放行）。只看阶段字段就会永远显示旧状态。

    这里从柜级事件流里挑「已仲裁 ARBITRATED + 非未来时间 + 非噪音码」的最新事件，
    比阶段字段新时采用，否则回落阶段字段。过滤依据：
    * 未仲裁(UNARBITRATED) 多是船司 EDI 的预估/重复推送（如每天一次的未来 EVENT_514）；
    * eventDate 晚于当前时间的都是预估，不能当已发生；
    * 只认 ``_EVENT_LABELS`` 里已翻译的业务节点，避免把 EVENT_558/506/308 这类
      货代内部码写进 D 列。
    """
    cutoff = now_ms if now_ms is not None else int(time.time() * 1000)
    best_code = clean_value(fallback_code)
    best_ts = _as_int(fallback_ts)
    if best_code not in _EVENT_LABELS:
        # 阶段字段本身是未翻译的内部码（如 EVENT_595）时不能直接用，
        # 否则 D 列会显示 “EVENT_595【Los Angeles, CA】”。交给事件流重选。
        best_code, best_ts = None, None
    for event in events:
        code = clean_value(event.get("code"))
        ts = _as_int(event.get("ts"))
        if not code or not ts or ts > cutoff:
            continue
        if code in _MILESTONE_NOISE_CODES or code not in _EVENT_LABELS:
            # EVENT_308 是船司 EDI 每天重复推的柜状态；EVENT_506/558/595 等是
            # 内部/预计码（eventDate 常见 00:00:00 的预估）。直接展示会让 D 列
            # 变成 “EVENT_558【CNYTN】” 这种货代内部码，所以只认已翻译的业务节点。
            continue
        if (clean_value(event.get("status")) or "").upper() != "ARBITRATED":
            continue
        if best_ts is None or ts > best_ts:
            best_code, best_ts = code, ts
    return best_code, best_ts


def _event_location(events: list[dict[str, Any]], code: str, ts: int) -> str:
    if not code or not ts:
        return ""
    for event in events:
        if event.get("code") == code and event.get("ts") == ts:
            return _format_location(event.get("location") or {})
    return ""


def _format_location(location: dict[str, Any]) -> str:
    city = clean_value(location.get("city"))
    state = clean_value(location.get("state"))
    country = clean_value(location.get("countryCode"))
    parts = [part for part in (city, state) if part and part not in {"--", "-"}]
    if not parts and country and country not in {"--", "-"}:
        parts = [country]
    return ", ".join(parts)


def _tracking_text(code: str, ts: int, location: str = "") -> str:
    if not ts:
        return ""
    label = _event_label(code)
    timestamp = format_timestamp(ts)
    if not timestamp:
        return label
    suffix = f"【{location}】" if location else ""
    return f"{timestamp}  {label}{suffix}"


def _event_label(code: str) -> str:
    code = clean_value(code)
    return _EVENT_LABELS.get(code, code or "状态更新")


def _service_channel(trans_mode: Any, shipment_type: Any, speed_mode: Any) -> str:
    mode = {"OCEAN": "海运", "AIR": "空运"}.get(clean_value(trans_mode), clean_value(trans_mode))
    shipment = {"LCL": "拼箱", "FCL": "整柜"}.get(
        clean_value(shipment_type), clean_value(shipment_type)
    )
    speed = {"PREMIUM": "优先", "STANDARD": "标准"}.get(
        clean_value(speed_mode), clean_value(speed_mode)
    )
    return " ".join(part for part in ("AGL", mode, shipment, speed) if part)


def _quotation(prefetched: dict[str, Any]) -> tuple[Any, str]:
    cargos = (prefetched.get("cargos") or {}).get("data", {}).get("cargos") or {}
    charges = (cargos.get("paymentInfo") or {}).get("charges") or []
    for item in charges:
        if clean_value(item.get("type")) != "quotation":
            continue
        charge = item.get("charge") or {}
        return _number_or_text(charge.get("value")), clean_value(charge.get("unit"))
    return "", ""


def _stop_id(stops: list[Any], stop_type: str) -> str:
    for stop in stops:
        if not isinstance(stop, dict):
            continue
        if clean_value(stop.get("stopType")) == stop_type:
            return clean_value(stop.get("stopId"))
    return ""


def _walk_boxes(boxes: list[Any]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []

    def walk(box: Any) -> None:
        if not isinstance(box, dict):
            return
        output.append(box)
        for child in box.get("childBoxes") or []:
            walk(child)

    for box in boxes:
        walk(box)
    return output


def _measurement_value(measurement: Any) -> Any:
    if isinstance(measurement, dict):
        return measurement.get("value")
    return measurement


def _number_or_text(value: Any) -> Any:
    text = clean_value(value)
    if not text:
        return ""
    try:
        number = float(text)
    except ValueError:
        return text
    return int(number) if number.is_integer() else number


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _date_text(timestamp: Any) -> str:
    formatted = format_timestamp(timestamp)
    return formatted.split(" ", 1)[0] if formatted else ""


def _normalize_fba(value: Any) -> str:
    match = _FBA_RE.search(clean_value(value).upper())
    return match.group(0) if match else ""


def parse_prefetched_data(html: str) -> dict[str, Any] | None:
    """从 AGL 订舱详情 HTML 中提取 ``window.shipmentDetailPreFetchedData``。"""
    index = html.find(_PREFETCH_MARKER)
    if index < 0:
        return None
    start = html.find("{", index + len(_PREFETCH_MARKER))
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for position in range(start, len(html)):
        char = html[position]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start : position + 1])
                except json.JSONDecodeError:
                    return None
    return None


def _fetch_bookings(context: Any, request: Any, timeout: float) -> list[dict[str, Any]]:
    headers = {
        key: value
        for key, value in request.all_headers().items()
        if not key.startswith(":")
        and key not in {"content-length", "host", "accept-encoding", "priority"}
    }
    base_body = json.loads(request.post_data or "{}")
    bookings: list[dict[str, Any]] = []
    page_number = 1
    while True:
        body = dict(base_body)
        # 不能沿用 AGL 页面首屏请求自带的 filters：那是 "Booked shipments"
        # 视图的默认筛选（STATUS 3 个 + EVENT_CODE 6 档），会把**整类终态**
        # 挡在外面，实测只能拿到 14/112 票订舱：
        #   EVENT_511「海运已送达」74 票、EVENT_518 4 票、EVENT_572「已取消」13 票、
        #   EVENT_560 1 票、无 eventCode 6 票全部查不到。
        # 于是货件一经海运签收就再也抓不到，飞书 D/H 列永远停在在途。
        # AGL 的阶段分组与中文状态也不对应（EVENT_568 已抵达卸货港被归到
        # ORIGIN_PORT，EVENT_509 归 DESTINATION_PORT，DELIVERED 只含空运 563），
        # 所以不要试图“补勾几档”，直接不传 filters；时间窗口交给
        # _filter_bookings_by_age 与 fetch_all 的客户端日期过滤控制。
        body["filters"] = []
        body["pagination"] = {"size": 100, "pageno": page_number}
        response = context.request.post(
            request.url,
            headers=headers,
            data=json.dumps(body),
            timeout=int(timeout * 1000),
        )
        if response.status != 200:
            raise LogisticsApiError(
                f"AGL 货件列表接口 HTTP {response.status}，登录态可能已失效。"
            )
        data = response.json()
        batch = data.get("bookingsListPageResult") or []
        bookings.extend(batch)
        total = _as_int(data.get("totalCount"))
        if not batch or len(bookings) >= total:
            break
        page_number += 1
        if page_number > 20:
            break
    return bookings


def _filter_bookings_by_age(
    bookings: list[dict[str, Any]],
    days: int,
    *,
    label: str = "",
) -> list[dict[str, Any]]:
    """只保留最近 ``days`` 天提交的订舱，控制逐票详情请求量。

    订舱列表本身不分页取不全，全量 100+ 票逐票取详情没必要；业务只关心
    最近 90/30 天。没有 submitTime/createTime 的票一律保留，宁多勿漏。
    """
    if days <= 0:
        return bookings
    cutoff = int(time.time() * 1000) - days * 86400 * 1000
    kept: list[dict[str, Any]] = []
    skipped = 0
    for booking in bookings:
        submit = _as_int(booking.get("submitTime")) or _as_int(
            booking.get("createTime")
        )
        if submit and submit < cutoff:
            skipped += 1
            continue
        kept.append(booking)
    if skipped and label:
        print(
            f"   {label} 跳过 {skipped} 票早于 {days} 天的订舱（不取详情）",
            file=__import__("sys").stderr,
        )
    return kept


def _fetch_booking_detail(
    context: Any, booking_id: str, timeout: float
) -> dict[str, Any]:
    response = context.request.get(
        AGL_DETAIL_URL.format(booking_id=booking_id),
        headers={"accept": "text/html,application/xhtml+xml"},
        timeout=int(timeout * 1000),
    )
    if response.status != 200:
        raise LogisticsApiError(f"HTTP {response.status}")
    data = parse_prefetched_data(response.text())
    if not data:
        raise LogisticsApiError("详情页没有预渲染数据")
    return data


def _select_agl_account(page: Any) -> None:
    if "global-picker" not in page.url:
        return
    button = page.get_by_role(
        "button", name=re.compile(r"选择账户|Select account|Continue", re.I)
    )
    if button.count():
        button.first.click()
        page.wait_for_timeout(3000)


def _looks_logged_out(page: Any) -> bool:
    url = page.url.lower()
    if "/ap/signin" in url or "/signin" in url:
        return True
    try:
        title = page.title().lower()
    except Exception:
        title = ""
    return "sign-in" in title or "登录" in title


def _browser_launch_options() -> dict[str, Any]:
    headless = os.getenv("AGL_HEADLESS", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    options: dict[str, Any] = {"headless": headless}
    executable = os.getenv("AGL_CHROME_PATH", "").strip()
    channel = os.getenv("AGL_BROWSER_CHANNEL", "").strip()
    if executable:
        options["executable_path"] = executable
    elif channel:
        options["channel"] = channel
    args = os.getenv("AGL_BROWSER_ARGS", "").strip()
    if args:
        options["args"] = args.split()
    return options
