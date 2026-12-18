#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
多货代物流单 → 飞书电子表格「测试表」定时同步

以 FBA 号为主键，把 8 家货代的物流单合并写入飞书电子表格。
已取消/作废的货代单不写入；同 FBA 号已有记录则覆盖更新。

用法:
    python3 sync_logistics_to_feishu.py                 # 最近 90 天
    python3 sync_logistics_to_feishu.py --days 7        # 最近 7 天
    python3 sync_logistics_to_feishu.py --dry-run       # 只打印，不写库
    python3 sync_logistics_to_feishu.py --providers lfgjwl,chhto
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import time
import types
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator, Mapping

import requests as _req

from logistics.config import PROVIDERS
from logistics.params import build_list_params
from logistics.providers import get_provider
from logistics.tail_tracking import (
    tail_delivered_time_for_rows,
    tail_tracking_for_rows,
)
from logistics.utils.text import (
    is_carrier_handoff_description,
    is_confirmed_delivery_description,
    is_pending_delivery_description,
)

# ── 配置 ──────────────────────────────────────────────────────────────────────

SPREADSHEET_TOKEN = os.getenv("FEISHU_SPREADSHEET_TOKEN", "")
SHEET_ID = os.getenv("FEISHU_SHEET_ID", "")
FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
# A=FBA单号 B=发货时间 C=收货渠道 D=轨迹信息 E=货代 F=跟踪单号
# G=到港时间 H=签收时间 I=写入来源 J=备注；K:M 是表内既有业务辅助列。
COLUMNS = ["FBA单号", "发货时间", "收货渠道", "轨迹信息", "货代", "跟踪单号", "到港时间", "签收时间", "录入方式", "备注"]
DATE_FIELDS = {"发货时间", "到港时间", "签收时间"}
_SHEET_DATE_EPOCH = date(1899, 12, 30)
_DATE_COLUMN_FORMAT = "yyyy/MM/dd"
_DATE_COLUMNS = ("B", "G", "H")
_DATE_FORMAT_CHUNK_ROWS = 4000
DATA_UPDATED_FIELD = "数据更新时间"
DATA_UPDATED_COLUMN = "N"

_TRACKING_SOURCE_PREFIX = "轨迹来源："
_TRACKING_SOURCE_RE = re.compile(r"(?m)^轨迹来源：(?:UPS尾程（Windows）|货代轨迹)\s*$")

DEFAULT_PROVIDERS = ["lfgjwl", "angtai", "sxt", "fangtuo", "maichuang", "chhto", "zebra", "hengyuan", "jiufang", "agl"]
DEFAULT_DAYS = 90
PAGE_SIZE = 30
_ZEBRA_MAX_PAGES = 60
_SHEET_READ_CHUNK_ROWS = 5000


@dataclass(frozen=True)
class FeishuSyncResult:
    merged_rows: int
    dropped_rows: int
    created_rows: int
    updated_rows: int
    failed_rows: int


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

def _sheet_range(r: str) -> str:
    return urllib.parse.quote(f"{SHEET_ID}!{r}", safe="")


def _feishu_read(path: str, *, retries: int = 4, timeout: int = 30) -> dict[str, Any]:
    """带重试的飞书 GET 请求。读取失败必须抛错，不能把失败误当成空数据。"""
    last_err = ""
    for attempt in range(retries):
        try:
            r = _req.get(
                f"{_FEISHU_BASE}/{path}",
                headers=_fheaders(), timeout=timeout,
            )
            try:
                resp = r.json()
            except ValueError:
                last_err = f"非JSON响应 HTTP {r.status_code}: {r.text[:200]!r}"
                resp = {}
            code = resp.get("code")
            if code == 0:
                return resp
            if code in (99991663, 99991661):
                _token_cache["token"] = ""  # token 失效，强制刷新
            last_err = f"code={code} {resp.get('msg', '')}".strip() or last_err
        except _req.RequestException as exc:
            last_err = f"请求异常: {exc}"
        if attempt < retries - 1:
            time.sleep(min(0.8 * (2 ** attempt), 8.0))
    raise RuntimeError(f"飞书读取失败（重试 {retries} 次）: {last_err}")


def _read_values(cell_range: str, *, retries: int = 4) -> list[list[Any]]:
    """带重试读取单元格。读失败绝不能静默返回空/残缺——否则已有行会被误判为新单。"""
    resp = _feishu_read(
        f"sheets/v2/spreadsheets/{SPREADSHEET_TOKEN}/values/{_sheet_range(cell_range)}",
        retries=retries,
    )
    return resp.get("data", {}).get("valueRange", {}).get("values") or []


def _sheet_row_count() -> int:
    """从表格元数据读取当前工作表总行数，避免硬编码读取上限。"""
    resp = _feishu_read(f"sheets/v3/spreadsheets/{SPREADSHEET_TOKEN}/sheets/query")
    sheets = resp.get("data", {}).get("sheets") or []
    for sheet in sheets:
        if sheet.get("sheet_id") == SHEET_ID:
            row_count = (sheet.get("grid_properties") or {}).get("row_count")
            if isinstance(row_count, int) and row_count > 0:
                return row_count
            raise RuntimeError(f"飞书工作表 {SHEET_ID} 未返回有效 row_count")
    raise RuntimeError(f"飞书工作表不存在: {SHEET_ID}")


def _iter_sheet_rows(
    start_col: str,
    end_col: str,
    *,
    row_count: int | None = None,
) -> Iterator[tuple[int, list[Any]]]:
    """按元数据行数分块读取，返回实际行号和行值。

    即使某一块末尾为空、飞书省略了尾部空数组，也会继续读取下一块，
    不会因为第 5000 行为空而漏掉 5001 行之后的数据。
    """
    total_rows = _sheet_row_count() if row_count is None else row_count
    for start_row in range(2, total_rows + 1, _SHEET_READ_CHUNK_ROWS):
        end_row = min(start_row + _SHEET_READ_CHUNK_ROWS - 1, total_rows)
        values = _read_values(f"{start_col}{start_row}:{end_col}{end_row}")
        for offset, row in enumerate(values):
            yield start_row + offset, row


