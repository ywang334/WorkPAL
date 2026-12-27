"""Structured failures shared by application services and transports."""

from __future__ import annotations

from typing import Any

from lychee_rag.contracts.base import ErrorCode


class DomainError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}
