from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv() -> None:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()


@dataclass(frozen=True)
class RequestPolicy:
    max_retries: int = 3
    retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504)
    backoff_base: float = 0.8
    backoff_max: float = 12.0
    jitter_ratio: float = 0.35
    min_interval: float = 0.6
    timeout: float = 30.0
    user_agent: str = "LogisticsClient/1.0"


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    login_path: str
    shipment_list_path: str
    shipment_view_path: str
    username_env: str
    password_env: str
    token_env: str
    referer_path: str = "/"
    app_base_url: str | None = None
    kind: str = "parcelos"
    extra_headers: dict[str, str] = field(default_factory=dict)
    request_policy: RequestPolicy = field(default_factory=RequestPolicy)

    def url(self, path: str) -> str:
        return urllib.parse.urljoin(self.base_url.rstrip("/") + "/", path.lstrip("/"))

    def app_url(self, path: str = "/") -> str:
        base_url = self.app_base_url or self.base_url
        return urllib.parse.urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))


PROVIDERS: dict[str, ProviderConfig] = {
    "lfgjwl": ProviderConfig(
        name="lfgjwl",
        base_url="https://lfgjwl.nextsls.com",
        login_path="/rest/tms/wos/auth/login",
        shipment_list_path="/rest/tms/wos/shipment/lists",
        shipment_view_path="/rest/tms/wos/shipment/view",
        username_env="LFGJWL_USERNAME",
        password_env="LFGJWL_PASSWORD",
        token_env="LFGJWL_TOKEN",
        referer_path="/tms/wos/shipment",
        kind="parcelos",
    ),
    "angtai": ProviderConfig(
        name="angtai",
        base_url="http://eusalj.nextsls.com",
        login_path="/rest/tms/wos/auth/login",
        shipment_list_path="/rest/tms/wos/shipment/lists",
        shipment_view_path="/rest/tms/wos/shipment/view",
        username_env="ANGTAI_USERNAME",
        password_env="ANGTAI_PASSWORD",
        token_env="ANGTAI_TOKEN",
        referer_path="/wos",
        kind="parcelos",
    ),
    "sxt": ProviderConfig(
        name="sxt",
        base_url="http://xxtgyl.nextsls.com",
        login_path="/rest/tms/wos/auth/login",
        shipment_list_path="/rest/tms/wos/shipment/lists",
        shipment_view_path="/rest/tms/wos/shipment/view",
        username_env="SXT_USERNAME",
        password_env="SXT_PASSWORD",
        token_env="SXT_TOKEN",
        referer_path="/wos",
        kind="parcelos",
    ),
    "fangtuo": ProviderConfig(
        name="fangtuo",
        base_url="http://hengyh.nextsls.com",
        login_path="/rest/tms/wos/auth/login",
        shipment_list_path="/rest/tms/wos/shipment/lists",
        shipment_view_path="/rest/tms/wos/shipment/view",
        username_env="FANGTUO_USERNAME",
        password_env="FANGTUO_PASSWORD",
        token_env="FANGTUO_TOKEN",
        referer_path="/tms/wos/home",
        kind="parcelos",
    ),
    "maichuang": ProviderConfig(
        name="maichuang",
        base_url="http://mancxp.nextsls.com",
        login_path="/rest/tms/wos/auth/login",
        shipment_list_path="/rest/tms/wos/shipment/lists",
        shipment_view_path="/rest/tms/wos/shipment/view",
        username_env="MAICHUANG_USERNAME",
        password_env="MAICHUANG_PASSWORD",
        token_env="MAICHUANG_TOKEN",
        referer_path="/wos",
        kind="parcelos",
    ),
    "chhto": ProviderConfig(
        name="chhto",
        base_url="https://vip.yjtms.com:11000/tms-saas-oms/",
        login_path="/user/oms/login",
        shipment_list_path="/dedicateline/order/manage/list",
        shipment_view_path="",
        username_env="CHHTO_USERNAME",
        password_env="CHHTO_PASSWORD",
        token_env="CHHTO_TOKEN",
        referer_path="/vipchlogin",
        app_base_url="https://vip.chhto.com",
        kind="chhto",
    ),
    "hengyuan": ProviderConfig(
        name="hengyuan",
        base_url="https://szhygj.t6soft.com",
        login_path="/logon/checkLogon",
        shipment_list_path="/admin/waybill/order/orderList",
        shipment_view_path="",
        username_env="HENGYUAN_USERNAME",
        password_env="HENGYUAN_PASSWORD",
        token_env="HENGYUAN_TOKEN",
        referer_path="/clogon",
        kind="hengyuan",
    ),
    "zebra": ProviderConfig(
        name="zebra",
        base_url="https://sba.itdida.com",
        login_path="/itdida-api/login",
        shipment_list_path="/keHuCaoZuo.xhtml",
        shipment_view_path="",
        username_env="ZEBRA_USERNAME",
        password_env="ZEBRA_PASSWORD",
        token_env="ZEBRA_TOKEN",
        referer_path="/itdida-flash/website/landing",
        kind="itdida",
    ),
    "jiufang": ProviderConfig(
        name="jiufang",
        base_url="https://www.jiufanglogistics.cn",
        login_path="/sso-api/sign/login/signin?_allow_anonymous=true",
        shipment_list_path="/prod-api/seaair/waybills/listPage",
        shipment_view_path="/prod-api/seaair/waybills/getWaybillById",
        username_env="JIUFANG_USERNAME",
        password_env="JIUFANG_PASSWORD",
        token_env="JIUFANG_TOKEN",
        referer_path="/order/client/shipment/shipmentList",
        app_base_url="https://www.jiufanglogistics.cn",
        kind="jiufang",
    ),
    "agl": ProviderConfig(
        name="agl",
        base_url="https://www.agl.amazon.com",
        login_path="",
        shipment_list_path="/api/get-bookings",
        shipment_view_path="",
        username_env="AGL_USERNAME",
        password_env="AGL_PASSWORD",
        token_env="AGL_TOKEN",
        referer_path="/shipments",
        kind="agl",
    ),
}