def _feishu_write(method: str, path: str, body: dict[str, Any], *, params: dict[str, str] | None = None, retries: int = 4) -> dict[str, Any]:
    """带重试的飞书写请求；容忍空响应/非 JSON（限流、网关抖动），失败退避后重试。"""
    last_err = ""
    for attempt in range(retries):
        try:
            r = _req.request(
                method, f"{_FEISHU_BASE}/{path}", headers=_fheaders(), json=body, params=params, timeout=30,
            )
            try:
                resp = r.json()
            except ValueError:
                last_err = f"非JSON响应 HTTP {r.status_code}: {r.text[:200]!r}"
                resp = {}
            code = resp.get("code")
            if code == 0:
                return resp
            # 99991663/99991661 = token 失效；限流/网关抖动 → 退避重试
            if code in (99991663, 99991661):
                _token_cache["token"] = ""  # 强制刷新
            last_err = f"code={code} {resp.get('msg', '')}".strip() or last_err
        except _req.RequestException as exc:
            last_err = f"请求异常: {exc}"
        if attempt < retries - 1:
            time.sleep(min(0.8 * (2 ** attempt), 8.0))
    raise RuntimeError(f"飞书写入失败（重试 {retries} 次）: {last_err}")


def _write_values(cell_range: str, values: list[list[Any]]) -> None:
    normalized = _normalize_date_value_ranges([(cell_range, values)])
    _feishu_write(
        "PUT", f"sheets/v2/spreadsheets/{SPREADSHEET_TOKEN}/values",
        {
            "valueRange": {
                "range": f"{SHEET_ID}!{cell_range}",
                "values": normalized[0][1],
            }
        },
        params={"valueInputOption": "RAW"},
    )


def _batch_write(value_ranges: list[tuple[str, list[list[Any]]]]) -> None:
    """一次请求写多个不连续区域（POST values_batch_update），大幅减少请求数。"""
    if not value_ranges:
        return
    value_ranges = _normalize_date_value_ranges(value_ranges)
    payload = [
        {"range": f"{SHEET_ID}!{rng}", "values": vals} for rng, vals in value_ranges
    ]
    _feishu_write(
        "POST", f"sheets/v2/spreadsheets/{SPREADSHEET_TOKEN}/values_batch_update",
        {"valueRanges": payload},
        params={"valueInputOption": "RAW"},
    )


def _ensure_date_column_formats(last_row: int) -> None:
    """确保日期列按日期显示，而不是把序列号显示成 46266。

    Sheets API 的日期单元格底层仍使用序列号；仅写入 ``46266`` 并不能保证
    表格的显示格式仍是日期，尤其是新增行或被人工改成“自动/数字”格式后。
    只刷新实际数据行，不能使用工作表的物理 ``row_count``；用户扩展
    网格后，大范围 style 请求可能被飞书以 ``90202 RangeVal`` 拒绝。
    按固定行数分段提交，避免数据持续增长后再次超出单次范围限制。
    """
    if last_row < 2:
        return
    for column in _DATE_COLUMNS:
        for start_row in range(2, last_row + 1, _DATE_FORMAT_CHUNK_ROWS):
            end_row = min(start_row + _DATE_FORMAT_CHUNK_ROWS - 1, last_row)
            _feishu_write(
                "PUT",
                f"sheets/v2/spreadsheets/{SPREADSHEET_TOKEN}/style",
                {
                    "appendStyle": {
                        "range": (
                            f"{SHEET_ID}!{column}{start_row}:"
                            f"{column}{end_row}"
                        ),
                        "style": {"formatter": _DATE_COLUMN_FORMAT},
                    }
                },
            )

# ── 值处理工具 ─────────────────────────────────────────────────────────────────

_PLACEHOLDERS = {"--", "-", "N/A", "n/a", "null", "None", "NULL"}

def _s(v: Any) -> str:
    return "" if v is None else str(v)


def _tracking_source_remark(tail_switched: bool) -> str:
    source = "UPS尾程（Windows）" if tail_switched else "货代轨迹"
    return f"{_TRACKING_SOURCE_PREFIX}{source}"


def _merge_tracking_source_remark(existing: Any, source_remark: Any) -> str:
    """只替换备注中由同步程序维护的轨迹来源行，保留其他人工备注。"""
    source = _s(source_remark).strip()
    lines = [
        line
        for line in _s(existing).splitlines()
        if not _TRACKING_SOURCE_RE.fullmatch(line.strip())
    ]
    if source:
        lines.append(source)
    return "\n".join(lines).strip()

def _fmt_date(s: Any) -> str:
    """任意日期字符串 → YYYY/MM/DD"""
    raw = _s(s).strip()[:10].replace("-", "/")
    parts = raw.split("/")
    if len(parts) == 3:
        try:
            y, mo, da = parts
            return f"{y}/{int(mo):02d}/{int(da):02d}"
        except ValueError:
            pass
    return raw


