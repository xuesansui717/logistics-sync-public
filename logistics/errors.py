from __future__ import annotations


class LogisticsApiError(RuntimeError):
    def __init__(self, message: str, response: dict | None = None):
        super().__init__(message)
        self.response = response or {}
