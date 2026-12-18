from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from logistics.remote_ups_tracking import (
    RemoteUpsTrackingClient,
    RemoteUpsTrackingError,
)


class RemoteUpsTrackingTests(unittest.TestCase):
    def _client(self, payload, *, returncode=0):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        identity = Path(temporary.name) / "identity"
        known_hosts = Path(temporary.name) / "known_hosts"
        identity.write_text("private", encoding="utf-8")
        known_hosts.write_text("host", encoding="utf-8")
        calls = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(
                returncode=returncode,
                stdout=json.dumps(payload),
                stderr="remote failed" if returncode else "",
            )

        client = RemoteUpsTrackingClient(
            host="203.0.113.50",
            user="Administrator",
            identity_file=str(identity),
            known_hosts_file=str(known_hosts),
            runner=runner,
        )
        return client, calls

    def test_converts_label_and_delivered_results(self) -> None:
        first = "1Z035B4X0326922684"
        second = "1Z035B4X0303476325"
        payload = {
            "attempts": 1,
            "results": [
                {
                    "tracking_number": first,
                    "package_status_code": "003",
                    "is_delivered": False,
                    "activity_count": 1,
                    "latest_activity": {
                        "date": "2026/07/05",
                        "time": "0:57",
                        "description": "Label created",
                        "location": "United States",
                        "code": "MP",
                        "gmt_date": "20260705",
                        "gmt_time": "07:57:43",
                        "gmt_offset": "-07:00",
                    },
                },
                {
                    "tracking_number": second,
                    "package_status_code": "011",
                    "is_delivered": True,
                    "activity_count": 8,
                    "latest_activity": {
                        "date": "2026/07/30",
                        "time": "10:21",
                        "description": "Delivered",
                        "location": "SMITHFIELD, NC, US",
                        "code": "9E",
                        "gmt_date": "20260730",
                        "gmt_time": "14:21:24",
                        "gmt_offset": "-04:00",
                    },
                },
            ],
        }
        client, calls = self._client(payload)

        response = client.track_many([first, second])

        self.assertEqual(response.results[0]["status"], "InfoReceived")
        self.assertEqual(response.results[1]["status"], "Delivered")
        self.assertEqual(
            response.results[1]["latest_event"]["time_utc"],
            "2026-07-30T14:21:24Z",
        )
        self.assertIn("StrictHostKeyChecking=yes", calls[0][0])
        self.assertIn("PYTHONIOENCODING=utf-8", calls[0][0][-1])
        self.assertIn("UPS_TRACKING_MAX_ATTEMPTS=1", calls[0][0][-1])
        self.assertIn("UPS_TRACKING_BACKOFF_BASE=5", calls[0][0][-1])
        self.assertIn("--sequential", calls[0][0][-1])
        self.assertIn("--delay-min 3", calls[0][0][-1])
        self.assertIn("--delay-max 5", calls[0][0][-1])

    def test_missing_result_is_isolated_for_upper_layer_retry(self) -> None:
        client, _calls = self._client({"attempts": 1, "results": []})

        response = client.track_many(["1Z035B4X0326922684"])

        self.assertEqual(response.results, [])

    def test_nonzero_remote_exit_is_an_error(self) -> None:
        client, _calls = self._client({}, returncode=1)

        with self.assertRaisesRegex(RemoteUpsTrackingError, "进程退出 1"):
            client.track_many(["1Z035B4X0326922684"])


if __name__ == "__main__":
    unittest.main()