def _sheet_value(field: str, value: Any) -> Any:
    """日期列写入飞书序列号，避免 Sheets API 把显示像日期的值存成文本。"""
    if field not in DATE_FIELDS or _is_blank(value):
        return _s(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    raw = _s(value).strip()[:10].replace("-", "/")
    try:
        parsed = datetime.strptime(raw, "%Y/%m/%d").date()
    except ValueError:
        return _s(value)
    return (parsed - _SHEET_DATE_EPOCH).days


def _record_values(rec: Mapping[str, Any]) -> list[Any]:
    return [_sheet_value(col, rec.get(col, "")) for col in COLUMNS]


def _column_number(column: str) -> int:
    number = 0
    for char in column.upper():
        number = number * 26 + ord(char) - ord("A") + 1
    return number


def _normalize_date_value_ranges(
    value_ranges: list[tuple[str, list[list[Any]]]],
) -> list[tuple[str, list[list[Any]]]]:
    """在最终 HTTP 边界强制 B/G/H 为数值日期，封住所有写入路径。"""
    date_fields_by_column = {2: "发货时间", 7: "到港时间", 8: "签收时间"}
    normalized: list[tuple[str, list[list[Any]]]] = []
    for cell_range, rows in value_ranges:
        match = re.fullmatch(r"([A-Z]+)\d+(?::([A-Z]+)\d+)?", cell_range.upper())
        if not match:
            normalized.append((cell_range, rows))
            continue
        start_column = _column_number(match.group(1))
        converted_rows: list[list[Any]] = []
        for row in rows:
            converted_row = list(row)
            for offset, value in enumerate(converted_row):
                field = date_fields_by_column.get(start_column + offset)
                if field:
                    converted_row[offset] = _sheet_value(field, value)
            converted_rows.append(converted_row)
        normalized.append((cell_range, converted_rows))
    return normalized

def _join(values: list[Any], sep: str = "; ") -> str:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        s = _s(v).strip()
        if s and s not in _PLACEHOLDERS and s not in seen:
            seen.add(s); out.append(s)
    return sep.join(out)

def _latest(values: list[Any]) -> str:
    vals = [_s(v).strip() for v in values if _s(v).strip()]
    return max(vals) if vals else ""

def _is_blank(v: Any) -> bool:
    return not _s(v).strip() or _s(v).strip() in _PLACEHOLDERS


def _now_shanghai_text() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime(
        "%Y/%m/%d %H:%M:%S"
    )


def _tracking_comparison_key(value: Any) -> str:
    """忽略纯格式空白差异，避免把同一轨迹误判为业务更新。"""
    return re.sub(r"\s+", " ", _s(value)).strip()


def _select_sheet_tracking(existing: Any, incoming: Any) -> tuple[str, bool]:
    """选择写入飞书的轨迹，避免旧快照覆盖已有值。

    货代后台可能把状态改成明确终态，但终态事件日期早于此前观察到的
    在途节点。明确终态允许纠正旧在途值；反过来，旧终态不能被较新的
    非终态快照冲掉。普通轨迹仍按事件时间单调更新。
    """
    old = _s(existing).strip()
    new = _s(incoming).strip()
    if not new:
        return old, bool(old)
    if not old:
        return new, False

    old_terminal = _is_confirmed_delivery_tracking(old)
    new_terminal = _is_confirmed_delivery_tracking(new)
    if old_terminal and not new_terminal:
        return old, True
    if new_terminal:
        return new, False

    old_event = _parse_ts(old)
    new_event = _parse_ts(new)
    if old_event and new_event and new_event[0] < old_event[0]:
        return old, True
    if old_event and not new_event:
        return old, True
    return new, False

# ── 取消单识别 ─────────────────────────────────────────────────────────────────

_CANCEL_KW = ("已取消", "取消", "作废", "cancelled", "canceled", "cancel")
_NOT_CANCEL_KW = ("未取消", "not cancelled", "not canceled")

def _is_cancelled(row: dict[str, Any]) -> bool:
    vals = [row.get("status"), row.get("latest_tracking")]
    raw = row.get("raw")
    if isinstance(raw, dict):
        for k, v in raw.items():
            kl = _s(k).lower()
            if "status" in kl or "state" in kl or "cancel" in kl or "状态" in _s(k):
                vals.append(v)
    text = " ".join(_s(v) for v in vals).casefold()
    if any(kw in text for kw in _NOT_CANCEL_KW):
        return False
    return any(kw in text for kw in _CANCEL_KW)

# ── ETA 提取 ───────────────────────────────────────────────────────────────────

_ETA_DATE = r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2})"
_ETA_TAG = re.compile(r"ETA[:：]\s*" + _ETA_DATE, re.I)
_ETA_BEFORE = re.compile(_ETA_DATE + r"\s*到[达港]")
_ETA_AFTER = re.compile(r"到[达港](?:时间)?[:：]?\s*" + _ETA_DATE)

def _norm_eta(raw: str) -> str:
    d = raw.replace(".", "-").replace("/", "-").split("-")
    if len(d) == 2:
        d = [str(datetime.now(timezone(timedelta(hours=8))).year)] + d
    y, mo, da = d
    return f"{y}/{int(mo):02d}/{int(da):02d}"

def _extract_eta(row: dict[str, Any]) -> str:
    eta = _s(row.get("expected_arrival_at")).strip()
    if eta:
        return _fmt_date(eta)
    text = _s(row.get("latest_tracking"))
    m = _ETA_TAG.search(text) or _ETA_BEFORE.search(text) or _ETA_AFTER.search(text)
    return _norm_eta(m.group(1)) if m else ""

# ── 轨迹解析 ───────────────────────────────────────────────────────────────────

_TS_RE = re.compile(r"(\d{2,4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?")

def _parse_ts(line: str) -> tuple[str, str] | None:
    line = _s(line).strip()
    if not line or line in _PLACEHOLDERS:
        return None
    m = _TS_RE.search(line)
    if not m:
        return None
    y, mo, d, hh, mi, ss = m.groups()
    y = y if len(y) == 4 else f"20{y}"
    ts = f"{y}/{int(mo):02d}/{int(d):02d} {int(hh or 0):02d}:{mi or '00'}:{ss or '00'}"
    desc = (line[:m.start()] + " " + line[m.end():]).strip().strip("|｜-—:：()（） ").strip()
    return ts, desc

def _is_internal_status_code(s: str) -> bool:
    """纯单个英文单词的状态码（如 Split/Predicted/Internet/WORKING）是货代内部单据状态，
    非物流轨迹，对运营无意义。中文状态、带时间戳或多词叙述（DELIVERED[...]）不算。"""
    return bool(re.fullmatch(r"[A-Za-z]+", s.strip()))

def _tracking_text(row: dict[str, Any]) -> str:
    tracking = _s(row.get("latest_tracking")).strip()
    status = _s(row.get("status")).strip()
    if _parse_ts(tracking):
        return tracking
    # 轨迹为空时才考虑用状态兜底，但内部状态码（Split/Predicted 等）直接留空
    if _is_blank(tracking):
        if _is_blank(status) or _is_internal_status_code(status):
            return ""
        return status
    if not _is_blank(status) and not _is_internal_status_code(status) and status not in tracking:
        return f"{tracking}（状态：{status}）"
    return tracking

def _format_tracking(rows: list[dict[str, Any]]) -> str:
    values = [_tracking_text(r) for r in rows]
    entries = [e for e in (_parse_ts(v) for v in values) if e]
    if not entries:
        return next((v for v in values if v and v not in _PLACEHOLDERS), "")
    ts, desc = max(entries, key=lambda e: e[0])
    return f"{ts}  {desc}" if desc else ts


