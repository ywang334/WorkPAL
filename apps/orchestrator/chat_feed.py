"""One stream per viewer. Durable state is reloaded only after writes."""

import asyncio
import json


class ExecutionFeed:
    def __init__(self, chat):
        self.chat = chat
        self.listeners = {}

    def changed(self, execution_id):
        for event in self.listeners.get(execution_id, ()):
            event.set()

    async def events(self, execution_id, user, output, authorized):
        from apps.orchestrator.chat_service import TERMINAL
        from packages.domain.core import DomainError

        dirty = asyncio.Event()
        listeners = self.listeners.setdefault(execution_id, set())
        listeners.add(dirty)
        dirty.set()
        clock = asyncio.get_running_loop().time
        checked = sent = clock()
        previous = None
        try:
            yield "retry: 1000\n\n"
            while True:
                if clock() - checked >= 10:
                    if not authorized():
                        return
                    checked = clock()
                    dirty.set()  # Also reconcile externally interrupted jobs.
                state = {}
                if dirty.is_set():
                    dirty.clear()
                    try:
                        current = self.chat.info(execution_id, user)
                    except DomainError:
                        return
                    state["execution"] = current.model_dump(mode="json")
                done = current.status in TERMINAL
                preview = {} if done else output.snapshot(execution_id)
                if state or preview != previous:
                    # Every connection starts with a full snapshot, never a tool
                    # payload or the private OpenCode event stream.
                    payload = json.dumps({**state, **preview}, ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                    previous, sent = preview, clock()
                    if done:
                        return
                elif clock() - sent >= 8:
                    yield ": keep-alive\n\n"
                    sent = clock()
                try:
                    await asyncio.wait_for(dirty.wait(), 0.2)
                except TimeoutError:
                    pass
        finally:
            listeners.discard(dirty)
            if not listeners:
                self.listeners.pop(execution_id, None)
