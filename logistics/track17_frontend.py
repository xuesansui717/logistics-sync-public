from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote, unquote, urlsplit


TRACK17_PAGE = "https://www.17track.net/zh-cn/track"
TRACK17_FRONTEND_API_SUFFIX = "/track/restapi"


class Track17FrontendError(RuntimeError):
    """17TRACK 公共查询页未能返回轨迹。"""


@dataclass(frozen=True)
class Track17FrontendResponse:
    results: list[dict[str, Any]]
    attempts: int
    batches: int


class Track17FrontendClient:
    """通过 17TRACK 公共前端查询轨迹，不使用 API 账号或 17token。

    页面自己生成临时 sign 并轮询公共前端接口。客户端只读取页面实际收到的
    JSON；浏览器或页面会话异常时，销毁整个临时 profile 后重新创建。
    """

    def __init__(
        self,
        *,
        timeout: float = 30,
        max_attempts: int = 3,
        batch_size: int = 40,
        backoff_base: float = 1,
        proxy_url: str | None = None,
        headless: bool | None = None,
        batch_fetcher: Callable[[list[str]], list[dict[str, Any]]] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts 必须大于等于 1")
        if not 1 <= batch_size <= 40:
            raise ValueError("batch_size 必须在 1 到 40 之间")
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.batch_size = batch_size
        self.backoff_base = max(backoff_base, 0)
        self.proxy_url = (
            proxy_url
            if proxy_url is not None
            else os.getenv("TRACK17_FRONTEND_PROXY_URL", "").strip()
        )
        self.headless = (
            headless
            if headless is not None
            else _env_bool("TRACK17_FRONTEND_HEADLESS", True)
        )
        self._batch_fetcher = batch_fetcher or self._fetch_batch_with_browser
        self._sleep = sleeper

    def track_many(
        self,
        tracking_numbers: Iterable[str],
    ) -> Track17FrontendResponse:
        numbers = _normalize_tracking_numbers(tracking_numbers)
        results: list[dict[str, Any]] = []
        total_attempts = 0
        batches = [
            numbers[index : index + self.batch_size]
            for index in range(0, len(numbers), self.batch_size)
        ]
        for batch in batches:
            batch_results, attempts = self._fetch_batch_with_retries(batch)
            results.extend(batch_results)
            total_attempts += attempts
        return Track17FrontendResponse(
            results=results,
            attempts=total_attempts,
            batches=len(batches),
        )

    def _fetch_batch_with_retries(
        self,
        numbers: list[str],
    ) -> tuple[list[dict[str, Any]], int]:
        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                raw_results = self._batch_fetcher(numbers)
                by_number = {
                    str(item.get("number") or "").upper(): item
                    for item in raw_results
                }
                missing = [number for number in numbers if number not in by_number]
                if missing:
                    raise Track17FrontendError(
                        f"17TRACK 前端未返回这些单号: {missing}"
                    )
                return [
                    summarize_frontend_shipment(by_number[number])
                    for number in numbers
                ], attempt
            except Exception as exc:
                last_error = exc
                if attempt < self.max_attempts:
                    self._sleep(self.backoff_base * (2 ** (attempt - 1)))
        raise Track17FrontendError(
            f"17TRACK 前端连续 {self.max_attempts} 次失败: "
            f"{type(last_error).__name__}: {last_error}"
        ) from last_error

    def _fetch_batch_with_browser(
        self,
        numbers: list[str],
    ) -> list[dict[str, Any]]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - 由部署环境决定
            raise Track17FrontendError(
                "缺少 playwright，请先安装 requirements.txt"
            ) from exc

        chrome_path = _find_chrome_path()
        launch_options: dict[str, Any] = {"headless": self.headless}
        if chrome_path:
            launch_options["executable_path"] = chrome_path
        proxy = _playwright_proxy(self.proxy_url)
        if proxy:
            launch_options["proxy"] = proxy

        query = quote(",".join(numbers), safe=",")
        page_url = f"{TRACK17_PAGE}?nums={query}"
        latest: dict[str, dict[str, Any]] = {}
        last_response_at = 0.0

        with tempfile.TemporaryDirectory(prefix="17track-frontend-") as profile:
            with sync_playwright() as playwright:
                context = playwright.chromium.launch_persistent_context(
                    profile,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    **launch_options,
                )
                try:
                    page = context.pages[0] if context.pages else context.new_page()

                    def capture(response: Any) -> None:
                        nonlocal last_response_at
                        if not response.url.endswith(TRACK17_FRONTEND_API_SUFFIX):
                            return
                        try:
                            data = response.json()
                        except Exception:
                            return
                        for item in data.get("shipments") or []:
                            number = str(item.get("number") or "").upper()
                            if number in numbers:
                                latest[number] = item
                        last_response_at = time.monotonic()

                    page.on("response", capture)
                    response = page.goto(
                        page_url,
                        wait_until="domcontentloaded",
                        timeout=int(self.timeout * 1000),
                    )
                    status = response.status if response else 0
                    if not 200 <= status < 400:
                        raise Track17FrontendError(
                            f"打开 17TRACK 查询页失败: HTTP {status}"
                        )

                    deadline = time.monotonic() + self.timeout
                    while time.monotonic() < deadline:
                        if all(
                            (latest.get(number) or {}).get("shipment")
                            for number in numbers
                        ):
                            break
                        if (
                            all(number in latest for number in numbers)
                            and last_response_at
                            and time.monotonic() - last_response_at >= 3
                        ):
                            break
                        page.wait_for_timeout(500)
                finally:
                    context.close()
        return [latest[number] for number in numbers if number in latest]


def summarize_frontend_shipment(item: dict[str, Any]) -> dict[str, Any]:
    shipment = item.get("shipment") or {}
    latest_status = shipment.get("latest_status") or {}
    latest_event = shipment.get("latest_event") or {}
    providers = (shipment.get("tracking") or {}).get("providers") or []
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    carrier_names: list[str] = []
    for provider_entry in providers:
        provider = provider_entry.get("provider") or {}
        carrier_name = str(provider.get("name") or "")
        if carrier_name and carrier_name not in carrier_names:
            carrier_names.append(carrier_name)
        for event in provider_entry.get("events") or []:
            key = (
                str(event.get("time_utc") or event.get("time_iso") or ""),
                str(event.get("description") or ""),
                str(event.get("location") or ""),
            )
            if key not in seen:
                seen.add(key)
                events.append(event)
    events.sort(
        key=lambda event: str(
            event.get("time_utc") or event.get("time_iso") or ""
        ),
        reverse=True,
    )
    return {
        "tracking_number": str(item.get("number") or ""),
        "carrier_code": item.get("carrier") or 0,
        "carrier_names": carrier_names,
        "state": item.get("state") or "",
        "status": latest_status.get("status") or "",
        "sub_status": latest_status.get("sub_status") or "",
        "latest_event": latest_event,
        "event_count": len(events),
        "events": events,
        "has_tracking": bool(shipment),
    }


def _normalize_tracking_numbers(values: Iterable[str]) -> list[str]:
    numbers = list(
        dict.fromkeys(str(value).strip().upper() for value in values if str(value).strip())
    )
    if not numbers:
        raise ValueError("至少需要一个跟踪单号")
    invalid = [number for number in numbers if not 5 <= len(number) <= 50]
    if invalid:
        raise ValueError(f"跟踪单号长度不合法: {invalid}")
    return numbers


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _find_chrome_path() -> str | None:
    configured = os.getenv("TRACK17_FRONTEND_CHROME_PATH", "").strip()
    if configured:
        if not Path(configured).is_file():
            raise Track17FrontendError(
                f"TRACK17_FRONTEND_CHROME_PATH 不存在: {configured}"
            )
        return configured
    candidates = [
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    return next(
        (candidate for candidate in candidates if candidate and Path(candidate).is_file()),
        None,
    )


def _playwright_proxy(proxy_url: str) -> dict[str, str] | None:
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    if not parsed.scheme or not parsed.hostname:
        raise Track17FrontendError("TRACK17_FRONTEND_PROXY_URL 格式不合法")
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    result = {"server": server}
    if parsed.username:
        result["username"] = unquote(parsed.username)
    if parsed.password:
        result["password"] = unquote(parsed.password)
    return result
