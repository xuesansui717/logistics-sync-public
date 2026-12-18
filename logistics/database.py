from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable


SHANGHAI_TZ = timezone(timedelta(hours=8))
_TRACKING_SPLIT_RE = re.compile(r"[\n\r,;，；|]+")

DeliveredShipmentKey = tuple[str, str, str]
DeliveredShipmentCache = dict[DeliveredShipmentKey, dict[str, Any]]


@dataclass(frozen=True)
class DatabaseSyncResult:
    sync_run_id: int
    rows_read: int
    raw_inserted: int
    staging_upserted: int
    facts_upserted: int
    tracking_numbers_upserted: int
    tracking_events_upserted: int
    invalid_fba_rows: int
    missing_account_rows: int = 0


_INPUT_COLUMNS = (
    "provider_code",
    "provider_name",
    "source_record_id",
    "fba_no",
    "shipment_no",
    "customer_no",
    "reference_no",
    "carrier_tracking_no",
    "tracking_numbers",
    "service_channel",
    "shipment_status",
    "is_cancelled",
    "latest_tracking",
    "latest_tracking_at",
    "latest_tracking_description",
    "tail_tracking",
    "tail_tracking_at",
    "tail_tracking_description",
    "tail_tracking_source",
    "depot",
    "warehouse_code",
    "warehouse_name",
    "country_code",
    "postal_code",
    "pieces",
    "actual_weight",
    "chargeable_weight",
    "volume_cbm",
    "amount",
    "currency_code",
    "shipping_at",
    "source_created_at",
    "received_at",
    "picked_at",
    "expected_arrival_at",
    "delivered_at",
    "source_payload",
    "payload_hash",
)


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text and text not in {"--", "-", "null", "None", "NULL"} else None


def _number(value: Any) -> Decimal | None:
    text = _clean(value)
    if text is None:
        return None
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def _datetime(value: Any) -> datetime | None:
    text = _clean(value)
    if text is None:
        return None
    normalized = text.replace("/", "-").replace("T", " ").strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = None
        for pattern in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
        ):
            try:
                parsed = datetime.strptime(normalized[:19], pattern)
                break
            except ValueError:
                continue
        if parsed is None:
            return None
    return parsed.replace(tzinfo=SHANGHAI_TZ) if parsed.tzinfo is None else parsed


