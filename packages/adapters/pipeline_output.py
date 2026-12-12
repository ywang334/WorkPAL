"""Transient, public model output for active pipeline steps."""

import asyncio
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field

import httpx

from packages.adapters.pipeline_preview import format_preview
from packages.domain.core import DomainError

JSON_PREFIX_LIMIT = 64_000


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
            and (key in self.parts or len(self.parts) < 4)
            and not (seed and key in self.parts)
        ):
            text = part.get("text")
            if isinstance(text, str):
                self.parts[key] = text[:self.text_limit()]
                self.preview_dirty = True
            else:
                self.parts.setdefault(key, "")

    def append(self, part_id: str, delta: str):
        remaining = self.text_limit() - len(self.parts[part_id])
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


@dataclass
class OfficeStep(LiveStep):
    secret: str = ""
    on_progress: Callable[[str], None] | None = None
    thinking_parts: set[str] = field(default_factory=set)
    tool_parts: set[str] = field(default_factory=set)
    seen_status: set[str] = field(default_factory=set)

    def begin_message(self, message_id):
        # The next assistant message can spend time on tools or reasoning before it has public text.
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
        had_text = bool(self.parts.get(key))
        super().part(part, seed=seed)
        if kind == "text" and not had_text and self.parts.get(key):
            self.report_text(key)
        if kind == "reasoning" and key not in self.seen_status and not self.thinking_parts and self.on_progress:
            self.on_progress("正在思考")
        if kind not in ("tool", "reasoning") or (seed and key in self.seen_status):
            return
        self.seen_status.add(key)
        # Only membership is public. Reasoning content and tool arguments never enter the feed.
        if kind == "reasoning":
            if (part.get("time") or {}).get("end") is None:
                self.thinking_parts.add(key)
            else:
                self.thinking_parts.discard(key)
        elif (part.get("state") or {}).get("status") in ("pending", "running"):
            self.tool_parts.add(key)
        else:
            self.tool_parts.discard(key)

    def report_text(self, key):
        if self.on_progress and not any(value for part_id, value in self.parts.items() if part_id != key):
            self.on_progress("正在生成回答")

    def append(self, part_id, delta):
        had_text = bool(self.parts[part_id])
        super().append(part_id, delta)
        if not had_text and self.parts[part_id]:
            self.report_text(part_id)

    def text_limit(self):
        from packages.workpal import configuration

        return configuration()["chat"]["stream_chars"]

    def public_text(self):
        if self.preview_dirty:
            text = "".join(self.parts.values())
            if self.secret:
                text = text.replace(self.secret, "[已隐藏执行凭证]")
                # A credential can span two deltas. Withhold any unfinished prefix.
                for length in range(min(len(self.secret)-1, len(text)), 0, -1):
                    if text.endswith(self.secret[:length]):
                        text = text[:-length]
                        break
            if text.strip():
                self.preview = text
            self.preview_dirty = False
        return self.preview


class PipelineOutput:
    def __init__(self):
        self.steps: dict[str, LiveStep] = {}

    async def seed(self, client, session, step):
        try:
            message = await client.latest(session)
        except (httpx.HTTPError, DomainError, ValueError):
            return
        if not message or self.steps.get(session) is not step:
            return
        info = message.get("info", {})
        if info.get("sessionID") != session:
            return
        if not step.message_id:
            step.message(info)
        for part in message.get("parts", []):
            step.part(part, seed=True)

    def accept(self, event):
        kind = event.get("type")
        props = event.get("properties", {})
        if kind == "message.updated":
            info = props.get("info", {})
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
                and part in step.parts
                and isinstance(delta, str)
            ):
                step.append(part, delta)

    async def watch(self, client):
        while True:
            try:
                async with client.http.stream(
                    "GET", "/global/event", timeout=httpx.Timeout(30),
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if self.steps and line.startswith("data:"):
                            with suppress(ValueError, AttributeError, TypeError):
                                event = json.loads(line[5:])
                                self.accept(event.get("payload", event))
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)

    def snapshot(self, run_id):
        result = {}
        for step in self.steps.values():
            if step.run_id != run_id:
                continue
            text = step.public_text()
            if text or isinstance(step, OfficeStep):
                result[step.key] = text
            if isinstance(step, OfficeStep):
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
