from __future__ import annotations

import os
import json
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote, unquote, urlsplit


UPS_TRACKING_PAGE = "https://www.ups.com/track"
UPS_TRACKING_API = "https://webapis.ups.com/track/api/Track/GetStatus"


class UpsTrackingError(RuntimeError):
    """UPS 官网访客轨迹接口请求失败。"""


@dataclass(frozen=True)
class UpsTrackingResponse:
    details: list[dict[str, Any]]
    attempts: int
    tracked_date_time: str
    transport: str = "http"


def _default_session_factory() -> Any:
    try:
        from curl_cffi import requests as curl_requests
    except ImportError as exc:  # pragma: no cover - 由部署环境决定
        raise RuntimeError(
            "缺少 curl_cffi，请先安装 requirements.txt"
        ) from exc
    # UPS 的 Akamai 边缘会校验 TLS/HTTP 浏览器指纹，普通 requests/curl
    # 即使请求头相同也可能被直接断开。
    session_kwargs: dict[str, Any] = {"impersonate": "chrome"}
    # 2026-11-09: Akamai 开始直接 reset 对 webapis.ups.com 的 HTTP/2 请求
    # （curl 92 “HTTP/2 stream 1 reset by server, error 0x2 INTERNAL_ERROR”），
    # 此时 /track 页面 GET 仍是 200，只有轨迹接口被掐断，表现为
    # “UPS 访客会话连续 N 次失败”。同一会话强制 HTTP/1.1 后页面与
    # 轨迹接口都恢复 200，因此默认降级；UPS 恢复 HTTP/2 后可用
    # UPS_TRACKING_HTTP1_ONLY=false 关掉。
    if _env_bool("UPS_TRACKING_HTTP1_ONLY", True):
        try:
            from curl_cffi.const import CurlHttpVersion
        except ImportError:  # pragma: no cover - 旧版 curl_cffi
            pass
        else:
            session_kwargs["http_version"] = CurlHttpVersion.V1_1
    return curl_requests.Session(**session_kwargs)


