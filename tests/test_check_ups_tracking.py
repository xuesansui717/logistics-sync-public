from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import check_ups_tracking as check


class SequentialUpsTrackingTests(unittest.TestCase):
    def test_failure_isolated_and_later_number_still_runs(self) -> None:
        numbers = ["1Z0000000000000001", "1Z0000000000000002"]

        class Client:
            max_attempts = 1

            def track(self, number):
                if number == numbers[0]:
                    raise RuntimeError("HTTP 401")
                return SimpleNamespace(
                    attempts=1,
                    transport="http",
                    tracked_date_time="now",
                    details=[{"trackingNumber": number}],
                )

        with patch.dict(
            "os.environ",
            {"UPS_TRACKING_MAX_CONSECUTIVE_FAILURES": "3"},
        ):
            payload = check._track_sequential(Client(), numbers, 0)

        self.assertEqual(len(payload["failures"]), 1)
        self.assertEqual(len(payload["results"]), 1)
        self.assertFalse(payload["stopped_early"])

    def test_consecutive_failures_open_circuit(self) -> None:
        numbers = [f"1Z00000000000000{i:02d}" for i in range(4)]

        class Client:
            max_attempts = 1

            def track(self, _number):
                raise RuntimeError("HTTP 401")

        with patch.dict(
            "os.environ",
            {"UPS_TRACKING_MAX_CONSECUTIVE_FAILURES": "2"},
        ):
            payload = check._track_sequential(Client(), numbers, 0)

        self.assertTrue(payload["stopped_early"])
        self.assertEqual(len(payload["failures"]), 4)

    def test_uses_random_delay_between_configured_bounds(self) -> None:
        numbers = ["1Z0000000000000001", "1Z0000000000000002"]

        class Client:
            max_attempts = 1

            def track(self, number):
                return SimpleNamespace(
                    attempts=1,
                    transport="http",
                    tracked_date_time="now",
                    details=[{"trackingNumber": number}],
                )

        with (
            patch.object(check.random, "uniform", return_value=4.25) as choose,
            patch.object(check.time, "sleep") as sleep,
        ):
            check._track_sequential(Client(), numbers, 3, 5)

        choose.assert_called_once_with(3, 5)
        sleep.assert_called_once_with(4.25)
