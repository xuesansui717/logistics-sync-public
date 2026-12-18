from __future__ import annotations

import json
import unittest
from http.cookiejar import Cookie
from unittest import mock

from logistics.config import PROVIDERS
from logistics.errors import LogisticsApiError
from logistics.providers.hengyuan import HengyuanProvider


class HengyuanProviderTest(unittest.TestCase):
    def test_auth_headers_use_exported_cookie_header(self) -> None:
        provider = HengyuanProvider(
            PROVIDERS["hengyuan"],
            token="JSESSIONID=session-id; T6-CSRF-TOKEN=csrf-token",
        )

        headers = provider._headers(auth=True)

        self.assertEqual(
            headers["Cookie"],
            "JSESSIONID=session-id; T6-CSRF-TOKEN=csrf-token",
        )

    def test_auth_headers_accept_legacy_bare_jsessionid(self) -> None:
        provider = HengyuanProvider(PROVIDERS["hengyuan"], token="session-id")

        self.assertEqual(
            provider._headers(auth=True)["Cookie"],
            "JSESSIONID=session-id",
        )

    def test_session_cookie_header_serializes_cookie_jar(self) -> None:
        provider = HengyuanProvider(PROVIDERS["hengyuan"])
        provider.http.cookies.set_cookie(
            Cookie(
                version=0,
                name="JSESSIONID",
                value="session-id",
                port=None,
                port_specified=False,
                domain="szhygj.t6soft.com",
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )

        self.assertEqual(provider._session_cookie_header(), "JSESSIONID=session-id")

    def test_order_track_request_includes_exported_session_cookie(self) -> None:
        provider = HengyuanProvider(
            PROVIDERS["hengyuan"],
            token="JSESSIONID=session-id; T6-CSRF-TOKEN=csrf-token",
        )
        captured: dict[str, object] = {}

        def fake_open(method, url, payload, headers):
            captured.update(
                method=method,
                url=url,
                payload=payload,
                headers=headers,
            )
            return b"<html></html>"

        provider.http.open_with_retries = fake_open

        self.assertEqual(provider.get_order_track("123"), "<html></html>")
        self.assertEqual(
            captured["headers"]["Cookie"],
            "JSESSIONID=session-id; T6-CSRF-TOKEN=csrf-token",
        )


class HengyuanListShipmentsTest(unittest.TestCase):
    """2026-11-04：接口在完整 JSON 后追加错误对象导致整家货代漏抓。"""

    @staticmethod
    def _response(*, code: int = 0, rows: int = 1) -> bytes:
        data = [{"pkid": index} for index in range(rows)]
        return json.dumps({"code": code, "data": data, "count": rows}).encode()

    def _provider(self) -> HengyuanProvider:
        return HengyuanProvider(
            PROVIDERS["hengyuan"],
            token="JSESSIONID=session-id",
        )

    def test_retries_when_response_has_trailing_server_error(self) -> None:
        provider = self._provider()
        dirty = self._response() + json.dumps(
            {"msg": "java.io.EOFException: 客户端中止连接。", "code": 500}
        ).encode()
        responses = [dirty, self._response()]
        calls: list[tuple[object, ...]] = []

        def fake_open(*args, **kwargs):
            calls.append(args)
            return responses.pop(0)

        provider.http.open_with_retries = fake_open  # type: ignore[method-assign]

        with mock.patch("logistics.providers.hengyuan.time.sleep") as sleep:
            result = provider.list_shipments({"page": 1})

        self.assertEqual(result["code"], 0)
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once()

    def test_keeps_first_document_when_trailing_error_persists(self) -> None:
        provider = self._provider()
        dirty = self._response() + (
            b'{"msg":"java.io.EOFException: client aborted","code":500}'
        )
        provider.http.open_with_retries = lambda *args, **kwargs: dirty  # type: ignore[method-assign]

        with mock.patch("logistics.providers.hengyuan.time.sleep"), \
                mock.patch("sys.stderr"):
            result = provider.list_shipments({"page": 1})

        self.assertEqual(result["code"], 0)
        self.assertEqual(len(result["data"]), 1)

    def test_raises_on_error_code_instead_of_returning_zero_rows(self) -> None:
        provider = self._provider()
        provider.http.open_with_retries = lambda *args, **kwargs: json.dumps(  # type: ignore[method-assign]
            {"msg": "登录失效，请重新登录系统", "code": 1001}
        ).encode()

        with self.assertRaises(LogisticsApiError):
            provider.list_shipments({"page": 1})

    def test_raises_after_invalid_json_retries(self) -> None:
        provider = self._provider()
        calls: list[tuple[object, ...]] = []

        def fake_open(*args, **kwargs):
            calls.append(args)
            return b"<html>not json</html>"

        provider.http.open_with_retries = fake_open  # type: ignore[method-assign]

        with mock.patch("logistics.providers.hengyuan.time.sleep"), \
                self.assertRaises(LogisticsApiError):
            provider.list_shipments({"page": 1})

        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
