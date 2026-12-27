"""Chat contracts on top of the unmodified OpenCode V1 API."""

import asyncio
import logging
import time

import httpx

from packages.adapters.chat_sessions import belongs_to_turn, message_id
from packages.domain.core import DomainError
from packages.workpal import configuration

logger = logging.getLogger(__name__)


class ChatInputs:
    """Text added by the owner of one execution, in submission order."""

    def __init__(self, bind_prompt):
        self.bind_prompt = bind_prompt
        self.changed = asyncio.Event()
        self.dispatched = asyncio.Event()
        self.last_prompt = None
        self.parts = []

    def add(self, text):
        self.parts.append({"type": "text", "text": text})
        self.dispatched.clear()
        self.changed.set()

    def take(self):
        parts, self.parts = self.parts, []
        self.changed.clear()
        self.dispatched.set()
        return parts

    def advance(self, body, completed):
        parent = message_id()
        self.bind_prompt(parent)
        completed.add(body["messageID"])
        self.last_prompt = (parent, len(self.parts))
        body.update(messageID=parent, parts=self.take())

    async def before_reply(self, client, session):
        # A question reply releases the native loop immediately. prompt_async
        # returns before the user message is stored. Wait for earlier additions
        # only when the user actually answers or dismisses a question.
        try:
            async with asyncio.timeout(10):
                while self.parts or self.last_prompt:
                    await self.dispatched.wait()
                    if not self.last_prompt:
                        continue
                    parent, count = self.last_prompt
                    try:
                        row = await client.api("GET", f"/session/{session}/message/{parent}", timeout=5)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != 404:
                            raise
                    else:
                        if row.get("info", {}).get("id") == parent and len(row.get("parts", [])) >= count:
                            if self.last_prompt == (parent, count):
                                self.last_prompt = None
                            continue
                    await asyncio.sleep(0.05)
        except (TimeoutError, httpx.HTTPError, ValueError):
            raise DomainError(
                "INSTRUCTION_PENDING", "补充要求尚未确认送达，请稍后再次提交回答。", 503
            ) from None