class UpsWebTrackingClient:
    """使用 UPS 官网匿名访客会话查询轨迹。

    Cookie、XSRF 和 Akamai 会话从不持久化；任一步失败都会丢弃整个
    Session，重新访问跟踪页建会话后退避重试。
    """

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        locale: str = "zh_CN",
        timeout: float = 30,
        max_attempts: int = 3,
        backoff_base: float = 1,
        session_factory: Callable[[], Any] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        browser_fallback: Callable[[list[str]], dict[str, Any]] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts 必须大于等于 1")
        self.proxy_url = (
            proxy_url
            if proxy_url is not None
            else os.getenv("UPS_TRACKING_PROXY_URL", "").strip()
        )
        self.locale = locale
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.backoff_base = max(backoff_base, 0)
        self._session_factory = session_factory or _default_session_factory
        self._sleep = sleeper
        if browser_fallback is not None:
            self._browser_fallback = browser_fallback
        elif _env_bool("UPS_TRACKING_BROWSER_FALLBACK", False):
            self._browser_fallback = self._request_with_browser
        else:
            self._browser_fallback = None

    def track(self, tracking_number: str) -> UpsTrackingResponse:
        return self.track_many([tracking_number])

    def track_many(
        self,
        tracking_numbers: Iterable[str],
    ) -> UpsTrackingResponse:
        numbers = _normalize_tracking_numbers(tracking_numbers)
        if len(numbers) != 1:
            raise ValueError(
                "UPS 官网匿名端点每次只能查询 1 个跟踪号，"
                "多单号请求会返回 HTTP 401"
            )
        last_error: Exception | None = None

        for attempt in range(1, self.max_attempts + 1):
            session = self._session_factory()
            try:
                data = self._request_once(session, numbers)
                return UpsTrackingResponse(
                    details=list(data["trackDetails"]),
                    attempts=attempt,
                    tracked_date_time=str(data.get("trackedDateTime") or ""),
                    transport="http",
                )
            except Exception as exc:
                last_error = exc
                if attempt < self.max_attempts:
                    self._sleep(self.backoff_base * (2 ** (attempt - 1)))
            finally:
                close = getattr(session, "close", None)
                if callable(close):
                    close()

        if self._browser_fallback is not None:
            try:
                data = self._browser_fallback(numbers)
                return UpsTrackingResponse(
                    details=list(data["trackDetails"]),
                    attempts=self.max_attempts + 1,
                    tracked_date_time=str(data.get("trackedDateTime") or ""),
                    transport="browser",
                )
            except Exception as browser_error:
                http_detail = (
                    f"{type(last_error).__name__}: {last_error}"
                    if last_error
                    else "未知错误"
                )
                raise UpsTrackingError(
                    "UPS HTTP 会话恢复失败，浏览器恢复也失败: "
                    f"HTTP={http_detail}; "
                    f"browser={type(browser_error).__name__}: {browser_error}"
                ) from browser_error

        detail = f"{type(last_error).__name__}: {last_error}" if last_error else "未知错误"
        raise UpsTrackingError(
            f"UPS 访客会话连续 {self.max_attempts} 次失败: {detail}"
        ) from last_error

    def _request_once(
        self,
        session: Any,
        tracking_numbers: list[str],
    ) -> dict[str, Any]:
        primary = tracking_numbers[0]
        page_url = (
            f"{UPS_TRACKING_PAGE}?loc={quote(self.locale)}"
            f"&tracknum={quote(primary)}"
        )
        request_kwargs: dict[str, Any] = {"timeout": self.timeout}
        if self.proxy_url:
            request_kwargs["proxy"] = self.proxy_url

        init_response = session.get(page_url, **request_kwargs)
        _require_http_success(init_response, "初始化 UPS 访客会话")

        headers = {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "origin": "https://www.ups.com",
            "referer": "https://www.ups.com/",
        }
        cookies = getattr(session, "cookies", None)
        if cookies is not None:
            token = cookies.get("X-XSRF-TOKEN-ST") or cookies.get("X-CSRF-TOKEN")
            if token:
                headers["x-xsrf-token"] = token

        payload = {
            "Locale": self.locale,
            "TrackingNumber": tracking_numbers,
            "isBarcodeScanned": False,
            "Requester": "st",
            "ClientUrl": f"{page_url}&requester=ST/",
        }
        api_response = session.post(
            f"{UPS_TRACKING_API}?loc={quote(self.locale)}",
            json=payload,
            headers=headers,
            **request_kwargs,
        )
        _require_http_success(api_response, "查询 UPS 轨迹")
        try:
            data = api_response.json()
        except Exception as exc:
            raise UpsTrackingError("UPS 轨迹接口返回的不是 JSON") from exc
        merged_details = _validated_track_details(data, ",".join(tracking_numbers))
        returned_numbers = {
            str(
                detail.get("trackingNumber")
                or detail.get("requestedTrackingNumber")
                or ""
            ).upper()
            for detail in merged_details
        }
        missing = [
            number for number in tracking_numbers if number not in returned_numbers
        ]
        if missing:
            raise UpsTrackingError(f"UPS 批量轨迹未返回这些单号: {missing}")
        return {
            "statusCode": "200",
            "trackedDateTime": str(data.get("trackedDateTime") or ""),
            "trackDetails": merged_details,
        }

    def _request_with_browser(
        self,
        tracking_numbers: list[str],
    ) -> dict[str, Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - 由部署环境决定
            raise UpsTrackingError(
                "浏览器恢复需要 playwright 和 Chrome/Chromium"
            ) from exc

        chrome_path = _find_chrome_path()
        headless = _env_bool("UPS_TRACKING_BROWSER_HEADLESS", False)
        page_url = (
            f"{UPS_TRACKING_PAGE}?loc={quote(self.locale)}"
            f"&tracknum={quote(tracking_numbers[0])}"
        )
        proxy = _playwright_proxy(self.proxy_url)
        launch_options: dict[str, Any] = {
            "headless": headless,
            "locale": self.locale.replace("_", "-"),
        }
        if _env_bool("UPS_TRACKING_BROWSER_DISABLE_HTTP2", False):
            launch_options["args"] = ["--disable-http2", "--disable-quic"]
        if chrome_path:
            launch_options["executable_path"] = chrome_path
        if proxy:
            launch_options["proxy"] = proxy

        browser_attempts = int(
            os.getenv("UPS_TRACKING_BROWSER_MAX_ATTEMPTS", "2")
        )
        last_error: Exception | None = None
        for attempt in range(1, max(browser_attempts, 1) + 1):
            try:
                with tempfile.TemporaryDirectory(prefix="ups-tracking-") as profile:
                    with sync_playwright() as playwright:
                        context = playwright.chromium.launch_persistent_context(
                            profile,
                            **launch_options,
                        )
                        try:
                            page = context.pages[0] if context.pages else context.new_page()
                            response = page.goto(
                                page_url,
                                wait_until="domcontentloaded",
                                timeout=int(self.timeout * 1000),
                            )
                            status = response.status if response else 0
                            if not 200 <= status < 400:
                                raise UpsTrackingError(
                                    f"浏览器初始化 UPS 会话失败: HTTP {status}"
                                )
                            page.wait_for_timeout(3000)
                            browser_results = []
                            for tracking_number in tracking_numbers:
                                browser_results.append(
                                    (
                                        tracking_number,
                                        _evaluate_after_navigation(
                                            page,
                                            self.locale,
                                            tracking_number,
                                        ),
                                    )
                                )
                        finally:
                            context.close()

                merged_details: list[dict[str, Any]] = []
                tracked_date_time = ""
                for tracking_number, browser_result in browser_results:
                    api_status = int(browser_result.get("status") or 0)
                    if not 200 <= api_status < 400:
                        raise UpsTrackingError(
                            "浏览器内 UPS 轨迹查询失败 "
                            f"{tracking_number}: HTTP {api_status}"
                        )
                    try:
                        data = json.loads(browser_result.get("text") or "")
                    except json.JSONDecodeError as exc:
                        raise UpsTrackingError(
                            f"浏览器内 UPS 轨迹响应不是 JSON: {tracking_number}"
                        ) from exc
                    merged_details.extend(
                        _validated_track_details(data, tracking_number)
                    )
                    tracked_date_time = str(
                        data.get("trackedDateTime") or tracked_date_time
                    )
                return {
                    "statusCode": "200",
                    "trackedDateTime": tracked_date_time,
                    "trackDetails": merged_details,
                }
            except Exception as exc:
                last_error = exc
                if attempt < browser_attempts:
                    self._sleep(self.backoff_base * (2 ** (attempt - 1)))
        raise UpsTrackingError(
            f"浏览器会话连续 {browser_attempts} 次失败: "
            f"{type(last_error).__name__}: {last_error}"
        ) from last_error


def summarize_tracking_detail(detail: dict[str, Any]) -> dict[str, Any]:
    activities = detail.get("shipmentProgressActivities") or []
    latest = activities[0] if activities else {}
    return {
        "tracking_number": (
            detail.get("trackingNumber")
            or detail.get("requestedTrackingNumber")
            or ""
        ),
        "package_status": detail.get("packageStatus") or "",
        "package_status_code": detail.get("packageStatusCode") or "",
        "is_delivered": bool(detail.get("isDelivered")),
        "latest_activity": {
            "date": latest.get("date") or "",
            "time": latest.get("time") or "",
            "location": latest.get("location") or "",
            "description": latest.get("activityScan") or "",
            "code": latest.get("actCode") or "",
            "gmt_date": latest.get("gmtDate") or "",
            "gmt_time": latest.get("gmtTime") or "",
            "gmt_offset": latest.get("gmtOffset") or "",
        },
        "activity_count": len(activities),
        "activities": activities,
    }


def _normalize_tracking_numbers(values: Iterable[str]) -> list[str]:
    numbers = list(
        dict.fromkeys(str(value).strip().upper() for value in values if str(value).strip())
    )
    if not numbers:
        raise ValueError("至少需要一个 UPS 跟踪单号")
    invalid = [number for number in numbers if not 7 <= len(number) <= 34]
    if invalid:
        raise ValueError(f"UPS 跟踪单号长度不合法: {invalid}")
    return numbers


def _require_http_success(response: Any, action: str) -> None:
    status = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status < 400:
        return
    raise UpsTrackingError(f"{action}失败: HTTP {status or 'unknown'}")


def _validated_track_details(
    data: dict[str, Any],
    tracking_number: str,
) -> list[dict[str, Any]]:
    if str(data.get("statusCode")) != "200":
        raise UpsTrackingError(
            f"UPS 轨迹接口业务失败 {tracking_number}: "
            f"{data.get('statusCode')} {data.get('statusText') or ''}".strip()
        )
    details = data.get("trackDetails")
    if not isinstance(details, list) or not details:
        raise UpsTrackingError(
            f"UPS 轨迹接口未返回 trackDetails: {tracking_number}"
        )
    return details


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _find_chrome_path() -> str | None:
    configured = os.getenv("UPS_TRACKING_CHROME_PATH", "").strip()
    if configured:
        if not Path(configured).is_file():
            raise UpsTrackingError(f"UPS_TRACKING_CHROME_PATH 不存在: {configured}")
        return configured
    candidates = [
        str(Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe")
        if os.environ.get("PROGRAMFILES")
        else None,
        str(
            Path(os.environ.get("PROGRAMFILES(X86)", ""))
            / "Google/Chrome/Application/chrome.exe"
        )
        if os.environ.get("PROGRAMFILES(X86)")
        else None,
        str(
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Google/Chrome/Application/chrome.exe"
        )
        if os.environ.get("LOCALAPPDATA")
        else None,
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    return next(
        (candidate for candidate in candidates if candidate and Path(candidate).is_file()),
        None,
    )


def _evaluate_after_navigation(
    page: Any,
    locale: str,
    tracking_number: str,
) -> dict[str, Any]:
    """UPS 首屏可能在风控 Cookie 建立后自动重载，等待稳定后重试。"""
    last_error: Exception | None = None
    for attempt in range(3):
        if attempt:
            page.wait_for_timeout(3000)
        try:
            return page.evaluate(
                _BROWSER_FETCH_SCRIPT,
                {
                    "locale": locale,
                    "trackingNumbers": [tracking_number],
                },
            )
        except Exception as exc:
            last_error = exc
            message = str(exc).lower()
            if "execution context was destroyed" not in message and "navigation" not in message:
                raise
    assert last_error is not None
    raise last_error


def _playwright_proxy(proxy_url: str) -> dict[str, str] | None:
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    if not parsed.scheme or not parsed.hostname:
        raise UpsTrackingError("UPS_TRACKING_PROXY_URL 格式不合法")
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    result = {"server": server}
    if parsed.username:
        result["username"] = unquote(parsed.username)
    if parsed.password:
        result["password"] = unquote(parsed.password)
    return result


_BROWSER_FETCH_SCRIPT = """
async ({locale, trackingNumbers}) => {
  const payload = {
    Locale: locale,
    TrackingNumber: trackingNumbers,
    isBarcodeScanned: false,
    Requester: "st",
    ClientUrl: window.location.href,
  };
  const cookie = document.cookie
    .split("; ")
    .find((item) => item.startsWith("X-XSRF-TOKEN-ST="));
  const headers = {
    accept: "application/json, text/plain, */*",
    "content-type": "application/json",
  };
  if (cookie) {
    headers["x-xsrf-token"] = decodeURIComponent(
      cookie.split("=").slice(1).join("=")
    );
  }
  const response = await fetch(
    `https://webapis.ups.com/track/api/Track/GetStatus?loc=${encodeURIComponent(locale)}`,
    {
      method: "POST",
      headers,
      credentials: "include",
      body: JSON.stringify(payload),
    }
  );
  return {status: response.status, text: await response.text()};
}
"""
