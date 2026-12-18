from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from logistics.alerts import send_alert


class AlertTests(unittest.TestCase):
    @patch.dict(
        "os.environ",
        {"LOGISTICS_ALERT_WEBHOOK_URL": "https://example.test/hook"},
    )
    @patch("logistics.alerts.urllib.request.urlopen")
    def test_sends_text_alert(self, urlopen) -> None:
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"code":0}'
        urlopen.return_value = response

        self.assertTrue(send_alert("统一同步失败", ["错误: session 失效"]))

        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["msg_type"], "text")
        self.assertIn("物流同步告警", payload["content"]["text"])
        self.assertIn("session 失效", payload["content"]["text"])

    @patch.dict("os.environ", {}, clear=True)
    def test_missing_webhook_is_non_fatal(self) -> None:
        self.assertFalse(send_alert("同步失败", ["错误: test"]))


if __name__ == "__main__":
    unittest.main()
