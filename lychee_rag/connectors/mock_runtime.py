"""Mock transport implements the same lifecycle while retaining deterministic fixtures."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from lychee_rag.connectors.base import BackendEvent, RunContext, RunHandle
from lychee_rag.connectors.mock import MockInvestigator

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService


class MockConnector:
    def __init__(self, service: LycheeService) -> None:
        self.service = service
        self.contexts: dict[str, RunContext] = {}

    async def probe(self) -> dict[str, Any]:
        return {"id": "mock", "available": True, "model": None}

    async def start(self, context: RunContext) -> RunHandle:
        self.contexts[context.run_id] = context
        return RunHandle(context.run_id)

    async def stream(self, handle: RunHandle) -> AsyncIterator[BackendEvent]:
        context = self.contexts[handle.handle_id]
        if handle.stop.is_set():
            return
        result = await asyncio.to_thread(
            MockInvestigator(self.service).investigate,
            session_id=context.session_id,
            source_id=context.context["source_id"],
            query=context.context["query"],
            expected_revision=context.context["revision"],
            run_id=context.run_id,
            epoch=context.epoch,
        )
        yield BackendEvent(context.run_id, context.epoch, "mock_result", result, context.turn_id)

    async def cancel(self, handle: RunHandle) -> dict[str, Any]:
        handle.stop.set()
        return {"confirmed": True}

    async def close(self, handle: RunHandle) -> None:
        self.contexts.pop(handle.handle_id, None)

    async def submit_tool_result(
        self, handle: RunHandle, call_id: str, result: dict[str, Any]
    ) -> None:
        raise RuntimeError("Mock directly executes shared application tools.")
