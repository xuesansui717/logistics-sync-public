from __future__ import annotations

import json
import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo


def send_alert(title: str, details: list[str]) -> bool:
    """通过飞书群机器人发送纯文本告警。

    告警失败只写 stderr，不覆盖原同步任务的异常。
    """
    webhook_url = os.getenv("LOGISTICS_ALERT_WEBHOOK_URL", "").strip()
    if not webhook_url:
        print("未配置 LOGISTICS_ALERT_WEBHOOK_URL，跳过告警", file=sys.stderr)
        return False

    timestamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    text = "\n".join(
        [
            f"[物流同步告警] {title}",
            f"时间: {timestamp}",
            f"主机: {socket.gethostname()}",
            *details,
        ]
    )
    payload = json.dumps(
        {"msg_type": "text", "content": {"text": text}},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
        code = result.get("code", result.get("StatusCode", 0))
        if code not in (0, "0", None):
            raise RuntimeError(result.get("msg") or result.get("StatusMessage") or str(result))
        return True
    except (urllib.error.URLError, ValueError, RuntimeError) as error:
        print(f"发送飞书告警失败: {error}", file=sys.stderr)
        return False
