#!/usr/bin/python3
from __future__ import annotations

import sys

from logistics.windows_wake import stop_windows_wake_task


def main() -> None:
    stopped = stop_windows_wake_task()
    state = "已主动停止" if stopped else "已提前结束"
    print(f"Windows UPS 保持唤醒任务{state}", file=sys.stderr)


if __name__ == "__main__":
    main()
