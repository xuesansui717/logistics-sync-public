#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
领星 OpenAPI 可复用 SDK
======================
将认证、签名、代理、HTTP 全部封装在一个模块中。

使用方法:
    1. 将 lingxing_sdk.py 复制到新项目
    2. 在 .env 中配置以下变量:
        LX_HOST=https://openapi.lingxing.com
        LX_APP_ID=your_app_id
        LX_APP_SECRET=your_app_secret
        PROXY_ENABLED=true
        PROXY_SERVER=ip:port
        PROXY_AUTH_KEY=user
        PROXY_AUTH_PWD=password
    3. 直接使用:

        import asyncio
        from lingxing_sdk import LingxingClient

        async def main():
            client = LingxingClient()
            token = await client.get_token()
            resp = await client.get("/erp/sc/data/seller/lists")
            print(resp.data)

        asyncio.run(main())

依赖: pip install aiohttp orjson pycryptodome pydantic
"""

import asyncio
import base64
import hashlib
import os
import time
from pathlib import Path
from typing import Any, Literal, Optional, Union

import aiohttp
import orjson
from Crypto.Cipher import AES

# ═══════════════════════════════════════════════════════════════
# 0. 轻量 .env 加载器（零外部依赖）
# ═══════════════════════════════════════════════════════════════


def _load_dotenv() -> None:
    """从同目录 .env 加载环境变量，已存在的环境变量不覆盖。"""
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv()

# ═══════════════════════════════════════════════════════════════
# 1. 配置（从环境变量读取）
# ═══════════════════════════════════════════════════════════════

DEFAULT_HOST = "https://openapi.lingxing.com"

CONFIG = {
    "host": os.getenv("LX_HOST", DEFAULT_HOST),
    "app_id": os.getenv("LX_APP_ID", ""),
    "app_secret": os.getenv("LX_APP_SECRET", ""),
    "proxy": {
        "enabled": os.getenv("PROXY_ENABLED", "true").lower() == "true",
        "server": os.getenv("PROXY_SERVER", ""),
        "auth_key": os.getenv("PROXY_AUTH_KEY", ""),
        "auth_pwd": os.getenv("PROXY_AUTH_PWD", ""),
    },
}

# ═══════════════════════════════════════════════════════════════
# 2. AES 加密工具
# ═══════════════════════════════════════════════════════════════

BLOCK_SIZE = 16  # bytes


def _pkcs7_pad(text: str) -> str:
    """PKCS7 填充"""
    pad_len = BLOCK_SIZE - len(text) % BLOCK_SIZE
    return text + chr(pad_len) * pad_len


def _aes_encrypt_ecb(key: str, data: str) -> str:
    """
    AES-ECB 加密 → Base64
    注意：领星约定用 app_id 作为 AES 加密密钥
    """
    key_bytes = key.encode("utf-8")
    data = _pkcs7_pad(data)
    cipher = AES.new(key_bytes, AES.MODE_ECB)
    encrypted = cipher.encrypt(data.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def _md5(text: str) -> str:
    """MD5 哈希（十六进制小写）"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


# ═══════════════════════════════════════════════════════════════
# 3. 签名生成
# ═══════════════════════════════════════════════════════════════


def _canonical_querystring(params: dict) -> str:
    """
    将参数字典格式化为规范查询字符串：
    1. 按 key 字母序排序
    2. dict/list 值用 orjson 序列化（紧凑、key 有序）
    3. 空字符串值跳过
    4. 拼接为 k1=v1&k2=v2
    """
    parts = []
    for k in sorted(params.keys()):
        v = params[k]
        if v == "":
            continue
        if isinstance(v, (dict, list)):
            v = orjson.dumps(v, option=orjson.OPT_SORT_KEYS).decode("utf-8")
        parts.append(f"{k}={v}")
    return "&".join(parts)


def _generate_sign(encrypt_key: str, request_params: dict) -> str:
    """
    领星签名算法：
    1. 参数排序 → 规范查询字符串
    2. MD5 → 大写
    3. AES-ECB 加密（密钥 = app_id）
    """
    querystring = _canonical_querystring(request_params)
    md5_hex = _md5(querystring).upper()
    return _aes_encrypt_ecb(encrypt_key, md5_hex)


# ═══════════════════════════════════════════════════════════════
# 4. 代理管理
# ═══════════════════════════════════════════════════════════════


class _ProxyManager:
    """构造 aiohttp 代理 URL，全局单例"""

    def __init__(self):
        self._proxy_url: Optional[str] = None

    def get_proxy(self) -> Optional[str]:
        cfg = CONFIG["proxy"]
        if not cfg["enabled"]:
            return None
        if self._proxy_url:
            return self._proxy_url
        server = cfg["server"]
        if not server:
            return None
        if cfg["auth_key"] and cfg["auth_pwd"]:
            self._proxy_url = f"http://{cfg['auth_key']}:{cfg['auth_pwd']}@{server}"
        else:
            self._proxy_url = f"http://{server}"
        return self._proxy_url


