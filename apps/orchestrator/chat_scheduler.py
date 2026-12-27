"""Single-process fair admission. Only the database can grant an execution."""

import asyncio
import logging
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass

from sqlalchemy import func, select

from packages.adapters.administration import effective
from packages.adapters.platform_store import executions
from packages.adapters.platform_store import users as accounts
from packages.contracts.common import now
from packages.workpal import configuration

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Admission:
    owner: str
    conversation: str | None
    provider: str


class ChatScheduler:
    def __init__(self, engine):
        self.engine = engine
        self.limits = configuration()["scheduling"]
        self.slots: dict[str, Admission] = {}
        self.active: dict[str, asyncio.Task] = {}
        self.wake = asyncio.Event()
        self.last_owner = ""

    def candidate(self, conn):
        # Read only scheduling fields, never all queued payloads or execution logs.
        t = executions.c

        def key(path):
            return func.json_extract(t.data, "$." + path)

        members = effective(accounts.c.disabled).subquery()
        queued = (
            select(
                t.id,
                t.owner_id,
                members.c.effective_concurrency,
                key("conversation_id").label("conversation"),
                key("provider").label("provider"),
            )
            .join(members, members.c.id == t.owner_id)
            .where(
                t.status == "queued",
                ~members.c.disabled,
                func.coalesce(key("admin_paused"), 0) == 0,
            )
            .order_by(key("created_at"), t.id)
        )
        busy = {v.conversation for v in self.slots.values() if v.conversation}
        users = Counter(s.owner for s in self.slots.values())
        providers = Counter(s.provider for s in self.slots.values())
        limits = self.limits
        choices = {}
        research = None
        for row in conn.execute(queued):
            if research is None:
                research = self.engine.research.counts()
                users.update(research)
            provider = row.provider or "default"
            if (
                row.conversation in busy
                or users[row.owner_id] >= row.effective_concurrency
                or providers[provider] >= limits["per_model"]
            ):
                continue
            choices.setdefault(
                row.owner_id,
                (row.id, Admission(row.owner_id, row.conversation, provider)),
            )
        if not choices:
            return None
        # Rotate even when only one slot is available. Idle users reserve no capacity.
        owners = sorted(choices)
        owner = next((u for u in owners if u > self.last_owner), owners[0])
        return choices[owner]

    def claim(self):
        if len(self.slots) >= self.limits["model_jobs"]:
            return None
        with self.engine.p.engine.begin() as conn:
            choice = self.candidate(conn)
            if not choice:
                return None
            key, slot = choice
            changed = conn.execute(
                executions.update()
                .where(executions.c.id == key, executions.c.status == "queued")
                .values(
                    status="running", data=func.json_set(executions.c.data, "$.started_at", now())
                )
            )
            if changed.rowcount != 1:
                return None
            row = dict(
                conn.execute(select(executions).where(executions.c.id == key)).mappings().one()
            )
        self.engine.feed.changed(key)
        self.slots[key] = slot
        self.last_owner = slot.owner
        return row

    async def run(self, row):
        key = row["id"]
        try:
            await self.engine.execute(row)
        except asyncio.CancelledError:
            self.engine.update(key, "interrupted", error="服务停止，本次任务已中断。")
            raise
        except TimeoutError:
            self.engine.update(key, "failed", error="任务超过运行时限，请核对已登记的产物。")
        except Exception:
            logger.exception("Execution %s failed", key)
            self.engine.update(key, "failed", error="任务执行失败，请核对已登记的产物。")

    def released(self, key, task):
        self.active.pop(key, None)
        self.slots.pop(key, None)
        if not task.cancelled() and task.exception():
            logger.error("Execution %s failed during cleanup", key, exc_info=task.exception())
        self.wake.set()

    async def serve(self):
        try:
            while True:
                self.wake.clear()
                try:
                    while row := self.claim():
                        key = row["id"]
                        task = asyncio.create_task(self.run(row), name="chat:" + key)
                        self.active[key] = task
                        task.add_done_callback(lambda t, k=key: self.released(k, t))
                except Exception:
                    logger.exception("Unable to claim queued execution")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 2)
        finally:
            pending = tuple(self.active.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
