from __future__ import annotations

import unittest

from logistics.tail_tracking import (
    _select_query_numbers,
    enrich_rows_with_tail_tracking,
    tail_delivered_time_for_rows,
    tail_tracking_for_rows,
)
from logistics.tail_tracking_cache import TailTrackingCache
import tempfile
from pathlib import Path
from types import SimpleNamespace
from logistics.track17_frontend import Track17FrontendResponse
from sync_logistics_to_feishu import group_by_fba


def _result(number: str, status: str, date: str = "2026-07-30") -> dict:
    return {
        "tracking_number": number,
        "carrier_code": 100002,
        "carrier_names": ["UPS"],
        "state": "Success",
        "status": status,
        "sub_status": status,
        "latest_event": {
            "time_iso": f"{date}T10:21:24-04:00",
            "time_utc": f"{date}T14:21:24Z",
            "time_raw": {
                "date": date,
                "time": "10:21:24",
                "timezone": "-04:00",
            },
            "description": status,
            "location": "SMITHFIELD, NC, US",
            "stage": status,
        },
        "event_count": 1,
        "events": [],
        "has_tracking": True,
    }


class FakeClient:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def track_many(self, numbers):
        self.calls.append(list(numbers))
        return Track17FrontendResponse(self.results, 1, 1)


