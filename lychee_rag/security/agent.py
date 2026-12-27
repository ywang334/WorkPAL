"""Ephemeral, run-scoped credentials. Never persisted or accepted as Human auth."""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError

AGENT_SCOPES = frozenset(
    {
        "discovery:read",
        "metadata:read",
        "content:read",
        "workspace:write",
        "evidence:write",
        "task:write",
        "session:checkpoint",
        "session:context",
    }
)


@dataclass(frozen=True)
class CallContext:
    principal_id: str
    project_id: str
    session_id: str
    run_id: str
    epoch: int
    scopes: frozenset[str]
    expires_at: float


class AgentCredentials:
    def __init__(self) -> None:
        self._bindings: dict[str, CallContext] = {}
        self._lock = threading.Lock()

    def issue(self, context: CallContext) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._bindings[token] = context
        return token

    def authenticate(self, authorization: str) -> CallContext:
        scheme, _, token = authorization.partition(" ")
        with self._lock:
            context = self._bindings.get(token) if scheme.lower() == "bearer" else None
        if context is None or context.expires_at <= time.monotonic():
            raise DomainError(ErrorCode.UNAUTHENTICATED, "Agent credential is invalid or expired.")
        return context

    def revoke(self, run_id: str) -> None:
        with self._lock:
            self._bindings = {t: c for t, c in self._bindings.items() if c.run_id != run_id}
