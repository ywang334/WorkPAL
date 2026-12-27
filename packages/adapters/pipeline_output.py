"""Transient, public model output for active pipeline steps."""

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field

import httpx

from packages.adapters.chat_notes import ChatNotes, public_chat_text
from packages.adapters.pipeline_preview import format_preview
from packages.domain.core import DomainError

logger = logging.getLogger(__name__)
JSON_PREFIX_LIMIT = 64_000
EVENT_CONNECT_SECONDS = 2.0


@dataclass
class LiveStep:
    run_id: str
    key: str
    role: str
    parent_id: str
    message_id: str | None = None
    parts: dict[str, str] = field(default_factory=dict)
    preview: str = ""
    preview_dirty: bool = False

    def text_limit(self):
        return JSON_PREFIX_LIMIT

    def message(self, info):
        if (
            info.get("role") == "assistant"
            and info.get("agent") == self.role
            and info.get("parentID") == self.parent_id
            and isinstance(info.get("id"), str)
            and self.message_id != info["id"]
        ):
            self.begin_message(info["id"])

    def begin_message(self, message_id):
        self.message_id = message_id
        self.parts.clear()
        self.preview = ""
        self.preview_dirty = False

    def part(self, part, *, seed=False):
        key = part.get("id")
        if (
            self.message_id
            and part.get("messageID") == self.message_id
            and part.get("type") == "text"
            and not part.get("synthetic")
            and isinstance(key, str)
            and (self.text_limit() is None or key in self.parts or len(self.parts) < 4)
            and not (seed and key in self.parts)
        ):
            text = part.get("text")
            if isinstance(text, str):
                self.parts[key] = text[:self.text_limit()]
                self.preview_dirty = True
            else:
                self.parts.setdefault(key, "")

    def append(self, part_id: str, delta: str):
        limit = self.text_limit()
        remaining = len(delta) if limit is None else limit - len(self.parts[part_id])
        if delta and remaining > 0:
            self.parts[part_id] += delta[:remaining]
            self.preview_dirty = True

    def public_text(self):
        if self.preview_dirty:
            preview = format_preview("".join(self.parts.values()))
            if preview is not None:
                self.preview = preview
            self.preview_dirty = False
        return self.preview


TOOL_PROGRESS = {
    "question": "正在整理需要确认的问题",
    "workpal_load_tools": "正在加载所需工具",
    "workpal_read_resource": "正在读取授权资料",
    "workpal_inspect_visual": "正在读取图像或文档页面",
    "skill": "正在加载 Skill",
    "bash": "正在沙箱中执行命令",
    "read": "正在读取文件",
    "edit": "正在修改文件",
    "write": "正在写入文件",
    "apply_patch": "正在应用文件修改",
    "glob": "正在查找文件",
    "list": "正在查看工作目录",
    "grep": "正在检索文件内容",
    "task": "正在执行子任务",
    "todowrite": "正在更新任务清单",
    "webfetch": "正在读取网页",
    "websearch": "正在搜索网页",
}


def tool_progress(tool, state):
    # Never publish tool arguments, arbitrary tool names or command output.
    pending = state["status"] == "pending"
    if pending and tool == "bash":
        return "正在准备沙箱命令"
    if pending and tool in ("write", "edit", "apply_patch"):
        return "正在准备文件内容"
    return TOOL_PROGRESS.get(tool, "正在准备调用工具" if pending else "正在执行工具")