_proxy = _ProxyManager()

# ═══════════════════════════════════════════════════════════════
# 5. 数据模型（纯 dict 实现，零外部依赖）
# ═══════════════════════════════════════════════════════════════


class ApiResponse:
    """统一 API 响应对象"""

    def __init__(self, raw: dict):
        self._raw = raw
        # 兼容 code 为 str/int 的情况
        _code = raw.get("code", -1)
        self.code: int = int(_code) if _code is not None else -1
        self.message: str = raw.get("message", "") or raw.get("msg", "")
        self.data: Any = raw.get("data")
        self.error_details: Any = raw.get("error_details") or raw.get("errorDetails")
        self.request_id: str = raw.get("request_id", "") or raw.get("requestId", "") or raw.get("require_id", "")
        self.response_time: str = raw.get("response_time", "") or raw.get("responseTime", "")
        _total = raw.get("total")
        self.total: Optional[int] = int(_total) if _total is not None else None

    @property
    def ok(self) -> bool:
        return self.code == 0 or self.code == 200

    def dict(self) -> dict:
        return self._raw

    def __repr__(self):
        return f"ApiResponse(code={self.code}, message={self.message!r}, request_id={self.request_id!r})"


class TokenInfo:
    """AccessToken 信息"""

    def __init__(self, raw: dict):
        self.access_token: str = raw.get("access_token", "")
        self.refresh_token: str = raw.get("refresh_token", "")
        self.expires_in: int = raw.get("expires_in", 0)
        self._created_at: float = time.time()

    @property
    def is_expired(self) -> bool:
        """是否已过期（提前 60 秒判定）"""
        return time.time() - self._created_at > self.expires_in - 60

    def __repr__(self):
        return f"TokenInfo(expires_in={self.expires_in}s)"


# ═══════════════════════════════════════════════════════════════
# 6. 核心客户端
# ═══════════════════════════════════════════════════════════════