def _should_use_tail_tracking(
    freight_tracking: str,
    tail_tracking: str,
    *,
    tail_available: bool,
    tail_delivered: str,
    tail_refresh_failed: bool,
) -> bool:
    """UPS 只有在完整签收或节点比货代更新时才覆盖货代轨迹。"""
    if not tail_available:
        return False
    if tail_refresh_failed and freight_tracking:
        return False
    freight_event = _parse_ts(freight_tracking)
    tail_event = _parse_ts(tail_tracking)
    if freight_event and not tail_event:
        return False
    if freight_event and tail_event:
        # 全箱签收只决定 H 列可以落签收日，不代表旧的 UPS
        # 节点可以覆盖更新的货代节点。已签收时允许同一时刻的
        # UPS 摘要；在途时仍要求 UPS 严格更晚。
        if tail_delivered:
            return tail_event[0] >= freight_event[0]
        return tail_event[0] > freight_event[0]
    return True


_CONFIRMED_DELIVERY_STATUS_RE = re.compile(
    r"(?:sign|signed|delivered|delivery completed|签收|已签收|已派送|已送达)",
    re.I,
)


def _is_confirmed_delivery_tracking(value: Any) -> bool:
    """只有明确的完成态文案才算签收。

    “签收后回传 POD”、“待签收”、“正在派送”等只是未来/进行中语义，
    不能触发终态缓存和签收时间。
    """
    text = _s(value).strip()
    parsed = _parse_ts(text)
    description = parsed[1] if parsed else text
    return is_confirmed_delivery_description(description)


def _row_has_explicit_delivery(row: Mapping[str, Any]) -> bool:
    """判断当前货代列表数据本身是否明确为终态。"""
    if not _is_blank(row.get("delivered_at")):
        # 交付 UPS/已移交快递服务商/预计送仓阶段回填的 delivered_at 不是签收终态。
        if not _tracking_contradicts_delivery(row.get("latest_tracking")):
            return True
    status = _s(row.get("status")).strip()
    if status and _CONFIRMED_DELIVERY_STATUS_RE.fullmatch(status):
        return True
    return _is_confirmed_delivery_tracking(row.get("latest_tracking"))


def _tracking_contradicts_delivery(value: Any) -> bool:
    """轨迹明确表明货物尚未签收——交接给尾程（“交付 UPS/FEDEX”“已移交
    快递服务商”“in transit”）或仍是未来/在途语义（“预计/计划送仓”“待签收”），
    且没有任何明确签收文案。此时货代回填的 delivered_at 只是交接/预计时间，
    不能当签收时间采信。"""
    text = _s(value).strip()
    parsed = _parse_ts(text)
    description = parsed[1] if parsed else text
    if is_confirmed_delivery_description(description):
        return False
    return is_carrier_handoff_description(description) or (
        is_pending_delivery_description(description)
    )


def _delivered_time(row: dict[str, Any]) -> str:
    d = _s(row.get("delivered_at")).strip()
    if d:
        # 聆风等在“交付 UPS/FEDEX”阶段就回填 delivered_time，长河在
        # “已移交快递服务商”时同理，斑马“预计美时X送仓”也会带上时间。
        # 这类交接/预计时间不是签收时间，若当前轨迹明确是交接/在途/未来
        # 语义且无签收文案，不能采信货代给的 delivered_at。
        if not _tracking_contradicts_delivery(_tracking_text(row)):
            return _fmt_date(d)
    tracking = _tracking_text(row)
    if not _is_confirmed_delivery_tracking(tracking):
        return ""
    p = _parse_ts(tracking)
    if not p:
        return ""
    # 详情备注有时在后补录时写明真实签收日，例如：
    # 2026-08-08 23:23:10  实际6-30货物已签收。H 列应使用 6-30，
    # 而不是备注录入日 8-08。
    actual = re.search(
        r"实际\s*(?:(\d{4})[-/.])?(\d{1,2})[-/.](\d{1,2})"
        r"[^。；;\n]{0,20}(?:已签收|签收)",
        p[1],
        re.I,
    )
    if actual:
        year = actual.group(1) or p[0][:4]
        return f"{year}/{int(actual.group(2)):02d}/{int(actual.group(3)):02d}"
    return _fmt_date(p[0])

# ── 发货时间口径 ───────────────────────────────────────────────────────────────

def _shipping_time(row: dict[str, Any]) -> str:
    if row.get("provider") in ("zebra", "hengyuan"):
        return _s(row.get("received_at")).strip() or _s(row.get("created_at")).strip()
    return _s(row.get("created_at")).strip()

# ── 货代数据抓取 ───────────────────────────────────────────────────────────────

def _make_args(page: int, page_size: int, created_range: str | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        page=page, page_size=page_size, active_tab="all",
        created_range=created_range, date_range=None, start_date=None, end_date=None,
        delivered_range=None, picking_range=None, keywords="", service="",
        order_state="", status="", business_type=None,
        hub_in_ids="", dest_ids="", no="", nos="", sorts="",
    )

def _within_days(created_at: str, since: str) -> bool:
    ca = _s(created_at).strip()[:10].replace("/", "-")
    return not ca or ca >= since


def _delivered_cache_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _s(row.get("provider")).strip(),
        _s(row.get("raw_id")).strip(),
        _norm_fba(row.get("fba_no")),
    )


def _tracking_number_list(value: Any) -> list[str]:
    """拆分跟踪号文本，去重并保持原顺序。"""
    values: list[str] = []
    for part in re.split(r"[\r\n,;|]+", _s(value)):
        number = part.strip()
        if number and number not in values:
            values.append(number)
    return values


def _cached_tracking_number_value(
    row: Mapping[str, Any], cached_value: Any,
) -> str:
    """过滤珩远历史缓存里的主运单号，只保留真实子单跟踪号。

    珩远的 ``waybillnumber``（如 SHW...）是货代主单号，不是箱件跟踪号。
    旧缓存可能曾把它作为无跟踪号时的兜底写入；当同一票已有真实 UPS
    子单时，不能继续把主单号回灌到飞书跟踪号列。
    """
    cached_numbers = _tracking_number_list(cached_value)
    if _s(row.get("provider")).strip() != "hengyuan":
        return _s(cached_value).strip()

    waybill = _s(row.get("shipment_no")).strip()
    current_numbers = _tracking_number_list(row.get("carrier_tracking_no"))
    if waybill and len(cached_numbers) > 1:
        filtered = [number for number in cached_numbers if number != waybill]
        if filtered:
            return "\n".join(filtered)
    if waybill and cached_numbers == [waybill] and current_numbers:
        return "\n".join(current_numbers)
    return "\n".join(cached_numbers)