@dataclass
class ChatStep(LiveStep):
    secret: str = ""
    on_progress: Callable[[str], None] | None = None
    notes: ChatNotes = field(default_factory=ChatNotes)
    thinking_parts: set[str] = field(default_factory=set)
    tool_parts: dict[str, str] = field(default_factory=dict)
    seen_status: set[str] = field(default_factory=set)
    loaded_skills: set[str] = field(default_factory=set)
    used_tools: bool = False

    def begin_message(self, message_id):
        # The next assistant message can spend time on tools or reasoning before it has public text.
        self.notes.checkpoint(self.parts)
        last_public_text = self.public_text()
        super().begin_message(message_id)
        self.preview = last_public_text
        self.thinking_parts.clear()
        self.tool_parts.clear()
        self.seen_status.clear()

    def part(self, part, *, seed=False):
        key, kind = part.get("id"), part.get("type")
        if not self.message_id or self.message_id != part.get("messageID") or not isinstance(key, str):
            return
        if part.get("synthetic") or part.get("ignored"):
            return
        had_text = bool(self.parts.get(key))
        super().part(part, seed=seed)
        if kind == "text" and not had_text and self.parts.get(key):
            self.report_text(key)
        if kind == "reasoning":
            self.notes.reasoning(part, seed=seed)
        if kind not in ("tool", "reasoning") or (seed and key in self.seen_status):
            return
        if kind == "reasoning":
            if (part.get("time") or {}).get("end") is None:
                if key in self.seen_status:
                    return
                if not self.tool_parts and not self.thinking_parts and self.on_progress:
                    self.on_progress("正在思考")
                self.thinking_parts.add(key)
            else:
                self.thinking_parts.discard(key)
            self.seen_status.add(key)
            return

        self.notes.checkpoint(self.parts)
        self.used_tools = True
        tool = part.get("tool")
        state = part.get("state") or {}
        status = state.get("status")
        if status in ("pending", "running"):
            # A reconnect can deliver a buffered start after the terminal event.
            if key in self.seen_status and (key not in self.tool_parts or status == "pending"):
                return
            self.seen_status.add(key)
            label = tool_progress(tool, state)
            if self.tool_parts.get(key) != label:
                self.tool_parts.pop(key, None)
                self.tool_parts[key] = label
                if self.on_progress:
                    self.on_progress(label)
            return
        if status not in ("completed", "error"):
            return
        self.seen_status.add(key)
        foreground = key == next(reversed(self.tool_parts), None)
        active = self.tool_parts.pop(key, None)
        if not self.on_progress:
            return
        result = None
        if tool == "skill" and status == "completed":
            from packages.adapters.assistant_profile import DOCUMENT_SKILLS, NATIVE_SKILLS

            args = state.get("input")
            name = args.get("name") if isinstance(args, dict) else None
            if isinstance(name, str) and name in NATIVE_SKILLS and name not in self.loaded_skills:
                self.loaded_skills.add(name)
                if name in DOCUMENT_SKILLS:
                    result = "已加载文档技能 · " + name
                else:
                    result = "已加载技能 · " + NATIVE_SKILLS[name]["title"]
        elif active and tool == "bash":
            result = "已取得命令执行结果" if status == "completed" else "命令执行未成功"
        if result:
            self.on_progress(result)
        if foreground or (result and self.tool_parts):
            # A tool can finish while other calls are still pending or running.
            self.on_progress(next(reversed(self.tool_parts.values()), "正在思考"))

    def report_text(self, key):
        self.notes.start_text(key)
        if self.on_progress and not self.tool_parts and not any(
            value for part_id, value in self.parts.items() if part_id != key
        ):
            self.on_progress("正在生成回答")

    def append(self, part_id, delta):
        if part_id not in self.parts:
            self.notes.append(part_id, delta)
            return
        had_text = bool(self.parts[part_id])
        super().append(part_id, delta)
        if not had_text and self.parts[part_id]:
            self.report_text(part_id)

    def text_limit(self):
        return None

    def public_text(self):
        if self.preview_dirty:
            text = "".join(self.parts.values())
            text = public_chat_text(text, self.secret)
            if text.strip():
                self.preview = text
            self.preview_dirty = False
        return self.preview


