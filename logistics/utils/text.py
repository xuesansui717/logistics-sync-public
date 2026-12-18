from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any


_PENDING_DELIVERY_RE = re.compile(
    r"(?:未|尚未|还未|待|等待|正在|预计|预估|计划|预约|安排)"
    r"[^。；;\n]{0,40}(?:签收|递送|派送|送达|送仓|到仓|到港|入仓)"
    r"|(?:签收|递送|派送|送达)(?:中|前|后|失败|异常)"
    r"|拒收|无法签收",
    re.I,
)
_CONFIRMED_DELIVERY_RE = re.compile(
    r"已签收|签收成功|成功签收|完成签收"
    r"|已递送|递送完成|已派送|派送完成"
    r"|已送达|送达完成|收件人已确认收到"
    r"|POD\s*已上传|已回传\s*POD|已上架|上架齐"
    r"|(?:receiver\s+has\s+)?acknowledged\s+receipt|\bDELIVERED\b",
    re.I,
)
# UPS 尾程摘要固定写成「X/Y箱已签收」。只有全部箱签收（X>=Y）才是终态；
# 0/3、1/2 这类部分签收仍是运输中，不能套用下面的“已签收”关键词。
_TAIL_BOX_DELIVERY_RE = re.compile(r"UPS尾程[:：]\s*(\d+)\s*/\s*(\d+)\s*箱已签收")
# 货物交接给尾程承运商 / 仍在途 / 仅预计送仓 —— 都不是签收终态。
# 聆风等 parcelos 系在“交付 UPS/FEDEX”阶段就会回填 delivered_time，
# 长河在“已移交快递服务商”时同理，这些时间点绝不能当签收日。
_CARRIER_HANDOFF_RE = re.compile(
    r"已交付\s*UPS|已交\s*UPS|货物已交\s*UPS|移交\s*UPS"
    r"|交付\s*UPS\s*/?\s*FEDEX|交付\s*FEDEX"
    r"|已移交快递服务商|已交快递服务商|移交承运商|已移交承运商"
    r"|\bin\s+transit\b",
    re.I,
)


def is_pending_delivery_description(value: Any) -> bool:
    return bool(_PENDING_DELIVERY_RE.search(clean_value(value)))


def is_carrier_handoff_description(value: Any) -> bool:
    """轨迹表明货物只是交接给尾程承运商或仍在途，尚未签收。

    这类文案（“已交付 UPS/FEDEX”“已移交快递服务商”“in transit”）常伴随
    货代回填的 delivered_time / delivered_at，但那只是交接时间而非签收时间，
    采信会造成签收倒推误判。
    """
    return bool(_CARRIER_HANDOFF_RE.search(clean_value(value)))


def is_confirmed_delivery_description(value: Any) -> bool:
    description = clean_value(value).strip()
    if not description or is_pending_delivery_description(description):
        return False
    box_progress = _TAIL_BOX_DELIVERY_RE.search(description)
    if box_progress:
        delivered = int(box_progress.group(1))
        total = int(box_progress.group(2))
        return total > 0 and delivered >= total
    if _CONFIRMED_DELIVERY_RE.search(description):
        return True
    return bool(
        re.fullmatch(
            r"(?:签收|递送|派送|送达)(?:\s*[\[【(（].*)?",
            description,
            re.I,
        )
    )


def strip_html(value: Any) -> str:
    text = "" if value is None else str(value)
    output = []
    in_tag = False
    for char in text:
        if char == "<":
            in_tag = True
            continue
        if char == ">":
            in_tag = False
            continue
        if not in_tag:
            output.append(char)
    return "".join(output).strip()


def html_text(value: Any) -> str:
    return html.unescape(strip_html(value)).strip()


def html_lines(value: Any) -> list[str]:
    text = "" if value is None else str(value)
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.I)
    return [line.strip() for line in html_text(text).splitlines() if line.strip()]


def clean_value(value: Any) -> str:
    if value is None or value == 0:
        return "" if value in (None, "") else str(value)
    return html_text(value)


def to_number(value: Any) -> int | float | str:
    text = clean_value(value)
    if not text:
        return ""
    try:
        number = float(text)
    except ValueError:
        return text
    return int(number) if number.is_integer() else number


def first_value(values: list[str]) -> str:
    return values[0] if values else ""


def first_match(value: Any, pattern: str) -> str:
    match = re.search(pattern, clean_value(value))
    return match.group(0) if match else ""


def extract_tracking_number(value: Any) -> str:
    text = "" if value is None else str(value)
    matches = re.findall(r"tracknum(?:bers)?=([^\"&<]+)", text)
    if matches:
        return "\n".join(unique_values(urllib.parse.unquote(match) for match in matches))
    lines = html_lines(text)
    candidates = [line for line in lines if re.search(r"\d", line)]
    if candidates:
        return "\n".join(unique_values(candidates))
    return ""


def split_amount_currency(value: Any) -> tuple[str, str]:
    lines = html_lines(value)
    if not lines:
        return "", ""
    amount = first_match(lines[0], r"\d+(?:\.\d+)?")
    currency = ""
    if len(lines) > 1:
        currency = first_match(lines[1], r"[A-Z]{3}")
    return amount, currency


def unique_values(values: Any) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        text = clean_value(value).strip()
        if text and text not in seen:
            seen.add(text)
            output.append(text)
    return output
