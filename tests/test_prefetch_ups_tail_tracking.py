from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from logistics.tail_tracking_cache import TailTrackingCache
from prefetch_ups_tail_tracking import (
    active_tracking_numbers,
    refresh_all_tracking_numbers,
)


FIRST = "1Z035B4X0303476325"
SECOND = "1Z035B4X0326922684"
THIRD = "1Z035B4X0326922685"


def _result(number: str, status: str = "InTransit") -> dict[str, object]:
    return {
        "tracking_number": number,
        "status": status,
        "has_tracking": True,
        "latest_event": {
            "stage": status,
            "time_iso": "2026-08-07T10:00:00-04:00",
        },
    }


class FakeClient:
    def __init__(self, fail_once: str = "") -> None:
        self.fail_once = fail_once
        self.calls: list[list[str]] = []
        self.last_failures: list[dict[str, str]] = []

    def track_many(self, numbers: list[str]) -> SimpleNamespace:
        self.calls.append(list(numbers))
        results = []
        self.last_failures = []
        for number in numbers:
            if number == self.fail_once:
                self.last_failures.append(
                    {"tracking_number": number, "error": "temporary"}
                )
                self.fail_once = ""
            else:
                results.append(_result(number))
        return SimpleNamespace(results=results)


class CircuitBreakingClient:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.last_failures: list[dict[str, str]] = []
        self.last_stopped_early = False

    def track_many(self, numbers: list[str]) -> SimpleNamespace:
        self.calls.append(list(numbers))
        self.last_stopped_early = True
        self.last_failures = [
            {"tracking_number": numbers[0], "error": "HTTP 401"},
            {"tracking_number": numbers[1], "error": "HTTP 401"},
            {
                "tracking_number": numbers[2],
                "error": "circuit_breaker: 连续失败达上限，本轮延后",
            },
        ]
        return SimpleNamespace(results=[])


class FullPrefetchTests(unittest.TestCase):
    def _cache(self) -> TailTrackingCache:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        cache = TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            clock=lambda: 1000.0,
        )
        self.addCleanup(cache.close)
        return cache

    def test_active_numbers_are_complete_deduplicated_and_skip_delivered(self) -> None:
        rows = [
            {"carrier_tracking_no": f"{FIRST}\n{SECOND}"},
            {"carrier_tracking_no": FIRST},
            {"carrier_tracking_no": THIRD, "delivered_at": "2026/08/07"},
        ]

        self.assertEqual(active_tracking_numbers(rows), [FIRST, SECOND])

    def test_provider_delivered_multibox_keeps_only_unconfirmed_number(self) -> None:
        cache = self._cache()
        cache.record_success(FIRST, _result(FIRST, "Delivered"))
        cache.record_success(SECOND, _result(SECOND, "InTransit"))
        rows = [
            {
                "fba_no": "FBA19MULTI",
                "carrier_tracking_no": FIRST,
                "delivered_at": "2026/08/06",
            },
            {
                "fba_no": "FBA19MULTI",
                "carrier_tracking_no": SECOND,
                "delivered_at": "2026/08/06",
            },
        ]

        self.assertEqual(
            active_tracking_numbers(rows, cache=cache),
            [SECOND],
        )

        cache.record_success(SECOND, _result(SECOND, "Delivered"))
        self.assertEqual(active_tracking_numbers(rows, cache=cache), [])

    def test_full_refresh_retries_failure_and_resumes_same_day(self) -> None:
        cache = self._cache()
        client = FakeClient(fail_once=SECOND)

        first = refresh_all_tracking_numbers(
            [FIRST, SECOND],
            client=client,
            cache=cache,
            fresh_since=900.0,
            batch_size=2,
            max_passes=2,
            retry_delay=0,
        )
        resumed = refresh_all_tracking_numbers(
            [FIRST, SECOND],
            client=client,
            cache=cache,
            fresh_since=900.0,
            batch_size=2,
            max_passes=2,
            retry_delay=0,
        )

        self.assertEqual(first.succeeded, 2)
        self.assertEqual(first.failed, 0)
        self.assertEqual(first.passes, 2)
        self.assertEqual(resumed.already_refreshed, 2)
        self.assertEqual(resumed.succeeded, 0)
        self.assertEqual(len(client.calls), 2)

    def test_full_refresh_stops_globally_when_windows_circuit_opens(self) -> None:
        cache = self._cache()
        client = CircuitBreakingClient()
        fourth = "1Z035B4X0326922686"

        stats = refresh_all_tracking_numbers(
            [FIRST, SECOND, THIRD, fourth],
            client=client,
            cache=cache,
            fresh_since=900.0,
            batch_size=3,
            max_passes=3,
            retry_delay=0,
        )

        self.assertTrue(stats.circuit_open)
        self.assertEqual(stats.failed, 4)
        self.assertEqual(stats.passes, 1)
        self.assertEqual(client.calls, [[FIRST, SECOND, THIRD]])
        entries = cache.get_many([FIRST, SECOND, THIRD, fourth])
        self.assertEqual(entries[FIRST].failure_count, 1)
        self.assertEqual(entries[SECOND].failure_count, 1)
        self.assertNotIn(THIRD, entries)
        self.assertNotIn(fourth, entries)


if __name__ == "__main__":
    unittest.main()
