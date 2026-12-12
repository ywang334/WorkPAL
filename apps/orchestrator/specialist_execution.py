"""Shared fixed-role execution: bounded repair, original-session recovery and cancellation."""

import asyncio
import copy
import json

import httpx

from apps.orchestrator.requirements import checksum
from packages.adapters.opencode import PREFLIGHT_RETRY_DELAYS, OpenCodePreflightError
from packages.adapters.pipeline_output import observe_output
from packages.adapters.validation_repair import (
    AUTO_REPAIR_LIMIT,
    REPAIRABLE_CODES,
    exhausted,
    has_validation_failure,
    validation_feedback,
)
from packages.contracts.common import now
from packages.domain.core import DomainError

PAUSED = "PAUSED"
PAUSED_MESSAGE = "已暂停，可随时继续执行。"

ACTIVITY = {
    "submitted": "任务已发送",
    "processing": "模型正在分析",
    "receiving": "正在生成分析结果",
    "returned": "结果已返回",
    "validating": "正在核对结果",
    "confirming": "正在确认原请求结果",
}


class SpecialistExecution:
    execution_protocol = "strategy-v1"
    execution_prefix = "strategy"

    def allow_repair(self, run_id):
        return True

    def run(self, run_id, owner=None):
        return self.run_type.model_validate(self.store.public(run_id, owner))

    def update_run_clock(self, run, previous_status):
        run.updated_at = now()

    def update(self, run_id, *, event=None, checkpoint=None, step=None, **changes):
        # No await occurs between this read and write. Parallel jobs always
        # reload the latest record, so one cannot overwrite its sibling's work.
        row = self.store.get(run_id, kind="run")
        run = self.run(run_id)
        if run.status in {"completed", "cancelled"}:
            return run
        previous_status = run.status
        for key, value in changes.items():
            setattr(run, key, value)
        if step:
            run.steps = (
                [step if old.key == step.key else old for old in run.steps]
                if any(old.key == step.key for old in run.steps)
                else [*run.steps, step]
            )
        if checkpoint:
            key, value = checkpoint
            row["data"]["checkpoints"][key] = value
        if event:
            run.events.append(self.event_type(title=event[0], detail=event[1]))
        self.update_run_clock(run, previous_status)
        row["data"]["public"] = run.model_dump(mode="json")
        self.store.put(run_id, row["owner_id"], run.task_id, "run", row["data"], run.status)
        return run

    def context_limit_bytes(self, schema):
        return 63000

    async def prepare_session(self, title):
        try:
            return await self.client.create_session(title)
        except httpx.HTTPError as error:
            raise OpenCodePreflightError(
                "会话连接暂不可用，尚未发送模型请求", error
            ) from error

    def repair_request(self, schema, payload, instruction, returned_output, error):
        return (
            {**payload, "validation_error": error, "previous_invalid_output": returned_output},
            instruction
            + "\n前次完整结果未通过校验。根据previous_invalid_output和validation_error"
            "修复全部错误字段和引用，保留正确内容、原文事实和工程边界，返回完整JSON。",
        )

    def checkpoint_repair_request(self, cp, schema, payload, instruction, returned_output, error):
        return self.repair_request(schema, payload, instruction, returned_output, error)

    def assemble_checkpoint_result(self, cp, result):
        return result

    @staticmethod
    def can_repair_failure(data):
        return has_validation_failure(data)

    def recover_run(self, run_id, owner, conn):
        row = self.store.get(run_id, owner, "run", conn)
        current = self.run_type.model_validate(row["data"]["public"])
        if current.status in {"completed", "cancelled", "queued", "running"}:
            return current
        prefix = self.execution_prefix.upper()
        if not current.recoverable and not self.can_repair_failure(row["data"]):
            raise DomainError(prefix + "_NOT_RECOVERABLE", "请根据错误补充或修正输入后重新开始", 409)
        if any(
            other["id"] != run_id and other["status"] in {"queued", "running"}
            for other in self.store.list(owner, current.task_id, "run", conn)
        ):
            raise DomainError(prefix + "_BUSY", "该任务已有其他执行，请先处理当前执行", 409)
        self.update_run_clock(current, current.status)
        current.status, current.error_code, current.error = "queued", None, None
        row["data"]["public"] = current.model_dump(mode="json")
        self.store.put(run_id, owner, current.task_id, "run", row["data"], "queued", conn)
        return current

    def prepare_validation_repair(self, cp, schema, feedback):
        raw = cp.get("latest_invalid_output")
        cp.setdefault("prior_attempts", []).append({
            "session": cp["session"], "attempt": cp["attempt"],
            "error": cp.get("error"), "instruction": cp["instruction"],
            "returned_output": copy.deepcopy(raw),
        })
        cp["attempt"] += 1
        cp["repair_feedback"] = feedback
        base = cp.get("base_payload", cp["payload"])
        instruction = cp.get("base_instruction", cp["instruction"])
        payload, prompt = self.checkpoint_repair_request(cp, schema, base, instruction, raw, feedback)
        request = self.request_builder(payload, schema, prompt)
        if len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()) > self.context_limit_bytes(schema):
            # Retain the entire rejected output in storage. Do not let its copy
            # consume the space needed for the original source material.
            payload = {**base, "validation_error": feedback,
                       "previous_output_saved": True}
            prompt = instruction + (
                "\n前次输出已保存，但完整副本超过修复输入预算。根据全部原文和validation_error"
                "重新返回完整合规JSON，保留工程事实，不得省略条目。"
            )
            request = self.request_builder(payload, schema, prompt)
            if len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()) > self.context_limit_bytes(schema):
                # Full diagnostics remain in the checkpoint. Fit only their
                # request-side copy, never trim frozen source material.
                low, high = 0, len(feedback)
                while low < high:
                    middle = (low + high + 1) // 2
                    candidate = {**payload, "validation_error": feedback[:middle]}
                    prepared = self.request_builder(candidate, schema, prompt)
                    if len(json.dumps(prepared, ensure_ascii=False, separators=(",", ":")).encode()) <= self.context_limit_bytes(schema):
                        low = middle
                    else:
                        high = middle - 1
                payload["validation_error"] = feedback[:low]
                cp["repair_feedback_shortened"] = True
                request = self.request_builder(payload, schema, prompt)
        cp.update(payload=payload, instruction=prompt, model_request=request,
                  session=None, state="prepared")
        cp.pop("returned_output", None)

    async def call(
        self,
        run_id,
        key,
        role,
        title,
        payload,
        schema,
        validator=None,
        repair_limit=AUTO_REPAIR_LIMIT,
        *,
        instruction=None,
    ):
        instruction = instruction if instruction is not None else self.instructions[role]
        fingerprint = checksum(
            [payload, schema.model_json_schema(), instruction, self.execution_protocol]
        )
        row = self.store.get(run_id, kind="run")
        cp = row["data"]["checkpoints"].get(key)
        if cp and cp["fingerprint"] != fingerprint:
            if cp.get("reused_from_run") and cp["state"] == "completed":
                cp = None
            else:
                raise DomainError(
                    "STRATEGY_CHECKPOINT_CONFLICT", "阶段输入已变化，不能复用原请求", 409
                )
        if cp and cp["state"] in {"failed", "repair_pending"} and cp.get("error_code") in REPAIRABLE_CODES:
            cp = copy.deepcopy(cp)
            cp["repair_cycle_start"] = cp["attempt"]
            raw = cp.get("latest_invalid_output", cp.get("returned_output"))
            if raw is None and cp.get("invalid_outputs"):
                raw = cp["invalid_outputs"][-1]
            cp["latest_invalid_output"] = raw
            feedback = cp.get("repair_feedback", cp.get("error", "修复原任务的无效输出"))
            if isinstance(raw, dict):
                try:
                    previous = schema.model_validate(raw)
                    if validator:
                        validator(previous)
                except (ValueError, DomainError) as error:
                    feedback = validation_feedback(error)
                else:
                    if self.run(run_id).cancel_requested:
                        raise asyncio.CancelledError()
                    cp["revalidation"] = {"at": now(), "previous_error_code": cp.get("error_code"), "previous_error": cp.get("error")}
                    cp.update(state="completed", result=previous.model_dump(mode="json"), error_code=None, error=None)
                    step = next(s for s in self.run(run_id).steps if s.key == key)
                    step.status, step.finished_at, step.summary, step.activity = (
                        "completed", now(), previous.summary, "原返回重新校验通过，无新增模型请求",
                    )
                    self.update(run_id, checkpoint=(key, cp), step=step,
                                event=(title + "重新校验通过", "沿用已保存的完整模型返回；未修改工程内容，无新增模型请求。"))
            if cp["state"] != "completed":
                self.prepare_validation_repair(cp, schema, feedback)
        elif cp and cp["state"] == "failed":
            raise DomainError(
                cp.get("error_code", "AGENT_OUTPUT_INVALID"),
                cp.get("error", "该阶段已明确失败，请修正输入后重新开始"),
                503,
            )
        if cp and cp["state"] == "completed":
            result = schema.model_validate(cp["result"])
            if validator:
                validator(result)
            if cp.get("reused_from_run") and not any(
                step.key == key for step in self.run(run_id).steps
            ):
                self.update(
                    run_id,
                    step=self.step_type(
                        key=key,
                        role=role,
                        title=title,
                        status="completed",
                        finished_at=now(),
                        activity="复用相同输入的已完成结果",
                        summary=result.summary,
                    ),
                    event=(title + "已复用", "输入、原文、角色指令及契约一致，无新增模型请求。"),
                )
            return result
        if not cp:
            if len(
                json.dumps(
                    self.request_builder(payload, schema, instruction),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ) > self.context_limit_bytes(schema):
                raise DomainError(
                    "STRATEGY_CONTEXT_BUDGET",
                    "完整任务超过上下文预算，请按控制子系统拆分；未发送或截断原文",
                    422,
                )
            cp = {
                "fingerprint": fingerprint,
                "payload": copy.deepcopy(payload),
                "base_payload": copy.deepcopy(payload),
                "instruction": instruction,
                "base_instruction": instruction,
                "role": role,
                "schema": schema.__name__,
                "schema_json": schema.model_json_schema(),
                "model_request": self.request_builder(payload, schema, instruction),
                "state": "prepared",
                "session": None,
                "attempt": 0,
                "repair_cycle_start": 0,
            }
        step = next(
            (s for s in self.run(run_id).steps if s.key == key),
            self.step_type(key=key, role=role, title=title, status="pending"),
        )
        step.status, step.started_at = "running", step.started_at or now()
        if cp["state"] in {"requested", "unknown"}:
            step.activity = ACTIVITY["confirming"]
        self.update(
            run_id, checkpoint=(key, cp), step=step, event=(title, "读取已冻结的相关条目与依据。")
        )
        preflight_delays = iter(PREFLIGHT_RETRY_DELAYS)
        while True:
            if self.run(run_id).cancel_requested:
                raise asyncio.CancelledError()
            observed_session = cp.get("session")
            output_returned = False
            try:
                if cp["state"] in {"requested", "unknown"}:
                    result = await observe_output(
                        self.client, run_id, key, cp["session"], role,
                        self.client.recover_strategy(cp["session"], schema, role, budget=self.timeout),
                    )
                else:
                    if not cp["session"]:
                        cp["session"] = await self.prepare_session(
                            f"{self.execution_prefix}/{run_id}/{key}/{cp['attempt']}"
                        )
                    if hasattr(self.client, "set_requirements_progress"):
                        observed_session = cp["session"]

                        def progress(activity):
                            current = self.run(run_id)
                            if current.status != "running" or current.cancel_requested:
                                return
                            live = next(s for s in current.steps if s.key == key)
                            live.activity = ACTIVITY.get(activity.get("state"), "正在处理")
                            live.characters = activity.get("characters", 0)
                            live.summary = activity.get("summary", "")
                            self.update(run_id, step=live)

                        self.client.set_requirements_progress(cp["session"], progress)
                    cp["state"] = "requested"
                    self.update(run_id, checkpoint=(key, cp))
                    async with asyncio.timeout(self.timeout):
                        result = await observe_output(
                            self.client, run_id, key, cp["session"], role,
                            self.client.strategy_prompt(
                                cp["session"], role, cp["payload"], schema, cp["instruction"]
                            ),
                        )
                output_returned = True
                cp["returned_output"] = result.model_dump(mode="json")
                returned = result
                result = self.assemble_checkpoint_result(cp, result)
                if validator:
                    try:
                        validator(result)
                    except DomainError as error:
                        if result is not returned:
                            error.invalid_output = result.model_dump(mode="json")
                        raise
                    except ValueError as error:
                        invalid = DomainError("AGENT_OUTPUT_INVALID", str(error), 503)
                        invalid.invalid_output = (
                            cp["returned_output"] if result is returned else result.model_dump(mode="json")
                        )
                        invalid.repair_feedback = validation_feedback(error)
                        raise invalid from None
                if self.run(run_id).cancel_requested:
                    raise asyncio.CancelledError()
                cp["state"], cp["result"] = "completed", result.model_dump(mode="json")
                step = next(s for s in self.run(run_id).steps if s.key == key)
                step.status, step.finished_at, step.summary, step.activity = (
                    "completed",
                    now(),
                    result.summary,
                    "分析结果已保存",
                )
                self.update(
                    run_id, checkpoint=(key, cp), step=step, event=(title + "完成", result.summary)
                )
                return result
            except (DomainError, TimeoutError) as error:
                code = getattr(error, "code", "RESULT_UNKNOWN")
                cp["error_code"] = code
                cp["error"] = getattr(error, "message", "模型请求超时，需查询原请求")
                if getattr(error, "request_not_sent", False):
                    cp["state"] = "prepared"
                    if isinstance(error, OpenCodePreflightError) and error.retryable:
                        delay = next(preflight_delays, None)
                        if delay is not None:
                            cp["preflight_retries"] = cp.get("preflight_retries", 0) + 1
                            step = next(s for s in self.run(run_id).steps if s.key == key)
                            step.activity = f"{error.message}。{delay} 秒后自动重试。"
                            self.update(
                                run_id, checkpoint=(key, cp), step=step,
                                event=(title + "连接重试", step.activity),
                            )
                            await asyncio.sleep(delay)
                            continue
                elif code in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"} or isinstance(
                    error, TimeoutError
                ):
                    cp["state"] = "unknown"
                else:
                    cp["state"] = "failed"
                if (
                    code == "AGENT_INFRA_RETRYABLE"
                    and cp.get("session")
                    and not cp.get("infra_retries")
                ):
                    # A correlated terminal model error is safe to retry. Keep the
                    # original session in the checkpoint and reuse the frozen request.
                    cp["infra_retries"] = [{
                        "session": cp["session"], "error_code": code, "at": now(),
                    }]
                    cp["session"], cp["state"] = None, "prepared"
                    self.update(
                        run_id,
                        checkpoint=(key, cp),
                        event=(title + "连接重试", "原会话已明确失败，沿用冻结的输入重试一次。"),
                    )
                    await asyncio.sleep(2)
                    continue
                raw = getattr(error, "invalid_output", None)
                if raw is None:
                    raw = cp.get("returned_output")
                if raw is not None:
                    cp.setdefault("invalid_outputs", []).append(raw)
                if code in REPAIRABLE_CODES:
                    cp["latest_invalid_output"] = raw
                    cp["repair_feedback"] = validation_feedback(error)
                    cp["last_response_truncated"] = getattr(error, "output_truncated", False)
                attempts = cp["attempt"] - cp.get("repair_cycle_start", 0)
                format_error = code == "AGENT_OUTPUT_INVALID" and not output_returned
                # Format repair is independent of engineering revision limits.
                # Unknown requests never repost, and explicit semantic limits stay.
                if (
                    code in REPAIRABLE_CODES
                    and attempts < (AUTO_REPAIR_LIMIT if format_error else repair_limit)
                    and (format_error or self.allow_repair(run_id))
                ):
                    self.prepare_validation_repair(cp, schema, cp["repair_feedback"])
                    self.update(
                        run_id, checkpoint=(key, cp), event=(title + "校验修复", cp["error"])
                    )
                    continue
                step = next(s for s in self.run(run_id).steps if s.key == key)
                if code in REPAIRABLE_CODES:
                    cp["state"] = "repair_pending"
                step.status = "unknown" if cp["state"] == "unknown" else "failed"
                step.activity = cp["error"]
                self.update(run_id, checkpoint=(key, cp), step=step)
                if code in REPAIRABLE_CODES:
                    raise exhausted(error, attempts) from None
                raise
            finally:
                if observed_session and hasattr(self.client, "set_requirements_progress"):
                    self.client.set_requirements_progress(observed_session, None)

    async def abort_pending(self, run_id):
        row = self.store.get(run_id, kind="run")
        pending = [
            cp["session"]
            for cp in row["data"]["checkpoints"].values()
            if cp.get("session") and cp["state"] in {"requested", "unknown"}
        ]
        results = await asyncio.gather(
            *(self.client.abort(session) for session in pending), return_exceptions=True
        )
        if not all(value is True for value in results):
            self.update(
                run_id,
                status="interrupted",
                recoverable=True,
                error_code="CANCEL_UNCONFIRMED",
                error="取消处理中：部分原会话尚未确认停止，可继续确认。",
            )
            return
        for cp in row["data"]["checkpoints"].values():
            if cp["state"] in {"requested", "unknown"}:
                cp["state"] = "cancelled"
        row["data"]["public"] = self.run(run_id).model_dump(mode="json")
        self.store.put(run_id, row["owner_id"], row["task_id"], "run", row["data"], row["status"])
        run = self.run(run_id)
        for step in run.steps:
            if step.status in {"pending", "running", "unknown"}:
                step.status, step.finished_at = "cancelled", now()
                self.update(run_id, step=step)
        self.update(
            run_id,
            status="cancelled",
            recoverable=False,
            error_code=None,
            error=None,
            event=("设计已取消", "全部在途会话已确认停止。"),
        )

    async def pause(self, run_id, owner):
        """Stop local work without aborting model sessions; recover resumes from checkpoints.

        In-flight requests stay "requested", so continuing only queries the original
        session (the same path as a service restart) and never reposts the prompt.
        """
        current = self.run(run_id, owner)
        if current.status not in {"queued", "running"} or current.cancel_requested:
            return current
        task = self.active_task if self.active_id == run_id else None
        if task:
            task.cancel()
            await asyncio.wait({task}, timeout=30)
        return self.update(
            run_id,
            status="interrupted",
            recoverable=True,
            error_code=PAUSED,
            error=PAUSED_MESSAGE,
            event=("执行已暂停", "已完成的结果已保存，继续执行时从暂停处接着进行。"),
        )

    async def serve(self):
        while True:
            self.wake.clear()
            queued = sorted(
                self.store.list(kind="run", status="queued"),
                key=lambda r: r["data"]["public"]["created_at"],
            )
            if queued:
                self.active_id = queued[0]["id"]
                self.active_task = asyncio.create_task(self.process(self.active_id))
                try:
                    await self.active_task
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                finally:
                    self.active_id = self.active_task = None
            else:
                try:
                    await asyncio.wait_for(self.wake.wait(), 2)
                except TimeoutError:
                    pass
