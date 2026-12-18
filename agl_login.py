from __future__ import annotations

import argparse
import email
import imaplib
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
from email.header import decode_header, make_header
from html import unescape
from pathlib import Path

from logistics.config import load_dotenv

AGL_SHIPMENTS_URL = "https://www.agl.amazon.com/shipments"
DEFAULT_STATE_PATH = Path(__file__).resolve().parent / ".agl" / "agl_storage_state.json"
DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / ".agl" / "chrome-profile"
DEFAULT_IMAP_HOST = "imap.163.com"
DEFAULT_IMAP_PORT = 993
DEFAULT_UPLOAD_HOST = "root@203.0.113.20"
DEFAULT_REMOTE_STATE_PATH = "/opt/logistics-sync-db/shared/agl_storage_state.json"

EMAIL_SELECTORS = (
    "#ap_email",
    "input[name='email']",
    "input[type='email']",
)
PASSWORD_SELECTORS = (
    "#ap_password",
    "input[name='password']",
    "input[type='password']",
)
OTP_SELECTORS = (
    "input[name='otpCode']",
    "#auth-mfa-otpcode",
    "input[autocomplete='one-time-code']",
    "input[name='code']",
)
CONTINUE_SELECTORS = (
    "#continue",
    "input#continue",
    "button[type='submit']",
    "input[type='submit']",
)
SUBMIT_SELECTORS = (
    "#signInSubmit",
    "input#signInSubmit",
    "button[type='submit']",
    "input[type='submit']",
)
OTP_SUBMIT_SELECTORS = (
    "#auth-signin-button",
    "input#auth-signin-button",
    "button[type='submit']",
    "input[type='submit']",
)
ERROR_SELECTORS = (
    "#auth-error-message-box",
    "#auth-warning-message-box",
    ".a-alert-error",
)
CAPTCHA_SELECTORS = (
    "#captchacharacters",
    "input[name='captchacharacters']",
    "img[src*='captcha']",
)

_OTP_KEYWORDS = (
    r"验证码|驗證碼|一次性密码|一次性密碼|动态密码|動態密碼|"
    r"安全码|安全碼|OTP|one[\s-]*time[\s-]*password|verification[\s-]*code|"
    r"security[\s-]*code|passcode"
)


def _first_visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector)
        try:
            if locator.count() and locator.first.is_visible():
                return locator.first
        except Exception:
            continue
    return None


def _click_first(page, selectors) -> bool:
    locator = _first_visible(page, selectors)
    if locator is None:
        return False
    locator.click()
    return True


def _click_button_text(page, pattern: str) -> bool:
    locator = page.get_by_role("button", name=re.compile(pattern, re.I))
    try:
        if locator.count() and locator.first.is_visible():
            locator.first.click()
            return True
    except Exception:
        pass
    return False


def _page_text(page, limit: int = 6000) -> str:
    try:
        return page.inner_text("body")[:limit]
    except Exception:
        return ""


def _is_login_url(url: str) -> bool:
    return any(part in url for part in ("/ap/", "signin", "transactionapproval"))


