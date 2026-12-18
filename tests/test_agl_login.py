from __future__ import annotations

import unittest
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import agl_login


class ExtractOtpTests(unittest.TestCase):
    def test_extracts_code_after_chinese_keyword(self) -> None:
        self.assertEqual(
            agl_login.extract_otp("您的验证码是 123456，请勿告诉他人。"),
            "123456",
        )

    def test_extracts_code_before_keyword(self) -> None:
        self.assertEqual(
            agl_login.extract_otp("654321 是您的一次性密码。"),
            "654321",
        )

    def test_normalizes_full_width_digits(self) -> None:
        self.assertEqual(
            agl_login.extract_otp("验证码：１２３４５６"),
            "123456",
        )

    def test_extracts_from_html(self) -> None:
        self.assertEqual(
            agl_login.extract_otp(
                "<p>Your Amazon verification code is <b>246810</b></p>"
            ),
            "246810",
        )

    def test_ignores_long_numbers_and_years(self) -> None:
        self.assertIsNone(agl_login.extract_otp("订单 123456789，日期 2026-11-03"))
        self.assertIsNone(agl_login.extract_otp("验证码是 12345"))

    def test_falls_back_to_single_six_digit_number(self) -> None:
        self.assertEqual(agl_login.extract_otp("Amazon code: 135790"), "135790")


class MessageParsingTests(unittest.TestCase):
    def test_multipart_message_text_contains_both_subject_and_body(self) -> None:
        message = MIMEMultipart()
        message["Subject"] = "Amazon 验证码"
        message["From"] = "user@example.com"
        message.attach(MIMEText("您的验证码是 123456", "plain", "utf-8"))

        text = agl_login._message_text(message)

        self.assertIn("Amazon 验证码", text)
        self.assertIn("123456", text)
        self.assertTrue(agl_login._message_is_amazon(message, text))

    def test_html_message_text_is_stripped(self) -> None:
        message = MIMEText("<p>Your code is <b>246810</b></p>", "html", "utf-8")
        message["Subject"] = "Amazon verification code"
        message["From"] = "user@example.com"

        text = agl_login._message_text(message)

        self.assertNotIn("<b>", text)
        self.assertEqual(agl_login.extract_otp(text), "246810")

    def test_non_amazon_message_is_not_accepted(self) -> None:
        message = MIMEText("验证码 123456", "plain", "utf-8")
        message["Subject"] = "某系统验证码"
        message["From"] = "user@example.com"

        self.assertFalse(agl_login._message_is_amazon(message, "验证码 123456"))


class ImapHelperTests(unittest.TestCase):
    def test_parses_uidnext(self) -> None:
        self.assertEqual(
            agl_login._parse_uidnext([b"INBOX (UIDNEXT 42)"]),
            42,
        )
        self.assertEqual(agl_login._parse_uidnext([b"MISSING"]), 0)

    def test_parses_list_folder(self) -> None:
        name, flags = agl_login._parse_list_folder(
            b'(\\HasNoChildren \\Inbox) "/" "INBOX"'
        )
        self.assertEqual(name, "INBOX")
        self.assertIn("\\Inbox", flags)

    def test_detects_163_spam_folder(self) -> None:
        self.assertTrue(agl_login._folder_is_spam("&V4NXPpCuTvY-"))
        self.assertTrue(agl_login._folder_is_spam("Junk"))
        self.assertFalse(agl_login._folder_is_spam("INBOX"))

    def test_quotes_mailbox_names(self) -> None:
        self.assertEqual(agl_login._quote_mailbox("INBOX"), '"INBOX"')
        self.assertEqual(
            agl_login._quote_mailbox('a"b'),
            '"a\\"b"',
        )


class GotoRetryTests(unittest.TestCase):
    """DNS 抖动导致的 page.goto 超时不应该让整个登录任务失败。"""

    class _FlakyPage:
        def __init__(self, failures: int) -> None:
            self.failures = failures
            self.calls = 0
            self.waits = 0

        def goto(self, url, wait_until=None, timeout=None):
            self.calls += 1
            if self.calls <= self.failures:
                raise RuntimeError("Page.goto: Timeout 90000ms exceeded.")

        def wait_for_timeout(self, ms):
            self.waits += 1

    def test_retries_until_success(self) -> None:
        page = self._FlakyPage(failures=2)
        agl_login._goto_shipments_with_retry(page, attempts=3)
        self.assertEqual(page.calls, 3)

    def test_succeeds_first_time_without_retry(self) -> None:
        page = self._FlakyPage(failures=0)
        agl_login._goto_shipments_with_retry(page, attempts=3)
        self.assertEqual(page.calls, 1)
        self.assertEqual(page.waits, 0)

    def test_raises_after_all_attempts(self) -> None:
        page = self._FlakyPage(failures=3)
        with self.assertRaises(RuntimeError):
            agl_login._goto_shipments_with_retry(page, attempts=3)
        self.assertEqual(page.calls, 3)


if __name__ == "__main__":
    unittest.main()