def apply_delivered_shipment_cache(
    rows: list[dict[str, Any]],
    delivered_shipments: Mapping[tuple[str, str, str], Mapping[str, Any]],
) -> int:
    """复用数据库已确认签收结果，避免再次请求货代逐单详情。"""
    applied = 0
    for row in rows:
        cached = delivered_shipments.get(_delivered_cache_key(row))
        if not cached:
            continue
        cached_tracking_source = _s(
            cached.get("latest_tracking_source")
        ).strip() or "provider"
        cached_tracking = _s(cached.get("latest_tracking")).strip()
        if cached_tracking:
            # 保留 DWD 终态轨迹及其真实来源。UPS 轨迹不能
            # 写回 latest_tracking 伪装成货代轨迹，但分组时必须
            # 把它作为独立候选，否则飞书会停在更旧的 UPS 缓存节点。
            row["_cached_terminal_tracking"] = cached_tracking
            row["_cached_terminal_tracking_source"] = cached_tracking_source
        # 旧版曾把“签收后回传 POD”这类未来语义误判为终态。
        # 这种污染缓存不得再跳过详情或覆盖当前列表数据。
        cached_event = _parse_ts(cached_tracking)
        cached_description = cached_event[1] if cached_event else cached_tracking
        if cached_tracking_source == "provider" and cached_tracking:
            # 除了明确的未来语义，旧版还会因“请留意官网递送情况”
            # 中的“递送”二字误判终态。若缓存文案不是明确完成态，
            # 且当前列表也没有签收状态/签收时间，不得继续复用该缓存。
            if is_pending_delivery_description(cached_description) or (
                not _is_confirmed_delivery_tracking(cached_tracking)
                and not _row_has_explicit_delivery(row)
            ):
                continue

        current_tracking = _s(row.get("latest_tracking")).strip()
        current_event = _parse_ts(current_tracking)
        current_is_newer = bool(
            current_event
            and cached_event
            and current_event[0] > cached_event[0]
        )

        cached_number = cached.get("carrier_tracking_no")
        if cached_number not in (None, ""):
            filtered_number = _cached_tracking_number_value(row, cached_number)
            if filtered_number:
                row["carrier_tracking_no"] = filtered_number

        # DWD 当前轨迹可能已经切到 UPS 尾程。它不能再伪装成货代轨迹
        # 回灌到 provider 行；UPS 结果由尾程缓存独立恢复。货代列表页若已有
        # 时间更晚的轨迹，必须保留新值，不能被旧终态缓存覆盖。
        if cached_tracking_source == "provider" and cached_tracking:
            if not current_tracking or not current_is_newer:
                row["latest_tracking"] = cached_tracking

        delivered_values = [row.get("delivered_at"), cached.get("delivered_at")]
        if current_is_newer and _is_confirmed_delivery_tracking(current_tracking):
            delivered_values.append(current_event[0])  # type: ignore[index]
        delivered_at = _latest(delivered_values)
        if delivered_at:
            row["delivered_at"] = delivered_at
        row["_tracking_terminal_cached"] = True
        applied += 1
    return applied

def fetch_all(
    providers: list[str],
    days: int,
    *,
    captured_rows: list[dict[str, Any]] | None = None,
    failures: list[str] | None = None,
    delivered_shipments: Mapping[
        tuple[str, str, str], Mapping[str, Any]
    ] | None = None,
) -> list[dict[str, Any]]:
    today = datetime.now(timezone(timedelta(hours=8)))
    since = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    created_range = f"{since}:{today.strftime('%Y-%m-%d')}"
    all_rows: list[dict[str, Any]] = []
    for name in providers:
        try:
            provider = get_provider(name)
            provider.ensure_token()
            server_side = provider.config.kind not in ("itdida", "hengyuan", "agl")
            collected: list[dict[str, Any]] = []
            cached_terminal = 0
            page = 1
            while True:
                try:
                    params = build_list_params(_make_args(page, PAGE_SIZE, created_range if server_side else None), provider.config)
                    rows = provider.extract_rows(provider.list_shipments(params))
                    if not rows:
                        break
                    normalized = provider.normalize_rows(rows, include_raw=True)
                    if delivered_shipments:
                        cached_terminal += apply_delivered_shipment_cache(
                            normalized,
                            delivered_shipments,
                        )
                    if captured_rows is not None:
                        # 数据库旁路需要保留取消单/缺 FBA 原始记录；这里与 active
                        # 共用同一批字典，后续 enrich 的轨迹也会同步反映到 captured_rows。
                        captured_rows.extend(normalized)
                    active = [r for r in normalized if not _is_cancelled(r)]
                    if not server_side:
                        kept = [r for r in active if _within_days(_shipping_time(r), since)]
                        # 斑马：立即丰富本页数据，ViewState 还是新鲜的
                        enrichable = [
                            row
                            for row in kept
                            if not row.get("_tracking_terminal_cached")
                        ]
                        if enrichable:
                            try:
                                provider.enrich_rows_with_tracking(enrichable)  # type: ignore[attr-defined]
                            except (AttributeError, Exception):
                                pass
                        collected.extend(kept)
                        if not kept:
                            break
                    else:
                        collected.extend(active)
                    if len(rows) < PAGE_SIZE:
                        break
                    page += 1
                    if not server_side and page > _ZEBRA_MAX_PAGES:
                        print(f"   [{name}] ⚠️ 达翻页上限，停止", file=sys.stderr)
                        break
                except Exception as exc:
                    print(f"   [{name}] 翻页 {page} 失败: {exc}，已收集 {len(collected)} 条", file=sys.stderr)
                    if not collected:
                        raise
                    if failures is not None:
                        failures.append(f"{name} 翻页 {page}: {exc}")
                    break
            all_rows.extend(collected)
            # 聆风系(server_side)翻完全部页后，批量丰富多箱跟踪号
            if server_side and collected:
                enrichable = [
                    row
                    for row in collected
                    if not row.get("_tracking_terminal_cached")
                ]
                try:
                    provider.enrich_rows_with_tracking(enrichable)  # type: ignore[attr-defined]
                except (AttributeError, Exception) as exc:
                    if str(exc):
                        print(f"   [{name}] 详情丰富跳过: {exc}", file=sys.stderr)
            print(
                f"   [{name}] {len(collected)} 条"
                f"（已签收缓存跳过详情 {cached_terminal} 条）",
                file=sys.stderr,
            )
        except Exception as exc:
            print(f"   [{name}] ⚠️ 失败: {exc}", file=sys.stderr)
            if failures is not None:
                failures.append(f"{name}: {exc}")
    return all_rows

