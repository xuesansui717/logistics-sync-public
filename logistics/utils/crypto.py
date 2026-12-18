from __future__ import annotations

import base64
import hashlib
import json
import secrets
import string
import time
from typing import Any


CHHTO_SIGN_SECRET = "<REDACTED>"
MIX_CHAR_ENCODE_MAP = str.maketrans({"a": "-", "c": "#", "x": "^", "M": "$"})


def encode_mix_char(value: str) -> str:
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return encoded.translate(MIX_CHAR_ENCODE_MAP)


def chhto_random_nonce(length: int = 8) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def chhto_sign(params: dict[str, Any]) -> str:
    parts = []
    for key in sorted(params):
        value = params[key]
        if value or value == 0:
            parts.append(f"{key}={value}")
    if not parts:
        return ""
    encoded = base64.b64encode("&".join(parts).encode("utf-8")).decode("ascii")
    return hashlib.md5(f"{encoded}{CHHTO_SIGN_SECRET}".encode("utf-8")).hexdigest().upper()


def chhto_token_header(timestamp_ms: int, nonce: str, token: str | None) -> str:
    payload = {"timestamp": timestamp_ms, "nonce": nonce, "token": token}
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return encode_mix_char(text)


def chhto_signed_headers(params: dict[str, Any], token: str | None) -> dict[str, str]:
    timestamp_ms = int(time.time() * 1000)
    nonce = chhto_random_nonce()
    version = "1.0"
    sign_seed: dict[str, Any] = {
        "timestamp": timestamp_ms,
        "nonce": nonce,
        "version": version,
        "token": token,
    }
    sign_seed.update(params)
    return {
        "version": version,
        "sign": chhto_sign(sign_seed),
        "token": chhto_token_header(timestamp_ms, nonce, token),
    }
