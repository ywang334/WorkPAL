"""Opaque HMAC-signed pagination cursors."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError


class CursorCodec:
    def __init__(self, secret: bytes) -> None:
        if len(secret) < 32:
            raise ValueError("cursor secret must contain at least 32 bytes")
        self._secret = secret

    def encode(self, payload: dict[str, Any]) -> str:
        body = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        signature = hmac.new(self._secret, body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(body + signature).rstrip(b"=").decode("ascii")

    def decode(self, cursor: str) -> dict[str, Any]:
        try:
            padding = "=" * (-len(cursor) % 4)
            decoded = base64.urlsafe_b64decode(cursor + padding)
            if len(decoded) <= 32:
                raise ValueError
            body, signature = decoded[:-32], decoded[-32:]
            expected = hmac.new(self._secret, body, hashlib.sha256).digest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError
            return payload
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise DomainError(
                ErrorCode.CURSOR_INVALID, "The pagination cursor is invalid."
            ) from exc