# ── FBA 号分组合并 ─────────────────────────────────────────────────────────────

def group_by_fba(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    groups: dict[str, list[dict]] = {}
    dropped = 0
    for r in rows:
        if _is_cancelled(r):
            continue
        fba = _norm_fba(r.get("fba_no"))
        if not fba:
            dropped += 1
            continue
        groups.setdefault(fba, []).append(r)
    merged = []
    for fba, items in groups.items():
        freight_tracking = _format_tracking(items)
        tail_tracking, tail_available = tail_tracking_for_rows(items)
        tail_delivered = tail_delivered_time_for_rows(items)
        tail_refresh_failed = any(
            bool(
                it.get("_tail_tracking_lookup_failed")
                or it.get("_tail_tracking_refresh_failed")
            )
            for it in items
        )
        tail_switched = _should_use_tail_tracking(
            freight_tracking,
            tail_tracking,
            tail_available=tail_available,
            tail_delivered=tail_delivered,
            tail_refresh_failed=tail_refresh_failed,
        )
        selected_tracking = tail_tracking if tail_switched else freight_tracking
        selected_is_tail = tail_switched
        for item in items:
            cached_tracking = _s(
                item.get("_cached_terminal_tracking")
            ).strip()
            if not cached_tracking:
                continue
            chosen, preserved = _select_sheet_tracking(
                selected_tracking,
                cached_tracking,
            )
            if not preserved and chosen == cached_tracking:
                selected_is_tail = (
                    _s(item.get("_cached_terminal_tracking_source")).strip()
                    == "ups_tail_windows"
                )
            selected_tracking = chosen
        tail_switched = selected_is_tail
        merged.append({
            "FBA单号":  fba,
            "发货时间": _fmt_date(_latest([_shipping_time(it) for it in items])),
            "收货渠道": _join([it.get("service_channel") for it in items]),
            "轨迹信息": selected_tracking,
            "货代":     _join([it.get("provider_name") for it in items]),
            "跟踪单号": _join([it.get("carrier_tracking_no") for it in items], "\n"),
            "到港时间": _latest([_extract_eta(it) for it in items]),
            "签收时间": _latest(
                [_delivered_time(it) for it in items] + [tail_delivered]
            ),
            "录入方式": "自动录入",
            "备注": _tracking_source_remark(tail_switched),
            # 详情接口失败时，列表页只能提供粗粒度状态/部分跟踪号。已有行
            # 更新必须跳过 D/F/H，避免把历史详细轨迹覆盖成“已签收”等状态。
            "_tracking_enrich_failed": any(
                bool(it.get("_tracking_enrich_failed")) for it in items
            ),
            "_tail_tracking_switched": tail_switched,
            # 同一 FBA 可能有多个箱号分批查询。只要已有一个
            # 可切换的实体节点，D/J 允许使用已缓存结果；所有箱号
            # 都没有结果时才保留飞书旧值。
            "_tail_tracking_lookup_failed": (
                not tail_switched and tail_refresh_failed
            ),
        })
    return merged, dropped

# ── 飞书电子表格操作 ───────────────────────────────────────────────────────────

def _norm_fba(v: Any) -> str:
    """标准化 FBA 号：只保留 FBA[A-Z0-9]+ 匹配部分，消除空格/大小写差异。"""
    m = re.search(r"FBA[A-Z0-9]+", _s(v).strip().upper())
    return m.group(0) if m else ""

def get_existing_records(
    *,
    remarks: dict[str, str] | None = None,
    trackings: dict[str, str] | None = None,
) -> dict[str, int]:
    """返回 FBA号 → 行号(1-based) 映射；可选同时收集备注和当前轨迹。"""
    mapping: dict[str, int] = {}
    end_col = DATA_UPDATED_COLUMN if remarks is not None or trackings is not None else "A"
    for row_num, row in _iter_sheet_rows("A", end_col):
        fba = _norm_fba(row[0] if row else "")
        if fba:
            mapping[fba] = row_num
            if remarks is not None:
                remarks[fba] = _s(row[9] if len(row) > 9 else "").strip()
            if trackings is not None:
                trackings[fba] = _s(row[3] if len(row) > 3 else "").strip()
    print(f"   表中已有 {len(mapping)} 条", file=sys.stderr)
    return mapping

def _read_all_rows() -> list[tuple[int, list[str]]]:
    """读取表格所有数据行，逻辑值为 A:J 加 N 列更新时间。"""
    result: list[tuple[int, list[str]]] = []
    for row_num, row in _iter_sheet_rows("A", DATA_UPDATED_COLUMN):
        raw_vals = [_s(v).strip() for v in row]
        core_vals = (raw_vals[:len(COLUMNS)] + [""] * len(COLUMNS))[
            :len(COLUMNS)
        ]
        data_updated_at = raw_vals[13] if len(raw_vals) > 13 else ""
        vals = core_vals + [data_updated_at]
        if any(vals):
            result.append((row_num, vals))
    return result

# 随时间推进的列（索引对应 COLUMNS）：去重合并时取时间最新的值，而非靠行序，
# 否则重复行里旧轨迹可能盖掉新轨迹（D=轨迹 G=到港 H=签收）。
_TIME_COL_IDX = (3, 6, 7)

def _merge_row_values(rows: list[list[str]]) -> list[str]:
    """合并多行同 FBA 的数据：静态列取非空值(完整度高者优先)，
    时间列(轨迹/到港/签收)取时间最新的值，避免旧行盖掉新轨迹。"""
    rows_sorted = sorted(rows, key=lambda r: sum(1 for v in r if v), reverse=True)
    merged = list(rows_sorted[0])
    for row in rows_sorted[1:]:
        for j, v in enumerate(row):
            if not merged[j] and v:
                merged[j] = v
    # 时间列单独按最新覆盖
    for j in _TIME_COL_IDX:
        vals = [row[j] for row in rows if j < len(row)]
        newest = _latest_by_ts(vals)
        if j == 3 and newest and not _is_confirmed_delivery_tracking(newest):
            # 手工抄的短日期（如“6/15已签收”“10-20派送”）没有 4 位年份，
            # _parse_ts 解析不了，会被任意带完整时间戳的非终态文案盖掉。
            # 去重合并必须和 _select_sheet_tracking 一样保护已签收的轨迹，
            # 否则同一 FBA 改过货代时，旧的“已下单”会顶掉新的“已签收”。
            delivered = [v for v in vals if _is_confirmed_delivery_tracking(v)]
            if delivered:
                newest = _latest_by_ts(delivered) or delivered[0]
        if newest:
            merged[j] = newest
    if len(merged) > 9:
        merged[9] = _merge_duplicate_remarks(rows, merged[3])
    if len(merged) > 10:
        matching_updates = [
            row[10]
            for row in rows
            if len(row) > 10 and row[3] == merged[3] and row[10]
        ]
        fallback_updates = [row[10] for row in rows if len(row) > 10]
        merged[10] = _latest_by_ts(matching_updates or fallback_updates)
    return merged


def _merge_duplicate_remarks(rows: list[list[str]], merged_tracking: str) -> str:
    """去重时合并所有人工备注，轨迹来源跟随被选中的 D 列轨迹。"""
    manual_lines: list[str] = []
    fallback_source = ""
    selected_source = ""
    for row in rows:
        remark = row[9] if len(row) > 9 else ""
        for line in _s(remark).splitlines():
            clean = line.strip()
            if not clean:
                continue
            if _TRACKING_SOURCE_RE.fullmatch(clean):
                fallback_source = fallback_source or clean
                if len(row) > 3 and row[3] == merged_tracking:
                    selected_source = clean
            elif clean not in manual_lines:
                manual_lines.append(clean)
    source = selected_source or fallback_source
    if source:
        manual_lines.append(source)
    return "\n".join(manual_lines)

def _latest_by_ts(values: list[str]) -> str:
    """从多个含时间戳的值里取时间最新的原值；无可解析时间戳时回退到非空值。"""
    best = None
    for v in values:
        p = _parse_ts(v)
        if p and (best is None or p[0] > best[0]):
            best = (p[0], v)
    if best:
        return best[1]
    return next((_s(v).strip() for v in values if _s(v).strip()), "")

def dedup_sheet() -> int:
    """去除表格中重复的 FBA 号：合并信息后保留行号最小的行，清空其余行。"""
    from collections import defaultdict
    rows = _read_all_rows()
    if not rows:
        return 0
    groups: dict[str, list[tuple[int, list[str]]]] = defaultdict(list)
    for row_num, vals in rows:
        fba = _norm_fba(vals[0])
        if fba:
            groups[fba].append((row_num, vals))
    cleared = 0
    for fba, recs in groups.items():
        if len(recs) <= 1:
            continue
        recs_sorted = sorted(recs, key=lambda x: x[0])
        keep_row = recs_sorted[0][0]
        merged_vals = _merge_row_values([v for _, v in recs_sorted])
        sheet_vals = [
            _sheet_value(col, merged_vals[idx])
            for idx, col in enumerate(COLUMNS)
        ]
        _batch_write([
            (f"A{keep_row}:J{keep_row}", [sheet_vals]),
            (
                f"{DATA_UPDATED_COLUMN}{keep_row}:{DATA_UPDATED_COLUMN}{keep_row}",
                [[merged_vals[10]]],
            ),
        ])
        for dup_row, _ in recs_sorted[1:]:
            _batch_write([
                (f"A{dup_row}:J{dup_row}", [[""] * len(COLUMNS)]),
                (
                    f"{DATA_UPDATED_COLUMN}{dup_row}:{DATA_UPDATED_COLUMN}{dup_row}",
                    [[""]],
                ),
            ])
            cleared += 1
    if cleared:
        print(f"   去重: 清除 {cleared} 条重复行", file=sys.stderr)
    return cleared

def _row_ranges(row_num: int, rec: dict[str, Any]) -> list[tuple[str, list[list[Any]]]]:
    """构造某行的待写区域，跳过本次不能安全覆盖的旧值列。"""
    eta = _s(rec.get("到港时间", ""))
    skipped: set[int] = set()
    if not eta:
        skipped.add(6)  # G=到港时间：本次为空时保留旧值
    if not _s(rec.get("发货时间", "")).strip():
        # B=发货时间：本次为空时保留旧值。老行 created_at 缺失时若被
        # 覆盖为空，历史回填/手工维护的值会被每日同步清掉。
        skipped.add(1)
    if rec.get("_tracking_enrich_failed"):
        # D=轨迹、F=跟踪号、H=签收时间均依赖详情接口。详情失败时只更新
        # 其他可靠字段，下一轮 enrich 成功后再恢复正常覆盖。
        skipped.add(5)
        if not rec.get("_tail_tracking_switched"):
            skipped.update((3, 7))
    if rec.get("_preserve_existing_tracking"):
        # 旧终态/旧轨迹被保护时，相关签收列也不能被本次较弱快照清空。
        skipped.update((3, 7))
    values = _record_values(rec)
    ranges: list[tuple[str, list[list[Any]]]] = []
    start: int | None = None
    for idx in range(len(COLUMNS) + 1):
        should_skip = idx == len(COLUMNS) or idx in skipped
        if should_skip and start is not None:
            end = idx - 1
            start_col = chr(ord("A") + start)
            end_col = chr(ord("A") + end)
            ranges.append(
                (
                    f"{start_col}{row_num}:{end_col}{row_num}",
                    [values[start:idx]],
                )
            )
            start = None
        elif not should_skip and start is None:
            start = idx
    preserve_data_updated_at = bool(
        rec.get("_preserve_data_updated_at")
        or (
            rec.get("_tracking_enrich_failed")
            and not rec.get("_tail_tracking_switched")
        )
    )
    if not preserve_data_updated_at and DATA_UPDATED_FIELD in rec:
        ranges.append(
            (
                f"{DATA_UPDATED_COLUMN}{row_num}:{DATA_UPDATED_COLUMN}{row_num}",
                [[_s(rec.get(DATA_UPDATED_FIELD, ""))]],
            )
        )
    return ranges


def update_row(row_num: int, rec: dict[str, Any]) -> None:
    _batch_write(_row_ranges(row_num, rec))


def flush_updates(pairs: list[tuple[int, dict[str, Any]]], batch: int = 80) -> tuple[int, int]:
    """批量更新已有行。返回 (成功行数, 失败行数)；单批失败自动降级为逐行，隔离坏行。"""
    ok = fail = 0
    ranges: list[tuple[str, list[list[Any]]]] = []
    pending: list[tuple[int, dict[str, Any]]] = []

    def _flush() -> None:
        nonlocal ok, fail, ranges, pending
        if not ranges:
            return
        try:
            _batch_write(ranges)
            ok += len(pending)
        except Exception as exc:
            print(f"   ⚠️ 批量更新 {len(pending)} 行失败，降级逐行: {exc}", file=sys.stderr)
            for rn, rc in pending:
                try:
                    _batch_write(_row_ranges(rn, rc))
                    ok += 1
                except Exception as exc2:
                    fail += 1
                    print(f"   ⚠️ 行 {rn}({rc.get('FBA单号','')}) 更新失败: {exc2}", file=sys.stderr)
        ranges = []
        pending = []

    for row_num, rec in pairs:
        ranges.extend(_row_ranges(row_num, rec))
        pending.append((row_num, rec))
        if len(ranges) >= batch:
            _flush()
    _flush()
    return ok, fail

def batch_append(records: list[dict[str, Any]], start_row: int) -> int:
    if not records:
        return 0
    end_row = start_row + len(records) - 1
    values = [_record_values(rec) for rec in records]
    updated_values = [[_s(rec.get(DATA_UPDATED_FIELD, ""))] for rec in records]
    _batch_write([
        (f"A{start_row}:J{end_row}", values),
        (
            f"{DATA_UPDATED_COLUMN}{start_row}:{DATA_UPDATED_COLUMN}{end_row}",
            updated_values,
        ),
    ])
    return len(records)

# ── 主流程 ─────────────────────────────────────────────────────────────────────

def sync_rows_to_feishu(
    raw: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> FeishuSyncResult:
    """把已抓取并过滤的有效货件写入飞书，不重复请求货代接口。"""
    print(f"共抓取 {len(raw)} 条", file=sys.stderr)
    if not raw:
        return FeishuSyncResult(0, 0, 0, 0, 0)
    merged, dropped = group_by_fba(raw)
    print(f"合并为 {len(merged)} 个 FBA 号，丢弃无 FBA 号 {dropped} 条", file=sys.stderr)
    if dry_run:
        for rec in merged[:5]:
            print(json.dumps(rec, ensure_ascii=False), file=sys.stderr)
        print(f"dry-run，共 {len(merged)} 条待写入", file=sys.stderr)
        return FeishuSyncResult(len(merged), dropped, 0, 0, 0)
    dedup_sheet()
    existing_remarks: dict[str, str] = {}
    existing_trackings: dict[str, str] = {}
    existing = get_existing_records(
        remarks=existing_remarks,
        trackings=existing_trackings,
    )
    next_row = (max(existing.values()) + 1) if existing else 2
    to_create, to_update = [], []
    changed_at = _now_shanghai_text()
    for rec in merged:
        fba = rec["FBA单号"]
        if fba in existing:
            rec["备注"] = _merge_tracking_source_remark(
                existing_remarks.get(fba, ""),
                rec.get("备注", ""),
            )
            old_tracking = existing_trackings.get(fba, "")
            selected_tracking, preserve_existing = _select_sheet_tracking(
                old_tracking,
                rec.get("轨迹信息", ""),
            )
            if preserve_existing:
                rec["轨迹信息"] = selected_tracking
                rec["备注"] = existing_remarks.get(fba, rec.get("备注", ""))
                rec["_preserve_existing_tracking"] = True
            new_tracking = _s(rec.get("轨迹信息", "")).strip()
            tracking_write_safe = not (
                rec.get("_tracking_enrich_failed")
                and not rec.get("_tail_tracking_switched")
            )
            if (
                tracking_write_safe
                and new_tracking
                and _tracking_comparison_key(new_tracking)
                != _tracking_comparison_key(old_tracking)
            ):
                rec[DATA_UPDATED_FIELD] = changed_at
            else:
                rec["_preserve_data_updated_at"] = True
            to_update.append((existing[fba], rec))
        else:
            if _s(rec.get("轨迹信息", "")).strip():
                rec[DATA_UPDATED_FIELD] = changed_at
            to_create.append(rec)
    updated, failed = flush_updates(to_update)
    created = batch_append(to_create, next_row)
    last_data_row = max(
        max(existing.values(), default=1),
        next_row + created - 1 if created else 1,
    )
    _ensure_date_column_formats(last_data_row)
    msg = f"完成: 新增 {created} 条, 更新 {updated} 条"
    if failed:
        msg += f", 失败 {failed} 条"
    print(msg, file=sys.stderr)
    return FeishuSyncResult(
        len(merged),
        dropped,
        created,
        updated,
        failed,
    )


def sync(
    providers: list[str],
    days: int,
    dry_run: bool,
) -> FeishuSyncResult:
    print(f"\n开始同步 货代 → 飞书 (最近 {days} 天)  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", file=sys.stderr)
    raw = fetch_all(providers, days)
    return sync_rows_to_feishu(raw, dry_run=dry_run)


def main() -> None:
    providers, days, dry_run = DEFAULT_PROVIDERS, DEFAULT_DAYS, False
    args, i = sys.argv[1:], 0
    while i < len(args):
        if args[i] == "--days" and i + 1 < len(args):
            days = int(args[i + 1]); i += 2
        elif args[i] == "--providers" and i + 1 < len(args):
            providers = [p.strip() for p in args[i + 1].split(",") if p.strip()]; i += 2
        elif args[i] == "--dry-run":
            dry_run = True; i += 1
        else:
            print(f"用法: {sys.argv[0]} [--days N] [--providers a,b] [--dry-run]", file=sys.stderr)
            sys.exit(1)
    unknown = [p for p in providers if p not in PROVIDERS]
    if unknown:
        print(f"未知货代: {unknown}，可选: {sorted(PROVIDERS)}", file=sys.stderr)
        sys.exit(1)
    sync(providers, days, dry_run)


if __name__ == "__main__":
    main()