class PipelineOutput:
    def __init__(self):
        self.steps: dict[str, LiveStep] = {}
        self.connected = asyncio.Event()
        self.questions_changed = asyncio.Event()
        self.on_usage = None

    async def before_prompt(self):
        # A very short first turn can finish during the initial SSE reconnect.
        # The stream is optional. An unavailable preview must never block a chat.
        if not self.connected.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self.connected.wait(), 1.5)

    async def follow_compaction(self, client, info):
        session = info.get("sessionID")
        step = self.steps.get(session)
        if (not isinstance(step, ChatStep) or info.get("agent") != step.role
                or info.get("role") != "assistant" or info.get("parentID") == step.parent_id):
            return
        from packages.adapters.chat_sessions import belongs_to_turn

        parent = step.parent_id
        if (await belongs_to_turn(client, session, parent, info)
                and self.steps.get(session) is step and step.parent_id == parent):
            step.parent_id = info["parentID"]

    async def seed(self, client, session, step, *, reconnect=False):
        try:
            message = await client.latest(session)
        except (httpx.HTTPError, DomainError, ValueError):
            return
        if not message or self.steps.get(session) is not step:
            return
        info = message.get("info", {})
        if info.get("sessionID") != session:
            return
        await self.follow_compaction(client, info)
        if reconnect or not step.message_id:
            step.message(info)
        for part in message.get("parts", []):
            step.part(part, seed=not reconnect)

    def accept(self, event):
        kind = event.get("type")
        props = event.get("properties", {})
        if kind in ("question.asked", "question.replied", "question.rejected"):
            # The event is a wakeup only. Query the authenticated native client
            # for the current list instead of forwarding raw tool events.
            self.questions_changed.set()
        elif kind == "message.updated":
            info = props.get("info", {})
            if self.on_usage:
                self.on_usage(info)
            if (step := self.steps.get(info.get("sessionID"))) is not None:
                step.message(info)
        elif kind == "message.part.updated":
            part = props.get("part", {})
            if (step := self.steps.get(part.get("sessionID"))) is not None:
                step.part(part)
        elif kind == "message.part.delta":
            step = self.steps.get(props.get("sessionID"))
            part = props.get("partID")
            delta = props.get("delta")
            if (
                step
                and step.message_id == props.get("messageID")
                and props.get("field") == "text"
                and (part in step.parts or isinstance(step, ChatStep))
                and isinstance(delta, str)
            ):
                step.append(part, delta)

    async def watch(self, client):
        while True:
            try:
                async with AsyncExitStack() as stack:
                    # The local server may accept a socket before its event route
                    # is ready. Limit the handshake independently of the SSE idle time.
                    async with asyncio.timeout(EVENT_CONNECT_SECONDS):
                        response = await stack.enter_async_context(
                            client.http.stream("GET", "/global/event", timeout=httpx.Timeout(30))
                        )
                    response.raise_for_status()
                    self.connected.set()
                    if self.steps:
                        self.questions_changed.set()
                    # The subscription is live before we read the missing prefix.
                    # Reconcile only the active, parent-bound assistant message.
                    await asyncio.gather(*(self.seed(client, session, step, reconnect=True)
                                           for session, step in tuple(self.steps.items())),
                                         return_exceptions=True)
                    async for line in response.aiter_lines():
                        if self.steps and line.startswith("data:"):
                            with suppress(ValueError, AttributeError, TypeError):
                                event = json.loads(line[5:])
                                payload = event.get("payload", event)
                                if payload.get("type") == "message.updated":
                                    await self.follow_compaction(client, payload.get("properties", {}).get("info", {}))
                                self.accept(payload)
            except (httpx.HTTPError, TimeoutError) as exc:
                logger.debug("OpenCode event connection closed (%s)", type(exc).__name__)
            finally:
                self.connected.clear()
            await asyncio.sleep(1)

    def snapshot(self, run_id):
        result = {}
        for step in self.steps.values():
            if step.run_id != run_id:
                continue
            text = step.public_text()
            if text or isinstance(step, ChatStep):
                result[step.key] = text
            if isinstance(step, ChatStep):
                result["activity"] = "tool" if step.tool_parts else "thinking" if step.thinking_parts else "reply"
        return result

    async def events(self, run_id):
        clock = asyncio.get_running_loop().time
        deadline = clock() + 55
        previous, sent = None, 0
        yield "retry: 1000\n\n"
        while clock() < deadline:
            current = self.snapshot(run_id)
            if current != previous:
                yield f"data: {json.dumps(current, ensure_ascii=False)}\n\n"
                previous, sent = current, clock()
            elif clock() - sent >= 10:
                yield ": keep-alive\n\n"
                sent = clock()
            await asyncio.sleep(0.2)


async def observe_output(client, run_id, key, session, role, operation):
    """Track the exact assistant response while sending or recovering a model request."""
    output = getattr(client, "pipeline_output", None)
    if output is None or not hasattr(client, "message_id"):
        return await operation
    step = LiveStep(run_id, key, role, client.message_id(session))
    output.steps[session] = step
    seed = asyncio.create_task(output.seed(client, session, step))
    try:
        return await operation
    finally:
        if output.steps.get(session) is step:
            output.steps.pop(session)
        seed.cancel()
        await asyncio.gather(seed, return_exceptions=True)
