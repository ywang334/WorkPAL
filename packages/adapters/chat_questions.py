"""Active OpenCode questions in one exclusively leased conversation sandbox."""

import asyncio
import logging
import re
from contextlib import suppress

import httpx

from packages.contracts.office import PendingQuestion
from packages.domain.core import DomainError

log = logging.getLogger(__name__)


def closed_question():
    return DomainError("QUESTION_CLOSED", "问题已处理或当前任务已结束。", 409)


def check_answers(request, answers):
    if answers is None:
        return
    if not request.questions or len(answers) != len(request.questions):
        raise DomainError("INVALID_ANSWERS", "请逐项回答后再提交。", 422)
    for item, values in zip(request.questions, answers):
        options = {option.label for option in item.options}
        if (
            not values
            or any(not value.strip() for value in values)
            or (not item.multiple and len(values) != 1)
            or (not item.custom and not options.issuperset(values))
        ):
            raise DomainError("INVALID_ANSWERS", "请检查每道题的选项或填写内容。", 422)


class QuestionChannel:
    def __init__(self, client, session, secret, report, *, inputs=None):
        self.client = client
        self.session = session
        self.secret = secret
        self.report = report
        self.inputs = inputs
        self.changed = client.pipeline_output.questions_changed
        self.pending: dict[str, PendingQuestion] = {}
        self.lock = asyncio.Lock()
        self.task = asyncio.create_task(self.watch())

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.pending.clear()

    async def belongs(self, session):
        # A delegated task can ask in a child session. Follow only authoritative
        # OpenCode parent links inside this execution's own workspace.
        visited = set()
        while session != self.session:
            if (
                not isinstance(session, str)
                or not re.fullmatch(r"ses_[\w-]+", session)
                or session in visited
            ):
                return False
            visited.add(session)
            try:
                row = await self.client.api("GET", f"/session/{session}", timeout=5)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    return False
                raise
            if row.get("id") != session:
                return False
            session = row.get("parentID")
        return True

    async def refresh(self):
        async with self.lock:
            rows = await self.client.api("GET", "/question", timeout=5)
            current = {}
            for row in rows:
                if not await self.belongs(row.get("sessionID")):
                    continue
                # Expose only the public prompt, never native session or tool identity.
                item = PendingQuestion(id=row["id"], questions=row["questions"])
                if self.secret:
                    for question in item.questions:
                        question.header = self.redact(question.header)
                        question.question = self.redact(question.question)
                        for option in question.options:
                            option.label = self.redact(option.label)
                            option.description = self.redact(option.description)
                current[item.id] = item
            if self.pending != current:
                self.pending = current
                self.report("等待你确认" if current else "正在思考")

    def redact(self, text):
        return text.replace(self.secret, "[已隐藏执行凭证]")

    async def watch(self):
        # Reconcile after reconnects, including when a proxy dropped the event.
        while True:
            with suppress(TimeoutError):
                delay = 15 if self.client.pipeline_output.connected.is_set() else 2
                await asyncio.wait_for(self.changed.wait(), delay)
            self.changed.clear()
            try:
                await self.refresh()
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                log.warning("OpenCode question sync failed (%s)", type(exc).__name__)
                await asyncio.sleep(1)
                self.changed.set()

    async def respond(self, question_id, answers, active):
        async with self.lock:
            request = self.pending.get(question_id)
            if not request or not active():
                raise closed_question()
            check_answers(request, answers)
            if self.inputs:
                await self.inputs.before_reply(self.client, self.session)
                if not active():
                    raise closed_question()
            # Empty selections are OpenCode's native "Unanswered" result.
            # Rejecting the tool can terminate the loop at a tool-only message.
            selections = answers if answers is not None else [[] for _ in request.questions]
            try:
                accepted = await self.client.api(
                    "POST", f"/question/{request.id}/reply", timeout=10, json={"answers": selections}
                )
            except (httpx.HTTPError, ValueError) as exc:
                self.changed.set()
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
                    self.pending.pop(question_id, None)
                    self.report("问题已关闭")
                    raise closed_question() from None
                raise DomainError(
                    "QUESTION_UNAVAILABLE", "暂时无法确认提交结果，请稍后重试。", 503
                ) from None
            if accepted is not True:
                self.changed.set()
                raise closed_question()
            self.pending.pop(question_id, None)
            self.report(
                "已跳过提问" if answers is None else "已提交回答",
                question_id=question_id,
                confirmation=[
                    {"question": item.question, "answers": values}
                    for item, values in zip(request.questions, answers or [])
                ],
            )
