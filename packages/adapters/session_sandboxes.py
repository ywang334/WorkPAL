"""Exclusive, in-process leases for the chat scheduler's private workspaces."""

import asyncio
import logging
import shutil
from contextlib import asynccontextmanager

from packages.adapters.assistant_sandbox import Sandbox
from packages.domain.core import DomainError
from packages.workpal import configuration

logger = logging.getLogger(__name__)


class SessionSandboxes:
    def __init__(self):
        self.idle = {}
        self.busy = set()
        self.closing = set()

    @staticmethod
    def cleanup_inputs(root):
        # Store holds the exclusive process lock before the scheduler starts.
        # SIGKILL may leave private hard links to files removed from the registry.
        native = root / "native"
        if native.is_symlink():
            return
        for owner in native.glob("?" * 64):
            if owner.is_symlink() or not owner.is_dir():
                continue
            for directory in owner.glob(".inputs-????????"):
                if not directory.is_symlink() and directory.is_dir():
                    try:
                        shutil.rmtree(directory)
                    except OSError:
                        logger.exception("Unable to remove an orphaned sandbox input directory")

    async def _dispose(self, sandbox):
        # A cancelled request must not interrupt reaping the guest and its file links.
        task = asyncio.create_task(sandbox.close())
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)
        await asyncio.shield(task)

    async def _expire(self, key, sandbox):
        try:
            async with asyncio.timeout(configuration()["sessions"]["idle_seconds"]):
                await sandbox.proc.wait()
        except TimeoutError:
            pass
        if self.idle.get(key, (None, None))[1] is asyncio.current_task():
            del self.idle[key]
            await self._dispose(sandbox)

    def _take(self, key):
        entry = self.idle.pop(key, None)
        if entry:
            sandbox, timer = entry
            timer.cancel()
            return sandbox
        return None

    @asynccontextmanager
    async def lease(self, base, binding, history, allowed):
        key = binding["owner_id"], binding["conversation_id"]
        if key in self.busy:
            raise DomainError("TASK_BUSY", "本对话有请求正在处理", 409)
        self.busy.add(key)
        try:
            sandbox = self._take(key)
            connection = base._chat_connection
            # The history path incorporates the policy, agent, skill versions and endpoint.
            # Dropping a permission must also revoke open file descriptors and scratch copies.
            if sandbox and (
                not binding.get("session_id")
                or sandbox.proc.returncode is not None
                or sandbox.connection != connection
                or sandbox.history != history
                or not history.is_file()
                or not sandbox.files.issubset(allowed)
            ):
                await self._dispose(sandbox)
                sandbox = None
            if sandbox is None:
                sandbox = Sandbox(connection, history)
            try:
                yield sandbox
            except BaseException:
                await self._dispose(sandbox)
                raise
            else:
                timer = asyncio.create_task(self._expire(key, sandbox))
                self.idle[key] = sandbox, timer
        finally:
            self.busy.discard(key)

    async def invalidate(self, owner, *, conversation=None, files=None):
        # Take all affected leases before yielding control to the next HTTP request.
        retired = [
            self._take(key)
            for key, (sandbox, _) in list(self.idle.items())
            if key[0] == owner
            and (conversation is None or key[1] == conversation)
            and (files is None or not sandbox.files.isdisjoint(files))
        ]
        if retired:
            await asyncio.gather(*(self._dispose(sandbox) for sandbox in retired))

    async def close(self):
        # Called after the scheduler has cancelled and joined all active turns.
        retired = [self._take(key) for key in list(self.idle)]
        await asyncio.gather(*(self._dispose(sandbox) for sandbox in retired), *self.closing)
