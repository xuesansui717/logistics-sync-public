from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable

from .track17_frontend import Track17FrontendResponse


class RemoteUpsTrackingError(RuntimeError):
    """Windows 尾程主机未能返回 UPS 轨迹。"""


class RemoteUpsTrackingClient:
    """Through SSH, use the Windows host's local egress to query UPS.

    Feishu, database and freight-forwarder credentials stay on the Linux
    server. The Windows host receives tracking numbers only and prints JSON.
    """

    def __init__(
        self,
        *,
        host: str | None = None,
        user: str | None = None,
        identity_file: str | None = None,
        known_hosts_file: str | None = None,
        python_path: str | None = None,
        workdir: str | None = None,
        batch_size: int | None = None,
        command_timeout: float | None = None,
        runner: Any = subprocess.run,
    ) -> None:
        self.host = (host or os.getenv("TAIL_WINDOWS_SSH_HOST", "")).strip()
        self.user = (user or os.getenv("TAIL_WINDOWS_SSH_USER", "Administrator")).strip()
        self.identity_file = (
            identity_file or os.getenv("TAIL_WINDOWS_SSH_IDENTITY_FILE", "")
        ).strip()
        self.known_hosts_file = (
            known_hosts_file or os.getenv("TAIL_WINDOWS_SSH_KNOWN_HOSTS_FILE", "")
        ).strip()
        self.python_path = (
            python_path
            or os.getenv(
                "TAIL_WINDOWS_PYTHON_PATH",
                r"C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe",
            )
        ).strip()
        self.workdir = (
            workdir or os.getenv("TAIL_WINDOWS_WORKDIR", r"C:\logistics-tail")
        ).strip()
        self.batch_size = batch_size or int(
            os.getenv("TAIL_WINDOWS_UPS_BATCH_SIZE", "50")
        )
        legacy_delay = os.getenv("TAIL_WINDOWS_UPS_REQUEST_DELAY", "").strip()
        self.request_delay_min = float(
            os.getenv("TAIL_WINDOWS_UPS_REQUEST_DELAY_MIN", legacy_delay or "3")
        )
        self.request_delay_max = float(
            os.getenv("TAIL_WINDOWS_UPS_REQUEST_DELAY_MAX", legacy_delay or "5")
        )
        self.command_timeout = command_timeout or float(
            os.getenv("TAIL_WINDOWS_COMMAND_TIMEOUT", "600")
        )
        self.last_failures: list[dict[str, str]] = []
        self.last_stopped_early = False
        self._runner = runner
        if not self.host:
            raise RemoteUpsTrackingError("TAIL_WINDOWS_SSH_HOST 未配置")
        if not 1 <= self.batch_size <= 100:
            raise RemoteUpsTrackingError("TAIL_WINDOWS_UPS_BATCH_SIZE 必须在 1-100 之间")
        if (
            self.request_delay_min < 0
            or self.request_delay_max < self.request_delay_min
        ):
            raise RemoteUpsTrackingError(
                "Windows UPS 查询间隔必须满足 0 <= min <= max"
            )
        for label, value in (
            ("SSH 私钥", self.identity_file),
            ("known_hosts", self.known_hosts_file),
        ):
            if not value or not Path(value).is_file():
                raise RemoteUpsTrackingError(f"{label}文件不存在: {value}")

    def track_many(
        self,
        tracking_numbers: Iterable[str],
    ) -> Track17FrontendResponse:
        numbers = list(
            dict.fromkeys(
                str(number).strip().upper()
                for number in tracking_numbers
                if str(number).strip()
            )
        )
        if not numbers:
            raise ValueError("至少需要一个跟踪单号")
        batches = [
            numbers[index : index + self.batch_size]
            for index in range(0, len(numbers), self.batch_size)
        ]
        results: list[dict[str, Any]] = []
        attempts = 0
        self.last_failures = []
        self.last_stopped_early = False
        for batch in batches:
            payload = self._run_batch(batch)
            attempts += int(payload.get("attempts") or 1)
            self.last_failures.extend(payload.get("failures") or [])
            self.last_stopped_early = self.last_stopped_early or bool(
                payload.get("stopped_early")
            )
            results.extend(
                _ups_summary_to_tail_result(item)
                for item in payload.get("results") or []
            )
        # Windows 端逐单查询并在连续失败时熔断；这里返回已成功
        # 的部分结果。缺失单号由上层缓存单独退避，不得让一个坏单
        # 拖垮整批。
        return Track17FrontendResponse(results, attempts, len(batches))

    def _run_batch(self, numbers: list[str]) -> dict[str, Any]:
        ssh = [
            "ssh",
            "-i",
            self.identity_file,
            "-o",
            f"UserKnownHostsFile={self.known_hosts_file}",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            f"{self.user}@{self.host}",
        ]
        number_args = " ".join(numbers)
        # 2026-11-03: 新 Windows 主机的 OpenSSH 默认 shell 是 PowerShell，
        # 直接发送 cmd 语法（set VAR=...&& cd /d）会报“系统找不到指定的路径”。
        # 显式套一层 cmd.exe，避免依赖 Windows 端的默认 shell 配置。
        remote_command = (
            'cmd.exe /c "'
            "set PYTHONIOENCODING=utf-8&& "
            "set UPS_TRACKING_BROWSER_FALLBACK=false&& "
            "set UPS_TRACKING_MAX_ATTEMPTS=1&& "
            "set UPS_TRACKING_BACKOFF_BASE=5&& "
            "set UPS_TRACKING_MAX_CONSECUTIVE_FAILURES=3&& "
            f"cd /d {self.workdir}&& "
            f"{self.python_path} check_ups_tracking.py --sequential "
            f"--delay-min {self.request_delay_min:g} "
            f"--delay-max {self.request_delay_max:g} {number_args}"
            '"'
        )
        try:
            completed = self._runner(
                ssh + [remote_command],
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=self.command_timeout,
                check=False,
            )
        except Exception as exc:
            raise RemoteUpsTrackingError(
                f"SSH 调用 Windows UPS 主机失败: {type(exc).__name__}: {exc}"
            ) from exc
        if completed.returncode:
            detail = (completed.stderr or completed.stdout or "").strip()[-1000:]
            raise RemoteUpsTrackingError(
                f"Windows UPS 进程退出 {completed.returncode}: {detail}"
            )
        try:
            payload = json.loads(completed.stdout)
        except Exception as exc:
            raise RemoteUpsTrackingError("Windows UPS 返回的不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise RemoteUpsTrackingError("Windows UPS 返回结构不正确")
        return payload


def _ups_summary_to_tail_result(item: dict[str, Any]) -> dict[str, Any]:
    number = str(item.get("tracking_number") or "").upper()
    activity = item.get("latest_activity") or {}
    activity_code = str(activity.get("code") or "").upper()
    package_status_code = str(item.get("package_status_code") or "")
    delivered = bool(item.get("is_delivered"))
    if delivered:
        status = "Delivered"
    elif package_status_code == "003" or activity_code == "MP":
        status = "InfoReceived"
    else:
        status = "InTransit"

    date = str(activity.get("date") or "").replace("/", "-")
    time_text = str(activity.get("time") or "")
    raw_date = date
    raw_time = time_text
    gmt_date = str(activity.get("gmt_date") or "")
    gmt_time = str(activity.get("gmt_time") or "")
    time_utc = ""
    if len(gmt_date) == 8 and gmt_time:
        time_utc = (
            f"{gmt_date[:4]}-{gmt_date[4:6]}-{gmt_date[6:8]}"
            f"T{gmt_time}Z"
        )
    time_iso = f"{date}T{time_text}" if date and time_text else ""
    event = {
        "time_iso": time_iso,
        "time_utc": time_utc,
        "time_raw": {
            "date": raw_date,
            "time": raw_time,
            "timezone": str(activity.get("gmt_offset") or ""),
        },
        "description": str(activity.get("description") or ""),
        "location": str(activity.get("location") or ""),
        "stage": status,
        "sub_status": status,
    }
    return {
        "tracking_number": number,
        "carrier_code": 100002,
        "carrier_names": ["UPS"],
        "state": "Success",
        "status": status,
        "sub_status": status,
        "latest_event": event,
        "event_count": int(item.get("activity_count") or 0),
        "events": [],
        "has_tracking": bool(activity),
        "source": "ups_web_via_windows",
    }
