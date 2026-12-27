"""Read-only reconciliation of in-flight native turns after a process restart."""

import asyncio
import logging

import httpx
from sqlalchemy import select

from packages.adapters.chat_protocol import ChatProtocol
from packages.adapters.chat_sessions import belongs_to_turn, receipts, turns
from packages.adapters.model_selection import bind_run_model
from packages.adapters.platform_store import executions, messages
from packages.contracts.common import now, uid
from packages.domain.core import DomainError

logger = logging.getLogger(__name__)


class ChatRecovery:
    def __init__(self, chat):
        self.chat = chat
        self.db = chat.p.db
        self.pending = []
        with self.db.engine.begin() as c:
            c.execute(
                receipts.update().where(receipts.c.status == "running").values(status="interrupted")
            )
            orphaned = (
                c.execute(select(executions).where(executions.c.status == "running"))
                .mappings()
                .all()
            )
            for row in orphaned:
                if (
                    isinstance(chat.client, ChatProtocol)
                    and row["data"].get("session_id")
                    and row["data"]["kind"] == "agent"
                ):
                    self.pending.append(row["id"])
                else:
                    c.execute(
                        executions.update()
                        .where(executions.c.id == row["id"])
                        .values(
                            status="interrupted",
                            data={
                                **row["data"],
                                "finished_at": now(),
                                "error": "服务重启中断了任务，请核对已有结果后重新发起。",
                            },
                        )
                    )

    async def run(self):
        if not self.pending:
            return
        # The local OpenCode process can take longer to start than the web server.
        # Independent users and offline tools may run while reconciliation waits.
        for _ in range(30):
            if self.chat.client.version:
                break
            await asyncio.sleep(1)
        for execution_id in self.pending:
            try:
                row = self.chat.get_row(execution_id)
                if row["status"] != "running":
                    continue
                if await self.restore(row):
                    continue
            except Exception:
                logger.warning("Cannot confirm previous execution %s", execution_id, exc_info=True)
            try:
                self.chat.update(
                    execution_id,
                    "interrupted",
                    error="任务因重启中断，已保留现有文件，未重复执行。",
                )
            except (DomainError, LookupError):
                pass
        self.pending.clear()

    @bind_run_model
    async def restore(self, row):
        eid, user, data = row["id"], row["owner_id"], row["data"]
        session, cid = data["session_id"], data["conversation_id"]
        with self.db.engine.connect() as c:
            records = (
                c.execute(
                    select(turns).where(
                        turns.c.execution_id == eid,
                        turns.c.owner_id == user,
                        turns.c.session_id == session,
                        turns.c.conversation_id == cid,
                        turns.c.kind == "chat",
                    )
                )
                .mappings()
                .all()
            )
            requests = c.execute(
                select(messages.c.data).where(
                    messages.c.conversation_id == cid,
                    messages.c.data["execution_id"].as_string() == eid,
                    messages.c.data["role"].as_string() == "user",
                )
            ).scalars().all()
            uncertain = c.execute(
                select(receipts.c.id).where(
                    receipts.c.execution_id == eid, receipts.c.status != "succeeded"
                )
            ).first()
        # Do not accept a fragment from a length continuation or another owner.
        if len(records) != 1 or len(requests) != 1 or uncertain:
            return False
        record = records[0]
        if record["signature"].startswith("private-"):
            # Never address a private session via the host workflow server.
            if not self.chat.isolate:
                return False
            from packages.adapters.assistant_sandbox import isolated_client
            history = self.chat.sessions.history_path(user, record["signature"])
            if not history.is_file():
                return False
            async with isolated_client(self.chat.client, history=history) as client:
                return await self.confirm(client, row, record)
        return await self.confirm(self.chat.client, row, record)

    async def confirm(self, client, row, record):
        eid, user, data = row["id"], row["owner_id"], row["data"]
        session, cid = data["session_id"], data["conversation_id"]
        try:
            response = await client.latest(session)
        except (httpx.HTTPError, DomainError):
            return False
        info = (response or {}).get("info", {})
        if not await belongs_to_turn(client, session, record["message_id"], info) or (
            record["assistant_id"] and record["assistant_id"] != info["id"]
        ):
            return False
        if not info.get("time", {}).get("completed"):
            await client.abort(session)
            return False
        if info.get("finish") != "stop" or info.get("error"):
            return False
        text = public_answer(response)
        if not text:
            return False
        self.chat.p.get_user(user)
        payload = data["payload"]
        self.chat.resources.snapshot(
            payload["agent_id"], payload["version"], user, payload.get("skill")
        )
        files = self.chat.files.list_execution(eid, user)
        result = {"message": text}
        if files:
            result["delivery"] = {"files": [f.id for f in files]}
        self.chat.sessions.answer(record["message_id"], info["id"])
        self.chat.commit_reply(
            eid,
            cid,
            dict(
                id=uid(),
                role="assistant",
                content=text,
                files=[f.model_dump() for f in files],
                execution_id=eid,
                created_at=now(),
            ),
            result,
        )
        return True


def public_answer(response):
    return "\n".join(
        part["text"]
        for part in response.get("parts", [])
        if part.get("type") == "text"
        and isinstance(part.get("text"), str)
        and not part.get("ignored")
        and not part.get("synthetic")
    ).strip()
