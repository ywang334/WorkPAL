"""Application-owned Codex runs, accounting, event fencing and transient UI deltas."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from lychee_rag.connectors.base import BackendEvent, BackendUnavailable, RunContext, RunHandle
from lychee_rag.connectors.codex import CAPABILITIES, CodexConnector
from lychee_rag.connectors.flash import CITATION, FlashConnector, grounded_answer, incomplete_answer
from lychee_rag.connectors.native import (
    CAPABILITIES as NATIVE_CAPABILITIES,
)
from lychee_rag.connectors.native import (
    NATIVE_TOOLS,
    NativeConnector,
)
from lychee_rag.constants import SCHEMA_VERSION
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.tools import FLASH_SEARCH, FLASH_TOOLS, ToolRegistry
from lychee_rag.domain.errors import DomainError
from lychee_rag.intent import Intent, IntentRouter
from lychee_rag.security.agent import AGENT_SCOPES, CallContext

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService


logger = logging.getLogger(__name__)


class RunManager:
    def __init__(self, service: LycheeService) -> None:
        self.s = service
        self.handles: dict[str, RunHandle] = {}
        self.deltas: dict[str, deque[dict[str, Any]]] = {}
        self.guard = threading.Lock()
        self.counter = 0
        self.stop_requests: set[str] = set()

    def live(self, sid: str, after: int) -> list[dict[str, Any]]:
        with self.guard:
            return [d for d in self.deltas.get(sid, []) if d["live_seq"] > after]

    def signal_stop(self, run: str) -> None:
        self.s.credentials.revoke(run)
        with self.guard:
            self.stop_requests.add(run)
            if handle := self.handles.get(run):
                handle.stop.set()

    def request_stop(self, sid: str, rid: str, revision: int) -> dict[str, Any]:
        with self.s._session_lock(sid), self.s._connection(write=True, session_id=sid) as db:
            digest, cached = self.s.sessions._cached(
                db, sid, rid, "stop", {"expected_revision": revision}
            )
            if cached:
                return cached
            session = self.s._session_row(db, sid)
            if session["revision"] != revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Session revision changed.")
            run = session["current_run_id"]
            if not run:
                result: dict[str, Any] = {"stopped": False}
            else:
                db.execute("UPDATE backend_runs SET status='stopping' WHERE id=?", (run,))
                db.execute("UPDATE sessions SET revision=revision+1 WHERE id=?", (sid,))
                op = str(uuid4())
                db.execute(
                    (
                        "INSERT INTO operations(id,scope_kind,scope_id,request_id,kind,sta"
                        "tus,phase,created_at,updated_at) VALUES "
                        "(?,'session',?,?,'stop','running','cancelling',?,?)"
                    ),
                    (op, sid, "stop:" + rid, self.s._now(), self.s._now()),
                )
                result = {"stopped": True, "operation_id": op, "control_pending": True}
                self.s._append_event(
                    db,
                    session_id=sid,
                    request_id=rid,
                    event_type="backend.stopping",
                    payload={"run_id": run},
                    actor_kind="human",
                )
            self.s.sessions._cache(db, sid, rid, digest, result)
        if run:
            self.signal_stop(run)
        return result

    async def run(self, sid: str, started: dict[str, Any]) -> None:
        with self.s._connection() as db:
            session = self.s._session_row(db, sid)
            flash = started.get("mode") == "flash"
            backend = "native" if flash else session["default_connector"]
            model_settings = (
                self.s.session_model_settings(session) if backend == "native" else self.s.settings
            )
        if backend == "mock":
            await asyncio.to_thread(self.s.sessions._run_mock, sid, started)
            return
        run = started["run_id"]
        connector = (
            FlashConnector(model_settings)
            if flash
            else NativeConnector(model_settings)
            if backend == "native"
            else CodexConnector(self.s.settings)
        )
        capabilities = NATIVE_CAPABILITIES if backend == "native" else CAPABILITIES
        handle = None
        title_watch_task: asyncio.Task[None] | None = None
        generate_placeholder_title = False
        title_query = ""
        buffers: dict[str, str] = {}
        completed: set[str] = set()
        timeout_seconds = (
            model_settings.flash_timeout_seconds if flash else self.s.settings.run_timeout_seconds
        )
        deadline = time.monotonic() + timeout_seconds
        try:
            with self.s._connection() as db:
                session = self.s._session_row(db, sid)
                project = session["project_id"]
                if flash and started.get("resumed"):
                    deadline -= self.s.flash.spent_seconds(
                        db, sid, started["turn_id"], started["epoch"]
                    )
                user = db.execute(
                    "SELECT content_blocks_json FROM messages WHERE id=?",
                    (started["user_message_id"],),
                ).fetchone()
                query = json.loads(user[0])[0]["text"]
                generate_placeholder_title = (
                    backend == "native" and not flash and session["title"] == "新的研究"
                )
                if generate_placeholder_title:
                    first_user = db.execute(
                        "SELECT content_blocks_json FROM messages WHERE session_id=? "
                        "AND role='user' ORDER BY created_at,id LIMIT 1",
                        (sid,),
                    ).fetchone()
                    title_query = json.loads(first_user[0])[0]["text"] if first_user else query
            if flash and time.monotonic() >= deadline:
                raise TimeoutError("Flash Turn time budget exhausted.")
            handoff = self.s.context.handoff(
                sid, run, current_input=query, resumed=started.get("resumed", False), flash=flash
            )
            principal = "flash:" + started["turn_id"] if flash else backend + ":" + run
            context = CallContext(
                principal, project, sid, run, started["epoch"], AGENT_SCOPES, deadline
            )
            token = self.s.credentials.issue(context)
            # MCP handshake may list tools during starting, but execution begins after readiness.
            with self.s._connection(write=True, session_id=sid) as db:
                row = self.s._session_row(db, sid)
                if row["current_run_id"] != run:
                    return
                current = db.execute(
                    "SELECT status FROM backend_runs WHERE id=?", (run,)
                ).fetchone()
                if current[0] == "stopping":
                    raise DomainError(ErrorCode.RUN_NOT_ACTIVE, "Stopped during startup.")
                db.execute("UPDATE backend_runs SET status='running' WHERE id=?", (run,))
            rc = RunContext(
                sid,
                run,
                started["turn_id"],
                started["epoch"],
                backend,
                (model_settings.harness_model or model_settings.codex_model)
                if backend == "native"
                else self.s.settings.codex_model,
                handoff["handoff_id"],
                handoff["context"],
                [
                    s.mcp_name
                    for s in ToolRegistry.implemented()
                    if set(s.required_scopes) <= AGENT_SCOPES
                    and (s.name in FLASH_TOOLS if flash else s.name != FLASH_SEARCH)
                    and (flash or backend != "native" or s.mcp_name in NATIVE_TOOLS)
                ],
                token,
                deadline,
            )

            async def prepare_connector() -> RunHandle:
                if flash:
                    if started.get("resumed"):
                        with self.s._connection() as db:
                            self.s.authorize_agent(context, sid, db)
                            rc.context["flash_recovery"] = self.s.flash.restore(db, sid, rc.turn_id)
                    return await connector.start(rc)
                decision = await IntentRouter(model_settings).classify(query, handoff["context"])
                effective_query = (
                    decision.resolved_question
                    if set(decision.intents)
                    <= {
                        Intent.CONTENT_QA,
                        Intent.COMPARE,
                        Intent.FILE_LOOKUP,
                        Intent.DIRECTORY_COUNT,
                        Intent.DIRECTORY_LIST,
                    }
                    else None
                ) or query
                rc.context["active_research_question"] = rc.context.get("objective")
                rc.context["objective"] = effective_query
                rc.context["intent"] = decision.model_dump(mode="json")
                rc.context["intent_instruction"] = decision.instruction
                with self.s._connection(write=True, session_id=sid) as db:
                    self.s.authorize_agent(context, sid, db)
                    if (
                        not decision.question
                        and decision.method != "fallback"
                        and not started.get("resumed", False)
                    ):
                        row = self.s._session_row(db, sid)
                        task = json.loads(row["task_state_json"])
                        if task.get("objective") != effective_query:
                            task["objective"] = effective_query
                            db.execute(
                                "UPDATE sessions SET task_state_json=?,revision=revision+1 "
                                "WHERE id=?",
                                (self.s._json(task), sid),
                            )
                    self.s._append_event(
                        db,
                        session_id=sid,
                        request_id=str(uuid4()),
                        event_type="intent.classified",
                        payload={
                            "run_id": run,
                            "decision": decision.model_dump(mode="json"),
                            "authorization": "unchanged",
                        },
                        actor_kind="system",
                    )
                return await connector.start(rc)

            startup = asyncio.create_task(prepare_connector())
            try:
                while not startup.done():
                    with self.guard:
                        stopped = run in self.stop_requests
                    if stopped:
                        raise DomainError(ErrorCode.RUN_NOT_ACTIVE, "Stopped during startup.")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Startup exceeded Run deadline.")
                    await asyncio.wait({startup}, timeout=0.1)
                handle = await startup
            finally:
                if not startup.done():
                    startup.cancel()
                    await asyncio.gather(startup, return_exceptions=True)
            with self.guard:
                self.handles[run] = handle
            with self.s._connection(write=True, session_id=sid) as db:
                self.s.authorize_agent(context, sid, db)
                db.execute(
                    "UPDATE backend_runs SET native_session_id=? WHERE id=?",
                    (handle.native_session_id, run),
                )
                db.execute(
                    "UPDATE run_details SET native_turn_id=?,phase='activated' WHERE id=?",
                    (handle.native_turn_id, run),
                )
                db.execute(
                    "UPDATE handoffs SET delivery_status='delivered' WHERE id=?",
                    (handoff["handoff_id"],),
                )
                self.s._append_event(
                    db,
                    session_id=sid,
                    request_id=str(uuid4()),
                    event_type="backend.activated",
                    payload={"run_id": run, "model": rc.model, "capabilities": capabilities},
                    actor_kind="system",
                )
            if generate_placeholder_title:
                await self._generate_and_store_title(connector, sid, run, title_query)
                if self._title_is_placeholder(sid, run):
                    title_watch_task = asyncio.create_task(
                        self._watch_placeholder_title(connector, sid, run, title_query)
                    )
            async for event in connector.stream(handle):
                with self.s._connection() as db:
                    row = self.s._session_row(db, sid)
                    if row["current_run_id"] != run or row["epoch"] != started["epoch"]:
                        return
                    self.s.sessions.authorize_history(db, sid)
                if event.type == "cancelled":
                    self.flush_partial(sid, started, buffers, completed)
                    with self.s._connection(write=True, session_id=sid) as db:
                        db.execute(
                            "UPDATE run_details SET phase='cancelled',remote_stop_unconfirmed=? "
                            "WHERE id=?",
                            (not event.payload.get("confirmed"), run),
                        )
                    self.s.sessions.interrupt(sid, run, "STOPPED_BY_USER")
                    return
                if event.type == "message_delta":
                    mid = event.payload.get("itemId", run)
                    text = event.payload.get("delta", "")
                    buffers[mid] = buffers.get(mid, "") + text
                    # Bound generated output as well as the transient queue.
                    if len(buffers[mid]) > 64000:
                        raise DomainError(
                            ErrorCode.BACKEND_UNAVAILABLE, "Generated response limit exceeded."
                        )
                    with self.guard:
                        self.counter += 1
                        self.deltas.setdefault(sid, deque(maxlen=1000)).append(
                            {
                                "live_seq": self.counter,
                                "run_id": run,
                                "epoch": started["epoch"],
                                "message_id": mid,
                                "chunk_index": self.counter,
                                "text": text,
                            }
                        )
                    continue
                if event.type == "tool_requested" and backend == "native":
                    if not self.record_event(sid, event):
                        return
                    result = await self.execute_native_tool(sid, context, event.payload)
                    await connector.submit_tool_result(handle, event.payload["call_id"], result)
                    self.record_event(
                        sid,
                        BackendEvent(
                            run,
                            started["epoch"],
                            "tool_observed",
                            {
                                "tool": event.payload["name"],
                                "request_id": event.payload["request_id"],
                                "status": "completed" if result["ok"] else "failed",
                            },
                            "observed:" + event.payload["call_id"],
                        ),
                    )
                    continue
                if not self.record_event(sid, event):
                    continue
                if event.type == "message_completed":
                    mid = event.payload["id"]
                    text = event.payload.get("text", "")
                    self.message(sid, started, text, "completed")
                    completed.add(mid)
                    with self.guard:
                        self.counter += 1
                        self.deltas.setdefault(sid, deque(maxlen=1000)).append(
                            {
                                "live_seq": self.counter,
                                "run_id": run,
                                "epoch": started["epoch"],
                                "message_id": mid,
                                "text": "",
                                "status": "completed",
                            }
                        )
                elif event.type == "error":
                    raise DomainError(ErrorCode.BACKEND_UNAVAILABLE, event.payload["message"])
                elif event.type == "run_completed":
                    status = event.payload.get("turn", {}).get("status")
                    if status != "completed":
                        raise DomainError(
                            ErrorCode.BACKEND_UNAVAILABLE, "Backend Turn did not complete."
                        )
                    with self.s._connection(write=True, session_id=sid) as db:
                        self.s.authorize_agent(context, sid, db)
                        if not db.execute(
                            "SELECT 1 FROM messages WHERE run_id=? AND role='assistant' "
                            "AND status='completed' LIMIT 1",
                            (run,),
                        ).fetchone():
                            raise DomainError(
                                ErrorCode.BACKEND_UNAVAILABLE,
                                "Backend completed without a user-visible answer.",
                            )
                        db.execute(
                            "UPDATE backend_runs SET status='completed',updated_at=? WHERE id=?",
                            (self.s._now(), run),
                        )
                        db.execute("UPDATE run_details SET phase='completed' WHERE id=?", (run,))
                        db.execute(
                            "UPDATE turns SET status='completed',updated_at=? WHERE id=?",
                            (self.s._now(), started["turn_id"]),
                        )
                        db.execute(
                            "UPDATE operations SET status='succeeded',phase='completed' WHERE id=?",
                            (started["operation_id"],),
                        )
                        db.execute(
                            "UPDATE sessions SET status='idle',current_run_id=NULL,"
                            "revision=revision+1,updated_at=? WHERE id=?",
                            (self.s._now(), sid),
                        )
                        self.s._append_event(
                            db,
                            session_id=sid,
                            request_id=str(uuid4()),
                            event_type="session.status_changed",
                            payload={"from": "running", "to": "idle", "run_id": run},
                            actor_kind="system",
                        )
                        self.s.sessions.checkpoint_in(db, sid, str(uuid4()))
        except Exception as exc:
            flash_timeout = flash and isinstance(exc, TimeoutError)
            if not isinstance(exc, DomainError) and not flash_timeout:
                logger.exception(
                    "Unhandled backend run failure",
                    extra={"session_id": sid, "run_id": run},
                )
            code = (
                exc.code.value
                if isinstance(exc, DomainError)
                else ErrorCode.TOOL_TIMEOUT.value
                if isinstance(exc, TimeoutError)
                else ErrorCode.BACKEND_UNAVAILABLE.value
            )
            message = (
                f"本轮 Flash 的 {timeout_seconds} 秒累计时间预算已用完。如需继续，请发送新问题。"
                if flash_timeout
                else exc.message
                if isinstance(exc, DomainError)
                else (
                    f"Investigation exceeded the {self.s.settings.run_timeout_seconds} second "
                    "deadline before producing a final answer. Saved Workspace files and "
                    "Evidence were preserved; resume explicitly."
                    if isinstance(exc, TimeoutError)
                    else str(exc)
                    if isinstance(exc, BackendUnavailable)
                    else "Backend interrupted; inspect compatibility/preflight and explicitly "
                    "resume."
                )
            )
            self.flush_partial(sid, started, buffers, completed)
            if flash_timeout:
                self.record_event(
                    sid,
                    BackendEvent(
                        run,
                        started["epoch"],
                        "flash_answer_status",
                        {"status": "incomplete", "reason": message},
                        str(uuid4()),
                    ),
                )
                with suppress(DomainError):
                    self.message(sid, started, message, "partial", include_saved_evidence=True)
            elif isinstance(exc, TimeoutError) and not any(buffers.values()):
                with self.s._connection() as db:
                    evidence_count = db.execute(
                        "SELECT count(*) FROM evidence WHERE session_id=?", (sid,)
                    ).fetchone()[0]
                self.message(
                    sid,
                    started,
                    "调查已达到时间上限, 最终回答未能完成。"
                    f"本轮 Workspace 与 {evidence_count} 条 Evidence 已保存; "
                    "可继续本调查并要求直接总结现有证据。",
                    "partial",
                )
            self.s.sessions.interrupt(sid, run, code)
            if isinstance(exc, TimeoutError) and not any(buffers.values()):
                with self.s._connection() as db:
                    evidence_count = db.execute(
                        "SELECT count(*) FROM evidence WHERE session_id=?", (sid,)
                    ).fetchone()[0]
                self.message(
                    sid,
                    started,
                    "调查已达到时间上限, 最终回答未能完成。"
                    f"本轮 Workspace 与 {evidence_count} 条 Evidence 已保存; "
                    "可继续本调查并要求直接总结现有证据。",
                    "partial",
                )
            self.s.sessions.interrupt(sid, run, code)
            with self.s._connection(write=True, session_id=sid) as db:
                status = (
                    "waiting_for_budget"
                    if code == "READ_BUDGET_EXCEEDED"
                    else ("unknown" if handle is not None else "failed")
                )
                db.execute(
                    "UPDATE operations SET status=?,phase=?,error_json=? WHERE id=?",
                    (
                        status,
                        "context" if status == "waiting_for_budget" else "backend",
                        self.s._json({"code": code, "message": message}),
                        started["operation_id"],
                    ),
                )
                db.execute("UPDATE run_details SET phase=? WHERE id=?", (status, run))
        finally:
            if title_watch_task is not None and not title_watch_task.done():
                title_watch_task.cancel()
                await asyncio.gather(title_watch_task, return_exceptions=True)
            self.s.credentials.revoke(run)
            if handle:
                await connector.close(handle)
            with self.guard:
                self.handles.pop(run, None)
                self.stop_requests.discard(run)
                self.deltas.pop(sid, None)
            with self.s._connection(write=True, session_id=sid) as db:
                db.execute(
                    (
                        "UPDATE operations SET status='succeeded',phase='stopped' WHERE "
                        "scope_id=? AND kind='stop' AND status='running'"
                    ),
                    (sid,),
                )

    async def _generate_title_candidate(self, connector: Any, sid: str, query: str) -> str | None:
        """Generate the first-turn title alongside the answer without affecting the Run."""
        summarize = getattr(connector, "summarize_title", None)
        if not callable(summarize):
            return None
        try:
            title = await asyncio.wait_for(
                summarize(query), timeout=self.s.settings.title_generation_timeout_seconds
            )
        except Exception:
            logger.warning(
                "Session title generation failed",
                extra={"session_id": sid},
                exc_info=True,
            )
            return None
        if not isinstance(title, str):
            return None
        title = re.sub(r"\s+", " ", title).strip()[:20]
        return title or None

    async def _generate_and_store_title(
        self, connector: Any, sid: str, run_id: str, query: str
    ) -> bool:
        """Persist the first-turn title before the answer stream begins."""
        title = await self._generate_title_candidate(connector, sid, query)
        return bool(title and self._store_generated_title(sid, run_id, title))

    def _title_is_placeholder(self, sid: str, run_id: str) -> bool:
        with self.s._connection() as db:
            session = self.s._session_row(db, sid)
            return bool(
                session["title"] == "新的研究"
                and session["status"] == "running"
                and session["current_run_id"] == run_id
            )

    async def _watch_placeholder_title(
        self, connector: Any, sid: str, run_id: str, query: str
    ) -> None:
        """Retry title generation periodically until the placeholder changes or the Run ends."""
        while True:
            await asyncio.sleep(self.s.settings.title_retry_interval_seconds)
            if not self._title_is_placeholder(sid, run_id):
                return
            if await self._generate_and_store_title(connector, sid, run_id, query):
                return
            if not self._title_is_placeholder(sid, run_id):
                return

    def _store_generated_title(self, sid: str, run_id: str, title: str) -> bool:
        """Persist a title during its first Run unless the placeholder was edited meanwhile."""
        with self.s._session_lock(sid), self.s._connection(write=True, session_id=sid) as db:
            session = self.s._session_row(db, sid)
            if (
                session["title"] != "新的研究"
                or session["status"] not in {"running", "idle"}
                or session["current_run_id"] not in {run_id, None}
            ):
                return False
            now = self.s._now()
            db.execute(
                "UPDATE sessions SET title=?,revision=revision+1,updated_at=? WHERE id=?",
                (title, now, sid),
            )
            self.s._append_event(
                db,
                session_id=sid,
                request_id=str(uuid4()),
                event_type="session.title_changed",
                payload={
                    "title": title,
                    "before_revision": session["revision"],
                    "after_revision": session["revision"] + 1,
                },
                actor_kind="system",
            )
            if session["status"] == "idle":
                self.s.sessions.checkpoint_in(db, sid, str(uuid4()))
            return True

    async def execute_native_tool(
        self, sid: str, context: CallContext, call: dict[str, Any]
    ) -> dict[str, Any]:
        rid = call["request_id"]
        spec = next(
            (item for item in ToolRegistry.implemented() if item.mcp_name == call["name"]), None
        )
        try:
            allowed = (
                spec is not None and (
                    spec.name in FLASH_TOOLS
                    if context.principal_id.startswith("flash:")
                    else spec.mcp_name in NATIVE_TOOLS
                )
            )
            if spec is None or not allowed:
                raise DomainError(ErrorCode.PERMISSION_DENIED, "Tool is unavailable.")
            result = await asyncio.to_thread(
                self.s.dispatch_tool,
                sid,
                request_id=rid,
                tool=spec.name,
                arguments=call["arguments"],
                actor_kind="agent",
                principal_id=context.principal_id,
                call_context=context,
            )
            data = ToolRegistry.output_models[spec.name].model_validate(result.data)
            revisions = {
                "session": result.session_revision,
                "workspace": result.workspace_revision,
            }
            return {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "data": data.model_dump(mode="json"),
                "meta": {
                    "request_id": rid,
                    "revisions": revisions,
                    "revision_refs": {
                        scope: {"session_id": sid, "scope": scope, "revision": revision}
                        for scope, revision in revisions.items()
                    },
                    "returned_chars": result.returned_chars,
                    "charged_chars": result.charged_chars,
                    "replayed": result.replayed,
                    "through_seq": result.through_seq,
                },
                "error": None,
            }
        except DomainError as exc:
            return {
                "schema_version": SCHEMA_VERSION,
                "ok": False,
                "data": None,
                "meta": {"request_id": rid},
                "error": {
                    "code": exc.code.value,
                    "message": exc.message,
                    "retryable": exc.retryable,
                    "details": {
                        key: val for key, val in exc.details.items() if key != "request_id"
                    },
                },
            }

    def record_event(self, sid: str, event: BackendEvent) -> bool:
        with self.s._connection(write=True, session_id=sid) as db:
            row = self.s._session_row(db, sid)
            if row["current_run_id"] != event.run_id or row["epoch"] != event.epoch:
                return False
            changed = db.execute(
                "INSERT OR IGNORE INTO backend_events VALUES (?,?,?,?,?)",
                (str(uuid4()), sid, event.run_id, event.native_event_id, event.type),
            ).rowcount
            if not changed:
                return False
            observed = (
                dict(event.payload)
                if event.type in {
                    "tool_observed",
                    "model_request_completed",
                    "flash_tool_rejected",
                    "flash_answer_status",
                }
                else {}
            )
            if event.type == "tool_observed":
                call = db.execute(
                    "SELECT id,tool FROM tool_calls WHERE session_id=? AND run_id=? "
                    "AND request_id=?",
                    (sid, event.run_id, observed.get("request_id")),
                ).fetchone()
                matched = call is not None and call["tool"].replace(".", "_") == observed.get(
                    "tool"
                )
                observed["tool_call_id"] = call["id"] if matched else None
                observed["association"] = "matched" if matched else "unmatched"
            if event.type == "usage":
                if "finish_reason" in event.payload:
                    observed["finish_reason"] = event.payload["finish_reason"]
                usage = event.payload.get("tokenUsage", {})
                total = usage.get("total", {})
                db.execute(
                    "UPDATE run_details SET usage_json=? WHERE id=?",
                    (
                        self.s._json(
                            {
                                "semantics": "cumulative",
                                "reported": usage,
                                "cost": None,
                                "input_tokens": total.get("inputTokens"),
                                "output_tokens": total.get("outputTokens"),
                                "total_tokens": total.get("totalTokens"),
                            }
                        ),
                        event.run_id,
                    ),
                )
            self.s._append_event(
                db,
                session_id=sid,
                request_id=str(uuid4()),
                event_type="backend." + event.type,
                payload={
                    "run_id": event.run_id,
                    "native_event_id": event.native_event_id,
                    **observed,
                },
                actor_kind="system",
            )
            return True

    def message(
        self, sid: str, started: dict[str, Any], text: str, status: str, *,
        include_saved_evidence: bool = False,
    ) -> None:
        # Some Responses providers emit an empty message before a function call.
        # It carries no user content and must not invalidate the revision the
        # model just obtained for the following evidence mutation.
        if not text.strip():
            return
        with self.s._connection(write=True, session_id=sid) as db:
            session = self.s._session_row(db, sid)
            if (
                session["current_run_id"] != started["run_id"]
                or session["epoch"] != started["epoch"]
            ):
                return
            self.s.sessions.authorize_history(db, sid)
            dependencies: dict[str, Any] = {}
            if started.get("mode") == "flash":
                evidence = self.s.flash.committed_in(db, sid, started["turn_id"])
                known = {item["id"] for item in evidence}
                if include_saved_evidence:
                    text = incomplete_answer(evidence, text)
                elif known:
                    text = grounded_answer(text, evidence)
                elif CITATION.search(text):
                    text = "本轮检索所得证据的原文版本已不可用，无法提供有据可查的回答。"
                receipt_rows = db.execute(
                    "SELECT r.content_dependencies_json FROM read_receipts r "
                    "JOIN backend_runs br ON br.id=r.run_id "
                    "WHERE r.session_id=? AND br.mode='flash' AND br.turn_id=?",
                    (sid, started["turn_id"]),
                )
            else:
                known = {
                    row[0]
                    for row in db.execute("SELECT id FROM evidence WHERE session_id=?", (sid,))
                }
                receipt_rows = db.execute(
                    "SELECT content_dependencies_json FROM read_receipts WHERE session_id=?", (sid,)
                )
            for row in receipt_rows:
                for dep in json.loads(row[0]):
                    dependencies[self.s._json(dep)] = dep
            evidence_ids = [
                e for e in re.findall(r"\[evidence:([a-f0-9-]{36})\]", text) if e in known
            ]
            text = re.sub(
                r"\[evidence:([a-f0-9-]{36})\]",
                lambda m: m[0] if m[1] in known else "[unverified citation]",
                text,
            )
            self.s.sessions._message(
                db,
                sid,
                started["run_id"],
                started["turn_id"],
                "assistant",
                text,
                str(uuid4()),
                list(dependencies.values()),
                evidence_ids,
                status=status,
            )
            db.execute("UPDATE sessions SET revision=revision+1 WHERE id=?", (sid,))

    def flush_partial(
        self, sid: str, started: dict[str, Any], buffers: dict[str, str], completed: set[str]
    ) -> None:
        for mid, text in buffers.items():
            if mid not in completed and text:
                with suppress(DomainError):
                    self.message(sid, started, text, "partial")