class ChatProtocol:
    tools_ready = None

    async def verify_assistant(self):
        from packages.adapters.chat_context import ASSISTANT_TOOLS

        if (
            getattr(self, "isolated", False)
            and getattr(self, "_checked_until", 0) > time.monotonic()
        ):
            return self.tools_ready
        self.tools_ready = False
        if not getattr(self, "isolated", False):
            raise DomainError("AGENT_PERMISSION_UNSAFE", "聊天必须在独立沙箱中执行", 503)
        agents = await self.api("GET", "/agent", timeout=10)
        agent = next((a for a in agents if a["name"] == "assistant"), None)
        if not agent:
            raise DomainError("AGENTS_NOT_READY", "通用助手尚未加载，请检查工作区配置", 503)
        registered = await self.api("GET", "/experimental/tool/ids", timeout=10)
        expected = {"workpal_" + name for name in ASSISTANT_TOOLS}
        if not isinstance(registered, list) or not all(isinstance(n, str) for n in registered):
            raise DomainError("ASSISTANT_TOOLS_NOT_READY", "工具目录无法验证。", 503)
        if any(name.startswith("industrial_control_") for name in registered):
            raise DomainError("AGENT_PERMISSION_UNSAFE", "通用工作区不能连接工程服务", 503)
        self.tools_ready = expected.issubset(registered)
        if self.tools_ready:
            self._checked_until = (
                time.monotonic() + configuration()["sessions"]["policy_cache_seconds"]
            )
        return self.tools_ready

    async def chat_turn(self, snapshot, message, files, handle, on_session):
        """Submit only the delta bound to this user and permission scope."""

        if not self.ready:
            raise DomainError("DEPENDENCY_NOT_READY", "模型未就绪", 503)
        await self.verify_assistant()
        binding = snapshot.get("_native", {})
        session = binding.get("session_id")
        if session:
            try:
                row = await self.api("GET", f"/session/{session}", timeout=5)
                if row.get("id") != session or (
                    getattr(self, "profile", None) and row.get("directory") != str(self.profile)
                ):
                    raise DomainError("SESSION_MISMATCH", status=409)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                # A confirmed deletion permits a new session for this turn only.
                # Never repost a previous prompt or an uncertain tool call.
                binding.pop("session_id", None)
                if snapshot.get("_missing_session"):
                    snapshot["_missing_session"]()
                session = await self.create_session("assistant/" + snapshot["id"])
        else:
            session = await self.create_session("assistant/" + snapshot["id"])
        if stream := getattr(self, "pipeline_output", None):
            await stream.before_prompt()
        on_session(session)
        from packages.adapters.chat_context import TurnResources

        resources = snapshot.get("_resources") or TurnResources(snapshot, files)
        connection = self._chat_connection
        body = dict(
            messageID=binding.get("message_id") or message_id(),
            agent="assistant",
            model={"providerID": self.settings.provider, "modelID": self.settings.model},
            parts=resources.parts(snapshot, message),
        )
        if not self.chat_vision:
            body["tools"] = {"workpal_inspect_visual": False}
        effort = snapshot.get("effort")
        if connection and effort in connection.effort_variants():
            body["variant"] = effort
        if snapshot.get("_images") and connection and not connection.vision:
            raise DomainError(
                "VISION_UNAVAILABLE", "当前模型配置仅支持文本，请选择支持图片的模型。", 422
            )
        body["parts"].extend(snapshot.get("_images", []))
        inputs = snapshot.get("_inputs")
        if inputs:
            body["parts"].extend(inputs.take())
        return await self._chat_completion(
            session,
            body,
            on_continue=snapshot.get("_on_continue"),
            on_answer=snapshot.get("_on_answer"),
            inputs=inputs,
        )

    @property
    def _chat_connection(self):
        settings = self.settings
        return next(
            (
                service.connection
                for service in settings.model_services
                if service.connection.provider == settings.provider
                and service.connection.model == settings.model
            ),
            None,
        )

    @property
    def chat_vision(self):
        connection = self._chat_connection
        return connection is None or connection.vision

    async def _chat_completion(
        self,
        session,
        body,
        *,
        on_continue=None,
        on_answer=None,
        inputs=None,
    ):
        """Continue only a confirmed length stop. Never repeat an uncertain prompt."""
        answer = ""
        after_tool = False
        completed = set()
        limit = configuration()["transport"]["output_continuations"]
        for attempt in range(limit + 1):
            original = body["messageID"]
            result = await self._chat_response(session, body, completed, inputs)
            # A user can submit at the boundary between the native response
            # and WorkPAL receiving it. Send only the outstanding delta.
            while inputs and inputs.parts:
                inputs.advance(body, completed)
                result = await self._chat_response(session, body, completed, inputs)
            if body["messageID"] != original:
                answer = ""
                after_tool = False
            info = result["info"]
            if observe := getattr(getattr(self, "pipeline_output", None), "on_usage", None):
                observe(info)
            if on_answer:
                on_answer(body["messageID"], info.get("id"))
            parts = result.get("parts", [])
            # Only the text after the last tool in a truncated message can
            # be resumed. Calls in previous messages do not reset the answer.
            start = 0
            if info["finish"] == "length":
                for index, part in enumerate(parts):
                    if part.get("type") == "tool":
                        start = index + 1
            text = "\n".join(
                part["text"]
                for part in parts[start:]
                if part.get("type") == "text"
                and isinstance(part.get("text"), str)
                and not part.get("ignored")
                and not part.get("synthetic")
            )
            # A model can restate its full answer after receiving the same
            # tool receipt. Only collapse a replay of the entire prefix.
            if after_tool and answer.strip() and text.startswith(answer):
                answer = text
            else:
                answer += text
            if info["finish"] == "stop":
                if not text.strip():
                    raise DomainError("AGENT_OUTPUT_INVALID", "模型未返回任务说明", 503)
                return answer.strip()

            usage = info.get("tokens")
            counts = (
                {
                    k: v
                    for k, v in usage.items()
                    if k in {"input", "output", "reasoning"} and type(v) is int
                }
                if isinstance(usage, dict)
                else {}
            )
            logger.warning(
                "OFFICE_OUTPUT_TRUNCATED model=%s session=%s attempt=%s tokens=%s",
                self.settings.model,
                session,
                attempt + 1,
                counts,
            )
            if attempt == limit or on_continue is None:
                error = DomainError(
                    "OFFICE_OUTPUT_TRUNCATED",
                    "模型单次输出达到上限，当前步骤未完成。",
                    503,
                )
                error.partial_text = answer.strip()
                raise error
            # Same session, fresh user message. All prompts, tool results and
            # file capabilities stay in the original authorization scope.
            completed.add(body["messageID"])
            parent = message_id()
            used_tools = on_continue(parent, attempt + 1, limit)
            after_tool = after_tool or bool(used_tools or start)
            prompt = (
                "上一条输出已截断。从正文断点继续，避免重复，平台将拼接正文。"
                "如尚未开始正文，直接完成任务。"
            )
            if after_tool:
                prompt += "沿用已完成步骤和工具结果，已生成文件不得重复写入。"
            body = {**body, "messageID": parent, "parts": [{"type": "text", "text": prompt}]}

    async def _prompt(self, session, body, completed, inputs):
        path = f"/session/{session}/message"
        if inputs is None:
            return await self.api("POST", path, json=body)
        # One native loop owns inference. Additional prompts join that loop
        # without claiming a second model slot, including on single-slot sites.
        request = asyncio.create_task(self.api("POST", path, json=body.copy()))
        wake = None
        try:
            while not request.done():
                wake = asyncio.create_task(inputs.changed.wait())
                await asyncio.wait((request, wake), return_when=asyncio.FIRST_COMPLETED)
                if request.done():
                    break
                # prompt_async acknowledges dispatch before storage. Confirm
                # the preceding message exists so rapid submissions stay ordered.
                try:
                    await self.api("GET", path + "/" + body["messageID"], timeout=5)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                    await asyncio.sleep(0.05)
                    continue
                if request.done():
                    break
                inputs.advance(body, completed)
                await self.api("POST", f"/session/{session}/prompt_async", json=body.copy())
            return request.result()
        finally:
            tasks = [task for task in (request, wake) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _chat_response(self, session, body, completed, inputs=None):
        """Poll after transport ambiguity. Only accept the current user message's result."""
        result = None
        try:
            result = await self._prompt(session, body, completed, inputs)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500 and exc.response.status_code not in (408, 429):
                raise DomainError(
                    "OFFICE_REQUEST_REJECTED", "请求被拒绝，请检查模型及工具配置。", 503
                ) from None
        except (httpx.HTTPError, ValueError):
            pass
        read_errors = idle_reads = 0
        retries = configuration()["transport"]["session_read_retries"]
        polled = False
        while True:
            info = result.get("info", {}) if isinstance(result, dict) else {}
            terminal = info.get("time", {}).get("completed") and info.get("finish") in {
                "length",
                "stop",
                "content-filter",
                "content_filter",
                "error",
            }
            if info.get("error") or terminal:
                if info.get("parentID") not in completed and await belongs_to_turn(
                    self, session, body["messageID"], info
                ):
                    if info.get("error"):
                        raise self.agent_error(info["error"])
                    if info["finish"] not in {"length", "stop"}:
                        raise DomainError(
                            "OFFICE_MODEL_STOPPED",
                            "模型提前终止，请核对已有文件和模型服务状态。",
                            503,
                        )
                    return result
                if not polled and info.get("agent") != "compaction" and info.get("parentID") not in completed:
                    raise DomainError("RESULT_UNKNOWN", "未能确认本轮模型结果。", 503)
            try:
                if polled:
                    idle_reads = idle_reads + 1 if await self.idle(session) else 0
                    if idle_reads >= retries:
                        raise DomainError(
                            "RESULT_UNKNOWN",
                            "原生会话已空闲，未确认本轮结果。未重复发送请求。",
                            503,
                        )
                result = await self.latest(session)
                polled = True
                read_errors = 0
            except (httpx.HTTPError, ValueError):
                read_errors += 1
                if read_errors >= retries:
                    raise DomainError(
                        "OFFICE_SESSION_UNAVAILABLE", "连续无法读取模型会话，请核对已有产物。", 503
                    ) from None
            await asyncio.sleep(min(5, 1 + read_errors))