PROVIDER_LABELS = {
    "lfgjwl": "聆风",
    "angtai": "昂泰",
    "sxt": "深鑫通",
    "fangtuo": "方拓",
    "maichuang": "迈创",
    "chhto": "长河",
    "zebra": "斑马",
    "hengyuan": "珩远",
    "jiufang": "九方",
    "agl": "AGL",
}


UNIFIED_FIELDS = [
    "provider",
    "provider_name",
    "raw_id",
    "shipment_no",
    "customer_no",
    "fba_no",
    "reference_no",
    "carrier_tracking_no",
    "service_channel",
    "status",
    "latest_tracking",
    "depot",
    "warehouse_code",
    "warehouse_name",
    "country",
    "postal_code",
    "pieces",
    "actual_weight",
    "chargeable_weight",
    "volume_cbm",
    "amount",
    "currency",
    "created_at",
    "received_at",
    "picked_at",
    "expected_arrival_at",
    "delivered_at",
]


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def load_request_policy(provider: ProviderConfig) -> RequestPolicy:
    prefix = provider.name.upper()
    policy = provider.request_policy
    return RequestPolicy(
        max_retries=env_int(f"{prefix}_MAX_RETRIES", policy.max_retries),
        retry_statuses=policy.retry_statuses,
        backoff_base=env_float(f"{prefix}_BACKOFF_BASE", policy.backoff_base),
        backoff_max=env_float(f"{prefix}_BACKOFF_MAX", policy.backoff_max),
        jitter_ratio=env_float(f"{prefix}_JITTER_RATIO", policy.jitter_ratio),
        min_interval=env_float(f"{prefix}_REQUEST_MIN_INTERVAL", policy.min_interval),
        timeout=env_float(f"{prefix}_REQUEST_TIMEOUT", policy.timeout),
        user_agent=os.getenv(f"{prefix}_USER_AGENT", policy.user_agent),
    )
