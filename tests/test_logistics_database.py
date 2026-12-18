from __future__ import annotations

import unittest

from logistics.database import (
    _REFRESH_LATEST_TRACKING_SQL,
    _UPSERT_FACT_SQL,
    _UPSERT_STAGING_SQL,
    _missing_source_accounts,
    build_database_record,
    split_tracking_numbers,
)


class TrackingNumberTests(unittest.TestCase):
    def test_split_tracking_numbers_deduplicates_without_reordering(self) -> None:
        self.assertEqual(
            split_tracking_numbers("1ZAAA\n1ZBBB；1ZAAA|1ZCCC"),
            ["1ZAAA", "1ZBBB", "1ZCCC"],
        )


class DatabaseRecordTests(unittest.TestCase):
    def test_build_record_parses_tracking_event_time_and_delivery(self) -> None:
        record = build_database_record(
            {
                "provider": "zebra",
                "provider_name": "斑马",
                "raw_id": "source-1",
                "shipment_no": "SHIP-1",
                "customer_no": " fba19ab1234 ",
                "fba_no": " fba19ab1234 ",
                "reference_no": "FBA19AB1234",
                "carrier_tracking_no": "1ZAAA\n1ZBBB\n1ZAAA",
                "service_channel": "海运",
                "status": "已签收",
                "latest_tracking": "2026-07-28 09:15:00  已签收",
                "received_at": "2026/07/01 08:00:00",
                "created_at": "2026/06/30 10:00:00",
                "raw": {"id": "source-1", "state": "delivered"},
            }
        )

        self.assertEqual(record["fba_no"], "FBA19AB1234")
        self.assertEqual(record["tracking_numbers"], ["1ZAAA", "1ZBBB"])
        self.assertEqual(
            record["latest_tracking_at"].isoformat(),
            "2026-07-28T09:15:00+08:00",
        )
        self.assertEqual(
            record["delivered_at"].isoformat(),
            "2026-07-28T00:00:00+08:00",
        )
        # 斑马发货时间按收货时间口径，保持现有飞书逻辑。
        self.assertEqual(
            record["shipping_at"].isoformat(),
            "2026-07-01T08:00:00+08:00",
        )
        self.assertIsNone(record["tail_tracking"])
        self.assertIsNone(record["tail_tracking_source"])

    def test_build_record_keeps_provider_and_ups_tail_events_separate(self) -> None:
        record = build_database_record(
            {
                "provider": "zebra",
                "provider_name": "斑马",
                "raw_id": "source-2",
                "fba_no": "FBA19TAIL001",
                "latest_tracking": "2026-08-01 10:00:00  货代已出库",
                "_tail_tracking_source": "ups_tail_windows",
                "_tail_tracking_results": [
                    {
                        "tracking_number": "1Z035B4X0326922684",
                        "has_tracking": True,
                        "status": "InTransit",
                        "latest_event": {
                            "stage": "InTransit",
                            "time_iso": "2026-08-06T12:30:00-04:00",
                            "location": "Louisville, KY",
                        },
                    }
                ],
                "raw": {"id": "source-2"},
            }
        )

        self.assertEqual(
            record["latest_tracking"],
            "2026-08-01 10:00:00  货代已出库",
        )
        self.assertEqual(record["tail_tracking_source"], "ups_tail_windows")
        self.assertIn("UPS 1Z035B4X0326922684 运输中", record["tail_tracking"])
        self.assertIsNotNone(record["tail_tracking_at"])

    def test_multibox_ups_delivery_uses_latest_box_date(self) -> None:
        first = "1Z035B4X0303476325"
        second = "1Z035B4X0326922684"
        record = build_database_record(
            {
                "provider": "hengyuan",
                "provider_name": "珩远",
                "raw_id": "source-multibox",
                "fba_no": "FBA19MULTIBOX",
                "carrier_tracking_no": f"{first}\n{second}",
                "delivered_at": "2026/08/06",
                "_tail_tracking_expected_numbers": [first, second],
                "_tail_tracking_results": [
                    {
                        "tracking_number": first,
                        "status": "Delivered",
                        "has_tracking": True,
                        "latest_event": {
                            "stage": "Delivered",
                            "time_iso": "2026-08-06T10:15:00-04:00",
                            "time_raw": {"date": "2026-08-06", "time": "10:15"},
                        },
                    },
                    {
                        "tracking_number": second,
                        "status": "Delivered",
                        "has_tracking": True,
                        "latest_event": {
                            "stage": "Delivered",
                            "time_iso": "2026-08-13T21:00:00-04:00",
                            "time_raw": {"date": "2026-08-13", "time": "21:00"},
                        },
                    },
                ],
                "raw": {"id": "source-multibox"},
            }
        )

        self.assertEqual(
            record["delivered_at"].isoformat(),
            "2026-08-13T00:00:00+08:00",
        )

    def test_cancelled_record_is_kept_for_database_staging(self) -> None:
        record = build_database_record(
            {
                "provider": "lfgjwl",
                "provider_name": "聆风",
                "raw_id": "cancelled-1",
                "fba_no": "FBA19ZZ9999",
                "status": "已取消",
                "raw": {"id": "cancelled-1", "status": "cancelled"},
            }
        )

        self.assertTrue(record["is_cancelled"])
        self.assertEqual(record["fba_no"], "FBA19ZZ9999")
        self.assertEqual(record["source_record_id"], "cancelled-1")


