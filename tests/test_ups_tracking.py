from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from logistics.ups_tracking import (
    _evaluate_after_navigation,
    _find_chrome_path,
    UpsTrackingError,
    UpsWebTrackingClient,
    summarize_tracking_detail,
)


class FakeCookies(dict):
    pass


class FakeResponse:
    def __init__(self, status_code: int, payload=None, json_error=None):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise self._json_error
        return self._payload


class FakeSession:
    def __init__(self, api_response: FakeResponse):
        self.api_response = api_response
        self.cookies = FakeCookies({"X-XSRF-TOKEN-ST": "fresh-token"})
        self.closed = False
        self.post_headers = {}
        self.post_json = None

    def get(self, url, **kwargs):
        return FakeResponse(200)

    def post(self, url, *, headers, json=None, **kwargs):
        self.post_headers = headers
        self.post_json = json
        return self.api_response

    def close(self):
        self.closed = True


class UpsTrackingTests(unittest.TestCase):
    def test_browser_evaluate_recovers_after_page_navigation(self) -> None:
        class Page:
            def __init__(self) -> None:
                self.calls = 0
                self.waits = []

            def evaluate(self, _script, argument):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("Execution context was destroyed by navigation")
                return {"status": 200, "argument": argument}

            def wait_for_timeout(self, milliseconds):
                self.waits.append(milliseconds)

        page = Page()
        result = _evaluate_after_navigation(page, "zh_CN", "1Z035B4X0326922684")

        self.assertEqual(result["status"], 200)
        self.assertEqual(page.calls, 2)
        self.assertEqual(page.waits, [3000])

    def test_finds_windows_chrome_from_program_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            chrome = Path(temp_dir) / "Google/Chrome/Application/chrome.exe"
            chrome.parent.mkdir(parents=True)
            chrome.touch()
            with patch.dict(
                os.environ,
                {"PROGRAMFILES": temp_dir, "UPS_TRACKING_CHROME_PATH": ""},
                clear=False,
            ):
                self.assertEqual(_find_chrome_path(), str(chrome))

    def test_recreates_entire_session_after_invalid_json(self) -> None:
        first = FakeSession(FakeResponse(200, json_error=ValueError("challenge")))
        second = FakeSession(
            FakeResponse(
                200,
                {
                    "statusCode": "200",
                    "trackedDateTime": "2026/08/04 5:53 EST",
                    "trackDetails": [{"trackingNumber": "1Z035B4X0326922684"}],
                },
            )
        )
        sessions = iter([first, second])
        sleeps = []
        client = UpsWebTrackingClient(
            session_factory=lambda: next(sessions),
            sleeper=sleeps.append,
            max_attempts=3,
            backoff_base=0.5,
        )

        response = client.track("1Z035B4X0326922684")

        self.assertEqual(response.attempts, 2)
        self.assertEqual(sleeps, [0.5])
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)
        self.assertEqual(second.post_headers["x-xsrf-token"], "fresh-token")
        self.assertEqual(
            second.post_json["TrackingNumber"],
            ["1Z035B4X0326922684"],
        )

    def test_rejects_multiple_numbers_before_request(self) -> None:
        numbers = ["1Z035B4X0326922684", "1Z035B4X0303476325"]
        session = FakeSession(
            FakeResponse(
                200,
                {
                    "statusCode": "200",
                    "trackDetails": [
                        {"trackingNumber": numbers[0]},
                        {"trackingNumber": numbers[1]},
                    ],
                },
            )
        )
        client = UpsWebTrackingClient(session_factory=lambda: session)

        with self.assertRaisesRegex(ValueError, "每次只能查询 1 个"):
            client.track_many(numbers)

        self.assertIsNone(session.post_json)

    def test_raises_after_all_sessions_fail(self) -> None:
        sessions = [FakeSession(FakeResponse(403)) for _ in range(2)]
        iterator = iter(sessions)
        client = UpsWebTrackingClient(
            session_factory=lambda: next(iterator),
            sleeper=lambda _: None,
            max_attempts=2,
        )

        with self.assertRaisesRegex(UpsTrackingError, "连续 2 次失败"):
            client.track("1Z035B4X0326922684")

        self.assertTrue(all(session.closed for session in sessions))

    def test_falls_back_to_fresh_browser_session(self) -> None:
        first = FakeSession(FakeResponse(401))
        browser_calls = []

        def browser_fallback(numbers):
            browser_calls.append(numbers)
            return {
                "statusCode": "200",
                "trackedDateTime": "2026/08/04 5:59 EST",
                "trackDetails": [{"trackingNumber": numbers[0]}],
            }

        client = UpsWebTrackingClient(
            session_factory=lambda: first,
            sleeper=lambda _: None,
            max_attempts=1,
            browser_fallback=browser_fallback,
        )

        response = client.track("1Z035B4X0326922684")

        self.assertEqual(response.transport, "browser")
        self.assertEqual(response.attempts, 2)
        self.assertEqual(browser_calls, [["1Z035B4X0326922684"]])

    def test_summarizes_latest_activity(self) -> None:
        result = summarize_tracking_detail(
            {
                "trackingNumber": "1Z035B4X0326922684",
                "packageStatus": "货件准备交付至 UPS",
                "packageStatusCode": "003",
                "isDelivered": False,
                "shipmentProgressActivities": [
                    {
                        "date": "2026/07/05",
                        "time": "0:57",
                        "location": "United States",
                        "activityScan": "发件人已创建标签，但是 UPS 尚未收到包裹。",
                        "actCode": "MP",
                        "gmtDate": "20260705",
                        "gmtTime": "07:57:43",
                        "gmtOffset": "-07:00",
                    }
                ],
            }
        )

        self.assertEqual(result["activity_count"], 1)
        self.assertEqual(
            result["latest_activity"]["description"],
            "发件人已创建标签，但是 UPS 尚未收到包裹。",
        )


class DefaultSessionFactoryTests(unittest.TestCase):
    """2026-11-09: Akamai reset HTTP/2 后，默认会话必须降到 HTTP/1.1。"""

    def setUp(self) -> None:
        try:
            from curl_cffi.const import CurlHttpVersion  # noqa: F401
        except ImportError:  # pragma: no cover - 部署环境决定
            self.skipTest("curl_cffi 未安装")

    def test_default_session_forces_http11(self) -> None:
        from curl_cffi.const import CurlHttpVersion

        from logistics.ups_tracking import _default_session_factory

        session = _default_session_factory()
        try:
            self.assertEqual(session.http_version, CurlHttpVersion.V1_1)
        finally:
            session.close()

    def test_env_can_disable_http11_downgrade(self) -> None:
        from curl_cffi.const import CurlHttpVersion

        from logistics.ups_tracking import _default_session_factory

        with patch.dict(os.environ, {"UPS_TRACKING_HTTP1_ONLY": "false"}):
            session = _default_session_factory()
        try:
            self.assertNotEqual(session.http_version, CurlHttpVersion.V1_1)
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
