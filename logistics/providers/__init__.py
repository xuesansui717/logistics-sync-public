from __future__ import annotations

from ..config import PROVIDERS
from ..errors import LogisticsApiError
from .agl import AglProvider
from .base import BaseProvider
from .chhto import ChhtoProvider
from .hengyuan import HengyuanProvider
from .lfgjwl import LfgjwlProvider
from .jiufang import JiufangProvider
from .zebra import ZebraProvider


PROVIDER_CLASSES = {
    "lfgjwl": LfgjwlProvider,
    "angtai": LfgjwlProvider,
    "sxt": LfgjwlProvider,
    "fangtuo": LfgjwlProvider,
    "maichuang": LfgjwlProvider,
    "chhto": ChhtoProvider,
    "zebra": ZebraProvider,
    "hengyuan": HengyuanProvider,
    "jiufang": JiufangProvider,
    "agl": AglProvider,
}


def get_provider(provider_name: str) -> BaseProvider:
    config = PROVIDERS.get(provider_name)
    provider_cls = PROVIDER_CLASSES.get(provider_name)
    if not config or not provider_cls:
        names = ", ".join(sorted(PROVIDERS))
        raise LogisticsApiError(f"未知物流商: {provider_name}，可选: {names}")
    return provider_cls(config)
