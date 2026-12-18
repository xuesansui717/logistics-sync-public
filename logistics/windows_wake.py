from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from typing import Any


WINDOWS_WAKE_TASK_NAME = "Logistics UPS Nightly Wake"


class WindowsWakeError(RuntimeError):
    """Windows 夜间保持唤醒任务未能停止。"""


def _powershell_encoded_command(script: str) -> str:
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def stop_windows_wake_task(
    *,
    host: str | None = None,
    user: str | None = None,
    identity_file: str | None = None,
    known_hosts_file: str | None = None,
    task_name: str = WINDOWS_WAKE_TASK_NAME,
    timeout: float = 30,
    runner: Any = subprocess.run,
) -> bool:
    """UPS 全量成功后通过 SSH 停止 Windows 保持唤醒任务。

    返回 True 表示当时任务在运行并已发出停止指令；False 表示任务存在但
    已经不在运行。任务不存在或 SSH 失败会显式报错。
    """
    resolved_host = (host or os.getenv("TAIL_WINDOWS_SSH_HOST", "")).strip()
    resolved_user = (
        user or os.getenv("TAIL_WINDOWS_SSH_USER", "Administrator")
    ).strip()
    resolved_identity = (
        identity_file or os.getenv("TAIL_WINDOWS_SSH_IDENTITY_FILE", "")
    ).strip()
    resolved_known_hosts = (
        known_hosts_file
        or os.getenv("TAIL_WINDOWS_SSH_KNOWN_HOSTS_FILE", "")
    ).strip()
    if not resolved_host:
        raise WindowsWakeError("TAIL_WINDOWS_SSH_HOST 未配置")
    for label, value in (
        ("SSH 私钥", resolved_identity),
        ("known_hosts", resolved_known_hosts),
    ):
        if not value or not Path(value).is_file():
            raise WindowsWakeError(f"{label}文件不存在: {value}")

    escaped_task_name = task_name.replace("'", "''")
    powershell = f"""
$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName '{escaped_task_name}' -ErrorAction SilentlyContinue
if ($null -eq $task) {{
    throw 'Windows wake task is missing'
}}
if ($task.State -eq 'Running') {{
    Stop-ScheduledTask -InputObject $task -ErrorAction Stop
    Write-Output 'stopped'
}} else {{
    Write-Output 'already_stopped'
}}
""".strip()
    remote_command = (
        "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass "
        f"-EncodedCommand {_powershell_encoded_command(powershell)}"
    )
    command = [
        "ssh",
        "-i",
        resolved_identity,
        "-o",
        f"UserKnownHostsFile={resolved_known_hosts}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        f"{resolved_user}@{resolved_host}",
        remote_command,
    ]
    try:
        completed = runner(
            command,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        raise WindowsWakeError(
            f"SSH 停止 Windows 唤醒任务失败: {type(exc).__name__}: {exc}"
        ) from exc
    if completed.returncode:
        detail = (completed.stderr or completed.stdout or "").strip()[-1000:]
        raise WindowsWakeError(
            f"Windows 唤醒任务停止命令退出 {completed.returncode}: {detail}"
        )
    return "stopped" in (completed.stdout or "").lower() and "already_stopped" not in (
        completed.stdout or ""
    ).lower()