class LatestTrackingSqlTests(unittest.TestCase):
    def test_current_provider_terminal_has_priority_over_old_history(self) -> None:
        self.assertIn(
            "event.sync_run_id = affected.current_sync_run_id",
            _REFRESH_LATEST_TRACKING_SQL,
        )
        self.assertIn("event.tracking_source = 'provider'", _REFRESH_LATEST_TRACKING_SQL)
        self.assertIn("delivered|signed", _REFRESH_LATEST_TRACKING_SQL)
        self.assertGreaterEqual(
            _REFRESH_LATEST_TRACKING_SQL.count("current_sync_run_id"),
            2,
        )
        for sql in (_UPSERT_STAGING_SQL, _UPSERT_FACT_SQL):
            self.assertIn("EXCLUDED.shipment_status", sql)
            self.assertIn("EXCLUDED.latest_tracking", sql)
            self.assertIn("delivered|signed", sql)


class MissingSourceAccountTests(unittest.TestCase):
    """缺 meta.source_account 账号的货代会被写库 SQL 的 INNER JOIN 静默丢掉。"""

    class _FakeConnection:
        def __init__(self, known: list[str]) -> None:
            self.known = known
            self.queries: list[tuple[str, tuple[object, ...]]] = []

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> object:
            self.queries.append((sql, params))
            known = self.known

            class _Cursor:
                def fetchall(self_nonlocal) -> list[tuple[str]]:
                    return [(code,) for code in known]

            return _Cursor()

    def test_reports_providers_without_account_rows(self) -> None:
        connection = self._FakeConnection(["chhto", "angtai"])
        missing = _missing_source_accounts(
            connection, ["chhto", "angtai", "jiufang", "agl"]
        )
        self.assertEqual(missing, {"jiufang", "agl"})
        self.assertEqual(connection.queries[0][1][0], ["agl", "angtai", "chhto", "jiufang"])

    def test_returns_empty_set_when_all_accounts_registered(self) -> None:
        connection = self._FakeConnection(["jiufang", "agl"])
        self.assertEqual(_missing_source_accounts(connection, ["jiufang", "agl"]), set())

    def test_does_not_query_for_empty_provider_list(self) -> None:
        connection = self._FakeConnection([])
        self.assertEqual(_missing_source_accounts(connection, []), set())
        self.assertEqual(connection.queries, [])


if __name__ == "__main__":
    unittest.main()
