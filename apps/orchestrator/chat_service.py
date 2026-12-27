"""Durable chat executions with per-execution tool capabilities."""

import asyncio
import hashlib
import json
import logging
import secrets
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import func, select

from apps.orchestrator.chat_feed import ExecutionFeed
from apps.orchestrator.chat_gateway import ChatGateway
from packages.adapters.chat_context import CONTEXT_TOOLS, TurnResources
from packages.adapters.chat_notes import archived_notes, public_chat_text
from packages.adapters.chat_protocol import ChatInputs
from packages.adapters.chat_questions import QuestionChannel, closed_question
from packages.adapters.chat_sessions import ChatSessions
from packages.adapters.model_selection import bind_run_model, capture_model, current_model
from packages.adapters.office_files import FileService, ToolRunner
from packages.adapters.office_inspection import IMAGE_TYPES
from packages.adapters.pipeline_output import ChatStep, PipelineOutput
from packages.adapters.platform_store import conversations, executions, messages
from packages.adapters.resource_library import ResourceService
from packages.adapters.session_sandboxes import SessionSandboxes
from packages.contracts.common import now, uid
from packages.contracts.office import ExecutionInfo
from packages.domain.core import DomainError
from packages.workpal import configuration, office_limit

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
logger = logging.getLogger("chat")


def file_list_label(names):
    names = list(names)
    first = "、".join(f"「{name}」" for name in names[:2])
    return f"{first}等 {len(names)} 个文件" if len(names) > 2 else first


