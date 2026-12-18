from __future__ import annotations

import unittest

from logistics.track17_frontend import (
    Track17FrontendClient,
    summarize_frontend_shipment,
)


class Track17FrontendTests(unittest.TestCase):
    def test_retries_batch_with_a_new_browser_session(self) -> None:
        calls = []

        def fetcher(numbers):
            calls.append(numbers)
            if len(calls) == 1:
                raise RuntimeError("page closed")
            return [
                {
                    "number": numbers[0],
                    "carrier": 100002,
                    "state": "Success",
                    "shipment": {"latest_status": {"status": "Delivered"}},
                }
            ]

        sleeps = []
        client = Track17FrontendClient(
            batch_fetcher=fetcher,
            sleeper=sleeps.append,
            backoff_base=0.5,
        )

        response = client.track_many(["1Z035B4X0303476325"])

        self.assertEqual(response.attempts, 2)
        self.assertEqual(sleeps, [0.5])
        self.assertEqual(response.results[0]["status"], "Delivered")

    def test_summarizes_and_deduplicates_provider_events(self) -> None:
        event = {
            "time_iso": "2026-07-30T10:21:24-04:00",
            "time_utc": "2026-07-30T14:21:24Z",
            "description": "Delivered, DELIVERED",
            "location": "SMITHFIELD, NC, US",
        }
        result = summarize_frontend_shipment(
            {
                "number": "1Z035B4X0303476325",
                "carrier": 100002,
                "state": "Success",
                "shipment": {
                    "latest_status": {
                        "status": "Delivered",
                        "sub_status": "Delivered_Other",
                    },
                    "latest_event": event,
                    "tracking": {
                        "providers": [
                            {
                                "provider": {"name": "UPS"},
                                "events": [event, dict(event)],
                            }
                        ]
                    },
                },
            }
        )

        self.assertEqual(result["carrier_names"], ["UPS"])
        self.assertEqual(result["event_count"], 1)
        self.assertTrue(result["has_tracking"])

    def test_splits_more_than_frontend_batch_limit(self) -> None:
        batches = []

        def fetcher(numbers):
            batches.append(numbers)
            return [{"number": number, "shipment": {}} for number in numbers]

        client = Track17FrontendClient(
            batch_size=2,
            batch_fetcher=fetcher,
        )
        client.track_many(["TRACK1", "TRACK2", "TRACK3"])

        self.assertEqual(batches, [["TRACK1", "TRACK2"], ["TRACK3"]])


if __name__ == "__main__":
    unittest.main()
