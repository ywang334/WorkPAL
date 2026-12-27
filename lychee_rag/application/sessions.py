"""Persistent local turns, checkpoint/replay and interrupted-run recovery."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from lychee_rag.connectors.codex import CAPABILITIES as CODEX_CAPABILITIES
from lychee_rag.connectors.native import CAPABILITIES as NATIVE_CAPABILITIES
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.canonical import canonical_hash, canonical_json
from lychee_rag.contracts.tools import FLASH_SEARCH
from lychee_rag.domain.errors import DomainError
from lychee_rag.intent import IntentRouter
from lychee_rag.retrieval.rg_search import match_excerpt
from lychee_rag.storage import connect_database, journal
from lychee_rag.storage.blob_gc import collect_blobs

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService


class SessionManager:
    def __init__(self, service: LycheeService) -> None:
        self.s = service
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="lychee-mock")
        self.scheduled: set[str] = set()
        self.guard = threading.Lock()
        self._gc_running = False
        self._gc_requested = False
        self._gc_future: Future[None] | None = None

    def schedule_blob_collection(self) -> None:
        """Coalesce deletion cleanup on the existing worker pool, after commit."""
        with self.guard:
            self._gc_requested = True
            if self._gc_running:
                return
            self._gc_running = True
            try:
                self._gc_future = self.pool.submit(self._collect_blobs)
            except RuntimeError:  # Service shutdown must not fail an already committed delete.
                self._gc_running = False

    def _collect_blobs(self) -> None:
        while True:
            with self.guard:
                self._gc_requested = False
            try:
                with closing(connect_database(self.s.settings.database_path)) as db:
                    collect_blobs(db, apply=True)
            except (ValueError, sqlite3.Error):
                logging.getLogger(__name__).exception("Unused content collection deferred")
            with self.guard:
                if not self._gc_requested:
                    self._gc_running = False
                    return

    def assert_writable(
        self, sid: str, *, run_id: str | None = None, epoch: int | None = None
    ) -> None:
        if sid in self.s.read_only_errors:
            raise DomainError(ErrorCode.INVALID_STATE, self.s.read_only_errors[sid])
        with self.s._connection() as db:
            row = self.s._session_row(db, sid)
            policy = db.execute(
                "SELECT policy FROM dataset_sessions WHERE session_id=?", (sid,)
            ).fetchone()
            if policy and policy[0] != "restored":
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    "Imported Session requires Source mapping or is read-only.",
                )
            if row["status"] in ("archived", "switching"):
                raise DomainError(ErrorCode.INVALID_STATE, "Session does not accept writes.")
            if run_id is not None and (
                row["current_run_id"] != run_id
                or row["epoch"] != epoch
                or row["status"] != "running"
            ):
                raise DomainError(ErrorCode.RUN_NOT_ACTIVE, "Run is no longer active.")

    def authorize_history(self, db: sqlite3.Connection, sid: str) -> None:
        self.s._session_row(db, sid)
        sources: set[str] = set()
        for row in db.execute(
            "SELECT content_dependencies_json FROM read_receipts WHERE session_id=?", (sid,)
        ):
            sources.update(d["source_id"] for d in json.loads(row[0]))
        for row in db.execute(
            "SELECT content_blocks_json FROM messages WHERE session_id=?", (sid,)
        ):
            for block in json.loads(row[0]):
                if block.get("dependencies") is None:
                    raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown history dependencies.")
                sources.update(d["source_id"] for d in block["dependencies"])
        for row in db.execute(
            "SELECT payload_json FROM events WHERE session_id=? AND type='session.forked'", (sid,)
        ):
            sources.update(
                d["source_id"] for d in json.loads(row[0]).get("content_dependencies", [])
            )
        for row in db.execute(
            "SELECT b.bytes FROM evidence e JOIN content_blobs b ON b.id=e.quote_ref "
            "WHERE e.session_id=?",
            (sid,),
        ):
            data = json.loads(row[0])
            if data.get("dependencies") is None:
                raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown evidence dependencies.")
            sources.update(d["source_id"] for d in data["dependencies"])
        for source in sources:
            self.s._assert_source_in_session_project(db, sid, source)

    def current_run_in(self, db: sqlite3.Connection, sid: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT br.*,rd.phase,rd.native_turn_id,rd.usage_json,rd.remote_stop_unconfirmed "
            "FROM backend_runs br LEFT JOIN run_details rd ON rd.id=br.id JOIN sessions s "
            "ON s.current_run_id=br.id WHERE s.id=?",
            (sid,),
        ).fetchone()
        return dict(row) if row else None

    def messages_in(
        self, db: sqlite3.Connection, sid: str, *, after_seq: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        self.authorize_history(db, sid)
        rows = db.execute(
            "SELECT m.*,COALESCE(br.mode,'agent') AS mode FROM messages m "
            "LEFT JOIN backend_runs br ON br.id=m.run_id WHERE m.session_id=? "
            "AND COALESCE(m.completed_seq,0)>? ORDER BY m.completed_seq,m.id LIMIT ?",
            (sid, after_seq, limit + 1),
        ).fetchall()
        messages: list[dict[str, Any]] = []
        size = 0
        for row in rows[:limit]:
            value = {
                k: row[k]
                for k in (
                    "id",
                    "session_id",
                    "run_id",
                    "turn_id",
                    "role",
                    "status",
                    "mode",
                    "created_at",
                    "completed_seq",
                )
            }
            value["content_blocks"] = json.loads(row["content_blocks_json"])
            size += len(self.s._json(value).encode())
            if messages and size > 120_000:
                break
            messages.append(value)
        more = len(rows) > len(messages)
        return {
            "messages": messages,
            "next_after_seq": messages[-1]["completed_seq"] if more and messages else None,
        }

    def messages(self, sid: str, after_seq: int, limit: int) -> dict[str, Any]:
        with self.s._connection() as db:
            return self.messages_in(db, sid, after_seq=after_seq, limit=limit)

    def events(self, sid: str, after_seq: int, limit: int = 100) -> dict[str, Any]:
        with self.s._connection() as db:
            self.authorize_history(db, sid)
            through = self.s._next_event_seq(db, sid) - 1
            if after_seq < 0 or after_seq > through:
                raise DomainError(ErrorCode.CURSOR_INVALID, "Event cursor is outside this Session.")
            rows = db.execute(
                "SELECT * FROM events WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?",
                (sid, after_seq, limit),
            ).fetchall()
            usage_by_run = {
                str(row["id"]): json.loads(row["usage_json"])
                for row in db.execute(
                    "SELECT id,usage_json FROM run_details WHERE session_id=?",
                    (sid,),
                )
                if row["usage_json"]
            }
            parsed = [(row, json.loads(row["payload_json"])) for row in rows]
            tool_call_ids = {
                str(payload["tool_call_id"])
                for _, payload in parsed
                if isinstance(payload.get("tool_call_id"), str)
            }
            tool_calls = {}
            if tool_call_ids:
                placeholders = ",".join("?" for _ in tool_call_ids)
                tool_calls = {
                    str(call["id"]): call
                    for call in db.execute(
                        f"SELECT id,tool,result_ref FROM tool_calls WHERE id IN ({placeholders})",
                        tuple(sorted(tool_call_ids)),
                    )
                }
            events = []
            for row, payload in parsed:
                run_id = row["run_id"]
                if row["type"] == "backend.usage" and run_id in usage_by_run:
                    payload["usage"] = usage_by_run[str(run_id)]
                tool_call = tool_calls.get(str(payload.get("tool_call_id")))
                if tool_call is not None:
                    payload["tool"] = tool_call["tool"]
                    if row["type"] == "tool.completed" and tool_call["result_ref"]:
                        result = self.s._load_blob(db, tool_call["result_ref"])
                        derived_trace = self._tool_trace_details(
                            db,
                            sid,
                            str(tool_call["tool"]),
                            result,
                            request_id=str(row["request_id"]),
                        )
                        recorded_trace = payload.get("trace")
                        if tool_call["tool"] == "workspace.rg" and isinstance(recorded_trace, dict):
                            recorded_trace.pop("hits", None)
                            recorded_trace.pop("hits_truncated", None)
                        payload["trace"] = {
                            **derived_trace,
                            **(recorded_trace if isinstance(recorded_trace, dict) else {}),
                        }
                        if tool_call["tool"] == "workspace.search":
                            # Rebuild old truncated excerpts without rewriting recorded events.
                            excerpts = {
                                hit["receipt_id"]: hit for hit in derived_trace["hits"]
                                if isinstance(hit.get("receipt_id"), str)
                            }
                            for hit in payload["trace"].get("hits", []):
                                if isinstance(hit, dict) and isinstance(hit.get("receipt_id"), str):
                                    excerpt = excerpts.get(hit["receipt_id"])
                                    if excerpt is not None:
                                        hit.update(
                                            text=excerpt["text"], match_spans=excerpt["match_spans"]
                                        )
                events.append(
                    {
                        **{
                            k: row[k]
                            for k in (
                                "event_id",
                                "schema_version",
                                "session_id",
                                "seq",
                                "run_id",
                                "epoch",
                                "request_id",
                                "type",
                                "created_at",
                            )
                        },
                        "actor": json.loads(row["actor_json"]),
                        "payload": payload,
                    }
                )
            return {
                "events": events,
                "through_seq": through,
                "next_after_seq": events[-1]["seq"] if events else after_seq,
            }

    @staticmethod
    def _budget_pair(budget: dict[str, Any], used: str, maximum: str) -> dict[str, int] | None:
        if not isinstance(budget.get(used), int) or not isinstance(budget.get(maximum), int):
            return None
        return {"used": int(budget[used]), "max": int(budget[maximum])}

    @staticmethod
    def _search_admission_trace(
        db: sqlite3.Connection, sid: str, request_id: str, result: dict[str, Any]
    ) -> dict[str, int]:
        candidates = result.get("candidates")
        if not isinstance(candidates, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("admitted"), bool)
            or (item["admitted"] and not isinstance(item.get("workspace_item_id"), str))
            for item in candidates
        ):
            return {}
        admitted = {item["workspace_item_id"] for item in candidates if item["admitted"]}
        if len(admitted) != sum(item["admitted"] for item in candidates):
            return {}
        added = {
            row[0]
            for row in db.execute(
                "SELECT json_extract(payload_json,'$.item.id') FROM events "
                "WHERE session_id=? AND request_id=? AND type='workspace.item_added'",
                (sid, request_id),
            )
        }
        if added - admitted:
            return {}
        return {
            "new_file_count": len(added),
            "existing_file_count": len(admitted - added),
            "not_admitted_file_count": len(candidates) - len(admitted),
            "image_not_admitted_count": sum(
                not item["admitted"]
                and isinstance(item.get("file"), dict)
                and str(item["file"].get("media_type", "")).startswith("image/")
                for item in candidates
            ),
        }

    def _tool_trace_details(
        self,
        db: sqlite3.Connection,
        sid: str,
        tool: str,
        result: dict[str, Any],
        *,
        request_id: str,
    ) -> dict[str, Any]:
        if tool in {"source.inventory", "source.directory_stats", "workspace.scope"}:
            return {
                "directory_path": result.get("path"),
                "total_files": result.get("total_files"),
                "scan_complete": result.get("scan_complete"),
            }
        if tool in {
            "source.tree",
            "source.list",
            "workspace.tree",
            "session.list",
            "evidence.list",
        }:
            listed = result.get("entries", result.get("sessions", result.get("evidence")))
            return {
                "listed_item_count": len(listed) if isinstance(listed, list) else None,
                "has_more": result.get("next_cursor") is not None,
            }
        if tool == "source.index_status":
            return {
                f"{kind}_status": index_state.get("status")
                for kind in ("sparse", "dense")
                if isinstance(index_state := result.get(kind), dict)
            }
        if tool in {"workspace.add", "workspace.remove"}:
            return {
                f"{key}_item_count": len(changed_items)
                for key in ("added", "removed", "unchanged")
                if isinstance(changed_items := result.get(key), list)
            }
        if tool in {"workspace.read", "workspace.read_many"}:
            raw_reads = result.get("reads") if tool == "workspace.read_many" else [result]
            reads = raw_reads if isinstance(raw_reads, list) else []
            trace_reads: list[dict[str, Any]] = []
            for read in reads:
                if not isinstance(read, dict):
                    continue
                item_id = read.get("item_id")
                item = (
                    db.execute(
                        """SELECT f.relative_path FROM workspace_items wi
                        LEFT JOIN files f ON f.id=wi.file_id
                        WHERE wi.id=? AND wi.workspace_id=(
                            SELECT id FROM workspaces WHERE session_id=?
                        )""",
                        (item_id, sid),
                    ).fetchone()
                    if isinstance(item_id, str)
                    else None
                )
                trace_reads.append(
                    {
                        "relative_path": item["relative_path"] if item is not None else None,
                        "locator": read.get("actual_locator"),
                        "returned_chars": len(read.get("text", "")),
                        "eof": read.get("eof"),
                        "truncated": bool(read.get("truncated", False)),
                    }
                )
            if tool == "workspace.read_many":
                return {
                    "read_count": len(trace_reads),
                    "returned_chars": result.get("returned_chars", 0),
                    "reads": trace_reads,
                }
            item_id = result.get("item_id")
            item = (
                db.execute(
                    """SELECT f.relative_path FROM workspace_items wi
                    LEFT JOIN files f ON f.id=wi.file_id
                    WHERE wi.id=? AND wi.workspace_id=(
                        SELECT id FROM workspaces WHERE session_id=?
                    )""",
                    (item_id, sid),
                ).fetchone()
                if isinstance(item_id, str)
                else None
            )
            return {
                "relative_path": item["relative_path"] if item is not None else None,
                "locator": result.get("actual_locator"),
                "returned_chars": result.get("returned_chars", 0),
                "charged_chars": result.get("charged_chars", 0),
                "eof": result.get("eof"),
                "truncated": bool(result.get("truncated", False)),
            }
        if tool in {"workspace.rg", "workspace.search", FLASH_SEARCH}:
            raw_hits = result.get("hits")
            hits: list[Any] = raw_hits if isinstance(raw_hits, list) else []
            trace_hits: list[dict[str, Any]] = []
            full_search_hits = tool in {"workspace.rg", FLASH_SEARCH}
            for raw_hit in hits if full_search_hits else hits[:20]:
                if not isinstance(raw_hit, dict):
                    continue
                text = raw_hit.get("text")
                text = text if isinstance(text, str) else ""
                if full_search_hits:
                    snippet = text if tool == FLASH_SEARCH else text.rstrip()
                    spans = raw_hit.get("match_spans")
                else:
                    snippet, spans = match_excerpt(text, raw_hit.get("match_spans"))
                trace_hits.append(
                    {
                        "item_id": raw_hit.get("item_id"),
                        "relative_path": raw_hit.get("relative_path"),
                        "resource_ref": raw_hit.get("resource_ref"),
                        "locator": raw_hit.get("locator"),
                        "match_spans": spans,
                        "receipt_id": raw_hit.get("receipt_id"),
                        "text": snippet,
                        **({"method": raw_hit["method"]} if "method" in raw_hit else {}),
                    }
                )
            searched_items = result.get("searched_items")
            return {
                "query": result.get("query"),
                "hit_count": len(hits),
                **(
                    {
                        "method": result.get("method"),
                        "fallback_reason": result.get("fallback_reason"),
                        "incomplete_sources": result.get("incomplete_sources", []),
                        "skipped_items": result.get("skipped_items", []),
                        "truncated": result.get("truncated", False),
                    }
                    if tool == FLASH_SEARCH
                    else {
                        "searched_item_count": len(searched_items)
                        if isinstance(searched_items, list)
                        else 0
                    }
                ),
                "returned_chars": result.get("returned_chars", result.get("charged_chars", 0)),
                "incomplete": bool(result.get("incomplete", False)),
                "hits": trace_hits,
                "hits_truncated": len(hits) > len(trace_hits),
            }
        if tool in {"source.search_name", "source.search_path"}:
            return {
                **self.s.source_search_trace_details(
                    result, request_id, search_name=tool == "source.search_name"
                ),
                **self._search_admission_trace(db, sid, request_id, result),
            }
        if tool in {"source.sparse_search", "source.dense_search"}:
            raw_candidates = result.get("candidates")
            candidates: list[Any] = raw_candidates if isinstance(raw_candidates, list) else []
            query: str | None = None
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                discoveries = candidate.get("discoveries")
                if not isinstance(discoveries, list):
                    continue
                for discovery in discoveries:
                    if not isinstance(discovery, dict) or discovery.get("request_id") != request_id:
                        continue
                    if query is None and isinstance(discovery.get("query"), str):
                        query = discovery["query"]
                    break
            return {
                "query": query,
                "result_count": len(candidates),
                "generation": result.get("generation"),
                "score_kind": result.get("score_kind"),
                **self._search_admission_trace(db, sid, request_id, result),
            }
        if tool == "workspace.list":
            raw_items = result.get("items")
            items: list[Any] = raw_items if isinstance(raw_items, list) else []
            workspace = db.execute(
                "SELECT id,file_capacity FROM workspaces WHERE session_id=?", (sid,)
            ).fetchone()
            active_files = (
                db.execute(
                    "SELECT COUNT(*) FROM workspace_items "
                    "WHERE workspace_id=? AND removed_at IS NULL AND resource_type='file'",
                    (workspace["id"],),
                ).fetchone()[0]
                if workspace is not None
                else 0
            )
            trace_items = []
            for raw_item in items[:20]:
                if not isinstance(raw_item, dict):
                    continue
                actor = raw_item.get("actor")
                trace_items.append(
                    {
                        "relative_path": raw_item.get("relative_path"),
                        "resource_type": raw_item.get("resource_type"),
                        "actor": actor.get("kind") if isinstance(actor, dict) else None,
                        "version_state": raw_item.get("version_state"),
                    }
                )
            return {
                "listed_item_count": len(items),
                "active_file_count": int(active_files),
                "file_capacity": workspace["file_capacity"] if workspace is not None else None,
                "items": trace_items,
                "items_truncated": len(items) > len(trace_items),
                "has_more": result.get("next_cursor") is not None,
            }
        if tool in {"evidence.commit", "evidence.commit_many"}:
            raw_evidence = result.get("evidence")
            evidence_items = raw_evidence if isinstance(raw_evidence, list) else [raw_evidence]
            trace_evidence: list[dict[str, Any]] = []
            for evidence in evidence_items:
                if not isinstance(evidence, dict):
                    continue
                evidence_id = evidence.get("id")
                row = (
                    db.execute(
                        "SELECT claim FROM evidence WHERE id=? AND session_id=?",
                        (evidence_id, sid),
                    ).fetchone()
                    if isinstance(evidence_id, str)
                    else None
                )
                trace_evidence.append(
                    {
                        "evidence_id": evidence_id,
                        "relative_path": evidence.get("relative_path"),
                        "locator": evidence.get("locator"),
                        "claim": row["claim"] if row is not None else None,
                        "version_state": evidence.get("version_state"),
                        "support_status": evidence.get("support_status"),
                    }
                )
            if tool == "evidence.commit_many":
                return {
                    "committed_evidence_count": len(trace_evidence),
                    "evidence_items": trace_evidence,
                }
            if not trace_evidence:
                return {}
            return trace_evidence[0]
        if tool == "evidence.verify":
            raw_results = result.get("results")
            results: list[Any] = raw_results if isinstance(raw_results, list) else []
            states: dict[str, int] = {}
            for item in results:
                if isinstance(item, dict) and isinstance(item.get("version_state"), str):
                    state = str(item["version_state"])
                    states[state] = states.get(state, 0) + 1
            return {"evidence_count": len(results), "version_states": states}
        if tool == "workspace.status":
            raw_budget = result.get("budget")
            budget: dict[str, Any] = raw_budget if isinstance(raw_budget, dict) else {}
            return {
                "workspace_revision": result.get("workspace_revision"),
                "read": self._budget_pair(budget, "read_chars_used", "max_read_chars"),
                "tool_calls": self._budget_pair(budget, "tool_calls_used", "max_tool_calls"),
                "retrieval_calls": self._budget_pair(
                    budget, "retrieval_calls_used", "max_retrieval_calls"
                ),
                "file_capacity": budget.get("file_capacity"),
                "active_file_count": result.get("active_file_count"),
                "remaining_file_capacity": result.get("remaining_file_capacity"),
            }
        return {}

    def checkpoint_in(self, db: sqlite3.Connection, sid: str, request_id: str) -> dict[str, Any]:
        state = journal.capture(db, sid)
        self.s._record_state(db, sid, state)
        through = self.s._next_event_seq(db, sid) - 1
        cp_id = str(uuid4())
        digest = canonical_hash(state)
        db.execute(
            "INSERT INTO checkpoints(id,session_id,through_seq,schema_version,"
            "core_state_json,core_hash,created_at) VALUES (?,?,?,1,?,?,?)",
            (cp_id, sid, through, canonical_json(state), digest, self.s._now()),
        )
        result = {"checkpoint_id": cp_id, "through_seq": through, "core_hash": digest}
        self.s._append_event(
            db,
            session_id=sid,
            request_id=request_id,
            event_type="checkpoint.created",
            payload={**result, "state_schema_version": 1},
            actor_kind="system",
        )
        return result

    def checkpoints(self, sid: str, limit: int = 100) -> dict[str, Any]:
        with self.s._connection() as db:
            self.authorize_history(db, sid)
            rows = db.execute(
                "SELECT id,through_seq,core_hash,created_at FROM checkpoints "
                "WHERE session_id=? ORDER BY through_seq DESC LIMIT ?",
                (sid, limit),
            )
            return {"checkpoints": [dict(r) for r in rows]}

    def replay(self, sid: str, through: int | None = None) -> dict[str, Any]:
        with self.s._connection() as db:
            self.authorize_history(db, sid)
            try:
                result = journal.reconstruct(db, sid, through)
            except (ValueError, KeyError, TypeError) as exc:
                raise DomainError(
                    ErrorCode.INVALID_STATE, "History cannot be safely reconstructed."
                ) from exc
            state = result["core_state"]
            # Human-only view. The raw core contains receipts/results and is never an Agent tool.
            return {
                **result,
                "read_only": True,
                "session": state["tables"]["sessions"][0],
                "messages": [
                    {**m, "content_blocks": json.loads(m["content_blocks_json"])}
                    for m in state["tables"]["messages"]
                ],
                "workspace_items": state["tables"]["workspace_items"],
                "directory_scopes": self.s.inventory.scope_views(state["tables"]["candidates"]),
                "evidence": state["tables"]["evidence"],
            }

    def _cached(
        self, db: sqlite3.Connection, sid: str, rid: str, operation: str, args: dict[str, Any]
    ) -> tuple[str, dict[str, Any] | None]:
        digest = canonical_hash({"operation": operation, "args": args})
        row = db.execute(
            "SELECT * FROM idempotency_keys WHERE principal_id='local-human' "
            "AND scope_kind='session' AND scope_id=? AND request_id=?",
            (sid, rid),
        ).fetchone()
        if row:
            if row["request_hash"] != digest:
                raise DomainError(ErrorCode.IDEMPOTENCY_CONFLICT, "Request ID already used.")
            self.authorize_history(db, sid)
            return digest, self.s._load_blob(db, row["result_ref"])
        return digest, None

    def _cache(
        self, db: sqlite3.Connection, sid: str, rid: str, digest: str, result: dict[str, Any]
    ) -> None:
        db.execute(
            "INSERT INTO idempotency_keys(principal_id,scope_kind,scope_id,request_id,"
            "request_hash,status,result_ref,created_at,completed_at) "
            "VALUES ('local-human','session',?,?,?,'completed',?,?,?)",
            (sid, rid, digest, self.s._store_blob(db, result), self.s._now(), self.s._now()),
        )

    def _message(
        self,
        db: sqlite3.Connection,
        sid: str,
        run: str,
        turn: str,
        role: str,
        text: str,
        rid: str,
        dependencies: list[dict[str, Any]],
        evidence_ids: list[str] | None = None,
        status: str = "completed",
    ) -> str:
        mid = str(uuid4())
        backend = db.execute(
            "SELECT connector,model,native_session_id FROM backend_runs WHERE id=?", (run,)
        ).fetchone()
        detail = db.execute("SELECT native_turn_id FROM run_details WHERE id=?", (run,)).fetchone()
        blocks = [
            {
                "type": "text",
                "text": text,
                "dependencies": dependencies,
                "provenance": {
                    "backend": backend["connector"],
                    "model": backend["model"],
                    "native_thread_id": backend["native_session_id"],
                    "native_turn_id": detail[0] if detail else None,
                    "evidence_ids": evidence_ids or [],
                },
            }
        ]
        ref = self.s._store_blob(db, {"content_blocks": blocks})
        seq = self.s._next_event_seq(db, sid)
        db.execute(
            "INSERT INTO messages(id,session_id,run_id,turn_id,role,content_ref,"
            "content_blocks_json,status,created_at,completed_seq) VALUES"
            " (?,?,?,?,?,?,?,?,?,?)",
            (mid, sid, run, turn, role, ref, self.s._json(blocks), status, self.s._now(), seq),
        )
        self.s._append_event(
            db,
            session_id=sid,
            request_id=rid,
            event_type="message.completed" if status == "completed" else "message.interrupted",
            payload={
                "message_id": mid,
                "role": role,
                "run_id": run,
                "turn_id": turn,
                "content_ref": ref,
                "content_dependencies": dependencies,
            },
            actor_kind="human" if role == "user" else "agent",
        )
        return mid

    def start(
        self,
        sid: str,
        *,
        request_id: str,
        expected_revision: int,
        content: str | None = None,
        resume: bool = False,
        mode: str = "agent",
    ) -> dict[str, Any]:
        self.assert_writable(sid)
        with self.s._session_lock(sid), self.s._connection(write=True, session_id=sid) as db:
            digest, cached = self._cached(
                db,
                sid,
                request_id,
                "resume" if resume else "message",
                {
                    "expected_revision": expected_revision, "content": content,
                    **({"mode": "flash"} if not resume and mode == "flash" else {}),
                },
            )
            if cached:
                return cached
            session = self.s._session_row(db, sid)
            resumed_from_run_id = None
            if resume and session["status"] == "running":
                return {"run_id": session["current_run_id"], "already_running": True}
            if session["revision"] != expected_revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Session revision has changed.")
            if session["status"] == "running":
                raise DomainError(ErrorCode.RUN_BUSY, "A turn is already running.")
            if resume:
                previous = db.execute(
                    "SELECT * FROM turns WHERE session_id=? AND status IN "
                    "('interrupted','failed') ORDER BY created_at DESC LIMIT 1",
                    (sid,),
                ).fetchone()
                if previous is None:
                    raise DomainError(
                        ErrorCode.INVALID_STATE, "No interrupted turn; send a new message."
                    )
                user = db.execute(
                    "SELECT * FROM messages WHERE id=?", (previous["user_message_id"],)
                ).fetchone()
                self.authorize_history(db, sid)
                content = json.loads(user["content_blocks_json"])[0]["text"]
                user_id, turn = user["id"], previous["id"]
                resumed_from_run_id = previous["run_id"]
                prior_run = db.execute(
                    "SELECT mode FROM backend_runs WHERE id=?", (resumed_from_run_id,)
                ).fetchone()
                mode = prior_run["mode"] if prior_run else "agent"
                if mode == "agent" and session["default_connector"] == "mock":
                    self.charge_history(db, sid, len(content))
            else:
                user_id, turn = "", str(uuid4())
            if not content or not content.strip():
                raise DomainError(ErrorCode.INVALID_ARGUMENT, "Message cannot be empty.")
            if not db.execute(
                "SELECT 1 FROM sources WHERE project_id=? AND access_enabled=1",
                (session["project_id"],),
            ).fetchone():
                raise DomainError(
                    ErrorCode.RESOURCE_NOT_FOUND, "Register an accessible Source first."
                )
            run, op = str(uuid4()), str(uuid4())
            epoch = session["epoch"] + 1
            now = self.s._now()
            backend = "native" if mode == "flash" else session["default_connector"]
            db.execute(
                "INSERT INTO"
                " backend_runs(id,session_id,connector,epoch,status,"
                "capabilities_json,created_at,updated_at,mode,turn_id) "
                "VALUES (?,?,?,?,'running',?,?,?,?,?)",
                (
                    run,
                    sid,
                    backend,
                    epoch,
                    self.s._json(
                        {"tool_execution_mode": "dispatcher", "isolation_level": "mock"}
                        if backend == "mock"
                        else CODEX_CAPABILITIES
                        if backend == "codex"
                        else NATIVE_CAPABILITIES
                    ),
                    now,
                    now,
                    mode,
                    turn,
                ),
            )
            if backend in {"codex", "native"}:
                model = (
                    self.s.settings.codex_model
                    if backend == "codex"
                    else self.s.session_model_settings(session).harness_model
                )
                db.execute(
                    "UPDATE backend_runs SET status='starting',model=? WHERE id=?",
                    (model, run),
                )
                db.execute(
                    "INSERT INTO run_details(id,session_id,usage_json) VALUES (?,?,?)",
                    (
                        run,
                        sid,
                        self.s._json(
                            {
                                "semantics": "cumulative",
                                "input_tokens": None,
                                "output_tokens": None,
                                "total_tokens": None,
                                "cost": None,
                            }
                        ),
                    ),
                )
            if resume:
                db.execute(
                    "UPDATE turns SET run_id=?,status='running',updated_at=? WHERE id=?",
                    (run, now, turn),
                )
            else:
                db.execute(
                    "INSERT INTO turns VALUES (?,?,?,?,'running',?,?)",
                    (turn, sid, "", run, now, now),
                )
                user_id = self._message(db, sid, run, turn, "user", content, request_id, [])
                db.execute("UPDATE turns SET user_message_id=? WHERE id=?", (user_id, turn))
            task = json.loads(session["task_state_json"])
            if mode == "agent" and IntentRouter.is_followup(content):
                previous = [
                    {"role": "user", "text": "\n".join(b.get("text", "") for b in json.loads(r[0]))}
                    for r in db.execute(
                        "SELECT content_blocks_json FROM messages WHERE session_id=? "
                        "AND role='user' "
                        "AND run_id!=? ORDER BY completed_seq DESC LIMIT 20",
                        (sid, run),
                    )
                ]
                task["objective"] = IntentRouter.followup_query(
                    content,
                    {"objective": task.get("objective"), "history": list(reversed(previous))},
                )
            elif mode == "agent" and (backend == "mock" or not task.get("objective")):
                task["objective"] = content
            db.execute(
                "UPDATE sessions SET status='running',current_run_id=?,epoch=?,revision=revision+1,"
                "task_state_json=?,updated_at=? WHERE id=?",
                (run, epoch, self.s._json(task), now, sid),
            )
            db.execute(
                "INSERT INTO"
                " operations(id,scope_kind,scope_id,request_id,kind,status,phase,"
                "created_at,updated_at) "
                "VALUES (?,'session',?,?,'turn','running','investigate',?,?)",
                (op, sid, "turn:" + request_id, now, now),
            )
            result = {
                "user_message_id": user_id,
                "turn_id": turn,
                "run_id": run,
                "epoch": epoch,
                "operation_id": op,
                "resumed": resume,
                "mode": mode,
            }
            self._cache(db, sid, request_id, digest, result)
            self.s._append_event(
                db,
                session_id=sid,
                request_id=request_id,
                event_type="session.status_changed",
                payload={
                    "from": session["status"],
                    "to": "running",
                    "run_id": run,
                    "epoch": epoch,
                    "turn_id": turn,
                    "mode": mode,
                    "resumed_from_run_id": resumed_from_run_id,
                    "before_revision": session["revision"],
                    "after_revision": session["revision"] + 1,
                },
                actor_kind="human",
            )
            return result

    def schedule(self, sid: str, result: dict[str, Any]) -> None:
        run = result.get("run_id")
        if not run or result.get("already_running"):
            return
        with self.guard:
            if run in self.scheduled:
                return
            self.scheduled.add(run)
        self.pool.submit(self.run, sid, result)

    def run(self, sid: str, started: dict[str, Any]) -> None:
        asyncio.run(self.s.runtime.run(sid, started))

    def _run_mock(self, sid: str, started: dict[str, Any]) -> None:
        from lychee_rag.connectors.base import RunContext
        from lychee_rag.connectors.mock_runtime import MockConnector

        run, epoch = started["run_id"], started["epoch"]
        try:
            self.assert_writable(sid, run_id=run, epoch=epoch)
            snapshot = self.s.get_session_snapshot(sid)
            sources = self.s.list_sources(snapshot["session"]["project_id"])
            with self.s._connection() as db:
                user = db.execute(
                    "SELECT content_blocks_json FROM messages WHERE id=?",
                    (started["user_message_id"],),
                ).fetchone()
            query = json.loads(user[0])[0]["text"]

            async def investigate() -> dict[str, Any]:
                connector = MockConnector(self.s)
                handle = await connector.start(
                    RunContext(
                        sid,
                        run,
                        started["turn_id"],
                        epoch,
                        "mock",
                        None,
                        "",
                        {
                            "source_id": sources[0]["id"],
                            "query": query,
                            "revision": snapshot["workspace"]["revision"],
                        },
                        [],
                        "",
                    )
                )
                try:
                    async for event in connector.stream(handle):
                        return event.payload
                    raise DomainError(ErrorCode.RUN_NOT_ACTIVE, "Mock run stopped.")
                finally:
                    await connector.close(handle)

            result = asyncio.run(investigate())
            with self.s._session_lock(sid), self.s._connection(write=True, session_id=sid) as db:
                session = self.s._session_row(db, sid)
                if session["current_run_id"] != run or session["epoch"] != epoch:
                    return
                deps: dict[str, dict[str, Any]] = {}
                for row in db.execute(
                    "SELECT content_dependencies_json FROM read_receipts WHERE session_id=?", (sid,)
                ):
                    for dep in json.loads(row[0]):
                        deps[self.s._json(dep)] = dep
                self._message(
                    db,
                    sid,
                    run,
                    started["turn_id"],
                    "assistant",
                    result["answer"],
                    str(uuid4()),
                    list(deps.values()),
                    result.get("evidence_ids", []),
                )
                now = self.s._now()
                db.execute(
                    "UPDATE backend_runs SET status='completed',updated_at=? WHERE id=?", (now, run)
                )
                db.execute(
                    "UPDATE turns SET status='completed',updated_at=? WHERE id=?",
                    (now, started["turn_id"]),
                )
                db.execute(
                    "UPDATE operations SET"
                    " status='succeeded',result_json=?,updated_at=? WHERE id=?",
                    (self.s._json(result), now, started["operation_id"]),
                )
                db.execute(
                    "UPDATE sessions SET"
                    " status='idle',current_run_id=NULL,revision=revision+1,"
                    "updated_at=? WHERE id=?",
                    (now, sid),
                )
                self.s._append_event(
                    db,
                    session_id=sid,
                    request_id=str(uuid4()),
                    event_type="session.status_changed",
                    payload={"from": "running", "to": "idle", "run_id": run},
                    actor_kind="system",
                )
                self.checkpoint_in(db, sid, str(uuid4()))
        except Exception as exc:
            code = exc.code.value if isinstance(exc, DomainError) else "INTERNAL_ERROR"
            self.interrupt(sid, run, code)

    def interrupt(self, sid: str, run: str, reason: str) -> None:
        with self.s._session_lock(sid), self.s._connection(write=True, session_id=sid) as db:
            self._interrupt_in(db, sid, run, reason)

    def _interrupt_in(self, db: sqlite3.Connection, sid: str, run: str, reason: str) -> None:
        session = self.s._session_row(db, sid)
        if session["current_run_id"] != run:
            return
        self.s.runtime.signal_stop(run)
        now = self.s._now()
        db.execute("UPDATE backend_runs SET status='cancelled',updated_at=? WHERE id=?", (now, run))
        db.execute("UPDATE turns SET status='interrupted',updated_at=? WHERE run_id=?", (now, run))
        db.execute(
            "UPDATE sessions SET status='paused',current_run_id=NULL,epoch=epoch+1,"
            "revision=revision+1,updated_at=? WHERE id=?",
            (now, sid),
        )
        db.execute(
            "UPDATE operations SET status='failed',error_json=?,updated_at=? "
            "WHERE scope_id=? AND kind='turn' AND status='running'",
            (
                self.s._json(
                    {"code": reason, "message": "Turn interrupted; explicit resume required."}
                ),
                now,
                sid,
            ),
        )
        self.s._append_event(
            db,
            session_id=sid,
            request_id=str(uuid4()),
            event_type="session.status_changed",
            payload={
                "from": session["status"],
                "to": "paused",
                "reason": reason,
                "run_id": run,
                "epoch": session["epoch"] + 1,
            },
            actor_kind="system",
        )
        self.checkpoint_in(db, sid, str(uuid4()))

    def stop(self, sid: str, rid: str, revision: int) -> dict[str, Any]:
        with self.s._connection() as db:
            backend = self.s._session_row(db, sid)["default_connector"]
        if backend in {"codex", "native"}:
            return self.s.runtime.request_stop(sid, rid, revision)
        self.assert_writable(sid)
        with self.s._session_lock(sid), self.s._connection(write=True, session_id=sid) as db:
            digest, cached = self._cached(db, sid, rid, "stop", {"expected_revision": revision})
            if cached:
                return cached
            row = self.s._session_row(db, sid)
            if row["revision"] != revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Session revision has changed.")
            run = row["current_run_id"]
            if run:
                self._interrupt_in(db, sid, run, "STOPPED_BY_USER")
            result = {"stopped": bool(run)}
            self._cache(db, sid, rid, digest, result)
            return result

    def charge_history(self, db: sqlite3.Connection, sid: str, amount: int) -> None:
        workspace = self.s._workspace_row(db, sid)
        available = min(
            workspace["max_read_chars"]
            - workspace["read_chars_used"]
            - workspace["reserved_read_chars"],
            workspace["max_session_read_chars"] - workspace["session_read_chars_used"],
        )
        if amount > available:
            raise DomainError(
                ErrorCode.READ_BUDGET_EXCEEDED, "Historical context budget exhausted."
            )
        db.execute(
            "UPDATE workspaces SET read_chars_used=read_chars_used+?,"
            "session_read_chars_used=session_read_chars_used+? WHERE id=?",
            (amount, amount, workspace["id"]),
        )

    def recover(self) -> None:
        with self.s._connection() as db:
            active = [
                (r["id"], r["current_run_id"])
                for r in db.execute(
                    "SELECT * FROM sessions WHERE id NOT IN "
                    "(SELECT session_id FROM dataset_sessions WHERE policy != 'restored')"
                )
                if r["id"] not in self.s.read_only_errors
            ]
        for sid, run in active:
            if run:
                self.s.runtime.signal_stop(run)
            with self.s._connection(write=True) as db:
                now = self.s._now()
                error = self.s._json(
                    {
                        "code": "RUN_NOT_ACTIVE",
                        "message": "Interrupted by service restart.",
                        "retryable": False,
                        "details": {},
                    }
                )
                db.execute(
                    "UPDATE tool_calls SET status='interrupted',updated_at=? WHERE"
                    " session_id=? AND status='started'",
                    (now, sid),
                )
                db.execute(
                    "UPDATE operations SET status='failed',error_json=?,updated_at=? "
                    "WHERE scope_kind='session' AND scope_id=? AND kind!='turn' AND"
                    " status='running'",
                    (error, now, sid),
                )
                db.execute(
                    "UPDATE idempotency_keys SET status='completed',error_json=?,completed_at=? "
                    "WHERE scope_kind='session' AND scope_id=? AND status='processing'",
                    (error, now, sid),
                )
                count = db.execute(
                    "SELECT COUNT(*) FROM budget_reservations WHERE session_id=? AND"
                    " status='reserved'",
                    (sid,),
                ).fetchone()[0]
                if count:
                    db.execute(
                        "UPDATE budget_reservations SET status='released',updated_at=?"
                        " WHERE session_id=? AND status='reserved'",
                        (now, sid),
                    )
                    db.execute(
                        "UPDATE workspaces SET reserved_read_chars=0 WHERE session_id=?", (sid,)
                    )
                    self.s._append_event(
                        db,
                        session_id=sid,
                        request_id=str(uuid4()),
                        event_type="budget.released",
                        payload={"reason": "restart", "released_reservations": count},
                        actor_kind="system",
                    )
            if run:
                self.interrupt(sid, run, "SERVICE_RESTARTED")
            self.s.evidence.check_versions(sid)

    def close(self) -> None:
        with self.s._connection() as db:
            active = [
                (r["id"], r["current_run_id"])
                for r in db.execute(
                    "SELECT id,current_run_id FROM sessions WHERE current_run_id IS NOT NULL"
                )
            ]
        for sid, run in active:
            self.s.runtime.signal_stop(run)
            if sid not in self.s.read_only_errors:
                self.interrupt(sid, run, "SERVICE_STOPPED")
        self.pool.shutdown(wait=True, cancel_futures=True)