class TailTrackingTests(unittest.TestCase):
    def _row(self, number="1Z035B4X0303476325"):
        return {
            "provider": "zebra",
            "provider_name": "斑马",
            "fba_no": "FBA19TAIL001",
            "carrier_tracking_no": number,
            "latest_tracking": "2026/07/28 09:00:00  目的港清关完成",
        }

    def test_label_created_does_not_replace_freight_tracking(self) -> None:
        row = self._row()
        enrich_rows_with_tail_tracking(
            [row],
            client=FakeClient([_result(row["carrier_tracking_no"], "InfoReceived")]),
        )

        merged, _ = group_by_fba([row])

        self.assertEqual(
            merged[0]["轨迹信息"],
            "2026/07/28 09:00:00  目的港清关完成",
        )
        self.assertFalse(merged[0]["_tail_tracking_switched"])

    def test_physical_scan_switches_without_mutating_freight_row(self) -> None:
        row = self._row()
        original = row["latest_tracking"]
        enrich_rows_with_tail_tracking(
            [row],
            client=FakeClient([_result(row["carrier_tracking_no"], "InTransit")]),
        )

        merged, _ = group_by_fba([row])

        self.assertEqual(row["latest_tracking"], original)
        self.assertTrue(merged[0]["_tail_tracking_switched"])
        self.assertIn("UPS 1Z035B4X0303476325 运输中", merged[0]["轨迹信息"])

    def test_stale_partial_ups_falls_back_to_newer_provider_tracking(self) -> None:
        row = self._row()
        row["latest_tracking"] = "2026/08/06 16:41:40  已递送"
        result = _result(row["carrier_tracking_no"], "InTransit", "2026-08-06")
        result["latest_event"]["time_raw"]["time"] = "04:42:00"
        result["latest_event"]["time_iso"] = "2026-08-06T04:42:00-04:00"
        result["latest_event"]["time_utc"] = "2026-08-06T08:42:00Z"
        row["_tail_tracking_expected_numbers"] = [row["carrier_tracking_no"]]
        row["_tail_tracking_results"] = [result]

        merged, _ = group_by_fba([row])

        self.assertEqual(
            merged[0]["轨迹信息"],
            "2026/08/06 16:41:40  已递送",
        )
        self.assertFalse(merged[0]["_tail_tracking_switched"])
        self.assertEqual(merged[0]["备注"], "轨迹来源：货代轨迹")

    def test_tail_refresh_failure_falls_back_to_provider_tracking(self) -> None:
        row = self._row()
        row["_tail_tracking_results"] = [
            _result(row["carrier_tracking_no"], "InTransit", "2026-08-07")
        ]
        row["_tail_tracking_refresh_failed"] = True

        merged, _ = group_by_fba([row])

        self.assertEqual(
            merged[0]["轨迹信息"],
            "2026/07/28 09:00:00  目的港清关完成",
        )
        self.assertFalse(merged[0]["_tail_tracking_switched"])
        self.assertTrue(merged[0]["_tail_tracking_lookup_failed"])

    def test_multi_box_delivery_time_requires_every_box_delivered(self) -> None:
        first = self._row("1Z035B4X0303476325")
        second = self._row("1Z035B4X0326922684")
        first["_tail_tracking_results"] = [
            _result(first["carrier_tracking_no"], "Delivered")
        ]
        second["_tail_tracking_results"] = [
            _result(second["carrier_tracking_no"], "InTransit")
        ]

        self.assertEqual(tail_delivered_time_for_rows([first, second]), "")
        text, switched = tail_tracking_for_rows([first, second])
        self.assertTrue(switched)
        self.assertIn("1/2箱已签收", text)
        self.assertIn(
            "最新箱：1Z035B4X0303476325；状态：已递送",
            text,
        )

        second["_tail_tracking_results"] = [
            _result(second["carrier_tracking_no"], "Delivered", "2026-07-31")
        ]
        self.assertEqual(
            tail_delivered_time_for_rows([first, second]),
            "2026/07/31",
        )
        delivered_text, switched = tail_tracking_for_rows([first, second])
        self.assertTrue(switched)
        self.assertIn(
            "UPS尾程：2/2箱已签收；最后签收箱：1Z035B4X0326922684；"
            "地点：SMITHFIELD, NC, US",
            delivered_text,
        )

    def test_provider_delivered_rows_are_not_queried_again(self) -> None:
        row = self._row()
        row["delivered_at"] = "2026/07/31 09:00:00"
        client = FakeClient([])

        stats = enrich_rows_with_tail_tracking([row], client=client)

        self.assertEqual(stats.candidates, 0)
        self.assertNotIn("_tail_tracking_results", row)

    def test_provider_delivered_text_is_not_queried_again(self) -> None:
        row = self._row()
        row["latest_tracking"] = "2026/07/31 09:00:00  已递送"
        client = FakeClient([])

        stats = enrich_rows_with_tail_tracking([row], client=client)

        self.assertEqual(stats.candidates, 0)
        self.assertEqual(client.calls, [])

    def test_provider_delivered_multibox_still_queries_every_box(self) -> None:
        first = "1Z035B4X0303476325"
        second = "1Z035B4X0326922684"
        row = self._row(f"{first}\n{second}")
        row["delivered_at"] = "2026/07/31 09:00:00"
        client = FakeClient(
            [_result(first, "Delivered"), _result(second, "InTransit")]
        )

        stats = enrich_rows_with_tail_tracking([row], client=client)

        self.assertEqual(stats.candidates, 2)
        self.assertEqual(client.calls, [[first, second]])
        self.assertEqual(tail_delivered_time_for_rows([row]), "")

    def test_provider_delivered_multibox_across_rows_still_queries(self) -> None:
        first = self._row("1Z035B4X0303476325")
        second = self._row("1Z035B4X0326922684")
        first["delivered_at"] = "2026/07/31 09:00:00"
        second["delivered_at"] = "2026/07/31 09:00:00"
        client = FakeClient(
            [
                _result(first["carrier_tracking_no"], "Delivered"),
                _result(second["carrier_tracking_no"], "InTransit"),
            ]
        )

        stats = enrich_rows_with_tail_tracking([first, second], client=client)

        self.assertEqual(stats.candidates, 2)
        self.assertEqual(
            client.calls,
            [[first["carrier_tracking_no"], second["carrier_tracking_no"]]],
        )
        self.assertEqual(tail_delivered_time_for_rows([first, second]), "")

    def test_provider_delivered_multibox_only_refreshes_unresolved_cache(self) -> None:
        first = "1Z035B4X0303476325"
        second = "1Z035B4X0326922684"
        row = self._row(f"{first}\n{second}")
        row["delivered_at"] = "2026/07/31 09:00:00"
        state = {"now": 1000.0}
        client = FakeClient([_result(second, "Delivered", "2026-08-13")])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            in_transit_ttl_hours=1,
            clock=lambda: state["now"],
        ) as cache:
            cache.record_success(first, _result(first, "Delivered"))
            cache.record_success(second, _result(second, "InTransit"))
            state["now"] += 3600
            stats = enrich_rows_with_tail_tracking(
                [row],
                client=client,
                cache=cache,
                now=state["now"],
            )

        self.assertEqual(stats.queried, 1)
        self.assertEqual(client.calls, [[second]])
        self.assertEqual(tail_delivered_time_for_rows([row]), "2026/08/13")

    def test_cache_limits_queries_and_reuses_success(self) -> None:
        rows = [
            self._row("1Z035B4X0303476325"),
            {**self._row("1Z035B4X0326922684"), "fba_no": "FBA19TAIL002"},
            {**self._row("1Z035B4X0326922685"), "fba_no": "FBA19TAIL003"},
        ]
        results = [
            _result(rows[0]["carrier_tracking_no"], "InTransit"),
            _result(rows[1]["carrier_tracking_no"], "InfoReceived"),
        ]
        client = FakeClient(results)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            clock=lambda: 1000.0,
        ) as cache:
            first = enrich_rows_with_tail_tracking(
                rows,
                client=client,
                cache=cache,
                max_queries=2,
                now=1000.0,
            )
            second_rows = [dict(row) for row in rows[:2]]
            for row in second_rows:
                row.pop("_tail_tracking_results", None)
                row.pop("_tail_tracking_lookup_failed", None)
            second = enrich_rows_with_tail_tracking(
                second_rows,
                client=client,
                cache=cache,
                max_queries=2,
                now=1001.0,
            )

        self.assertEqual(first.queried, 2)
        self.assertEqual(first.returned, 2)
        self.assertEqual(first.deferred, 1)
        self.assertEqual(second.queried, 0)
        self.assertEqual(second.cached, 2)
        self.assertEqual(len(client.calls), 1)

    def test_daily_success_is_not_queried_again_after_eight_hours(self) -> None:
        row = self._row()
        number = row["carrier_tracking_no"]
        client = FakeClient([_result(number, "InTransit")])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            clock=lambda: 1000.0,
        ) as cache:
            cache.record_success(number, _result(number, "InTransit"))
            stats = enrich_rows_with_tail_tracking(
                [row],
                client=client,
                cache=cache,
                now=1000.0 + 8 * 3600,
            )

        self.assertEqual(stats.queried, 0)
        self.assertEqual(client.calls, [])

    def test_morning_policy_only_retries_failures_from_today(self) -> None:
        failed = self._row("1Z035B4X0303476325")
        new = {**self._row("1Z035B4X0326922684"), "fba_no": "FBA19NEW002"}
        state = {"now": 100000.0}
        client = FakeClient([_result(failed["carrier_tracking_no"], "InTransit")])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            failure_retry_hours=6,
            clock=lambda: state["now"],
        ) as cache:
            cache.record_failure(failed["carrier_tracking_no"], "temporary")
            # 08:00补查凌晨失败项时不继续受普通6小时
            # 失败退避限制；它是当天唯一次固定补查机会。
            state["now"] += 1
            stats = enrich_rows_with_tail_tracking(
                [failed, new],
                client=client,
                cache=cache,
                query_policy="failed_today",
                now=state["now"],
            )

        self.assertEqual(stats.queried, 1)
        self.assertEqual(client.calls, [[failed["carrier_tracking_no"]]])

    def test_midday_policy_reads_cache_without_network(self) -> None:
        cached = self._row()
        new = {**self._row("1Z035B4X0326922684"), "fba_no": "FBA19NEW002"}
        client = FakeClient([])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            clock=lambda: 1000.0,
        ) as cache:
            cache.record_success(
                cached["carrier_tracking_no"],
                _result(cached["carrier_tracking_no"], "InTransit"),
            )
            stats = enrich_rows_with_tail_tracking(
                [cached, new],
                client=client,
                cache=cache,
                query_policy="none",
                now=1000.0 + 30 * 3600,
            )

        self.assertEqual(stats.queried, 0)
        self.assertEqual(stats.cached, 1)
        self.assertEqual(client.calls, [])

    def test_stale_cache_survives_refresh_failure(self) -> None:
        row = self._row()
        number = row["carrier_tracking_no"]
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            in_transit_ttl_hours=1,
            failure_retry_hours=2,
            clock=lambda: 1000.0,
        ) as cache:
            cache.record_success(number, _result(number, "InTransit"))

            class FailingClient:
                def track_many(self, _numbers):
                    raise RuntimeError("Windows offline")

            stats = enrich_rows_with_tail_tracking(
                [row],
                client=FailingClient(),
                cache=cache,
                max_queries=1,
                now=1000.0 + 3600,
            )

        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.returned, 1)
        self.assertTrue(row["_tail_tracking_results"])
        self.assertNotIn("_tail_tracking_lookup_failed", row)

    def test_provider_delivery_uses_cache_without_network_request(self) -> None:
        row = self._row()
        row["latest_tracking"] = "2026/07/31 09:00:00  已递送"
        number = row["carrier_tracking_no"]
        client = FakeClient([])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            clock=lambda: 1000.0,
        ) as cache:
            cache.record_success(number, _result(number, "Delivered"))
            stats = enrich_rows_with_tail_tracking(
                [row],
                client=client,
                cache=cache,
                now=1001.0,
            )

        self.assertEqual(stats.candidates, 0)
        self.assertEqual(stats.cached, 1)
        self.assertEqual(client.calls, [])
        merged, _ = group_by_fba([row])
        # 缓存可以用来确认签收日，但旧 UPS 节点不能
        # 覆盖更晚的货代签收轨迹。
        self.assertFalse(merged[0]["_tail_tracking_switched"])
        self.assertEqual(
            merged[0]["轨迹信息"],
            "2026/07/31 09:00:00  已递送",
        )
        self.assertEqual(merged[0]["签收时间"], "2026/07/31")

    def test_recent_unresolved_number_precedes_historical_refresh(self) -> None:
        recent = "1Z035B4X0303476325"
        historical = "1Z035B4X0326922684"
        rows = {
            recent: [
                {
                    "fba_no": "FBA19RECENT",
                    "latest_tracking": "2026/08/06 12:00:00 运输中",
                }
            ],
            historical: [
                {
                    "fba_no": "FBA19OLD",
                    "latest_tracking": "2026/07/01 12:00:00 运输中",
                }
            ],
        }
        entries = {
            historical: SimpleNamespace(
                result=_result(historical, "InTransit")
            )
        }

        selected = _select_query_numbers(
            [historical, recent],
            rows,
            entries,
            1,
            1785988800.0,  # 2026-08-06 12:00:00 Asia/Shanghai
        )

        self.assertEqual(selected, [recent])

    def test_partial_multibox_cache_never_marks_delivered(self) -> None:
        row = self._row("1Z035B4X0303476325\n1Z035B4X0326922684")
        row["_tail_tracking_expected_numbers"] = [
            "1Z035B4X0303476325",
            "1Z035B4X0326922684",
        ]
        row["_tail_tracking_results"] = [
            _result("1Z035B4X0303476325", "Delivered")
        ]

        text, switched = tail_tracking_for_rows([row])

        self.assertTrue(switched)
        self.assertIn("1/2箱已签收", text)
        self.assertEqual(tail_delivered_time_for_rows([row]), "")

        row["_tail_tracking_lookup_failed"] = True
        merged, _ = group_by_fba([row])
        self.assertFalse(merged[0]["_tail_tracking_switched"])
        self.assertTrue(merged[0]["_tail_tracking_lookup_failed"])
        self.assertEqual(
            merged[0]["轨迹信息"],
            "2026/07/28 09:00:00  目的港清关完成",
        )
        self.assertEqual(
            merged[0]["备注"],
            "轨迹来源：货代轨迹",
        )


if __name__ == "__main__":
    unittest.main()
