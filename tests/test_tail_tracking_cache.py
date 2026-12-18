from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from logistics.tail_tracking_cache import TailTrackingCache


class TailTrackingCacheTests(unittest.TestCase):
    def _cache(self, now: list[float]) -> TailTrackingCache:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        cache = TailTrackingCache(
            Path(temporary.name) / "tail.sqlite3",
            in_transit_ttl_hours=6,
            info_ttl_hours=24,
            failure_retry_hours=2,
            clock=lambda: now[0],
        )
        self.addCleanup(cache.close)
        return cache

    def test_success_is_cached_until_status_ttl(self) -> None:
        now = [1000.0]
        cache = self._cache(now)
        number = "1Z035B4X0303476325"
        cache.record_success(number, {"tracking_number": number, "status": "InTransit"})

        entry = cache.get_many([number])[number]

        self.assertIsNotNone(entry.result)
        self.assertEqual(entry.last_success_at, now[0])
        self.assertFalse(entry.is_due(now[0] + 6 * 3600 - 1))
        self.assertTrue(entry.is_due(now[0] + 6 * 3600))

    def test_failure_backoff_keeps_previous_result(self) -> None:
        now = [1000.0]
        cache = self._cache(now)
        number = "1Z035B4X0303476325"
        cache.record_success(number, {"tracking_number": number, "status": "InTransit"})
        now[0] += 6 * 3600
        cache.record_failure(number, "HTTP 401")

        entry = cache.get_many([number])[number]

        self.assertIsNotNone(entry.result)
        self.assertEqual(entry.failure_count, 1)
        self.assertFalse(entry.is_due(now[0] + 2 * 3600 - 1))
        self.assertTrue(entry.is_due(now[0] + 2 * 3600))
