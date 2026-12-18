from __future__ import annotations

import json
import os
import urllib.parse
from typing import Any

from ..config import ProviderConfig, PROVIDER_LABELS, UNIFIED_FIELDS
from ..errors import LogisticsApiError
from ..http import HttpClient


class BaseProvider:
    def __init__(self, config: ProviderConfig, token: str | None = None):
        self.config = config
        raw_token = token if token is not None else os.getenv(config.token_env, "")
        self.token = "" if is_placeholder_token(raw_token) else raw_token
        self.http = HttpClient(config)

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def provider(self) -> ProviderConfig:
        return self.config

    def login(self, username: str | None = None, password: str | None = None) -> str:
        raise NotImplementedError

    def list_shipments(self, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def get_shipment_detail(self, shipment_id: str) -> dict[str, Any]:
        raise LogisticsApiError(f"{self.name} 暂未配置详情接口")

    def extract_rows(self, response: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError

    def normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def normalize_rows(self, rows: list[dict[str, Any]], include_raw: bool = False) -> list[dict[str, Any]]:
        normalized = []
        for row in rows:
            item = self.with_base_fields(self.normalize_row(row))
            if include_raw:
                item["raw"] = row
            normalized.append(item)
        return normalized

    def with_base_fields(self, item: dict[str, Any]) -> dict[str, Any]:
        base = {
            "provider": self.name,
            "provider_name": PROVIDER_LABELS.get(self.name, self.name),
        }
        base.update({field: item.get(field, "") for field in UNIFIED_FIELDS if field not in base})
        return base

    def ensure_token(self) -> None:
        if self.token:
            return
        username = os.getenv(self.config.username_env)
        password = os.getenv(self.config.password_env)
        if username and password:
            self.login(username, password)

    def require_credentials(self, username: str | None, password: str | None) -> tuple[str, str]:
        username = username or os.getenv(self.config.username_env)
        password = password or os.getenv(self.config.password_env)
        if not username or not password:
            raise LogisticsApiError(f"缺少账号密码，请设置 {self.config.username_env} 和 {self.config.password_env}")
        return username, password

    def require_token(self) -> str:
        if not self.token:
            raise LogisticsApiError(f"缺少 token，请设置 {self.config.token_env} 或先 login")
        return self.token

    def json_headers(self, auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json;charset=utf-8",
            "token-type": "web",
            "User-Agent": self.http.policy.user_agent,
            "Origin": self.config.app_url("/"),
            "Referer": self.config.app_url(self.config.referer_path),
        }
        headers.update(self.config.extra_headers)
        if auth:
            headers["token"] = self.require_token()
        return headers

    def post_json(self, path: str, body: dict[str, Any], auth: bool = True) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        response = self.http.request_json("POST", self.config.url(path), payload, self.json_headers(auth=auth))
        success = response.get("success")
        if success not in (1, True, None):
            raise LogisticsApiError(response.get("info") or "接口返回失败", response)
        return response

    def get_json(self, path: str, auth: bool = True) -> dict[str, Any]:
        response = self.http.request_json("GET", self.config.url(path), None, self.json_headers(auth=auth))
        success = response.get("success")
        if success not in (1, True, None):
            raise LogisticsApiError(response.get("info") or "接口返回失败", response)
        return response

    def form_headers(
        self,
        auth: bool = True,
        referer: str | None = None,
        accept: str = "application/json, text/plain, */*",
    ) -> dict[str, str]:
        return {
            "Accept": accept,
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
            "User-Agent": self.http.policy.user_agent,
            "Origin": self.config.app_url("/").rstrip("/"),
            "Referer": self.config.app_url(referer or self.config.referer_path),
        }

    def form_request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        body = remove_empty_values(body or {})
        url = self.config.url(path)
        payload = None
        if method.upper() != "GET":
            payload = urllib.parse.urlencode(body).encode("utf-8")
        elif body:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}{urllib.parse.urlencode(body)}"
        return self.http.request_json(method, url, payload, headers)


def remove_empty_values(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if value is not None}


def is_placeholder_token(value: str | None) -> bool:
    return (value or "").strip() in {"", "your_token_here"}
