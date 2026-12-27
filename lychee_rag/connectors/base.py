"""Transport-independent execution contracts (no web or vendor SDK imports)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class RunContext:
    session_id: str
    run_id: str
    turn_id: str
    epoch: int
    connector_id: str
    model: str | None
    handoff_id: str
    context: dict[str, Any]
    tool_manifest: list[str]
    scoped_credential_ref: str = field(repr=False)
    deadline: float = 0


@dataclass
class RunHandle:
    handle_id: str
    native_session_id: str | None = None
    native_turn_id: str | None = None
    stop: threading.Event = field(default_factory=threading.Event, repr=False)
    transport: Any = field(default=None, repr=False)


@dataclass(frozen=True)
class BackendEvent:
    run_id: str
    epoch: int
    type: str
    payload: dict[str, Any]
    native_event_id: str | None = None


class AgentConnector(Protocol):
    async def probe(self) -> dict[str, Any]: ...
    async def start(self, context: RunContext) -> RunHandle: ...
    def stream(self, handle: RunHandle) -> AsyncIterator[BackendEvent]: ...
    async def cancel(self, handle: RunHandle) -> dict[str, Any]: ...
    async def close(self, handle: RunHandle) -> None: ...
    async def submit_tool_result(
        self, handle: RunHandle, call_id: str, result: dict[str, Any]
    ) -> None: ...


class BackendUnavailable(RuntimeError):
    pass


class RPCClient:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        self.sequence = 0
        self.reader = asyncio.create_task(self.read())

    async def send(self, value: dict[str, Any]) -> None:
        import json

        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps(value) + "\n").encode())
        await self.process.stdin.drain()

    async def call(self, method: str, params: dict[str, Any], timeout: float = 60) -> Any:
        self.sequence += 1
        rid = self.sequence
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.pending[rid] = future
        await self.send({"id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(rid, None)

    async def read(self) -> None:
        import json

        assert self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                event = json.loads(line)
                if "method" not in event and event.get("id") in self.pending:
                    future = self.pending[event["id"]]
                    if not future.done():
                        if "error" in event:
                            future.set_exception(
                                BackendUnavailable(
                                    "Codex rejected "
                                    + str(event["error"].get("message", "request"))[:200]
                                )
                            )
                        else:
                            future.set_result(event.get("result"))
                elif "id" in event and "method" in event:
                    # No implicit native tool/permission approval. Corpus tools use MCP directly.
                    await self.send(
                        {
                            "id": event["id"],
                            "error": {
                                "code": -32601,
                                "message": (
                                    "Interactive/native approval is not available in this "
                                    "investigation."
                                ),
                            },
                        }
                    )
                else:
                    self.events.put_nowait(event)
        except Exception:
            pass
        finally:
            for f in self.pending.values():
                if not f.done():
                    f.set_exception(BackendUnavailable("Codex transport closed."))
            if not self.events.full():
                self.events.put_nowait({"method": "transport/closed"})