class ChatService:
    def __init__(self, platform, client, *, isolate=False):
        self.isolate = isolate
        self.output = PipelineOutput() if isolate else getattr(client, "pipeline_output", PipelineOutput())
        self.p, self.client = platform, client
        self.files = FileService(platform)
        self.sessions = ChatSessions(platform.engine, client, self.files, isolate=isolate)
        self.sandboxes = SessionSandboxes()
        self.gateway = ChatGateway(self)
        self.feed = ExecutionFeed(self)
        self.tool_slots = asyncio.Semaphore(configuration()["scheduling"]["tool_jobs"])
        self.runner = ToolRunner(self.files)
        self.resources = ResourceService(platform)
        from apps.orchestrator.chat_scheduler import ChatScheduler
        from apps.orchestrator.research_tasks import ResearchTasks
        self.research = ResearchTasks(self)
        self.pauses = {}
        self.guests = {}
        self.controlling = set()
        self.scheduler = ChatScheduler(self)
        self.wake = self.scheduler.wake
        self.scopes = {}
        self.inputs: dict[str, ChatInputs] = {}
        self.questions: dict[str, QuestionChannel] = {}
        self.active = self.scheduler.active
        self.tool_tasks = {}
        self.cleanup_requested = asyncio.Event()
        from apps.orchestrator.chat_recovery import ChatRecovery

        self.recovery = ChatRecovery(self)

    def get_row(self, execution_id, user=None):
        with self.p.engine.connect() as c:
            q = select(executions).where(executions.c.id == execution_id)
            if user is not None:
                q = q.where(executions.c.owner_id == user)
            row = c.execute(q).mappings().first()
        if not row:
            raise DomainError("NOT_FOUND", status=404)
        return dict(row)

    def info(self, execution_id, user):
        row = self.get_row(execution_id, user)
        return self.execution_info(row, self.files.list_execution(execution_id, user))

    def live_notes(self, execution_id):
        for step in self.output.steps.values():
            if isinstance(step, ChatStep) and step.run_id == execution_id:
                return step.notes.snapshot(step.secret)
        return {}

    async def execution_notes(self, execution_id, user):
        row = self.get_row(execution_id, user)
        notes = row["data"].get("step_notes", {})
        if row["status"] not in TERMINAL:
            notes = self.live_notes(execution_id)
        elif self.isolate or not notes:
            # A fast tool round can finish between subscriptions. Prefer the
            # redacted live parts and fill only gaps from this turn's archive.
            archived = await asyncio.to_thread(archived_notes, self.sessions, row)
            notes = {**archived, **notes}
        return sorted(notes.values(), key=lambda note: note["time"])

    def execution_info(self, row, files):
        d = row["data"]
        paused = d.get("admin_paused") and row["status"] not in TERMINAL
        channel = self.questions.get(row["id"]) if row["status"] == "running" and not paused else None
        return ExecutionInfo(
            questions=list(channel.pending.values()) if channel else [],
            id=row["id"],
            kind=d["kind"],
            conversation_id=d.get("conversation_id"),
            status="paused" if paused else row["status"],
            created_at=d["created_at"],
            events=d["events"],
            finished_at=d.get("finished_at"),
            files=files,
            storage_warning=d.get("storage_warning"),
            result=d.get("result"),
            error=d.get("error"),
        )

    async def answer_question(self, execution_id, user, question_id, answers):
        row = self.get_row(execution_id, user)
        channel = self.questions.get(execution_id)
        if row["data"].get("admin_paused") or not channel or row["data"].get("session_id") != channel.session:
            raise closed_question()

        def active():
            return (self.questions.get(execution_id) is channel
                    and self.get_row(execution_id, user)["status"] == "running")

        await channel.respond(question_id, answers, active)

    def update(self, execution_id, status=None, **values):
        if status in TERMINAL:
            values["finished_at"] = now()
            if notes := self.live_notes(execution_id):
                values["step_notes"] = notes
        with self.p.engine.begin() as c:
            row = (
                c.execute(select(executions).where(executions.c.id == execution_id))
                .mappings()
                .one()
            )
            c.execute(
                executions.update()
                .where(
                    executions.c.id == execution_id, executions.c.status.in_(("queued", "running"))
                )
                .values(status=status or row["status"], data={**row["data"], **values})
            )

        self.feed.changed(execution_id)

    def event(self, execution_id, label, **detail):
        entry = json.dumps(dict(time=now(), label=label, **detail), ensure_ascii=False)
        with self.p.engine.begin() as c:
            c.execute(
                executions.update()
                .where(
                    executions.c.id == execution_id,
                    executions.c.status.in_(("queued", "running")),
                )
                .values(data=func.json_insert(executions.c.data, "$.events[#]", func.json(entry)))
            )

        self.feed.changed(execution_id)

    def create(self, user, kind, payload, conversation_id, conn, attachments=()):
        execution_id = uid()
        capture_model(conn, execution_id)
        received_at = now()
        events = [dict(time=received_at, label="已收到请求，等待开始处理")]
        if attachments:
            names = file_list_label(f["name"] for f in attachments)
            events.append(dict(time=received_at, label=f"已收到文件{names}"))
        data = dict(
            kind=kind,
            provider=(current_model.get() or {}).get("provider", "default"),
            payload=payload,
            conversation_id=conversation_id,
            created_at=received_at,
            events=events,
            error=None,
            result=None,
            session_id=None,
        )
        conn.execute(
            executions.insert().values(id=execution_id, owner_id=user, status="queued", data=data)
        )
        return execution_id

    def conversation(self, conversation_id, user, conn):
        row = (
            conn.execute(
                select(conversations).where(
                    conversations.c.id == conversation_id, conversations.c.owner_id == user
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise DomainError("NOT_FOUND", status=404)
        return dict(row["data"])

    async def checkpoint(self, key):
        while gate := self.pauses.get(key):
            await gate.wait()

    async def pause(self, key, paused):
        row = self.get_row(key)
        if (
            key in self.controlling
            or row["status"] in TERMINAL
            or bool(row["data"].get("admin_paused")) == paused
        ):
            raise DomainError("TASK_CHANGED", "任务状态已变化，请刷新", 409)
        live = row["status"] == "running"
        if live and key not in self.active:
            raise DomainError("TASK_CHANGED", "正在核对任务状态，请稍后重试", 409)
        self.controlling.add(key)
        sandbox = self.guests.get(key)
        try:
            if live and paused:
                self.pauses[key] = asyncio.Event()
            if sandbox:
                await sandbox.suspend(paused)
            if self.get_row(key)["status"] in TERMINAL:
                raise DomainError("TASK_CHANGED", "任务已结束", 409)
            self.update(key, admin_paused=paused)
            self.event(key, "管理员已暂停任务" if paused else "管理员已恢复任务")
            if not paused:
                self.release_pause(key)
            self.wake.set()
        except BaseException:
            if paused:
                if sandbox and self.guests.get(key) is sandbox:
                    with suppress(DomainError):
                        await sandbox.suspend(False)
                self.release_pause(key)
            raise
        finally:
            self.controlling.discard(key)

    def release_pause(self, key):
        if gate := self.pauses.pop(key, None):
            gate.set()

    async def cancel(self, execution_id, user, *, admin=False):
        row = self.get_row(execution_id, user)
        if row["status"] in TERMINAL:
            return self.info(execution_id, user)
        self.update(
            execution_id,
            "cancelled",
            error="管理员已终止本次任务。"
            if admin
            else "你已停止本次任务。可以修改问题后再次发送。",
        )
        for scope in self.scopes.values():
            if scope["execution_id"] == execution_id:
                scope["revoked"] = True
        task = self.active.get(execution_id)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif not self.isolate and row["data"].get("session_id"):
            await self.client.abort(row["data"]["session_id"])
        self.release_pause(execution_id)
        for task in list(self.tool_tasks.get(execution_id, set())):
            task.cancel()
        self.wake.set()
        return self.info(execution_id, user)

    def scope(self, token):
        scope = self.scopes.get(hashlib.sha256(token.encode()).hexdigest())
        if not scope or scope["revoked"]:
            raise DomainError("TOOL_FORBIDDEN", status=403)
        return scope

    async def call(self, token, tool, arguments):
        scope = self.scopes.get(hashlib.sha256(token.encode()).hexdigest())
        if not scope or scope["revoked"] or tool not in CONTEXT_TOOLS:
            raise DomainError("TOOL_FORBIDDEN", "工具调用未授权或已过期", 403)
        self.p.get_user(scope["user"])
        snapshot = self.resources.snapshot(
            scope["agent_id"], scope["version"], scope["user"], scope.get("skill")
        )
        if token in json.dumps(arguments, ensure_ascii=False):
            raise DomainError("TOOL_FORBIDDEN", "工具内容不能包含执行凭证", 403)
        if self.get_row(scope["execution_id"])["status"] != "running":
            raise DomainError("TOOL_FORBIDDEN", status=403)
        await self.checkpoint(scope["execution_id"])
        scope["pending_calls"] = scope.get("pending_calls", 0) + 1
        try:
            async with self.tool_slots:
                if scope["revoked"]:
                    raise DomainError("TOOL_FORBIDDEN", status=403)
                return await self.run_scoped_tool(scope, snapshot, tool, arguments)
        finally:
            scope["pending_calls"] -= 1

    async def run_scoped_tool(self, scope, snapshot, tool, arguments):
        try:
            request = CONTEXT_TOOLS[tool][2].model_validate(arguments)
        except ValidationError as exc:
            raise DomainError(
                "INVALID_TOOL_ARGUMENTS", "请按工具定义提供参数：" + tool, 422
            ) from exc
        if tool == "read_resource":
            if request.resource == "conversation" and "conversation" not in scope["resources"].items:
                # Native history can begin after an earlier turn changed the permission set.
                # Only expose messages this user can read in this very conversation.
                with self.p.engine.connect() as conn:
                    self.conversation(scope["conversation_id"], scope["user"], conn)
                    rows = conn.execute(
                        select(messages.c.data)
                        .where(messages.c.conversation_id == scope["conversation_id"])
                        .order_by(messages.c.data["created_at"].as_string(), messages.c.id)
                    ).scalars()
                    scope["resources"].items["conversation"] = json.dumps(
                        [{"role": m["role"], "content": m["content"]} for m in rows
                         if m["role"] in ("user", "assistant")],
                        ensure_ascii=False,
                    )
            result = scope["resources"].read(**request.model_dump())
            skill = next((s for s in snapshot["skills"] if s["id"] == request.resource), None)
            if skill and not request.offset:
                self.event(
                    scope["execution_id"],
                    "已加载 Skill：" + skill["title"],
                    version=skill["version"],
                )
            return result
        if tool == "inspect_visual":
            if not scope["vision"]:
                raise DomainError("VISION_UNAVAILABLE", "当前模型不支持图片输入。", 422)
            row, _ = self.files.require(request.file_id, scope["user"], scope["files"])
            name = row["data"]["name"]
            unit = "页" if Path(name).suffix.lower() == ".pdf" else "帧"
            label = f"「{name}」第 {request.page} {unit}"
            self.event(scope["execution_id"], "读取图像 · " + label, tool=tool)
            part = await self.runner.visual(
                request.file_id, request.page, scope["user"], scope["files"]
            )
            return {"output": label, "attachments": [part]}
        raise DomainError("TOOL_FORBIDDEN", status=403)

    async def publish(self, scope, artifacts):
        self.resources.snapshot(scope["agent_id"], scope["version"], scope["user"], scope["skill"])
        try:
            files = await self.runner.publish(artifacts, scope)
        except DomainError as exc:
            if exc.code == "STORAGE_QUOTA_EXCEEDED":
                self.update(scope["execution_id"], storage_warning=exc.message)
            raise
        self.event(scope["execution_id"], "已生成" + file_list_label(f["name"] for f in files))
        return files

    @asynccontextmanager
    async def workspace(self, binding, scope, token, attachments):
        if not self.isolate:
            yield self.client
            return

        from functools import partial

        user = scope["user"]
        history = self.sessions.history_path(user, binding["signature"])
        sources = []
        mounted = {}
        for file_id in scope["files"]:
            row, path = self.files.require(file_id, user, scope["files"])
            name = row["data"]["name"]
            if any(not s or s in (".", "..") or Path(s).name != s or not s.isprintable() for s in (file_id, name)):
                raise DomainError("FILE_INVALID", "附件路径无效", 422)
            mounted[file_id] = f"/inputs/{file_id}/{name}"
            sources.append((path, mounted[file_id]))

        # Preserve message order and use only paths validated for this workspace.
        try:
            current = [mounted[item["id"]] for item in attachments]
        except KeyError as exc:
            raise DomainError("FILE_NOT_FOUND", "本轮附件已不可用，请重新选择。", 404) from exc

        async def invoke(name, body):
            return await self.gateway.invoke(name, body, expected_handle=token)

        async with self.sandboxes.lease(self.client, binding, history, scope["files"]) as sandbox:
            if sandbox.proc is None:
                label = "正在准备独立工作环境"
                if binding.get("session_id") and history.is_file():
                    label = "正在恢复会话并载入文件" if scope["files"] else "正在恢复会话上下文"
                self.event(scope["execution_id"], label)
            elif current:
                self.event(scope["execution_id"], "正在载入本轮附件")
            async with sandbox.turn(
                self.client,
                sources=sources,
                attachments=current,
                invoke=invoke,
                publish=partial(self.publish, scope),
                tools=scope["resources"].tools,
                stream_events=True,
                bundles=scope["resources"].bundles,
            ) as client:
                from packages.adapters.token_usage import observe

                client.pipeline_output.on_usage = partial(observe, self.p.engine, user)
                scope["client"] = client
                key = scope["execution_id"]
                self.guests[key] = sandbox
                try:
                    await self.checkpoint(key)
                    yield client
                    await self.checkpoint(key)
                finally:
                    self.guests.pop(key, None)
                self.event(scope["execution_id"], "正在保存会话和文件")

    async def complete_turn(self, snapshot, message, files, token, on_session, scope):
        # A terminal model response can have deliverable files even if its text is missing.
        # Exit the workspace normally only for those confirmed terminal responses.
        async with self.workspace(
            snapshot["_native"], scope, token, message.get("files", [])
        ) as client:
            try:
                await self.checkpoint(scope["execution_id"])
                answer = await client.chat_turn(snapshot, message, files, token, on_session)
                await self.checkpoint(scope["execution_id"])
                return answer
            except DomainError as error:
                if error.code not in {"AGENT_OUTPUT_INVALID", "OFFICE_OUTPUT_TRUNCATED"}:
                    raise
                exc = error
            finally:
                self.inputs.pop(scope["execution_id"], None)
                if channel := self.questions.pop(scope["execution_id"], None):
                    await channel.close()
        outputs = self.files.list_execution(scope["execution_id"], scope["user"])
        # A registered artifact proves a write, not completion of the entire request.
        if exc.code == "OFFICE_OUTPUT_TRUNCATED":
            message = exc.message
            if outputs:
                message += f" 已保留 {len(outputs)} 个文件，可下载核对。"
            partial = public_chat_text(getattr(exc, "partial_text", ""), token)
            if partial.strip():
                scope["incomplete"] = message
                return "【未完成的正文】\n\n" + partial
            raise DomainError(exc.code, message, exc.status) from exc
        if not outputs:
            raise exc
        raise DomainError("AGENT_OUTPUT_INVALID", "文件已保留，模型未返回正文。", 503) from exc

    def commit_reply(self, execution_id, conversation_id, message, result, error=None):
        # Include both the user-facing projection and terminal execution in one commit.
        with self.p.engine.begin() as c:
            finished = now()
            data = c.execute(
                select(executions.c.data).where(
                    executions.c.id == execution_id, executions.c.status == "running"
                )
            ).scalar_one_or_none()
            if not data:
                return
            if notes := self.live_notes(execution_id):
                data["step_notes"] = notes
            if error:
                result["partial"] = True
            else:
                data["events"].append({"label": "任务已完成", "time": finished})
            updated = c.execute(
                executions.update()
                .where(executions.c.id == execution_id, executions.c.status == "running")
                .values(
                    status="failed" if error else "succeeded",
                    data={**data, "finished_at": finished, "result": result, "error": error},
                )
            )
            if updated.rowcount:
                c.execute(
                    messages.insert().values(
                        id=message["id"], conversation_id=conversation_id, data=message
                    )
                )

        self.feed.changed(execution_id)

    @bind_run_model
    async def execute(self, row):
        execution_id, user, data = row["id"], row["owner_id"], row["data"]
        if self.get_row(execution_id)["status"] != "running":
            return
        token = session_id = None
        try:
            self.p.get_user(user)
            if data["kind"] != "agent":
                raise DomainError("AGENT_REQUIRED", "请在对话中说明需求，由智能体完成操作。", 409)
            self.event(execution_id, "正在读取本轮请求")
            payload, conversation_id = data["payload"], data["conversation_id"]
            snapshot = self.resources.snapshot(
                payload["agent_id"], payload["version"], user, payload.get("skill")
            )
            snapshot["effort"] = payload.get("effort")
            token = secrets.token_urlsafe(40)
            file_context = self.files.conversation_files(conversation_id, user)
            allowed = {f["id"] for f in file_context}
            scope = dict(
                execution_id=execution_id,
                agent_id=payload["agent_id"],
                version=payload["version"],
                skill=payload.get("skill"),
                user=user,
                conversation_id=conversation_id,
                vision=getattr(self.client, "chat_vision", True),
                files=allowed,
                revoked=False,
            )
            self.scopes[hashlib.sha256(token.encode()).hexdigest()] = scope
            binding = self.sessions.bind(user, conversation_id, snapshot, execution_id)
            snapshot["_native"] = binding
            snapshot["_on_answer"] = self.sessions.answer
            snapshot["_missing_session"] = lambda: self.event(
                execution_id, "原生会话缺失，已为当前请求建立新会话"
            )
            with self.p.engine.connect() as c:
                requests = c.execute(
                    select(messages.c.data).where(
                        messages.c.conversation_id == conversation_id,
                        messages.c.data["execution_id"].as_string() == execution_id,
                        messages.c.data["role"].as_string() == "user",
                    ).order_by(messages.c.data["created_at"].as_string(), messages.c.id)
                ).scalars().all()
            current = requests[0]
            snapshot["_resources"] = scope["resources"] = TurnResources(snapshot, file_context)

            def on_session(session):
                nonlocal session_id
                session_id = session
                self.sessions.record(binding, session)
                if session in self.gateway.sessions:
                    raise DomainError("SESSION_MISMATCH", status=409)
                self.gateway.attach(session, binding["message_id"], token)
                client = scope.get("client", self.client)
                if hasattr(client, "message_id") and hasattr(client, "pipeline_output"):
                    client.pipeline_output.steps[session] = ChatStep(
                        execution_id,
                        "text",
                        "assistant",
                        binding["message_id"],
                        secret=token,
                        on_progress=lambda label: self.event(execution_id, label),
                    )
                    if self.isolate:
                        self.output.steps[execution_id] = client.pipeline_output.steps[session]
                self.update(execution_id, session_id=session)
                self.event(execution_id, "正在思考")
                if getattr(client, "isolated", False):
                    self.questions[execution_id] = QuestionChannel(
                        client, session, token,
                        lambda label, **fields: self.event(execution_id, label, **fields),
                        inputs=inbox,
                    )

            def bind_prompt(parent, *, steering=True):
                if scope["revoked"] or self.get_row(execution_id)["status"] != "running":
                    raise DomainError("TOOL_FORBIDDEN", "当前任务已停止或过期。", 403)
                self.p.get_user(user)
                self.resources.snapshot(
                    scope["agent_id"], scope["version"], user, scope.get("skill")
                )
                self.sessions.record({**binding, "message_id": parent}, session_id)
                # OpenCode may finish a tool for the preceding message after
                # accepting a new user instruction within this same execution.
                if steering:
                    scope.setdefault("parents", set()).add(self.gateway.sessions[session_id][0])
                else:
                    scope.pop("parents", None)
                self.gateway.attach(session_id, parent, token)
                client = scope.get("client", self.client)
                step = None
                if hasattr(client, "pipeline_output"):
                    step = client.pipeline_output.steps.get(session_id)
                    if step is not None:
                        step.parent_id = parent
                return step

            def on_continue(parent, attempt, limit):
                if scope.get("pending_calls") or self.tool_tasks.get(execution_id):
                    raise DomainError("RESULT_UNKNOWN", "还有工具正在执行，已停止重复调用。", 409)
                step = bind_prompt(parent, steering=False)
                self.event(execution_id, f"单次输出达到上限，正在接续处理（{attempt}/{limit}）")
                return bool(step and step.used_tools)

            snapshot["_on_continue"] = on_continue
            inbox = ChatInputs(bind_prompt)
            self.inputs[execution_id] = snapshot["_inputs"] = inbox
            for request in requests[1:]:
                inbox.add(request["content"])
            for item in current.get("files", []):
                if Path(item["name"]).suffix.lower() in IMAGE_TYPES:
                    parts = snapshot.setdefault("_images", [])
                    if len(parts) < office_limit("visual_batch"):
                        self.event(execution_id, f"正在准备图片「{item['name']}」以供识别")
                        part = await self.runner.visual(item["id"], 1, user, allowed)
                        part["filename"] = (
                            Path(item["name"]).stem + "." + part["filename"].split(".")[-1]
                        )
                        parts.append(part)
            text = await self.complete_turn(snapshot, current, file_context, token, on_session, scope)
            await self.checkpoint(execution_id)
            output_files = self.files.list_execution(execution_id, user)
            # An owner may archive a resource or revoke sharing while inference
            # is in progress. Do not commit a reply under an obsolete permission.
            self.p.get_user(user)
            self.resources.snapshot(
                payload["agent_id"], payload["version"], user, payload.get("skill")
            )
            text = text.replace(token, "[已隐藏执行凭证]")
            message = dict(
                id=uid(),
                role="assistant",
                content=text,
                files=[f.model_dump() for f in output_files],
                execution_id=execution_id,
                created_at=now(),
            )
            result = {"message": text}
            if output_files:
                result["delivery"] = {
                    "files": [item.id for item in output_files],
                }
            self.commit_reply(
                execution_id, conversation_id, message, result, scope.get("incomplete")
            )
        except asyncio.CancelledError:
            if notes := self.live_notes(execution_id):
                self.update(execution_id, step_notes=notes)
            raise
        except asyncio.TimeoutError:
            self.update(execution_id, "failed", error="任务超过时限，请缩小材料或拆分任务")
        except Exception as exc:
            if not isinstance(exc, DomainError):
                logger.exception("Chat execution %s failed", execution_id)
            self.update(
                execution_id,
                "failed",
                error=exc.message
                if isinstance(exc, DomainError)
                else "任务处理失败，请检查材料后重试",
            )
        finally:
            self.release_pause(execution_id)
            self.inputs.pop(execution_id, None)
            if self.gateway.sessions.get(session_id, (None, None))[1] == token:
                self.gateway.detach(session_id)
            self.output.steps.pop(execution_id if self.isolate else session_id, None)
            if token:
                self.scopes.pop(hashlib.sha256(token.encode()).hexdigest(), None)
            current = self.get_row(execution_id)
            if self.isolate and current["status"] != "succeeded" and data.get("conversation_id"):
                await self.sandboxes.invalidate(user, conversation=data["conversation_id"])
            if not self.isolate and current["status"] != "succeeded" and current["data"].get("session_id"):
                await self.client.abort(current["data"]["session_id"])
            pending = list(self.tool_tasks.pop(execution_id, set()))
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def maintain(self):
        from packages.adapters.token_usage import import_history
        try:
            await asyncio.to_thread(import_history,self.p)
        except Exception:
            logger.exception("Could not import historical usage")
        settings = configuration()["sessions"]
        interval = settings["cleanup_seconds"]
        next_check = 0
        loop = asyncio.get_running_loop()
        while True:
            self.cleanup_requested.clear()
            if loop.time() >= next_check:
                next_check = loop.time() + interval
                try:
                    expired = await asyncio.to_thread(
                        self.sessions.expire_history, settings["history_retention_days"]
                    )
                    for owner, cid in expired:
                        await self.sandboxes.invalidate(owner, conversation=cid)
                except Exception:
                    logger.exception("Conversation expiry will be retried")
            try:
                await self.sessions.cleanup()
            except Exception:
                logger.exception("Cleanup will be retried")
            try:
                await asyncio.wait_for(
                    self.cleanup_requested.wait(), max(0, next_check - loop.time())
                )
            except TimeoutError:
                pass

    async def serve(self):
        await asyncio.to_thread(self.sandboxes.cleanup_inputs, self.p.root)
        reconcile = asyncio.create_task(self.recovery.run(), name="chat:recover")
        cleanup = asyncio.create_task(self.maintain(), name="chat:cleanup")
        try:
            await self.scheduler.serve()
        finally:
            cleanup.cancel()
            reconcile.cancel()
            await asyncio.gather(cleanup, reconcile, return_exceptions=True)
            await self.sandboxes.close()