class LingxingClient:
    """
    领星 OpenAPI 客户端 —— 可复用的唯一入口。

    使用方式:

        client = LingxingClient()                    # 从 .env 读取配置
        client = LingxingClient(host=..., app_id=..., app_secret=...)  # 显式传入

        token = await client.get_token()             # 获取/复用 token
        resp = await client.get("/path")             # GET 请求
        resp = await client.post("/path", body={})   # POST 请求
        resp = await client.request("PUT", "/path", body={})  # 通用请求

        await client.close()                         # 释放连接池
    """

    # ---- Token 接口路径 ----
    TOKEN_PATH = "/api/auth-server/oauth/access-token"
    REFRESH_PATH = "/api/auth-server/oauth/refresh"

    def __init__(
        self,
        host: Optional[str] = None,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        default_timeout: int = 30,
    ):
        self.host = host or CONFIG["host"]
        self.app_id = app_id or CONFIG["app_id"]
        self.app_secret = app_secret or CONFIG["app_secret"]
        self.default_timeout = default_timeout

        # 内部状态
        self._token: Optional[TokenInfo] = None
        self._session: Optional[aiohttp.ClientSession] = None

    # ── Session 管理 ──────────────────────────────

    async def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建可复用 session"""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.default_timeout)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self):
        """释放连接池"""
        if self._session and not self._session.closed:
            await self._session.close()

    # ── Token 管理 ──────────────────────────────

    async def get_token(self, force_refresh: bool = False) -> str:
        """
        获取 access_token 字符串。
        - 自动缓存，过期前复用
        - force_refresh=True 强制重新获取
        """
        if self._token and not self._token.is_expired and not force_refresh:
            return self._token.access_token

        self._token = await self._fetch_token()
        return self._token.access_token

    async def refresh_token(self, refresh_token: str) -> TokenInfo:
        """用 refresh_token 续期，返回新的 TokenInfo"""
        path = self.REFRESH_PATH
        params = {"appId": self.app_id, "refreshToken": refresh_token}
        resp = await self._raw_request("POST", self.host + path, params=params, sign_required=False)
        if resp.code != 200:
            raise RuntimeError(f"refresh_token 失败: code={resp.code}, {resp.message}")
        data = resp.data
        if isinstance(data, str):
            import json
            data = json.loads(data)
        self._token = TokenInfo(data)
        return self._token

    async def _fetch_token(self) -> TokenInfo:
        """从 API 获取新 token"""
        path = self.TOKEN_PATH
        params = {"appId": self.app_id, "appSecret": self.app_secret}
        resp = await self._raw_request("POST", self.host + path, params=params, sign_required=False)
        if resp.code != 200:
            raise RuntimeError(f"获取 access_token 失败: code={resp.code}, {resp.message}")
        data = resp.data
        if isinstance(data, str):
            import json
            data = json.loads(data)
        if not isinstance(data, dict):
            raise TypeError(f"token 数据格式异常: {type(data)}")
        return TokenInfo(data)

    # ── 便捷请求方法 ──────────────────────────────

    async def get(self, path: str, params: Optional[dict] = None) -> ApiResponse:
        """GET 请求"""
        return await self.request("GET", path, params=params)

    async def post(self, path: str, body: Optional[dict] = None, params: Optional[dict] = None) -> ApiResponse:
        """POST 请求"""
        return await self.request("POST", path, params=params, body=body)

    async def put(self, path: str, body: Optional[dict] = None) -> ApiResponse:
        """PUT 请求"""
        return await self.request("PUT", path, body=body)

    async def delete(self, path: str, body: Optional[dict] = None) -> ApiResponse:
        """DELETE 请求"""
        return await self.request("DELETE", path, body=body)

    # ── 核心请求方法 ──────────────────────────────

    async def request(
        self,
        method: Literal["GET", "POST", "PUT", "DELETE"],
        path: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        headers: Optional[dict] = None,
        timeout: Optional[int] = None,
    ) -> ApiResponse:
        """
        发起带签名的 OpenAPI 请求。

        参数:
            method:  HTTP 方法
            path:    API 路径，如 "/erp/sc/data/seller/lists"
            params:  query 参数
            body:    请求体（JSON）
            headers: 额外的请求头
            timeout: 超时秒数

        返回:
            ApiResponse 对象
        """
        # 确保有 token
        access_token = await self.get_token()

        # 组装签名参数
        sign_params = {
            "app_key": self.app_id,
            "access_token": access_token,
            "timestamp": str(int(time.time())),
        }

        # 合并所有参数用于签名计算
        params = dict(params or {})
        gen_sign = dict(params)
        if body:
            gen_sign.update(body)
        gen_sign.update(sign_params)

        sign = _generate_sign(self.app_id, gen_sign)
        sign_params["sign"] = sign
        params.update(sign_params)

        return await self._raw_request(
            method, self.host + path, params=params, body=body,
            headers=headers, timeout=timeout, sign_required=False,
        )

    async def _raw_request(
        self,
        method: str,
        url: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        headers: Optional[dict] = None,
        timeout: Optional[int] = None,
        sign_required: bool = True,
    ) -> ApiResponse:
        """
        底层 HTTP 请求（不做签名处理）。
        sign_required=False 用于 token 接口等不需要业务签名的请求。
        """
        headers = dict(headers or {})
        timeout_val = timeout or self.default_timeout

        # 如果请求体不为空且未设置 Content-Type，默认 application/json
        if body and "Content-Type" not in headers:
            headers["Content-Type"] = "application/json"

        # 请求体用 orjson 序列化（紧凑、key 有序）
        data = orjson.dumps(body, option=orjson.OPT_SORT_KEYS) if body else None

        # 获取代理
        kwargs = {}
        proxy_url = _proxy.get_proxy()
        if proxy_url:
            kwargs["proxy"] = proxy_url

        session = await self._get_session()
        async with session.request(
            method=method,
            url=url,
            params=params,
            data=data,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_val),
            **kwargs,
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(
                    f"HTTP {resp.status}: {await resp.text()}"
                )
            return ApiResponse(await resp.json())


# ═══════════════════════════════════════════════════════════════
# 7. 快捷函数（兼容旧代码风格）
# ═══════════════════════════════════════════════════════════════


async def quick_call(
    path: str,
    method: Literal["GET", "POST", "PUT", "DELETE"] = "GET",
    body: Optional[dict] = None,
    params: Optional[dict] = None,
) -> ApiResponse:
    """
    一行调用（每次新建 client，用完释放）。

    适用于简单脚本：

        resp = await quick_call("/erp/sc/data/seller/lists")
        print(resp.data)
    """
    client = LingxingClient()
    try:
        return await client.request(method, path, params=params, body=body)
    finally:
        await client.close()


# ═══════════════════════════════════════════════════════════════
# 8. 测试入口
# ═══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    async def _demo():
        client = LingxingClient()
        try:
            # 演示：获取 token 并查询店铺列表
            token = await client.get_token()
            print(f"[token] 获取成功, expires_in={token if isinstance(token, str) else 'xxx'}s")
            resp = await client.get("/erp/sc/data/seller/lists")
            print(f"店铺数: {len(resp.data or [])}, code={resp.code}, request_id={resp.request_id}")
        finally:
            await client.close()

    asyncio.run(_demo())
