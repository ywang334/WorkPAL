"""Trusted native-tool callbacks. Model inputs carry no authentication material."""

import asyncio

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from packages.adapters.chat_sessions import belongs_to_turn, fingerprint, receipts
from packages.domain.core import DomainError


class ChatGateway:
    def __init__(self, chat):
        self.chat = chat
        self.sessions = {}
        self.pending = {}

    def attach(self, session, parent, handle):
        self.sessions[session] = (parent, handle)

    def detach(self, session):
        self.sessions.pop(session, None)

    async def invoke(self, name, body, *, expected_handle=None):
        session = body.session_id
        bound = self.sessions.get(session)
        if not bound or (expected_handle is not None and bound[1] != expected_handle):
            raise DomainError("TOOL_FORBIDDEN", "此轮任务已经结束。", 403)
        parent, handle = bound
        # Trust the assistant link reported by the runtime, not an ID in the model arguments.
        scope = self.chat.scope(handle)
        client = scope.get("client", self.chat.client)
        response = await client.api(
            "GET", f"/session/{session}/message/{body.assistant_id}", timeout=10
        )
        info = response.get("info", {})
        # A prompt appended while a tool is in flight keeps the original
        # callback's identity and receipt. Never extend it across executions.
        if info.get("parentID") in scope.get("parents", ()):
            parent = info["parentID"]

        def authorized():
            current, token = self.sessions.get(session, (None, None))
            return token == handle and (parent == current or parent in scope.get("parents", ()))

        if (
            info.get("id") != body.assistant_id
            or not await belongs_to_turn(client, session, parent, info)
            or not authorized()
        ):
            raise DomainError("TOOL_FORBIDDEN", "无法确认工具所属的消息。", 403)
        eid = scope["execution_id"]
        identity = fingerprint([scope["user"], session, parent, body.assistant_id, body.call_id])
        operation = fingerprint([name, body.arguments])
        db = self.chat.p.engine
        # Share one verified response across concurrent retries of the same call.
        if identity in self.pending:
            old, task = self.pending[identity]
            if old != operation:
                raise DomainError("IDEMPOTENCY_CONFLICT", status=409)
            return await asyncio.shield(task)
        try:
            with db.begin() as c:
                c.execute(
                    receipts.insert().values(
                        id=identity,
                        execution_id=eid,
                        message_id=parent,
                        assistant_id=body.assistant_id,
                        operation=operation,
                        status="running",
                        artifacts=[],
                    )
                )
        except IntegrityError:
            with db.connect() as c:
                old = c.execute(select(receipts).where(receipts.c.id == identity)).mappings().one()
            if old["operation"] != operation or old["status"] != "succeeded":
                raise DomainError("RESULT_UNKNOWN", "该调用已受理，请核对已有结果。", 409) from None
            if identity in scope.setdefault("receipts", {}):
                return scope["receipts"][identity]
            raise DomainError("RESULT_UNKNOWN", "已有执行回执，请勿重复操作。", 409) from None

        async def perform():
            status = "interrupted"
            try:
                if not authorized():
                    raise DomainError("TOOL_FORBIDDEN", status=403)
                result = await self.chat.call(handle, name, body.arguments)
                status = "succeeded"
                scope.setdefault("receipts", {})[identity] = result
                return result
            except Exception:
                status = "failed"
                raise
            finally:
                with db.begin() as c:
                    c.execute(
                        receipts.update().where(receipts.c.id == identity).values(status=status)
                    )
                self.pending.pop(identity, None)

        task = asyncio.create_task(perform(), name="tool:" + eid)
        self.pending[identity] = (operation, task)
        tracked = self.chat.tool_tasks.setdefault(eid, set())
        tracked.add(task)
        try:
            return await task
        finally:
            tracked.discard(task)
            self.pending.pop(identity, None)