def _json_value(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def split_tracking_numbers(value: Any) -> list[str]:
    text = _clean(value)
    if text is None:
        return []
    result: list[str] = []
    for part in _TRACKING_SPLIT_RE.split(text):
        number = part.strip()
        if number and number not in result:
            result.append(number)
    return result


def build_database_record(row: dict[str, Any]) -> dict[str, Any]:
    # 延迟导入，避免数据库模块反向影响现有飞书同步脚本的启动。
    from sync_logistics_to_feishu import (
        _delivered_time,
        _extract_eta,
        _is_cancelled,
        _norm_fba,
        _parse_ts,
        _shipping_time,
        _tracking_text,
    )
    from logistics.tail_tracking import (
        tail_delivered_time_for_rows,
        tail_tracking_for_rows,
    )

    provider_code = _clean(row.get("provider"))
    if provider_code is None:
        raise ValueError("物流记录缺少 provider")

    raw_payload = row.get("raw")
    if not isinstance(raw_payload, dict):
        raw_payload = {key: value for key, value in row.items() if key != "raw"}
    source_payload = _json_value(raw_payload)
    payload_json = json.dumps(
        source_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    payload_hash = hashlib.md5(payload_json.encode("utf-8")).hexdigest()

    source_record_id = (
        _clean(row.get("raw_id"))
        or _clean(row.get("shipment_no"))
        or _clean(row.get("reference_no"))
        or f"payload:{payload_hash}"
    )
    fba_no = _norm_fba(row.get("fba_no")) or None
    tracking_text = _clean(_tracking_text(row))
    tracking_at = None
    tracking_description = None
    if tracking_text:
        parsed_tracking = _parse_ts(tracking_text)
        if parsed_tracking:
            tracking_at = _datetime(parsed_tracking[0])
            tracking_description = _clean(parsed_tracking[1])

    tail_tracking, tail_switched = tail_tracking_for_rows([row])
    tail_tracking_text = _clean(tail_tracking) if tail_switched else None
    tail_tracking_at = None
    tail_tracking_description = None
    if tail_tracking_text:
        parsed_tail_tracking = _parse_ts(tail_tracking_text)
        if parsed_tail_tracking:
            tail_tracking_at = _datetime(parsed_tail_tracking[0])
            tail_tracking_description = _clean(parsed_tail_tracking[1])
    tail_tracking_source = (
        (_clean(row.get("_tail_tracking_source")) or "ups_tail_windows")
        if tail_tracking_text
        else None
    )

    carrier_tracking_no = _clean(row.get("carrier_tracking_no"))
    provider_delivered_at = _datetime(_delivered_time(row))
    tail_delivered_at = _datetime(tail_delivered_time_for_rows([row]))
    delivered_at = max(
        (
            value
            for value in (provider_delivered_at, tail_delivered_at)
            if value is not None
        ),
        default=None,
    )
    expected_arrival_at = _datetime(_extract_eta(row))

    return {
        "provider_code": provider_code,
        "provider_name": _clean(row.get("provider_name")) or provider_code,
        "source_record_id": source_record_id,
        "fba_no": fba_no,
        "shipment_no": _clean(row.get("shipment_no")),
        "customer_no": _clean(row.get("customer_no")),
        "reference_no": _clean(row.get("reference_no")),
        "carrier_tracking_no": carrier_tracking_no,
        "tracking_numbers": split_tracking_numbers(carrier_tracking_no),
        "service_channel": _clean(row.get("service_channel")),
        "shipment_status": _clean(row.get("status")),
        "is_cancelled": _is_cancelled(row),
        "latest_tracking": tracking_text,
        "latest_tracking_at": tracking_at,
        "latest_tracking_description": tracking_description,
        "tail_tracking": tail_tracking_text,
        "tail_tracking_at": tail_tracking_at,
        "tail_tracking_description": tail_tracking_description,
        "tail_tracking_source": tail_tracking_source,
        "depot": _clean(row.get("depot")),
        "warehouse_code": _clean(row.get("warehouse_code")),
        "warehouse_name": _clean(row.get("warehouse_name")),
        "country_code": _clean(row.get("country")),
        "postal_code": _clean(row.get("postal_code")),
        "pieces": _number(row.get("pieces")),
        "actual_weight": _number(row.get("actual_weight")),
        "chargeable_weight": _number(row.get("chargeable_weight")),
        "volume_cbm": _number(row.get("volume_cbm")),
        "amount": _number(row.get("amount")),
        "currency_code": _clean(row.get("currency")),
        "shipping_at": _datetime(_shipping_time(row)),
        "source_created_at": _datetime(row.get("created_at")),
        "received_at": _datetime(row.get("received_at")),
        "picked_at": _datetime(row.get("picked_at")),
        "expected_arrival_at": expected_arrival_at,
        "delivered_at": delivered_at,
        "source_payload": source_payload,
        "payload_hash": payload_hash,
    }


def prepare_database_records(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [build_database_record(row) for row in rows]


def database_connection_settings() -> dict[str, Any]:
    sync_password = os.getenv("PWD_RW_SYNC", "")
    if sync_password:
        user = os.getenv("RDS_SYNC_USER", "rw_sync")
        password = sync_password
    else:
        user = os.getenv("RDS_USER", "")
        password = os.getenv("RDS_PASSWORD", "")

    values: dict[str, Any] = {
        "host": os.getenv("RDS_HOST", ""),
        "port": int(os.getenv("RDS_PORT", "5432")),
        "dbname": os.getenv("RDS_DATABASE", ""),
        "user": user,
        "password": password,
        "sslmode": os.getenv("RDS_SSLMODE", "prefer"),
        "connect_timeout": 10,
    }
    missing = [
        name
        for name in ("host", "dbname", "user", "password")
        if not values[name]
    ]
    if missing:
        raise RuntimeError(f"缺少数据库配置: {', '.join(missing)}")
    return values


def load_delivered_shipment_cache(
    *,
    providers: Iterable[str],
    days: int,
) -> DeliveredShipmentCache:
    """读取已经确认签收的来源货件，供后续同步跳过昂贵的重复详情请求。

    缓存只包含 DWD 已确认 ``delivered_at`` 的记录，并把数据库中只增不删的
    多箱跟踪号一并带回。调用方仍会抓取货代列表和保存原始记录，只是不再为
    这些终态货件重复调用逐单详情接口。
    """
    try:
        import psycopg
    except ImportError as error:
        raise RuntimeError("缺少 psycopg，请先安装 requirements.txt") from error

    provider_list = list(dict.fromkeys(providers))
    if not provider_list:
        return {}

    settings = database_connection_settings()
    with psycopg.connect(**settings) as connection:
        rows = connection.execute(
            """
            SELECT
                fact.provider_code,
                fact.source_record_id,
                fact.fba_no,
                fact.latest_tracking,
                fact.latest_tracking_source,
                fact.delivered_at,
                COALESCE(
                    string_agg(
                        DISTINCT number.tracking_number,
                        E'\n'
                        ORDER BY number.tracking_number
                    ),
                    ''
                ) AS carrier_tracking_no
            FROM dwd.fact_logistics_shipment AS fact
            LEFT JOIN dwd.fact_logistics_tracking_number AS number
              ON number.logistics_fact_id = fact.logistics_fact_id
            WHERE fact.provider_code = ANY(%s)
              AND fact.delivered_at IS NOT NULL
              AND COALESCE(fact.shipping_at, fact.source_created_at)
                    >= now() - make_interval(days => %s)
            GROUP BY
                fact.provider_code,
                fact.source_record_id,
                fact.fba_no,
                fact.latest_tracking,
                fact.latest_tracking_source,
                fact.delivered_at
            """,
            (provider_list, max(int(days), 1)),
        ).fetchall()

    cache: DeliveredShipmentCache = {}
    for (
        provider_code,
        source_record_id,
        fba_no,
        latest_tracking,
        latest_tracking_source,
        delivered_at,
        carrier_tracking_no,
    ) in rows:
        key = (
            str(provider_code),
            str(source_record_id),
            str(fba_no).strip().upper(),
        )
        cache[key] = {
            "latest_tracking": latest_tracking,
            "latest_tracking_source": latest_tracking_source,
            "delivered_at": delivered_at,
            "carrier_tracking_no": carrier_tracking_no,
        }
    return cache


def _temp_table_sql() -> str:
    return """
        CREATE TEMP TABLE logistics_sync_input (
            provider_code text NOT NULL,
            provider_name text NOT NULL,
            source_record_id text NOT NULL,
            fba_no text,
            shipment_no text,
            customer_no text,
            reference_no text,
            carrier_tracking_no text,
            tracking_numbers text[] NOT NULL,
            service_channel text,
            shipment_status text,
            is_cancelled boolean NOT NULL,
            latest_tracking text,
            latest_tracking_at timestamptz,
            latest_tracking_description text,
            tail_tracking text,
            tail_tracking_at timestamptz,
            tail_tracking_description text,
            tail_tracking_source text,
            depot text,
            warehouse_code text,
            warehouse_name text,
            country_code text,
            postal_code text,
            pieces numeric(20, 6),
            actual_weight numeric(20, 6),
            chargeable_weight numeric(20, 6),
            volume_cbm numeric(20, 6),
            amount numeric(20, 6),
            currency_code text,
            shipping_at timestamptz,
            source_created_at timestamptz,
            received_at timestamptz,
            picked_at timestamptz,
            expected_arrival_at timestamptz,
            delivered_at timestamptz,
            source_payload jsonb NOT NULL,
            payload_hash text NOT NULL
        ) ON COMMIT DROP
    """


_INSERT_RAW_SQL = """
    INSERT INTO ods.source_api_raw (
        source_system_id,
        source_account_id,
        resource_code,
        source_record_id,
        source_record_version,
        source_created_at,
        source_updated_at,
        operation_type,
        payload,
        payload_hash,
        sync_run_id
    )
    SELECT DISTINCT
        system.source_system_id,
        account.source_account_id,
        'shipment',
        input.source_record_id,
        '',
        input.source_created_at,
        input.latest_tracking_at,
        CASE WHEN input.is_cancelled THEN 'delete' ELSE 'snapshot' END,
        input.source_payload,
        input.payload_hash,
        %(sync_run_id)s
    FROM logistics_sync_input AS input
    JOIN meta.source_system AS system
      ON system.source_code = 'logistics'
    JOIN meta.source_account AS account
      ON account.source_system_id = system.source_system_id
     AND account.account_code = input.provider_code
    ON CONFLICT (
        source_account_id,
        resource_code,
        source_record_id,
        source_record_version,
        payload_hash
    ) DO NOTHING
    RETURNING raw_id
"""


_UPSERT_STAGING_SQL = """
    WITH resolved_all AS (
        SELECT
            input.*,
            system.source_system_id,
            account.source_account_id,
            raw.raw_id
        FROM logistics_sync_input AS input
        JOIN meta.source_system AS system
          ON system.source_code = 'logistics'
        JOIN meta.source_account AS account
          ON account.source_system_id = system.source_system_id
         AND account.account_code = input.provider_code
        JOIN ods.source_api_raw AS raw
          ON raw.source_account_id = account.source_account_id
         AND raw.resource_code = 'shipment'
         AND raw.source_record_id = input.source_record_id
         AND raw.source_record_version = ''
         AND raw.payload_hash = input.payload_hash
    ),
    resolved AS (
        SELECT DISTINCT ON (
            source_account_id,
            source_record_id,
            COALESCE(fba_no, '')
        ) *
        FROM resolved_all
        ORDER BY
            source_account_id,
            source_record_id,
            COALESCE(fba_no, ''),
            (latest_tracking_at IS NOT NULL) DESC,
            latest_tracking_at DESC NULLS LAST,
            raw_id DESC
    )
    INSERT INTO stg.logistics_shipment (
        source_system_id,
        source_account_id,
        source_record_id,
        provider_code,
        provider_name,
        shipment_no,
        customer_no,
        fba_no,
        reference_no,
        carrier_tracking_no,
        service_channel,
        shipment_status,
        is_cancelled,
        latest_tracking,
        latest_tracking_at,
        depot,
        warehouse_code,
        warehouse_name,
        country_code,
        postal_code,
        pieces,
        actual_weight,
        chargeable_weight,
        volume_cbm,
        amount,
        currency_code,
        shipping_at,
        source_created_at,
        received_at,
        picked_at,
        expected_arrival_at,
        delivered_at,
        raw_id,
        sync_run_id,
        source_payload
    )
    SELECT
        source_system_id,
        source_account_id,
        source_record_id,
        provider_code,
        provider_name,
        shipment_no,
        customer_no,
        fba_no,
        reference_no,
        carrier_tracking_no,
        service_channel,
        shipment_status,
        is_cancelled,
        latest_tracking,
        latest_tracking_at,
        depot,
        warehouse_code,
        warehouse_name,
        country_code,
        postal_code,
        pieces,
        actual_weight,
        chargeable_weight,
        volume_cbm,
        amount,
        currency_code,
        shipping_at,
        source_created_at,
        received_at,
        picked_at,
        expected_arrival_at,
        delivered_at,
        raw_id,
        %(sync_run_id)s,
        source_payload
    FROM resolved
    ON CONFLICT (
        source_account_id,
        source_record_id,
        (COALESCE(fba_no, ''))
    ) DO UPDATE
    SET provider_name = EXCLUDED.provider_name,
        shipment_no = COALESCE(EXCLUDED.shipment_no, stg.logistics_shipment.shipment_no),
        customer_no = COALESCE(EXCLUDED.customer_no, stg.logistics_shipment.customer_no),
        reference_no = COALESCE(EXCLUDED.reference_no, stg.logistics_shipment.reference_no),
        carrier_tracking_no = COALESCE(
            EXCLUDED.carrier_tracking_no,
            stg.logistics_shipment.carrier_tracking_no
        ),
        service_channel = COALESCE(
            EXCLUDED.service_channel,
            stg.logistics_shipment.service_channel
        ),
        shipment_status = COALESCE(
            EXCLUDED.shipment_status,
            stg.logistics_shipment.shipment_status
        ),
        is_cancelled = EXCLUDED.is_cancelled,
        latest_tracking = CASE
            WHEN EXCLUDED.latest_tracking IS NULL
                THEN stg.logistics_shipment.latest_tracking
            WHEN (
                lower(coalesce(EXCLUDED.shipment_status, ''))
                    ~ '(^|[^a-z])(delivered|signed)([^a-z]|$)'
                OR coalesce(EXCLUDED.latest_tracking, '')
                    ~ '(已签收|签收成功|完成签收|已递送|递送完成|已派送|派送完成|已送达|送达完成|收件人已确认收到)'
            )
                THEN EXCLUDED.latest_tracking
            WHEN EXCLUDED.latest_tracking_at IS NOT NULL
             AND (
                    stg.logistics_shipment.latest_tracking_at IS NULL
                 OR EXCLUDED.latest_tracking_at >= stg.logistics_shipment.latest_tracking_at
             )
                THEN EXCLUDED.latest_tracking
            WHEN EXCLUDED.latest_tracking_at IS NULL
             AND stg.logistics_shipment.latest_tracking_at IS NULL
                THEN EXCLUDED.latest_tracking
            ELSE stg.logistics_shipment.latest_tracking
        END,
        latest_tracking_at = CASE
            WHEN (
                lower(coalesce(EXCLUDED.shipment_status, ''))
                    ~ '(^|[^a-z])(delivered|signed)([^a-z]|$)'
                OR coalesce(EXCLUDED.latest_tracking, '')
                    ~ '(已签收|签收成功|完成签收|已递送|递送完成|已派送|派送完成|已送达|送达完成|收件人已确认收到)'
            )
                THEN EXCLUDED.latest_tracking_at
            WHEN EXCLUDED.latest_tracking_at IS NULL
                THEN stg.logistics_shipment.latest_tracking_at
            WHEN stg.logistics_shipment.latest_tracking_at IS NULL
              OR EXCLUDED.latest_tracking_at >= stg.logistics_shipment.latest_tracking_at
                THEN EXCLUDED.latest_tracking_at
            ELSE stg.logistics_shipment.latest_tracking_at
        END,
        depot = COALESCE(EXCLUDED.depot, stg.logistics_shipment.depot),
        warehouse_code = COALESCE(
            EXCLUDED.warehouse_code,
            stg.logistics_shipment.warehouse_code
        ),
        warehouse_name = COALESCE(
            EXCLUDED.warehouse_name,
            stg.logistics_shipment.warehouse_name
        ),
        country_code = COALESCE(
            EXCLUDED.country_code,
            stg.logistics_shipment.country_code
        ),
        postal_code = COALESCE(EXCLUDED.postal_code, stg.logistics_shipment.postal_code),
        pieces = COALESCE(EXCLUDED.pieces, stg.logistics_shipment.pieces),
        actual_weight = COALESCE(
            EXCLUDED.actual_weight,
            stg.logistics_shipment.actual_weight
        ),
        chargeable_weight = COALESCE(
            EXCLUDED.chargeable_weight,
            stg.logistics_shipment.chargeable_weight
        ),
        volume_cbm = COALESCE(EXCLUDED.volume_cbm, stg.logistics_shipment.volume_cbm),
        amount = COALESCE(EXCLUDED.amount, stg.logistics_shipment.amount),
        currency_code = COALESCE(
            EXCLUDED.currency_code,
            stg.logistics_shipment.currency_code
        ),
        shipping_at = COALESCE(EXCLUDED.shipping_at, stg.logistics_shipment.shipping_at),
        source_created_at = COALESCE(
            EXCLUDED.source_created_at,
            stg.logistics_shipment.source_created_at
        ),
        received_at = COALESCE(EXCLUDED.received_at, stg.logistics_shipment.received_at),
        picked_at = COALESCE(EXCLUDED.picked_at, stg.logistics_shipment.picked_at),
        expected_arrival_at = COALESCE(
            EXCLUDED.expected_arrival_at,
            stg.logistics_shipment.expected_arrival_at
        ),
        delivered_at = CASE
            WHEN EXCLUDED.delivered_at IS NULL
                THEN stg.logistics_shipment.delivered_at
            WHEN stg.logistics_shipment.delivered_at IS NULL
              OR EXCLUDED.delivered_at >= stg.logistics_shipment.delivered_at
                THEN EXCLUDED.delivered_at
            ELSE stg.logistics_shipment.delivered_at
        END,
        raw_id = EXCLUDED.raw_id,
        sync_run_id = EXCLUDED.sync_run_id,
        source_payload = EXCLUDED.source_payload,
        last_seen_at = now(),
        updated_at = now()
    RETURNING logistics_stg_id
"""


_UPSERT_FACT_SQL = """
    INSERT INTO dwd.fact_logistics_shipment (
        source_system_id,
        source_account_id,
        source_record_id,
        fba_no,
        provider_code,
        provider_name,
        shipment_no,
        customer_no,
        reference_no,
        service_channel,
        shipment_status,
        is_cancelled,
        latest_tracking,
        latest_tracking_at,
        depot,
        warehouse_code,
        warehouse_name,
        country_code,
        postal_code,
        pieces,
        actual_weight,
        chargeable_weight,
        volume_cbm,
        amount,
        currency_code,
        shipping_at,
        source_created_at,
        received_at,
        picked_at,
        expected_arrival_at,
        delivered_at,
        raw_id,
        sync_run_id
    )
    SELECT
        source_system_id,
        source_account_id,
        source_record_id,
        fba_no,
        provider_code,
        provider_name,
        shipment_no,
        customer_no,
        reference_no,
        service_channel,
        shipment_status,
        is_cancelled,
        latest_tracking,
        latest_tracking_at,
        depot,
        warehouse_code,
        warehouse_name,
        country_code,
        postal_code,
        pieces,
        actual_weight,
        chargeable_weight,
        volume_cbm,
        amount,
        currency_code,
        shipping_at,
        source_created_at,
        received_at,
        picked_at,
        expected_arrival_at,
        delivered_at,
        raw_id,
        %(sync_run_id)s
    FROM stg.logistics_shipment
    WHERE sync_run_id = %(sync_run_id)s
      AND fba_no ~ '^FBA[A-Z0-9]+$'
    ON CONFLICT (source_account_id, source_record_id, fba_no) DO UPDATE
    SET provider_name = EXCLUDED.provider_name,
        shipment_no = COALESCE(EXCLUDED.shipment_no, dwd.fact_logistics_shipment.shipment_no),
        customer_no = COALESCE(EXCLUDED.customer_no, dwd.fact_logistics_shipment.customer_no),
        reference_no = COALESCE(
            EXCLUDED.reference_no,
            dwd.fact_logistics_shipment.reference_no
        ),
        service_channel = COALESCE(
            EXCLUDED.service_channel,
            dwd.fact_logistics_shipment.service_channel
        ),
        shipment_status = COALESCE(
            EXCLUDED.shipment_status,
            dwd.fact_logistics_shipment.shipment_status
        ),
        is_cancelled = EXCLUDED.is_cancelled,
        latest_tracking = CASE
            WHEN EXCLUDED.latest_tracking IS NULL
                THEN dwd.fact_logistics_shipment.latest_tracking
            WHEN (
                lower(coalesce(EXCLUDED.shipment_status, ''))
                    ~ '(^|[^a-z])(delivered|signed)([^a-z]|$)'
                OR coalesce(EXCLUDED.latest_tracking, '')
                    ~ '(已签收|签收成功|完成签收|已递送|递送完成|已派送|派送完成|已送达|送达完成|收件人已确认收到)'
            )
                THEN EXCLUDED.latest_tracking
            WHEN EXCLUDED.latest_tracking_at IS NOT NULL
             AND (
                    dwd.fact_logistics_shipment.latest_tracking_at IS NULL
                 OR EXCLUDED.latest_tracking_at >= dwd.fact_logistics_shipment.latest_tracking_at
             )
                THEN EXCLUDED.latest_tracking
            WHEN EXCLUDED.latest_tracking_at IS NULL
             AND dwd.fact_logistics_shipment.latest_tracking_at IS NULL
                THEN EXCLUDED.latest_tracking
            ELSE dwd.fact_logistics_shipment.latest_tracking
        END,
        latest_tracking_at = CASE
            WHEN (
                lower(coalesce(EXCLUDED.shipment_status, ''))
                    ~ '(^|[^a-z])(delivered|signed)([^a-z]|$)'
                OR coalesce(EXCLUDED.latest_tracking, '')
                    ~ '(已签收|签收成功|完成签收|已递送|递送完成|已派送|派送完成|已送达|送达完成|收件人已确认收到)'
            )
                THEN EXCLUDED.latest_tracking_at
            WHEN EXCLUDED.latest_tracking_at IS NULL
                THEN dwd.fact_logistics_shipment.latest_tracking_at
            WHEN dwd.fact_logistics_shipment.latest_tracking_at IS NULL
              OR EXCLUDED.latest_tracking_at >= dwd.fact_logistics_shipment.latest_tracking_at
                THEN EXCLUDED.latest_tracking_at
            ELSE dwd.fact_logistics_shipment.latest_tracking_at
        END,
        depot = COALESCE(EXCLUDED.depot, dwd.fact_logistics_shipment.depot),
        warehouse_code = COALESCE(
            EXCLUDED.warehouse_code,
            dwd.fact_logistics_shipment.warehouse_code
        ),
        warehouse_name = COALESCE(
            EXCLUDED.warehouse_name,
            dwd.fact_logistics_shipment.warehouse_name
        ),
        country_code = COALESCE(
            EXCLUDED.country_code,
            dwd.fact_logistics_shipment.country_code
        ),
        postal_code = COALESCE(
            EXCLUDED.postal_code,
            dwd.fact_logistics_shipment.postal_code
        ),
        pieces = COALESCE(EXCLUDED.pieces, dwd.fact_logistics_shipment.pieces),
        actual_weight = COALESCE(
            EXCLUDED.actual_weight,
            dwd.fact_logistics_shipment.actual_weight
        ),
        chargeable_weight = COALESCE(
            EXCLUDED.chargeable_weight,
            dwd.fact_logistics_shipment.chargeable_weight
        ),
        volume_cbm = COALESCE(EXCLUDED.volume_cbm, dwd.fact_logistics_shipment.volume_cbm),
        amount = COALESCE(EXCLUDED.amount, dwd.fact_logistics_shipment.amount),
        currency_code = COALESCE(
            EXCLUDED.currency_code,
            dwd.fact_logistics_shipment.currency_code
        ),
        shipping_at = COALESCE(EXCLUDED.shipping_at, dwd.fact_logistics_shipment.shipping_at),
        source_created_at = COALESCE(
            EXCLUDED.source_created_at,
            dwd.fact_logistics_shipment.source_created_at
        ),
        received_at = COALESCE(EXCLUDED.received_at, dwd.fact_logistics_shipment.received_at),
        picked_at = COALESCE(EXCLUDED.picked_at, dwd.fact_logistics_shipment.picked_at),
        expected_arrival_at = COALESCE(
            EXCLUDED.expected_arrival_at,
            dwd.fact_logistics_shipment.expected_arrival_at
        ),
        delivered_at = CASE
            WHEN EXCLUDED.delivered_at IS NULL
                THEN dwd.fact_logistics_shipment.delivered_at
            WHEN dwd.fact_logistics_shipment.delivered_at IS NULL
              OR EXCLUDED.delivered_at >= dwd.fact_logistics_shipment.delivered_at
                THEN EXCLUDED.delivered_at
            ELSE dwd.fact_logistics_shipment.delivered_at
        END,
        raw_id = EXCLUDED.raw_id,
        sync_run_id = EXCLUDED.sync_run_id,
        last_seen_at = now(),
        updated_at = now()
    RETURNING logistics_fact_id
"""


_UPSERT_TRACKING_NUMBERS_SQL = """
    WITH resolved AS (
        SELECT DISTINCT
            fact.logistics_fact_id,
            unnest(input.tracking_numbers) AS tracking_number
        FROM logistics_sync_input AS input
        JOIN meta.source_system AS system
          ON system.source_code = 'logistics'
        JOIN meta.source_account AS account
          ON account.source_system_id = system.source_system_id
         AND account.account_code = input.provider_code
        JOIN dwd.fact_logistics_shipment AS fact
          ON fact.source_account_id = account.source_account_id
         AND fact.source_record_id = input.source_record_id
         AND fact.fba_no = input.fba_no
        WHERE input.fba_no ~ '^FBA[A-Z0-9]+$'
    )
    INSERT INTO dwd.fact_logistics_tracking_number (
        logistics_fact_id,
        tracking_number
    )
    SELECT logistics_fact_id, tracking_number
    FROM resolved
    WHERE NULLIF(btrim(tracking_number), '') IS NOT NULL
    ON CONFLICT (logistics_fact_id, tracking_number) DO UPDATE
    SET last_seen_at = now()
    RETURNING tracking_number_id
"""


_UPSERT_TRACKING_EVENTS_SQL = """
    WITH resolved AS (
        SELECT
            fact.logistics_fact_id,
            input.*,
            raw.raw_id
        FROM logistics_sync_input AS input
        JOIN meta.source_system AS system
          ON system.source_code = 'logistics'
        JOIN meta.source_account AS account
          ON account.source_system_id = system.source_system_id
         AND account.account_code = input.provider_code
        JOIN dwd.fact_logistics_shipment AS fact
          ON fact.source_account_id = account.source_account_id
         AND fact.source_record_id = input.source_record_id
         AND fact.fba_no = input.fba_no
        JOIN ods.source_api_raw AS raw
          ON raw.source_account_id = account.source_account_id
         AND raw.resource_code = 'shipment'
         AND raw.source_record_id = input.source_record_id
         AND raw.source_record_version = ''
         AND raw.payload_hash = input.payload_hash
        WHERE input.fba_no ~ '^FBA[A-Z0-9]+$'
    ), events AS (
        SELECT
            logistics_fact_id,
            latest_tracking_at AS event_at,
            latest_tracking_description AS event_description,
            latest_tracking AS tracking_text,
            'provider'::text AS tracking_source,
            shipment_status,
            raw_id
        FROM resolved
        WHERE NULLIF(btrim(latest_tracking), '') IS NOT NULL

        UNION ALL

        SELECT
            logistics_fact_id,
            tail_tracking_at AS event_at,
            tail_tracking_description AS event_description,
            tail_tracking AS tracking_text,
            tail_tracking_source AS tracking_source,
            shipment_status,
            raw_id
        FROM resolved
        WHERE NULLIF(btrim(tail_tracking), '') IS NOT NULL
          AND NULLIF(btrim(tail_tracking_source), '') IS NOT NULL
    ), deduplicated AS (
        SELECT DISTINCT
            logistics_fact_id,
            event_at,
            event_description,
            tracking_text,
            tracking_source,
            md5(tracking_text) AS tracking_hash,
            shipment_status,
            raw_id
        FROM events
    )
    INSERT INTO dwd.fact_logistics_tracking_event (
        logistics_fact_id,
        event_at,
        event_description,
        tracking_text,
        tracking_hash,
        tracking_source,
        shipment_status,
        raw_id,
        sync_run_id
    )
    SELECT
        logistics_fact_id,
        event_at,
        event_description,
        tracking_text,
        tracking_hash,
        tracking_source,
        shipment_status,
        raw_id,
        %(sync_run_id)s
    FROM deduplicated
    ON CONFLICT (logistics_fact_id, tracking_source, tracking_hash) DO UPDATE
    SET event_at = COALESCE(
            EXCLUDED.event_at,
            dwd.fact_logistics_tracking_event.event_at
        ),
        event_description = COALESCE(
            EXCLUDED.event_description,
            dwd.fact_logistics_tracking_event.event_description
        ),
        shipment_status = COALESCE(
            EXCLUDED.shipment_status,
            dwd.fact_logistics_tracking_event.shipment_status
        ),
        raw_id = EXCLUDED.raw_id,
        sync_run_id = EXCLUDED.sync_run_id,
        last_observed_at = now()
    RETURNING tracking_event_id
"""


_REFRESH_LATEST_TRACKING_SQL = """
    WITH affected AS (
        SELECT fact.logistics_fact_id, fact.sync_run_id AS current_sync_run_id
        FROM dwd.fact_logistics_shipment AS fact
        WHERE fact.sync_run_id = %(sync_run_id)s
    ),
    latest AS (
        SELECT DISTINCT ON (event.logistics_fact_id)
            event.logistics_fact_id,
            event.tracking_text,
            event.event_at,
            event.tracking_source,
            affected.current_sync_run_id
        FROM dwd.fact_logistics_tracking_event AS event
        JOIN affected
          ON affected.logistics_fact_id = event.logistics_fact_id
        ORDER BY
            event.logistics_fact_id,
            -- 货代后台可能把历史在途单修正为已签收，签收日期反而更早。
            -- 当前同步明确返回的货代终态应优先于旧历史事件；UPS 尾程
            -- 仍按事件时间参与排序，不被历史货代终态无条件压过。
            (
                event.sync_run_id = affected.current_sync_run_id
                AND event.tracking_source = 'provider'
                AND (
                    lower(coalesce(event.shipment_status, ''))
                        ~ '(^|[^a-z])(delivered|signed)([^a-z]|$)'
                    OR coalesce(event.event_description, '')
                        ~ '(已签收|签收成功|完成签收|已递送|递送完成|已派送|派送完成|已送达|送达完成|收件人已确认收到)'
                )
            ) DESC,
            (event.event_at IS NOT NULL) DESC,
            event.event_at DESC NULLS LAST,
            event.last_observed_at DESC,
            event.tracking_event_id DESC
    )
    UPDATE dwd.fact_logistics_shipment AS fact
    SET latest_tracking = latest.tracking_text,
        latest_tracking_at = latest.event_at,
        latest_tracking_source = latest.tracking_source,
        updated_at = now()
    FROM latest
    WHERE fact.logistics_fact_id = latest.logistics_fact_id
"""


def _returned_count(cursor: Any) -> int:
    return len(cursor.fetchall())


def _record_quality_results(connection: Any, sync_run_id: int) -> None:
    """为统一平台规则写入本次物流同步的质量结果。"""
    connection.execute(
        """
        WITH metrics(rule_code, metric_value) AS (
            VALUES
                ('sync_run_completed'::text, 1::numeric),
                (
                    'logistics_fact_nonempty'::text,
                    (SELECT COUNT(*)::numeric FROM dwd.fact_logistics_shipment)
                )
        ), evaluated AS (
            SELECT
                rule.data_quality_rule_id,
                rule.rule_code,
                rule.checked_table,
                rule.comparison_operator,
                rule.threshold_value,
                rule.failure_severity,
                metrics.metric_value,
                CASE
                    WHEN rule.comparison_operator = 'eq'
                        THEN metrics.metric_value = rule.threshold_value
                    WHEN rule.comparison_operator = 'gte'
                        THEN metrics.metric_value >= rule.threshold_value
                    WHEN rule.comparison_operator = 'lte'
                        THEN metrics.metric_value <= rule.threshold_value
                    ELSE false
                END AS passed
            FROM meta.data_quality_rule AS rule
            JOIN metrics USING (rule_code)
            WHERE rule.enabled
        )
        INSERT INTO meta.data_quality_result (
            data_quality_rule_id, check_code, checked_table, status,
            affected_rows, message, details, job_code, sync_run_id,
            metric_value, threshold_value
        )
        SELECT
            data_quality_rule_id,
            rule_code,
            checked_table,
            CASE WHEN passed THEN 'pass' ELSE failure_severity END,
            metric_value::bigint,
            rule_code || ': value=' || metric_value::text ||
                ', expected ' || comparison_operator || ' ' ||
                threshold_value::text,
            jsonb_build_object('operator', comparison_operator),
            'logistics_shipment',
            %s,
            metric_value,
            threshold_value
        FROM evaluated
        """,
        (sync_run_id,),
    )


def _missing_source_accounts(
    connection: Any,
    provider_codes: Iterable[str],
) -> set[str]:
    """找出 meta.source_account 里没登记（或未启用）的货代代码。

    写库 SQL 以 INNER JOIN meta.source_account（account_code = provider_code）
    解析 source_account_id，缺账号的货代会被**静默丢弃**且 run 仍是 success。
    2026-11-17 查到九方/AGL 因此漏了整批数据，这里显式报出来，
    避免以后新增货代时重复踩坑（补账号见数据平台迁移 113）。
    """
    codes = sorted({str(code) for code in provider_codes if code})
    if not codes:
        return set()
    rows = connection.execute(
        """
        SELECT account.account_code
        FROM meta.source_account AS account
        JOIN meta.source_system AS system
          ON system.source_system_id = account.source_system_id
        WHERE system.source_code = 'logistics'
          AND account.account_code = ANY(%s)
          AND account.enabled
        """,
        (codes,),
    ).fetchall()
    known = {str(row[0]) for row in rows}
    return {code for code in codes if code not in known}


def sync_logistics_rows(
    rows: Iterable[dict[str, Any]],
    *,
    providers: Iterable[str],
    days: int,
) -> DatabaseSyncResult:
    try:
        import psycopg
        from psycopg.types.json import Jsonb
    except ImportError as error:
        raise RuntimeError(
            "缺少 psycopg，请先安装 requirements.txt"
        ) from error

    prepared = prepare_database_records(rows)
    settings = database_connection_settings()
    provider_list = list(providers)
    run_id = 0

    with psycopg.connect(**settings) as connection:
        missing_accounts = _missing_source_accounts(connection, provider_list)
        missing_account_rows = 0
        if missing_accounts:
            skipped_by_provider = Counter(
                record["provider_code"]
                for record in prepared
                if record["provider_code"] in missing_accounts
            )
            missing_account_rows = sum(skipped_by_provider.values())
            print(
                "⚠️  数据库缺少来源账号 meta.source_account，以下货代的明细会被丢弃"
                "（飞书正常，数据库不回写）: "
                + ", ".join(
                    f"{code}={count}条"
                    for code, count in skipped_by_provider.most_common()
                )
                + "；请让数据平台补 meta.source_account 账号行",
                file=sys.stderr,
            )

        run_id = connection.execute(
            """
            INSERT INTO meta.sync_run (
                job_code,
                status,
                window_start,
                window_end,
                rows_read,
                details
            )
            VALUES (
                'logistics_shipment',
                'running',
                now() - make_interval(days => %s),
                now(),
                %s,
                jsonb_build_object('providers', %s::jsonb, 'days', %s)
            )
            RETURNING sync_run_id
            """,
            (
                days,
                len(prepared),
                json.dumps(provider_list, ensure_ascii=False),
                days,
            ),
        ).fetchone()[0]
        connection.commit()

        try:
            with connection.transaction():
                connection.execute(_temp_table_sql())
                copy_sql = (
                    "COPY logistics_sync_input ("
                    + ", ".join(_INPUT_COLUMNS)
                    + ") FROM STDIN"
                )
                with connection.cursor().copy(copy_sql) as copy:
                    for record in prepared:
                        values = [
                            Jsonb(record[column])
                            if column == "source_payload"
                            else record[column]
                            for column in _INPUT_COLUMNS
                        ]
                        copy.write_row(values)

                params = {"sync_run_id": run_id}
                raw_inserted = _returned_count(
                    connection.execute(_INSERT_RAW_SQL, params)
                )
                staging_upserted = _returned_count(
                    connection.execute(_UPSERT_STAGING_SQL, params)
                )
                facts_upserted = _returned_count(
                    connection.execute(_UPSERT_FACT_SQL, params)
                )
                tracking_numbers_upserted = _returned_count(
                    connection.execute(_UPSERT_TRACKING_NUMBERS_SQL, params)
                )
                tracking_events_upserted = _returned_count(
                    connection.execute(_UPSERT_TRACKING_EVENTS_SQL, params)
                )
                connection.execute(_REFRESH_LATEST_TRACKING_SQL, params)

                invalid_fba_rows = sum(
                    1 for record in prepared if not record["fba_no"]
                )
                skipped_rows = invalid_fba_rows + missing_account_rows
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET status = 'success',
                        finished_at = now(),
                        rows_inserted = %s,
                        rows_updated = %s,
                        rows_skipped = %s,
                        details = details || jsonb_build_object(
                            'staging_upserted', %s,
                            'facts_upserted', %s,
                            'tracking_numbers_upserted', %s,
                            'tracking_events_upserted', %s,
                            'tracking_rule', 'event_time_monotonic',
                            'missing_source_accounts', %s::jsonb,
                            'missing_source_account_rows', %s
                        )
                    WHERE sync_run_id = %s
                    """,
                    (
                        raw_inserted,
                        staging_upserted,
                        skipped_rows,
                        staging_upserted,
                        facts_upserted,
                        tracking_numbers_upserted,
                        tracking_events_upserted,
                        json.dumps(sorted(missing_accounts), ensure_ascii=False),
                        missing_account_rows,
                        run_id,
                    ),
                )
                _record_quality_results(connection, run_id)
        except Exception as error:
            connection.rollback()
            connection.execute(
                """
                UPDATE meta.sync_run
                SET status = 'failed',
                    finished_at = now(),
                    rows_failed = %s,
                    error_message = %s
                WHERE sync_run_id = %s
                """,
                (len(prepared), f"{type(error).__name__}: {error}"[:2000], run_id),
            )
            connection.commit()
            raise

    return DatabaseSyncResult(
        sync_run_id=run_id,
        rows_read=len(prepared),
        raw_inserted=raw_inserted,
        staging_upserted=staging_upserted,
        facts_upserted=facts_upserted,
        tracking_numbers_upserted=tracking_numbers_upserted,
        tracking_events_upserted=tracking_events_upserted,
        invalid_fba_rows=invalid_fba_rows,
        missing_account_rows=missing_account_rows,
    )
