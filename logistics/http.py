from __future__ import annotations

import gzip
import json
import random
import time
import urllib.error
import urllib.request
import uuid
import zlib
from http.cookiejar import CookieJar
from typing import Any

from .config import ProviderConfig, RequestPolicy, load_request_policy
from .errors import LogisticsApiError


class HttpClient:
    def __init__(self, provider: ProviderConfig):
        self.provider = provider
        self.policy: RequestPolicy = load_request_policy(provider)
        self.cookies = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self._last_request_at = 0.0

    def open_with_retries(
        self,
        method: str,
        url: str,
        payload: bytes | None,
        headers: dict[str, str],
    ) -> bytes:
        last_error: Exception | None = None
        for attempt in range(self.policy.max_retries + 1):
            self._wait_for_rate_limit()
            request_headers = dict(headers)
            request_headers["User-Agent"] = request_headers.get("User-Agent", self.policy.user_agent)
            request_headers["X-Client-Request-Id"] = str(uuid.uuid4())
            request = urllib.request.Request(url, data=payload, headers=request_headers, method=method)

            try:
                with self.opener.open(request, timeout=self.policy.timeout) as resp:
                    raw = decode_http_body(resp.read(), resp.headers.get("Content-Encoding"))
                    self._last_request_at = time.monotonic()
                    return raw
            except urllib.error.HTTPError as exc:
                self._last_request_at = time.monotonic()
                raw_text = exc.read().decode("utf-8", errors="replace")
                if self._should_retry_status(exc.code, attempt):
                    self._sleep_before_retry(attempt, exc.headers.get("Retry-After"))
                    continue
                raise LogisticsApiError(f"HTTP {exc.code}: {raw_text[:500]}") from exc
            except urllib.error.URLError as exc:
                self._last_request_at = time.monotonic()
                last_error = exc
                if attempt < self.policy.max_retries:
                    self._sleep_before_retry(attempt)
                    continue
                raise LogisticsApiError(f"请求失败: {exc}") from exc
        raise LogisticsApiError(f"请求失败: {last_error}")

    def request_json(
        self,
        method: str,
        url: str,
        payload: bytes | None,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        raw = self.open_with_retries(method, url, payload, headers)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise LogisticsApiError(f"返回不是 JSON: {raw[:500]!r}") from exc

    def _wait_for_rate_limit(self) -> None:
        if self._last_request_at <= 0 or self.policy.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        wait_seconds = self.policy.min_interval - elapsed
        if wait_seconds <= 0:
            return
        jitter = random.uniform(0, self.policy.min_interval * self.policy.jitter_ratio)
        time.sleep(wait_seconds + jitter)

    def _should_retry_status(self, status: int, attempt: int) -> bool:
        return attempt < self.policy.max_retries and status in self.policy.retry_statuses

    def _sleep_before_retry(self, attempt: int, retry_after: str | None = None) -> None:
        delay = self.policy.backoff_base * (2 ** attempt)
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        delay = min(delay, self.policy.backoff_max)
        delay += random.uniform(0, max(delay * self.policy.jitter_ratio, 0))
        time.sleep(delay)


def decode_http_body(raw: bytes, content_encoding: str | None) -> bytes:
    encoding = (content_encoding or "").lower().strip()
    if not encoding and raw.startswith(b"\x1f\x8b"):
        encoding = "gzip"
    if "gzip" in encoding:
        return gzip.decompress(raw)
    if "deflate" in encoding:
        return zlib.decompress(raw)
    if encoding in {"br", "zstd"}:
        raise LogisticsApiError(f"暂不支持的响应压缩格式: {encoding}")
    return raw