def _goto_shipments_with_retry(page, *, attempts: int = 3, timeout_ms: int = 90000) -> None:
    """打开 AGL 货件页，遇到超时/解析抖动自动重试。

    www.agl.amazon.com 是 CNAME → tp.*-frontier.amazon.com → cloudfront，
    DNS 偶发解析失败会让 page.goto 直接 90s 超时（2026-11-27 两次实测），
    重试通常立刻成功，不该让整个登录任务失败。
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            page.goto(
                AGL_SHIPMENTS_URL,
                wait_until="domcontentloaded",
                timeout=timeout_ms,
            )
            return
        except Exception as error:  # noqa: BLE001 - Playwright 异常类型不稳定
            last_error = error
            print(f"打开 AGL 货件页失败（尝试 {attempt}/{attempts}）: {error}")
            if attempt < attempts:
                page.wait_for_timeout(5000)
    raise RuntimeError(f"打开 AGL 货件页连续 {attempts} 次失败: {last_error}")


def _is_agl_authenticated(url: str) -> bool:
    return "agl.amazon.com" in url and not _is_login_url(url)


def _is_agl_shipments(url: str) -> bool:
    return "agl.amazon.com/shipments" in url and not _is_login_url(url)


def _looks_like_signin(page) -> bool:
    if _is_login_url(page.url):
        return True
    return bool(_first_visible(page, EMAIL_SELECTORS + PASSWORD_SELECTORS))


def _select_account_if_present(page) -> None:
    text = _page_text(page, 1500)
    if not (
        "global-picker" in page.url
        or "account-picker" in page.url
        or re.search(r"选择账户|Select account|Choose an account", text, re.I)
    ):
        return
    if _click_button_text(page, r"选择账户|Select account|Continue|继续"):
        page.wait_for_timeout(2000)


def _error_text(page) -> str:
    for selector in ERROR_SELECTORS:
        locator = page.locator(selector)
        try:
            if locator.count() and locator.first.is_visible():
                text = locator.first.inner_text().strip()
                if text:
                    return text
        except Exception:
            continue
    return ""


def _has_captcha(page) -> bool:
    if _first_visible(page, CAPTCHA_SELECTORS):
        return True
    text = _page_text(page, 4000)
    return bool(
        re.search(
            r"输入您看到的字符|Type the characters you see|"
            r"机器人验证|not a robot|CAPTCHA",
            text,
            re.I,
        )
    )


def _login_state(page) -> str:
    if _first_visible(page, OTP_SELECTORS):
        return "otp"
    if _has_captcha(page):
        return "captcha"
    if _error_text(page):
        return "error"
    if _is_agl_authenticated(page.url) and not _looks_like_signin(page):
        return "success"
    return "pending"


def _wait_for_state(page, timeout: float) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _login_state(page)
        if state != "pending":
            return state, _error_text(page)
        page.wait_for_timeout(1000)
    return "timeout", ""


def _wait_for_password_or_state(page, timeout: float = 20) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _first_visible(page, PASSWORD_SELECTORS):
            return "password"
        state = _login_state(page)
        if state != "pending":
            return state
        page.wait_for_timeout(1000)
    return "timeout"


def _submit_email(page, username: str) -> bool:
    field = _first_visible(page, EMAIL_SELECTORS)
    if field is None:
        return False
    field.fill(username)
    _click_first(page, CONTINUE_SELECTORS)
    page.wait_for_timeout(2500)
    _select_account_if_present(page)
    return True


def _submit_password(page, password: str) -> bool:
    field = _first_visible(page, PASSWORD_SELECTORS)
    if field is None:
        return False
    field.fill(password)
    if not _click_first(page, SUBMIT_SELECTORS):
        field.press("Enter")
    page.wait_for_timeout(4000)
    return True


def _submit_otp(page, code: str) -> None:
    field = _first_visible(page, OTP_SELECTORS)
    if field is None:
        raise RuntimeError("验证码输入框不存在")
    field.fill(code)
    if not _click_first(page, OTP_SUBMIT_SELECTORS):
        if not _click_button_text(page, r"提交代码|Submit|Continue|Sign in|登录|继续"):
            field.press("Enter")
    page.wait_for_timeout(5000)


def _save_state(context, state_path: Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    context.storage_state(path=str(state_path))
    try:
        state_path.chmod(0o600)
    except OSError:
        pass


def _has_amazon_cookie(context) -> bool:
    for cookie in context.cookies():
        domain = (cookie.get("domain") or "").lower()
        if "amazon.com" in domain or "agl.amazon.com" in domain:
            return True
    return False


def _launch_manual_browser(playwright):
    """优先用本机 Chrome；没有时退回 Playwright 自带 Chromium。"""
    options = {"headless": False}
    channel = os.getenv("AGL_LOGIN_CHANNEL", "chrome").strip()
    if channel:
        try:
            return playwright.chromium.launch(channel=channel, **options)
        except Exception:
            pass
    return playwright.chromium.launch(**options)


def _launch_auto_context(playwright, profile_dir: Path, headless: bool):
    """自动登录用持久化 profile，保留 Amazon 的设备信任 cookie。"""
    profile_dir.mkdir(parents=True, exist_ok=True)
    options = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "viewport": {"width": 1400, "height": 1000},
        "args": ["--start-maximized"],
    }
    channel = os.getenv("AGL_LOGIN_CHANNEL", "chrome").strip()
    if channel:
        try:
            return playwright.chromium.launch_persistent_context(
                channel=channel, **options
            )
        except Exception:
            pass
    return playwright.chromium.launch_persistent_context(**options)


def _resolve_state_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path.resolve()


def _keychain_secret(service: str) -> str:
    if sys.platform != "darwin":
        return ""
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _secret(env_name: str, keychain_service: str) -> str:
    value = os.getenv(env_name, "").strip()
    if value:
        return value
    return _keychain_secret(keychain_service)


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _message_text(message) -> str:
    parts = [_decode_header(message.get("Subject"))]
    parts.append(_decode_header(message.get("From")))
    if message.is_multipart():
        for part in message.walk():
            content_type = part.get_content_type()
            if content_type not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, "replace")
            except LookupError:
                text = payload.decode("utf-8", "replace")
            if content_type == "text/html":
                text = re.sub(r"<[^>]+>", " ", text)
            parts.append(unescape(text))
    else:
        content_type = message.get_content_type()
        payload = message.get_payload(decode=True)
        if payload:
            charset = message.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, "replace")
            except LookupError:
                text = payload.decode("utf-8", "replace")
            if content_type == "text/html":
                text = re.sub(r"<[^>]+>", " ", text)
            parts.append(unescape(text))
    return "\n".join(part for part in parts if part)


def _message_is_amazon(message, text: str) -> bool:
    sender = _decode_header(message.get("From")).lower()
    subject = _decode_header(message.get("Subject")).lower()
    haystack = f"{sender} {subject}".lower()
    return "amazon" in haystack or "亚马逊" in haystack or "amazon" in text.lower()


def extract_otp(text: str) -> str | None:
    """从 Amazon 验证码邮件里提取 6 位数字验证码。"""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text)

    for match in re.finditer(_OTP_KEYWORDS, text, re.I):
        window = text[match.end() : match.end() + 160]
        hit = re.search(r"(?<!\d)(\d{6})(?!\d)", window)
        if hit:
            return hit.group(1)
    for match in re.finditer(_OTP_KEYWORDS, text, re.I):
        window = text[max(0, match.start() - 80) : match.start()]
        hit = re.search(r"(?<!\d)(\d{6})(?!\d)", window)
        if hit:
            return hit.group(1)

    candidates = re.findall(r"(?<!\d)(\d{6})(?!\d)", text)
    candidates = [
        code
        for code in candidates
        if not (code.startswith("20") and 2000 <= int(code) <= 2099)
    ]
    return candidates[0] if candidates else None


def _send_imap_id(mail: imaplib.IMAP4_SSL) -> None:
    """网易 163 IMAP 要求登录后发送 ID，否则 SELECT 会报 Unsafe Login。"""
    imaplib.Commands["ID"] = ("AUTH",)
    args = (
        '("name" "agl-login" "contact" "local" '
        '"version" "1.0" "vendor" "local")'
    )
    try:
        typ, data = mail._simple_command("ID", args)
        mail._untagged_response(typ, data, "ID")
    except Exception:
        pass


def _quote_mailbox(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _parse_uidnext(data) -> int:
    for item in data or []:
        if isinstance(item, bytes):
            item = item.decode("utf-8", "replace")
        match = re.search(r"UIDNEXT\s+(\d+)", str(item), re.I)
        if match:
            return int(match.group(1))
    return 0


def _parse_list_folder(raw) -> tuple[str, str]:
    if isinstance(raw, bytes):
        raw_text = raw.decode("utf-8", "replace")
    else:
        raw_text = str(raw)
    match = re.match(r'\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]*)"\s+(?P<name>.+)$', raw_text)
    if not match:
        return "", ""
    name = match.group("name").strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1]
    return name, match.group("flags")


def _folder_is_spam(name: str) -> bool:
    return bool(
        re.search(r"spam|junk|垃圾|广告|&V4NXPpCuTvY-", name, re.I)
    )


class OtpMailbox:
    """读取 163 邮箱里 Amazon 新到的验证码邮件，不标记已读。"""

    def __init__(self, host: str, user: str, auth_code: str, port: int = DEFAULT_IMAP_PORT):
        self.host = host
        self.user = user
        self.mail = imaplib.IMAP4_SSL(host, port, timeout=30)
        self.mail.login(user, auth_code)
        _send_imap_id(self.mail)
        self.folders = self._candidate_folders()
        self.next_uids = {folder: self._uidnext(folder) for folder in self.folders}

    def _candidate_folders(self) -> list[str]:
        folders = ["INBOX"]
        try:
            typ, data = self.mail.list()
        except Exception:
            return folders
        for raw in data or []:
            name, flags = _parse_list_folder(raw)
            if not name or "\\Noselect" in flags:
                continue
            if _folder_is_spam(name) and name not in folders:
                folders.append(name)
        return folders

    def _select(self, folder: str) -> bool:
        for name in (folder, _quote_mailbox(folder)):
            try:
                typ, _ = self.mail.select(name, readonly=True)
                if typ == "OK":
                    return True
            except Exception:
                continue
        return False

    def _uidnext(self, folder: str) -> int:
        for name in (folder, _quote_mailbox(folder)):
            try:
                typ, data = self.mail.status(name, "(UIDNEXT)")
                if typ == "OK":
                    return _parse_uidnext(data)
            except Exception:
                continue
        return 1

    def _fetch_message(self, uid: str):
        typ, data = self.mail.uid("fetch", uid, "(BODY.PEEK[])")
        if typ != "OK":
            return None
        for item in data or []:
            if (
                isinstance(item, tuple)
                and len(item) >= 2
                and isinstance(item[1], (bytes, bytearray))
            ):
                return email.message_from_bytes(bytes(item[1]))
        return None

    def fetch_new_code(self) -> str | None:
        for folder in self.folders:
            start = self.next_uids.get(folder, 1)
            if not self._select(folder):
                continue
            try:
                typ, data = self.mail.uid("search", None, f"UID {start}:*")
            except Exception:
                continue
            if typ != "OK" or not data or not data[0]:
                continue
            uids = []
            for raw in data[0].split():
                try:
                    uid = int(raw)
                except ValueError:
                    continue
                if uid >= start:
                    uids.append(str(uid))
            # 首次连接或状态异常时 UIDNEXT 可能为 1，只扫最近 50 封，避免拉全邮箱。
            ordered_uids = sorted(uids, key=int)
            if len(ordered_uids) > 50:
                ordered_uids = ordered_uids[-50:]
            for uid in ordered_uids:
                message = self._fetch_message(uid)
                if message is None:
                    continue
                text = _message_text(message)
                code = extract_otp(text)
                if code and _message_is_amazon(message, text):
                    self.next_uids[folder] = int(uid) + 1
                    return code
                self.next_uids[folder] = max(self.next_uids.get(folder, 1), int(uid) + 1)
        return None

    def wait_for_code(
        self,
        timeout: float,
        otp_file: Path | None = None,
    ) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if otp_file and otp_file.exists():
                code = otp_file.read_text(encoding="utf-8").strip()
                if code:
                    return code
            try:
                code = self.fetch_new_code()
            except Exception as exc:
                print(f"读取验证码邮件失败: {exc}", file=sys.stderr)
                code = None
            if code:
                return code
            time.sleep(3)
        return None

    def close(self) -> None:
        try:
            self.mail.logout()
        except Exception:
            pass


def _auto_credentials() -> tuple[str, str, str, str]:
    username = os.getenv("AGL_USERNAME", "").strip() or os.getenv("AGL_EMAIL", "").strip()
    password = _secret("AGL_PASSWORD", "agl-amazon-password")
    imap_user = os.getenv("AGL_IMAP_USER", "").strip() or username
    imap_code = _secret("AGL_IMAP_AUTH_CODE", "agl-163-imap-auth-code")
    return username, password, imap_user, imap_code


def _print_missing_credentials(username: str, password: str, imap_code: str, otp_file: Path | None) -> None:
    if not username:
        print(
            "缺少 Amazon 邮箱：在 .env 设置 AGL_USERNAME，或导出环境变量 AGL_USERNAME。",
            file=sys.stderr,
        )
    if not password:
        print(
            "缺少 Amazon 密码：在 .env 设置 AGL_PASSWORD，或存入 macOS Keychain：\n"
            "  security add-generic-password -U -s agl-amazon-password -a \"$USER\" -w",
            file=sys.stderr,
        )
    if not imap_code and otp_file is None:
        print(
            "缺少 163 IMAP 授权码（不是邮箱登录密码）：在 .env 设置 AGL_IMAP_AUTH_CODE，或存入 Keychain：\n"
            "  security add-generic-password -U -s agl-163-imap-auth-code -a \"$USER\" -w\n"
            "也可以先用 --otp-file 指定一个临时验证码文件。",
            file=sys.stderr,
        )


def _upload_state(state_path: Path) -> None:
    host = os.getenv("AGL_UPLOAD_HOST", DEFAULT_UPLOAD_HOST).strip()
    remote_path = os.getenv("AGL_REMOTE_STATE_PATH", DEFAULT_REMOTE_STATE_PATH).strip()
    owner = os.getenv("AGL_UPLOAD_OWNER", "datasync:datasync").strip()
    print(f"上传登录态到 {host}:{remote_path} ...")
    subprocess.run(
        ["scp", "-q", str(state_path), f"{host}:{remote_path}"],
        check=True,
        timeout=120,
    )
    command = f"chown {shlex.quote(owner)} {shlex.quote(remote_path)} && chmod 600 {shlex.quote(remote_path)}"
    subprocess.run(
        ["ssh", host, command],
        check=True,
        timeout=60,
    )
    print("服务器登录态已更新")


def _auto_login(args, state_path: Path) -> int:
    username, password, imap_user, imap_code = _auto_credentials()
    otp_file = Path(args.otp_file).expanduser() if args.otp_file else None
    if not username or not password or (not imap_code and otp_file is None):
        _print_missing_credentials(username, password, imap_code, otp_file)
        return 1

    mailbox = None
    if imap_code:
        imap_host = os.getenv("AGL_IMAP_HOST", DEFAULT_IMAP_HOST).strip()
        imap_port = int(os.getenv("AGL_IMAP_PORT", str(DEFAULT_IMAP_PORT)))
        try:
            mailbox = OtpMailbox(imap_host, imap_user, imap_code, imap_port)
            print(f"已连接邮箱 {imap_user}，等待登录触发验证码邮件")
        except Exception as exc:
            if otp_file is None:
                print(f"163 IMAP 连接失败: {exc}", file=sys.stderr)
                print(
                    "请确认邮箱已开启 IMAP 并使用「授权码」而不是登录密码。",
                    file=sys.stderr,
                )
                return 1
            print(f"163 IMAP 连接失败（改用 --otp-file）: {exc}", file=sys.stderr)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright，请先执行: pip install playwright", file=sys.stderr)
        if mailbox:
            mailbox.close()
        return 1

    headless = args.headless or os.getenv("AGL_LOGIN_HEADLESS", "").lower() in (
        "1",
        "true",
        "yes",
    )

    try:
        with sync_playwright() as playwright:
            context = _launch_auto_context(playwright, Path(args.profile_dir), headless)
            page = context.pages[0] if context.pages else context.new_page()
            _goto_shipments_with_retry(page)
            page.wait_for_timeout(2500)
            _select_account_if_present(page)

            if _is_agl_shipments(page.url) and not _looks_like_signin(page):
                print("现有登录态仍有效，直接保存")
                _save_state(context, state_path)
            else:
                if _first_visible(page, EMAIL_SELECTORS):
                    print(f"填写 Amazon 账号 {username}")
                    _submit_email(page, username)
                state = _wait_for_password_or_state(page, timeout=25)
                if state == "password":
                    print("填写 Amazon 密码")
                    _submit_password(page, password)
                    state, detail = _wait_for_state(page, timeout=60)
                elif state == "pending":
                    state, detail = _wait_for_state(page, timeout=60)
                else:
                    detail = _error_text(page)

                if state == "error":
                    print(f"Amazon 登录失败: {detail}", file=sys.stderr)
                    raise RuntimeError("Amazon 登录失败")
                if state == "captcha":
                    screenshot = state_path.parent / "agl_captcha.png"
                    page.screenshot(path=str(screenshot), full_page=True)
                    print(
                        f"Amazon 要求图形验证码，自动登录无法继续。截图: {screenshot}",
                        file=sys.stderr,
                    )
                    print("请运行 python3 agl_login.py 手动完成一次登录。", file=sys.stderr)
                    raise RuntimeError("Amazon 图形验证码")
                if state == "otp":
                    print("需要邮箱验证码，等待新邮件 ...")
                    code = None
                    if mailbox is not None:
                        code = mailbox.wait_for_code(args.timeout, otp_file)
                    elif otp_file is not None:
                        deadline = time.monotonic() + args.timeout
                        while time.monotonic() < deadline and not code:
                            if otp_file.exists():
                                code = otp_file.read_text(encoding="utf-8").strip()
                            if not code:
                                time.sleep(2)
                    if not code:
                        print(
                            f"等待验证码超时（{args.timeout}s），请检查 163 邮箱或改用 --otp-file。",
                            file=sys.stderr,
                        )
                        raise RuntimeError("等待验证码超时")
                    print(f"收到验证码（{len(code)} 位），提交")
                    _submit_otp(page, code)
                    state, detail = _wait_for_state(page, timeout=90)
                    if state == "error":
                        print(f"验证码提交失败: {detail}", file=sys.stderr)
                        raise RuntimeError("验证码提交失败")
                    if state == "otp":
                        print("仍停留在验证码页面，可能验证码已过期。", file=sys.stderr)
                        raise RuntimeError("验证码未通过")
                elif state == "success":
                    pass
                elif state == "timeout":
                    raise RuntimeError(f"登录超时，当前页面: {page.url}")

                _goto_shipments_with_retry(page)
                page.wait_for_timeout(3000)
                _select_account_if_present(page)
                if _looks_like_signin(page) or not _is_agl_shipments(page.url):
                    raise RuntimeError(f"登录后仍被重定向到登录页: {page.url}")
                if not _has_amazon_cookie(context):
                    raise RuntimeError("没有检测到 Amazon cookie")
                _save_state(context, state_path)

            context.close()
    except Exception as exc:
        print(f"自动登录失败: {exc}", file=sys.stderr)
        return 1
    finally:
        if mailbox:
            mailbox.close()

    print(f"登录态已保存: {state_path}")
    print("上传到生产服务器:")
    print(
        "  scp "
        f"{state_path} "
        f"{DEFAULT_UPLOAD_HOST}:{DEFAULT_REMOTE_STATE_PATH}"
    )
    if args.upload:
        try:
            _upload_state(state_path)
        except Exception as exc:
            print(f"上传失败: {exc}", file=sys.stderr)
            return 1
    return 0


def _manual_login(args, state_path: Path) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright，请先执行: pip install playwright", file=sys.stderr)
        return 1

    with sync_playwright() as playwright:
        browser = _launch_manual_browser(playwright)
        context = browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai")
        page = context.new_page()
        _goto_shipments_with_retry(page)
        _select_account_if_present(page)

        print("已打开 AGL 货件页面。")
        print("请在浏览器窗口里完成 Amazon 登录/验证码，直到看到货件列表。")
        print("登录完成后回到这里按回车保存登录态。")
        try:
            input()
        except EOFError:
            print("没有交互终端，已取消。", file=sys.stderr)
            context.close()
            browser.close()
            return 1

        # 用户可能停在登录完成后的任意页面，回到货件列表再检查 cookie。
        try:
            if "agl.amazon.com/shipments" not in page.url:
                page.goto(
                    AGL_SHIPMENTS_URL,
                    wait_until="domcontentloaded",
                    timeout=90000,
                )
                _select_account_if_present(page)
        except Exception:
            pass
        page.wait_for_timeout(3000)

        if not _has_amazon_cookie(context):
            print("没有检测到 Amazon/AGL cookie，登录态未保存。", file=sys.stderr)
            context.close()
            browser.close()
            return 1

        _save_state(context, state_path)
        context.close()
        browser.close()

    print(f"登录态已保存: {state_path}")
    print("上传到生产服务器:")
    print(
        "  scp "
        f"{state_path} "
        f"{DEFAULT_UPLOAD_HOST}:{DEFAULT_REMOTE_STATE_PATH}"
    )
    if args.upload:
        try:
            _upload_state(state_path)
        except Exception as exc:
            print(f"上传失败: {exc}", file=sys.stderr)
            return 1
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description=(
            "打开 AGL 登录页，人工或自动完成 Amazon 登录后保存浏览器登录态。"
            "自动模式需要 AGL_USERNAME / AGL_PASSWORD 和 163 IMAP 授权码。"
        )
    )
    parser.add_argument(
        "--state",
        default=os.getenv("AGL_STORAGE_STATE", str(DEFAULT_STATE_PATH)),
        help="storage state 输出路径，默认读取 AGL_STORAGE_STATE",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="自动填写账号密码，并通过 163 IMAP 读取邮箱验证码",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="自动模式使用无头浏览器（默认可见浏览器，风控更低）",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.getenv("AGL_LOGIN_PROFILE_DIR", str(DEFAULT_PROFILE_DIR)),
        help="自动模式持久化 Chrome profile 目录",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="等待验证码邮件的秒数，默认 180",
    )
    parser.add_argument(
        "--otp-file",
        default=os.getenv("AGL_OTP_FILE", ""),
        help="从文件读取验证码（调试/无 IMAP 时使用）",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="保存后 scp 到生产服务器并修正 datasync 权限",
    )
    parser.add_argument(
        "--test-mail",
        action="store_true",
        help="只测试 163 IMAP 连接和授权码，不启动浏览器",
    )
    args = parser.parse_args()

    state_path = _resolve_state_path(args.state)

    if args.test_mail:
        username, _, imap_user, imap_code = _auto_credentials()
        if not imap_user or not imap_code:
            _print_missing_credentials(username, "set", imap_code, None)
            return 1
        try:
            mailbox = OtpMailbox(
                os.getenv("AGL_IMAP_HOST", DEFAULT_IMAP_HOST).strip(),
                imap_user,
                imap_code,
                int(os.getenv("AGL_IMAP_PORT", str(DEFAULT_IMAP_PORT))),
            )
        except Exception as exc:
            print(f"IMAP 连接失败: {exc}", file=sys.stderr)
            return 1
        print(f"IMAP 连接成功: {imap_user}")
        print(f"候选文件夹: {mailbox.folders}")
        print(f"UIDNEXT: {mailbox.next_uids}")
        mailbox.close()
        return 0

    if args.auto:
        return _auto_login(args, state_path)
    return _manual_login(args, state_path)


if __name__ == "__main__":
    raise SystemExit(main())
