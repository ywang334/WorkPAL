"""Pinned historical resources. Discovery, admission and delivery remain separate.

All public sections are constructed from checkpoint projections, never raw event
JSON. SQLite-only deliveries reserve/settle within their final transaction; file
search I/O runs outside it, with a separately committed total-budget reservation.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel

from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.canonical import canonical_hash
from lychee_rag.contracts.tools import WorkspaceAddRequest
from lychee_rag.domain.errors import DomainError
from lychee_rag.storage import journal

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService, ToolExecutionResult, _ToolContext

SCOPES = {
    "overview": ("task", "summary"),
    "messages": ("messages",),
    "activity": ("activity",),
    "evidence": ("evidence",),
    "full": ("task", "summary", "messages", "activity", "evidence", "workspace_manifest"),
}


class HistoryManager:
    def __init__(self, service: LycheeService) -> None:
        self.s = service

    def checkpoint(
        self, db: sqlite3.Connection, sid: str, target: str, checkpoint: str
    ) -> tuple[sqlite3.Row, dict[str, Any]]:
        self.s.history_target(db, sid, target)
        cp = db.execute(
            "SELECT * FROM checkpoints WHERE id=? AND session_id=?", (checkpoint, target)
        ).fetchone()
        if cp is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Checkpoint was not found.")
        try:
            state = json.loads(cp["core_state_json"])
            if canonical_hash(state) != cp["core_hash"]:
                raise ValueError("hash")
            if state.get("state_schema_version") not in (1, 2):
                raise ValueError("schema")
            journal.verify_blobs(db, state)
        except (ValueError, KeyError, TypeError) as exc:
            raise DomainError(
                ErrorCode.HISTORICAL_CONTENT_UNAVAILABLE, "Checkpoint dependencies are unavailable."
            ) from exc
        # Fork task/context inherits a conservative dependency set, even when no
        # Evidence or Receipt was copied into the branch.
        state["_fork_dependencies"] = [
            d
            for r in db.execute(
                "SELECT payload_json FROM events WHERE session_id=? AND seq<=? "
                "AND type='session.forked'",
                (target, cp["through_seq"]),
            )
            for d in json.loads(r[0]).get("content_dependencies", [])
        ]
        return cp, state

    def dependencies(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        deps: dict[str, dict[str, Any]] = {}
        for dep in state.get("_fork_dependencies", []):
            deps[self.s._json(dep)] = dep
        for row in state["tables"]["read_receipts"]:
            for dep in json.loads(row["content_dependencies_json"]):
                if not dep.get("source_id"):
                    raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown content dependencies.")
                deps[self.s._json(dep)] = dep
        for row in state["tables"]["messages"]:
            for block in json.loads(row["content_blocks_json"]):
                if "dependencies" not in block or block["dependencies"] is None:
                    raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown message dependencies.")
                for dep in block["dependencies"]:
                    if not dep.get("source_id"):
                        raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown dependencies.")
                    deps[self.s._json(dep)] = dep
        for row in state["tables"]["evidence"]:
            ref = json.loads(row["origin_ref_json"])
            if ref["type"] == "file":
                deps[self.s._json(ref)] = ref
        return list(deps.values())

    def authorize(self, db: sqlite3.Connection, sid: str, deps: list[dict[str, Any]]) -> None:
        for dep in deps:
            source = dep.get("source_id")
            if not source:
                raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown content dependencies.")
            self.s._assert_source_in_session_project(db, sid, source)
            if file_id := dep.get("file_id"):
                self.s.inventory.assert_file_allowed(db, sid, file_id)
        if not self.s.inventory.allows_dependencies(db, sid, deps):
            raise DomainError(ErrorCode.PERMISSION_DENIED, "该文件不在当前研究范围内。")

    def item(self, db: sqlite3.Connection, sid: str, item_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT wi.* FROM workspace_items wi JOIN workspaces w ON w.id=wi.workspace_id "
            "WHERE w.session_id=? AND wi.id=? AND wi.removed_at IS NULL",
            (sid, item_id),
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.NOT_ADMITTED, "Resource is not admitted.")
        return row  # type: ignore[no-any-return]

    def attached(self, db: sqlite3.Connection, sid: str, target: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT wi.* FROM workspace_items wi JOIN workspaces w ON w.id=wi.workspace_id "
            "WHERE w.session_id=? AND wi.target_session_id=? AND wi.removed_at IS NULL",
            (sid, target),
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.NOT_ADMITTED, "Historical Session is not admitted.")
        return row  # type: ignore[no-any-return]

    @staticmethod
    def resource(item: Any) -> dict[str, Any]:
        if item["resource_type"] == "file":
            return {
                "type": "file",
                "file_id": item["file_id"],
                "source_id": item["source_id"],
                "version": item["version"],
            }
        return {
            "type": "session",
            "session_id": item["target_session_id"],
            "checkpoint_id": item["checkpoint_id"],
        }

    def metadata(self, db: sqlite3.Connection, sid: str, target: str) -> dict[str, Any]:
        row = self.s.history_target(db, sid, target)
        cp = db.execute(
            "SELECT id,through_seq FROM checkpoints WHERE session_id=? "
            "ORDER BY through_seq DESC,created_at DESC LIMIT 1",
            (target,),
        ).fetchone()
        # Objective participates in authorized search, but is not repeatedly returned for free.
        return {
            **self.s._session_view(row),
            "session_id": target,
            "checkpoint_id": cp["id"] if cp else None,
            "through_seq": cp["through_seq"] if cp else 0,
        }

    def discover(
        self, db: sqlite3.Connection, ctx: _ToolContext, v: dict[str, Any]
    ) -> dict[str, Any]:
        project = self.s._session_row(db, ctx.session_id)["project_id"]
        filters = v.get("filters", {})
        if filters.get("project_id") not in (None, project):
            raise DomainError(ErrorCode.PERMISSION_DENIED, "Cross-project discovery is forbidden.")
        rows = db.execute(
            "SELECT s.* FROM sessions s JOIN workpal_session_owners o ON o.session_id=s.id "
            "WHERE s.project_id=? AND o.owner_id=? ORDER BY s.updated_at DESC, s.id",
            (project, self.s.session_owner(db, ctx.session_id)),
        ).fetchall()
        values = []
        for row in rows:
            if any(
                filters.get(k) and filters[k] != row[col]
                for k, col in (("backend", "default_connector"), ("status", "status"))
            ):
                continue
            if filters.get("from") and row["updated_at"] < filters["from"]:
                continue
            if filters.get("to") and row["updated_at"] > filters["to"]:
                continue
            if ctx.tool == "session.search":
                query = v["query"].casefold()
                if query not in row["title"].casefold():
                    try:
                        self.s.sessions.authorize_history(db, row["id"])
                    except DomainError:
                        continue
                    objective = json.loads(row["task_state_json"]).get("objective", "")
                    if query not in objective.casefold():
                        continue
            values.append(self.metadata(db, ctx.session_id, row["id"]))
        binding = {
            "kind": "session.list",
            "sid": ctx.session_id,
            "principal": ctx.principal_id,
            "filters": filters,
            "snapshot": canonical_hash(values),
            "permissions": self.permissions(db, project),
        }
        offset = self.offset(v.get("cursor"), binding)
        limit = v.get("limit", v.get("top_k", 20))
        page = values[offset : offset + limit]
        if ctx.tool == "session.list":
            cursor = (
                self.s._cursor.encode({**binding, "offset": offset + len(page)})
                if offset + len(page) < len(values)
                else None
            )
            return {"sessions": page, "next_cursor": cursor}
        candidates = []
        for rank, meta in enumerate(page, 1):
            if not meta["checkpoint_id"] or meta["session_id"] == ctx.session_id:
                continue
            old = db.execute(
                "SELECT * FROM candidates WHERE session_id=? AND target_session_id=? "
                "AND checkpoint_id=?",
                (ctx.session_id, meta["session_id"], meta["checkpoint_id"]),
            ).fetchone()
            discovery = {
                "method": "session_search",
                "query": v["query"],
                "rank": rank,
                "request_id": ctx.request_id,
            }
            cid = old["id"] if old else str(uuid4())
            discoveries = json.loads(old["discoveries_json"]) if old else []
            discoveries.append(discovery)
            if old:
                db.execute(
                    "UPDATE candidates SET discoveries_json=? WHERE id=?",
                    (self.s._json(discoveries), cid),
                )
            else:
                db.execute(
                    "INSERT INTO candidates(id,session_id,resource_type,target_session_id,"
                    "checkpoint_id,discoveries_json,created_at) VALUES (?,?,'session',?,?,?,?)",
                    (
                        cid,
                        ctx.session_id,
                        meta["session_id"],
                        meta["checkpoint_id"],
                        self.s._json(discoveries),
                        self.s._now(),
                    ),
                )
            admitted = (
                db.execute(
                    "SELECT 1 FROM workspace_items wi JOIN workspaces w ON w.id=wi.workspace_id "
                    "WHERE w.session_id=? AND target_session_id=? AND removed_at IS NULL",
                    (ctx.session_id, meta["session_id"]),
                ).fetchone()
                is not None
            )
            candidate = {
                "id": cid,
                "resource_type": "session",
                "session": meta,
                "resource_ref": {
                    "type": "session",
                    "session_id": meta["session_id"],
                    "checkpoint_id": meta["checkpoint_id"],
                },
                "discoveries": discoveries,
                "admitted": admitted,
            }
            candidates.append(candidate)
            self.s._append_event(
                db,
                session_id=ctx.session_id,
                request_id=ctx.request_id,
                event_type="candidate.discovered",
                payload=candidate,
                actor_kind=ctx.actor_kind,
            )
        return {"candidates": candidates}

    def permissions(self, db: sqlite3.Connection, project: str) -> str:
        return canonical_hash(
            [
                dict(r)
                for r in db.execute(
                    "SELECT id,access_enabled FROM sources WHERE project_id=? ORDER BY id",
                    (project,),
                )
            ]
        )

    def offset(self, cursor: str | None, binding: dict[str, Any]) -> int:
        if not cursor:
            return 0
        value = self.s._cursor.decode(cursor)
        if {k: val for k, val in value.items() if k != "offset"} != binding:
            raise DomainError(ErrorCode.CURSOR_EXPIRED, "Cursor scope or resource changed.")
        return int(value["offset"])

    def add(
        self, db: sqlite3.Connection, ctx: _ToolContext, value: WorkspaceAddRequest
    ) -> dict[str, Any]:
        workspace = self.s._workspace_row(db, ctx.session_id)
        if workspace["revision"] != value.expected_revision:
            raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace revision has changed.")
        targets: dict[tuple[str, str], Any] = {}
        for target in value.items:
            key = (target.type, target.file_id if target.type == "file" else target.session_id)
            if key in targets and targets[key] != target:
                raise DomainError(ErrorCode.INVALID_ARGUMENT, "Conflicting duplicate admission.")
            targets[key] = target
            if target.candidate_id:
                candidate = db.execute(
                    "SELECT * FROM candidates WHERE id=? AND session_id=?",
                    (target.candidate_id, ctx.session_id),
                ).fetchone()
                field = "file_id" if target.type == "file" else "target_session_id"
                if (
                    candidate is None
                    or candidate[field] != key[1]
                    or (
                        target.type == "session"
                        and candidate["checkpoint_id"] != target.checkpoint_id
                    )
                ):
                    raise DomainError(ErrorCode.INVALID_ARGUMENT, "Candidate binding mismatch.")
        sessions = [t for t in targets.values() if t.type == "session"]
        for target in sessions:
            if target.session_id == ctx.session_id:
                raise DomainError(ErrorCode.INVALID_ARGUMENT, "Cannot attach the current Session.")
            _, state = self.checkpoint(db, ctx.session_id, target.session_id, target.checkpoint_id)
            self.authorize(db, ctx.session_id, self.dependencies(state))
        active = {
            r["target_session_id"]: r
            for r in db.execute(
                "SELECT * FROM workspace_items WHERE workspace_id=? AND resource_type='session' "
                "AND removed_at IS NULL",
                (workspace["id"],),
            )
        }
        if (
            len(active) + sum(t.session_id not in active for t in sessions)
            > workspace["session_capacity"]
        ):
            raise DomainError(ErrorCode.CAPACITY_EXCEEDED, "Session capacity would be exceeded.")
        result: dict[str, Any] = {
            "added": [],
            "unchanged": [],
            "workspace_revision": workspace["revision"],
        }
        files = [t for t in targets.values() if t.type == "file"]
        if files:
            result = self.s._tool_workspace_add(db, ctx, value.model_copy(update={"items": files}))
        for target in sessions:
            if old := active.get(target.session_id):
                if old["checkpoint_id"] != target.checkpoint_id or old["scope"] != target.scope:
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE, "Use refresh to change checkpoint/scope."
                    )
                result["unchanged"].append(self.s._workspace_item_view(old))
                continue
            iid, now = str(uuid4()), self.s._now()
            db.execute(
                "INSERT INTO workspace_items(id,workspace_id,resource_type,target_session_id,"
                "checkpoint_id,scope,reason,actor_json,candidate_id,version_state,"
                "checked_at,admitted_at) "
                "VALUES (?,?,'session',?,?,?,?,?,?,'valid',?,?)",
                (
                    iid,
                    workspace["id"],
                    target.session_id,
                    target.checkpoint_id,
                    target.scope,
                    value.reason,
                    self.s._json({"kind": ctx.actor_kind}),
                    target.candidate_id,
                    now,
                    now,
                ),
            )
            item = self.s._workspace_item_view(self.item(db, ctx.session_id, iid))
            result["added"].append(item)
            result["workspace_revision"] += 1
            self.s._append_event(
                db,
                session_id=ctx.session_id,
                request_id=ctx.request_id,
                event_type="workspace.item_added",
                actor_kind=ctx.actor_kind,
                payload={
                    "item": item,
                    "before_revision": result["workspace_revision"] - 1,
                    "after_revision": result["workspace_revision"],
                },
            )
        if any(i["resource_type"] == "session" for i in result["added"]):
            db.execute(
                "UPDATE workspaces SET revision=? WHERE id=?",
                (result["workspace_revision"], workspace["id"]),
            )
            self.s.evidence.bump(db, ctx.session_id)
        return result

    def refresh(
        self, db: sqlite3.Connection, ctx: _ToolContext, v: dict[str, Any]
    ) -> dict[str, Any]:
        item = self.item(db, ctx.session_id, v["item_id"])
        workspace = self.s._workspace_row(db, ctx.session_id)
        if workspace["revision"] != v["expected_revision"]:
            raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace revision changed.")
        if not v.get("checkpoint_id") or v.get("target_version"):
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Session refresh needs checkpoint_id.")
        _, state = self.checkpoint(
            db, ctx.session_id, item["target_session_id"], v["checkpoint_id"]
        )
        self.authorize(db, ctx.session_id, self.dependencies(state))
        scope = v.get("scope") or item["scope"]
        db.execute(
            "UPDATE workspace_items SET checkpoint_id=?,scope=?,reason=?,checked_at=?,"
            "version_state='valid' WHERE id=?",
            (v["checkpoint_id"], scope, v["reason"], self.s._now(), item["id"]),
        )
        db.execute("UPDATE workspaces SET revision=revision+1 WHERE id=?", (workspace["id"],))
        self.s.evidence.bump(db, ctx.session_id)
        updated = self.s._workspace_item_view(self.item(db, ctx.session_id, item["id"]))
        self.s._append_event(
            db,
            session_id=ctx.session_id,
            request_id=ctx.request_id,
            event_type="workspace.item_refreshed",
            actor_kind=ctx.actor_kind,
            payload={
                "old_ref": self.resource(item),
                "old_scope": item["scope"],
                "item": updated,
                "before_revision": workspace["revision"],
                "after_revision": workspace["revision"] + 1,
            },
        )
        return {"item": updated, "workspace_revision": workspace["revision"] + 1}

    def blocks(
        self, db: sqlite3.Connection, sid: str, item: Any, section: str
    ) -> list[dict[str, Any]]:
        if section not in SCOPES[item["scope"]]:
            raise DomainError(ErrorCode.PERMISSION_DENIED, "Section is outside the attached scope.")
        cp, state = self.checkpoint(db, sid, item["target_session_id"], item["checkpoint_id"])
        deps = self.dependencies(state)
        # Mixed text cannot be safely redacted by removing only references.
        if section != "evidence":
            self.authorize(db, sid, deps)
        tables = state["tables"]
        events = {
            r["seq"]: r
            for r in db.execute(
                "SELECT event_id,seq,type,payload_json FROM events WHERE session_id=? AND seq<=?",
                (item["target_session_id"], cp["through_seq"]),
            )
        }
        result: list[dict[str, Any]] = []

        def emit(
            seq: int, bid: str, text: str, dependencies: list[dict[str, Any]], **extra: Any
        ) -> None:
            if not text or seq not in events:
                return
            result.append(
                {
                    "event_id": events[seq]["event_id"],
                    "seq": seq,
                    "block_id": bid,
                    "section": section,
                    "text": text,
                    "dependencies": dependencies,
                    "provenance": {
                        "session_id": item["target_session_id"],
                        "checkpoint_id": item["checkpoint_id"],
                    },
                    **extra,
                }
            )

        if section in {"task", "summary", "workspace_manifest"}:
            seq = max(events, default=0)
            if section == "workspace_manifest":
                content: Any = [
                    self.resource(r) for r in tables["workspace_items"] if not r["removed_at"]
                ]
            else:
                task = json.loads(tables["sessions"][0]["task_state_json"])
                content = task if section == "task" else task.get("conclusions", [])
            emit(seq, section, self.s._json(content), deps)
        elif section == "messages":
            for message in tables["messages"]:
                seq = message["completed_seq"]
                if seq is None or seq > cp["through_seq"]:
                    continue
                for index, block in enumerate(json.loads(message["content_blocks_json"])):
                    if block.get("dependencies") is None:
                        raise DomainError(
                            ErrorCode.PERMISSION_DENIED, "Unknown message dependencies."
                        )
                    emit(
                        seq,
                        f"{message['id']}:{index}",
                        block.get("text", ""),
                        deps,
                        role=message["role"],
                        message_id=message["id"],
                    )
        elif section == "evidence":
            for evidence in tables["evidence"]:
                seq = next(
                    (
                        n
                        for n, e in events.items()
                        if e["type"] == "evidence.committed"
                        and json.loads(e["payload_json"]).get("id") == evidence["id"]
                    ),
                    None,
                )
                # Fork copies are represented by its session.forked event.
                if seq is None:
                    seq = next((n for n, e in events.items() if e["type"] == "session.forked"), 0)
                ref = json.loads(evidence["origin_ref_json"])
                quote = self.s._load_blob(db, evidence["quote_ref"])
                evidence_deps = quote.get("dependencies")
                if evidence_deps is None:
                    raise DomainError(ErrorCode.PERMISSION_DENIED, "Unknown evidence dependencies.")
                self.authorize(db, sid, evidence_deps)
                locator = json.loads(evidence["locator_json"])
                extra = {
                    "evidence_id": evidence["id"],
                    "origin_ref": ref,
                    "origin_locator": locator,
                    "parent_evidence_id": evidence["parent_evidence_id"],
                    "quote_hash": evidence["quote_hash"],
                    "version_state": evidence["version_state"],
                    "budget_category": "file" if ref["type"] == "file" else "session",
                }
                emit(
                    seq,
                    f"{evidence['id']}:claim",
                    evidence["claim"],
                    evidence_deps,
                    evidence_part="claim",
                    **extra,
                )
                emit(
                    seq,
                    f"{evidence['id']}:quote",
                    quote["text"],
                    evidence_deps,
                    evidence_part="quote",
                    **extra,
                )
        elif section == "activity":
            for call in tables["tool_calls"]:
                seq = next(
                    (
                        n
                        for n, e in events.items()
                        if e["type"] in {"tool.completed", "tool.failed"}
                        and json.loads(e["payload_json"]).get("tool_call_id") == call["id"]
                    ),
                    0,
                )
                # Project only actual delivered receipt excerpts. Never serialize
                # raw result/event blobs (they may include unrelated historical data).
                excerpts = [
                    segment["text"]
                    for receipt in tables["read_receipts"]
                    if receipt["tool_call_id"] == call["id"]
                    for segment in json.loads(receipt["segments_json"])
                ]
                emit(
                    seq,
                    call["id"],
                    self.s._json(
                        {
                            "tool": call["tool"],
                            "status": call["status"],
                            "delivered_excerpts": excerpts,
                        }
                    ),
                    deps,
                )
        return sorted(result, key=lambda b: (b["seq"], b["block_id"]))

    def available(
        self, db: sqlite3.Connection, sid: str, maximum: int, *, own_reservation: int = 0
    ) -> dict[str, int]:
        w = self.s._workspace_row(db, sid)
        reserved = w["reserved_read_chars"] - own_reservation
        return {
            "total": max(
                0,
                min(
                    maximum,
                    w["max_response_chars"],
                    w["max_read_chars"] - w["read_chars_used"] - reserved,
                ),
            ),
            "file": max(0, w["max_file_read_chars"] - w["file_read_chars_used"] - reserved),
            "session": max(
                0, w["max_session_read_chars"] - w["session_read_chars_used"] - reserved
            ),
        }

    def receipt(
        self,
        db: sqlite3.Connection,
        ctx: _ToolContext,
        item: Any,
        segments: list[dict[str, Any]],
        locator: dict[str, Any],
    ) -> str:
        rid = str(uuid4())
        text = "".join(s["text"] + ("\n" if s.get("has_newline") else "") for s in segments)
        deps = {self.s._json(d): d for b in segments for d in b.get("dependencies", [])}
        if item["resource_type"] == "file":
            deps[self.s._json(self.resource(item))] = self.resource(item)
        db.execute(
            "INSERT INTO read_receipts(id,session_id,run_id,epoch,request_id,tool_call_id,"
            "resource_ref_json,item_id,locator_json,segments_json,returned_text_hash,charged_chars,"
            "content_dependencies_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rid,
                ctx.session_id,
                ctx.run_id,
                ctx.epoch,
                ctx.request_id,
                ctx.tool_call_id,
                self.s._json(self.resource(item)),
                item["id"],
                self.s._json(locator),
                self.s._json(segments),
                "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
                len(text),
                self.s._json(list(deps.values())),
                self.s._now(),
            ),
        )
        return rid

    def charge(self, db: sqlite3.Connection, ctx: _ToolContext, costs: dict[str, int]) -> None:
        db.execute(
            "UPDATE workspaces SET read_chars_used=read_chars_used+?,"
            "file_read_chars_used=file_read_chars_used+?,"
            "session_read_chars_used=session_read_chars_used+? "
            "WHERE session_id=?",
            (sum(costs.values()), costs["file"], costs["session"], ctx.session_id),
        )
        self.s._append_event(
            db,
            session_id=ctx.session_id,
            request_id=ctx.request_id,
            event_type="budget.settled",
            payload={"categories": costs},
            actor_kind=ctx.actor_kind,
        )

    def read(
        self, db: sqlite3.Connection, ctx: _ToolContext, v: dict[str, Any]
    ) -> ToolExecutionResult:
        item = (
            self.item(db, ctx.session_id, v["item_id"])
            if "item_id" in v
            else self.attached(db, ctx.session_id, v["session_id"])
        )
        section = v.get("section") or (v.get("locator") or {}).get("section") or "evidence"
        cp, _ = self.checkpoint(
            db, ctx.session_id, item["target_session_id"], item["checkpoint_id"]
        )
        locator = v.get("locator") or {"kind": "events", "from_seq": 1, "to_seq": cp["through_seq"]}
        if locator["kind"] != "events" or locator["to_seq"] > cp["through_seq"]:
            raise DomainError(
                ErrorCode.RANGE_INVALID, "Event range is outside the pinned checkpoint."
            )
        if locator.get("section") and locator["section"] != section:
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Conflicting sections.")
        limits = self.available(db, ctx.session_id, v["max_chars"])
        if limits["total"] <= 0 or (section != "evidence" and limits["session"] <= 0):
            raise DomainError(ErrorCode.READ_BUDGET_EXCEEDED, "History reading budget exhausted.")
        blocks = [
            b
            for b in self.blocks(db, ctx.session_id, item, section)
            if locator["from_seq"] <= b["seq"] <= locator["to_seq"]
        ]
        binding = {
            "kind": "history.read",
            "sid": ctx.session_id,
            "principal": ctx.principal_id,
            "item_id": item["id"],
            "checkpoint": item["checkpoint_id"],
            "scope": item["scope"],
            "locator": locator,
            "section": section,
            "permissions": self.permissions(
                db, self.s._session_row(db, ctx.session_id)["project_id"]
            ),
        }
        offset = self.offset(v.get("cursor"), binding)
        limits = self.available(db, ctx.session_id, v["max_chars"])
        costs = {"file": 0, "session": 0}
        segments: list[dict[str, Any]] = []
        position = 0
        for block in blocks:
            if len(segments) >= 50:
                break
            text = block["text"]
            end = position + len(text)
            if end <= offset:
                position = end
                continue
            start = max(0, offset - position)
            category = block.get("budget_category", "session")
            count = min(
                len(text) - start,
                limits["total"] - sum(costs.values()),
                limits[category] - costs[category],
            )
            if count <= 0:
                break
            segments.append(
                {
                    **block,
                    "text": text[start : start + count],
                    "start_char": start,
                    "end_char": start + count,
                    "complete": start == 0 and count == len(text),
                    "scope": item["scope"],
                }
            )
            costs[category] += count
            position = end
            if start + count < len(text):
                break
        count = sum(costs.values())
        remaining = offset + count < sum(len(b["text"]) for b in blocks)
        if remaining and not count:
            raise DomainError(ErrorCode.READ_BUDGET_EXCEEDED, "History reading budget exhausted.")
        cursor = self.s._cursor.encode({**binding, "offset": offset + count}) if remaining else None
        actual = {
            "kind": "events",
            "from_seq": segments[0]["seq"] if segments else locator["from_seq"],
            "to_seq": segments[-1]["seq"] if segments else locator["to_seq"],
            "section": section,
        }
        rid = self.receipt(db, ctx, item, segments, actual)
        self.charge(db, ctx, costs)
        data = {
            "item_id": item["id"],
            "resource_ref": self.resource(item),
            "segments": segments,
            "receipt_id": rid,
            "actual_locator": actual,
            "checkpoint_id": item["checkpoint_id"],
            "text": "".join(b["text"] for b in segments),
            "truncated": remaining,
            "next_cursor": cursor,
            "eof": not remaining,
        }
        if ctx.tool == "session.get":
            data = {
                "session_id": item["target_session_id"],
                "section": section,
                "content": data,
                "next_cursor": cursor,
            }
        return self.s._finish_success(db, ctx, data, charged_chars=count, returned_chars=count)

    def authorize_cached(self, db: sqlite3.Connection, sid: str, value: Any) -> None:
        if isinstance(value, list):
            for element in value:
                self.authorize_cached(db, sid, element)
        elif isinstance(value, dict):
            if value.get("item_id") and value.get("checkpoint_id"):
                item = self.item(db, sid, value["item_id"])
                if item["checkpoint_id"] != value["checkpoint_id"]:
                    raise DomainError(ErrorCode.STALE_RESOURCE, "Cached checkpoint changed.")
                for seg in value.get("segments", []):
                    if (
                        seg.get("scope") != item["scope"]
                        or seg.get("section") not in SCOPES[item["scope"]]
                    ):
                        raise DomainError(ErrorCode.PERMISSION_DENIED, "Cached scope changed.")
                    self.authorize(db, sid, seg["dependencies"])
            for element in value.values():
                self.authorize_cached(db, sid, element)

    def execute(self, ctx: _ToolContext, request: BaseModel) -> ToolExecutionResult:
        v = request.model_dump(mode="json", by_alias=True)
        try:
            if ctx.tool == "workspace.search":
                return self.search(ctx, v)
            if ctx.tool in {"workspace.add", "session.attach"}:
                if ctx.tool == "session.attach":
                    v = {
                        "request_id": ctx.request_id,
                        "expected_revision": v["expected_revision"],
                        "reason": v["reason"],
                        "items": [
                            {
                                "type": "session",
                                "session_id": v["session_id"],
                                "checkpoint_id": v["checkpoint_id"],
                                "scope": v["scope"],
                            }
                        ],
                    }
                value = WorkspaceAddRequest.model_validate(v)
                self.s.evidence.check_admission(ctx.session_id, value)
                with self.s._connection(write=True) as db:
                    return self.s._finish_success(db, ctx, self.add(db, ctx, value))
            with self.s._connection(write=True) as db:
                if ctx.tool in {"session.list", "session.search"}:
                    return self.s._finish_success(db, ctx, self.discover(db, ctx, v))
                if ctx.tool == "workspace.refresh":
                    return self.s._finish_success(db, ctx, self.refresh(db, ctx, v))
                if ctx.tool == "session.fork":
                    result = self.fork_in(db, ctx.session_id, v, ctx.operation_id)
                    finished = self.s._finish_success(
                        db, ctx, {"operation_id": result["operation_id"]}
                    )
                    db.execute(
                        "UPDATE operations SET result_json=? WHERE id=?",
                        (self.s._json(result), ctx.operation_id),
                    )
                    return finished
                return self.read(db, ctx, v)
        except DomainError as exc:
            self.s._finish_error(ctx, exc)
            raise

    @staticmethod
    def spans(text: str, query: str) -> list[list[int]]:
        folded, positions = "", []
        for index, char in enumerate(text):
            part = char.casefold()
            folded += part
            positions.extend([index] * len(part))
        needle, start, spans = query.casefold(), 0, []
        while needle and (found := folded.find(needle, start)) >= 0:
            spans.append([positions[found], positions[found + len(needle) - 1] + 1])
            start = found + len(needle)
        return spans

    def search(self, ctx: _ToolContext, v: dict[str, Any]) -> ToolExecutionResult:
        reservation = str(uuid4())
        with self.s._connection(write=True) as db:
            w = self.s._workspace_row(db, ctx.session_id)
            rows = db.execute(
                "SELECT * FROM workspace_items WHERE workspace_id=? "
                "AND removed_at IS NULL ORDER BY "
                "resource_type,source_id,file_id,target_session_id,id",
                (w["id"],),
            ).fetchall()
            if v["item_ids"] is not None:
                selected = set(v["item_ids"])
                if selected - {r["id"] for r in rows}:
                    raise DomainError(ErrorCode.NOT_ADMITTED, "Search includes an unadmitted item.")
                rows = [r for r in rows if r["id"] in selected]
            rows = [r for r in rows if r["resource_type"] in v["item_types"]]
            amount = self.available(db, ctx.session_id, v["max_chars"])["total"]
            if amount <= 0:
                raise DomainError(ErrorCode.READ_BUDGET_EXCEEDED, "Search budget exhausted.")
            db.execute(
                "UPDATE workspaces SET reserved_read_chars=reserved_read_chars+? WHERE id=?",
                (amount, w["id"]),
            )
            db.execute(
                "INSERT INTO budget_reservations(id,session_id,operation_id,category,amount,"
                "status,created_at,updated_at) VALUES (?,?,?,'read',?,'reserved',?,?)",
                (
                    reservation,
                    ctx.session_id,
                    ctx.operation_id,
                    amount,
                    self.s._now(),
                    self.s._now(),
                ),
            )
            revision = w["revision"]
        try:
            records: list[tuple[Any, dict[str, Any]]] = []
            skipped, searched = [], []
            blocks: list[dict[str, Any]]
            for row in rows:
                try:
                    if row["resource_type"] == "file":
                        with self.s._connection() as db:
                            file = self.s._active_file_item(db, ctx.session_id, row["id"])
                        with SourceAccessor(
                            Path(file["root_path"]),
                            max_file_bytes=self.s.settings.max_source_file_bytes,
                            document_cache_dir=self.s.settings.document_cache_dir,
                        ) as accessor:
                            loaded = accessor.load(
                                file["relative_path"], expected_hash=file["version"]
                            )
                        blocks = [
                            {
                                "line": n,
                                "text": line.rstrip("\n"),
                                "has_newline": False,
                                "budget_category": "file",
                            }
                            for n, line in enumerate(loaded.text.splitlines(keepends=True), 1)
                        ]
                    else:
                        blocks = []
                        with self.s._connection() as db:
                            for section in SCOPES[row["scope"]]:
                                blocks.extend(self.blocks(db, ctx.session_id, row, section))
                    searched.append(row["id"])
                    for block in blocks:
                        if self.spans(block["text"], v["query"]):
                            records.append((row, block))
                except DomainError as exc:
                    if v["item_ids"] is not None:
                        raise
                    skipped.append({"item_id": row["id"], "reason": exc.code.value})
            with self.s._connection(write=True) as db:
                current = self.s._workspace_row(db, ctx.session_id)
                if current["revision"] != revision:
                    raise DomainError(ErrorCode.STALE_RESOURCE, "Workspace changed during search.")
                limits = self.available(db, ctx.session_id, amount, own_reservation=amount)
                binding = {
                    "kind": "workspace.search",
                    "sid": ctx.session_id,
                    "principal": ctx.principal_id,
                    "query": v["query"],
                    "types": v["item_types"],
                    "ids": v["item_ids"],
                    "revision": revision,
                    "records": canonical_hash([b for _, b in records]),
                    "permissions": self.permissions(
                        db, self.s._session_row(db, ctx.session_id)["project_id"]
                    ),
                }
                offset = self.offset(v.get("cursor"), binding)
                position, costs = 0, {"file": 0, "session": 0}
                hits: list[dict[str, Any]] = []
                for row, block in records:
                    end = position + len(block["text"])
                    if end <= offset:
                        position = end
                        continue
                    category = block.get("budget_category", "session")
                    start = max(0, offset - position)
                    count = min(
                        end - position - start,
                        limits["total"] - sum(costs.values()),
                        limits[category] - costs[category],
                    )
                    if count <= 0 or len(hits) >= v["limit"]:
                        break
                    item = self.item(db, ctx.session_id, row["id"])
                    self.authorize(db, ctx.session_id, block.get("dependencies", []))
                    if row["resource_type"] == "file":
                        self.s._active_file_item(db, ctx.session_id, row["id"])
                    segment = {
                        **block,
                        "text": block["text"][start : start + count],
                        "start_char": start,
                        "end_char": start + count,
                        "complete": start == 0 and count == len(block["text"]),
                    }
                    if row["resource_type"] == "session":
                        segment["scope"] = row["scope"]
                        locator = {
                            "kind": "events",
                            "from_seq": block["seq"],
                            "to_seq": block["seq"],
                            "event_id": block["event_id"],
                            "block_id": block["block_id"],
                            "start_char": start,
                            "end_char": start + count,
                            "section": block["section"],
                        }
                    else:
                        locator = {
                            "kind": "lines",
                            "start": block["line"],
                            "end": block["line"],
                            "start_char": start,
                            "end_char": start + count,
                        }
                    rid = self.receipt(db, ctx, item, [segment], locator)
                    hits.append(
                        {
                            "item_id": item["id"],
                            "resource_ref": self.resource(item),
                            "checkpoint_id": item["checkpoint_id"],
                            "locator": locator,
                            "segments": [segment],
                            "text": segment["text"],
                            "receipt_id": rid,
                            "match_spans": self.spans(segment["text"], v["query"]),
                        }
                    )
                    costs[category] += count
                    position = end
                    if start + count < len(block["text"]):
                        break
                count = sum(costs.values())
                remaining = offset + count < sum(len(b["text"]) for _, b in records)
                if remaining and not count:
                    raise DomainError(
                        ErrorCode.READ_BUDGET_EXCEEDED, "Search category budget exhausted."
                    )
                self.charge(db, ctx, costs)
                db.execute(
                    "UPDATE workspaces SET reserved_read_chars=reserved_read_chars-? WHERE id=?",
                    (amount, current["id"]),
                )
                db.execute(
                    "UPDATE budget_reservations SET "
                    "status='settled',amount=?,updated_at=? WHERE id=?",
                    (count, self.s._now(), reservation),
                )
                return self.s._finish_success(
                    db,
                    ctx,
                    {
                        "query": v["query"],
                        "hits": hits,
                        "receipts": [h["receipt_id"] for h in hits],
                        "searched_items": searched,
                        "skipped_items": skipped,
                        "incomplete": bool(skipped),
                        "truncated": remaining,
                        "next_cursor": self.s._cursor.encode({**binding, "offset": offset + count})
                        if remaining
                        else None,
                    },
                    charged_chars=count,
                    returned_chars=count,
                    trace={
                        "query": v["query"],
                        "hit_count": len(hits),
                        "searched_item_count": len(searched),
                        "returned_chars": count,
                        "incomplete": bool(skipped),
                    },
                )
        except Exception:
            self.s._release_reservation(ctx, reservation)
            raise

    def lineage(self, db: sqlite3.Connection, parent: str) -> list[dict[str, Any]]:
        seen: set[str] = set()
        chain: list[dict[str, Any]] = []
        current: str | None = parent
        while current:
            if current in seen or len(chain) >= 31:
                raise DomainError(
                    ErrorCode.LINEAGE_TOO_DEEP, "Evidence chain exceeds 32 or contains a cycle."
                )
            seen.add(current)
            row = db.execute("SELECT * FROM evidence WHERE id=?", (current,)).fetchone()
            if row is None:
                raise DomainError(
                    ErrorCode.HISTORICAL_CONTENT_UNAVAILABLE, "Evidence ancestor is missing."
                )
            chain.append(
                {
                    "evidence_id": row["id"],
                    "session_id": row["session_id"],
                    "origin_ref": json.loads(row["origin_ref_json"]),
                    "locator": json.loads(row["locator_json"]),
                }
            )
            current = row["parent_evidence_id"]
        return chain

    def inherit(self, db: sqlite3.Connection, ctx: _ToolContext, value: Any) -> dict[str, Any]:
        self.s.evidence.revision(db, ctx.session_id, value.expected_revision)
        receipt = db.execute(
            "SELECT * FROM read_receipts WHERE id=? AND session_id=?",
            (value.read_receipt_id, ctx.session_id),
        ).fetchone()
        if receipt is None:
            raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Current Session receipt required.")
        item = self.item(db, ctx.session_id, receipt["item_id"])
        ref = json.loads(receipt["resource_ref_json"])
        if (
            item["resource_type"] != "session"
            or ref != self.resource(item)
            or item["scope"] not in {"evidence", "full"}
        ):
            raise DomainError(ErrorCode.NOT_ADMITTED, "Pinned evidence scope is required.")
        self.authorize(db, ctx.session_id, json.loads(receipt["content_dependencies_json"]))
        _, state = self.checkpoint(
            db, ctx.session_id, item["target_session_id"], item["checkpoint_id"]
        )
        parent = next(
            (r for r in state["tables"]["evidence"] if r["id"] == value.parent_evidence_id), None
        )
        if parent is None:
            raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Parent is not in this checkpoint.")
        self.lineage(db, parent["id"])
        quote = self.s._load_blob(db, parent["quote_ref"])
        segments = json.loads(receipt["segments_json"])
        if not any(
            b.get("evidence_id") == parent["id"]
            and b.get("evidence_part") == "quote"
            and b.get("complete")
            and b["text"] == quote["text"]
            and b.get("origin_ref") == json.loads(parent["origin_ref_json"])
            and b.get("origin_locator") == json.loads(parent["locator_json"])
            and b.get("scope") == item["scope"]
            for b in segments
        ):
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED,
                "Receipt must deliver the complete parent quote and reference.",
            )
        if value.origin_ref.model_dump(mode="json") != json.loads(
            parent["origin_ref_json"]
        ) or value.locator.model_dump(mode="json", exclude_none=True) != json.loads(
            parent["locator_json"]
        ):
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Inherited origin and locator cannot change."
            )
        eid = self.copy_evidence(db, ctx.session_id, parent, value.claim, value.read_receipt_id)
        self.s.evidence.bump(db, ctx.session_id)
        result = self.s.evidence.view(
            db, db.execute("SELECT * FROM evidence WHERE id=?", (eid,)).fetchone(), content=False
        )
        self.s._append_event(
            db,
            session_id=ctx.session_id,
            request_id=ctx.request_id,
            event_type="evidence.committed",
            actor_kind=ctx.actor_kind,
            payload={**result, "quote_ref": parent["quote_ref"]},
        )
        return {"evidence": result}

    def copy_evidence(
        self, db: sqlite3.Connection, sid: str, parent: Any, claim: str, receipt: str | None = None
    ) -> str:
        self.lineage(db, parent["id"])
        eid = str(uuid4())
        db.execute(
            "INSERT INTO evidence(id,session_id,origin_ref_json,locator_json,read_receipt_id,claim,"
            "quote_ref,quote_hash,parent_evidence_id,version_state,support_status,"
            "checked_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,'unavailable','unreviewed',NULL,?)",
            (
                eid,
                sid,
                parent["origin_ref_json"],
                parent["locator_json"],
                receipt,
                claim,
                parent["quote_ref"],
                parent["quote_hash"],
                parent["id"],
                self.s._now(),
            ),
        )
        return eid

    def fork_in(
        self, db: sqlite3.Connection, sid: str, v: dict[str, Any], op: str
    ) -> dict[str, Any]:
        self.s.evidence.revision(db, sid, v["expected_revision"])
        cp, state = self.checkpoint(db, sid, sid, v["checkpoint_id"])
        self.authorize(db, sid, self.dependencies(state))
        parent = state["tables"]["sessions"][0]
        backend = v.get("backend") or parent["default_connector"]
        if backend != "native":
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Unknown Backend.")
        items = [r for r in state["tables"]["workspace_items"] if not r["removed_at"]]
        budget = state["tables"]["workspaces"][0]
        for kind in ("file", "session"):
            if sum(r["resource_type"] == kind for r in items) > budget[f"{kind}_capacity"]:
                raise DomainError(ErrorCode.CAPACITY_EXCEEDED, "Fork exceeds inherited capacity.")
        for item in items:
            if item["resource_type"] == "file":
                self.s._assert_source_in_session_project(db, sid, item["source_id"])
            else:
                _, attached = self.checkpoint(
                    db, sid, item["target_session_id"], item["checkpoint_id"]
                )
                self.authorize(db, sid, self.dependencies(attached))
        child, wid, now = str(uuid4()), str(uuid4()), self.s._now()
        db.execute(
            "INSERT INTO sessions(id,project_id,title,status,task_state_json,parent_session_id,"
            "parent_checkpoint_id,default_connector,created_at,updated_at) VALUES "
            "(?,?,?,'paused',?,?,?,?,?,?)",
            (
                child,
                parent["project_id"],
                v.get("title") or f"Fork: {parent['title']}",
                parent["task_state_json"],
                sid,
                cp["id"],
                backend,
                now,
                now,
            ),
        )
        config = {
            k: val
            for k, val in budget.items()
            if k.startswith("max_") or k.endswith("_capacity") or k == "tool_timeout_seconds"
        }
        values = {"id": wid, "session_id": child, **config}
        db.execute(
            f"INSERT INTO workspaces({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
            list(values.values()),
        )
        if v.get("start"):
            objective = json.loads(parent["task_state_json"]).get("objective", "")
            if not objective:
                raise DomainError(ErrorCode.INVALID_STATE, "Fork start requires a saved objective.")
            self.s.sessions.charge_history(db, child, len(objective))
        for item in items:
            copied = {
                **item,
                "id": str(uuid4()),
                "workspace_id": wid,
                "candidate_id": None,
                "actor_json": self.s._json({"kind": "human"}),
                "admitted_at": now,
                "reason": "Inherited from parent checkpoint",
            }
            db.execute(
                f"INSERT INTO workspace_items({','.join(copied)}) "
                f"VALUES ({','.join('?' for _ in copied)})",
                list(copied.values()),
            )
        evidence_map = {
            r["id"]: self.copy_evidence(db, child, r, r["claim"])
            for r in state["tables"]["evidence"]
        }
        task = json.loads(parent["task_state_json"])
        for conclusion in task.get("conclusions", []):
            conclusion["evidence_ids"] = [
                evidence_map.get(e, e) for e in conclusion.get("evidence_ids", [])
            ]
        db.execute("UPDATE sessions SET task_state_json=? WHERE id=?", (self.s._json(task), child))
        self.s._append_event(
            db,
            session_id=child,
            request_id=v["request_id"],
            event_type="session.forked",
            payload={
                "parent_session_id": sid,
                "parent_checkpoint_id": cp["id"],
                "evidence_mapping": evidence_map,
                "content_dependencies": self.dependencies(state),
            },
            actor_kind="human",
        )
        result = {
            "operation_id": op,
            "session_id": child,
            "status": "paused",
            "parent_checkpoint_id": cp["id"],
        }
        db.execute(
            "UPDATE operations SET "
            "status='succeeded',phase='completed',result_json=?,updated_at=? WHERE id=?",
            (self.s._json(result), now, op),
        )
        self.s.sessions.checkpoint_in(db, child, str(uuid4()))
        return result

    def fork(self, sid: str, v: dict[str, Any]) -> dict[str, Any]:
        self.s.sessions.assert_writable(sid)
        with self.s._session_lock(sid), self.s._connection(write=True) as db:
            digest, cached = self.s.sessions._cached(db, sid, v["request_id"], "fork", v)
            if cached:
                self.s.sessions.authorize_history(db, cached["session_id"])
                return cached
            op, now = str(uuid4()), self.s._now()
            db.execute(
                "INSERT INTO operations(id,scope_kind,scope_id,request_id,kind,status,"
                "created_at,updated_at) "
                "VALUES (?,'session',?,?,'fork','running',?,?)",
                (op, sid, v["request_id"], now, now),
            )
            result = self.fork_in(db, sid, v, op)
            self.s.sessions._cache(db, sid, v["request_id"], digest, result)
            return result

    def commit_event(self, db: sqlite3.Connection, ctx: _ToolContext, value: Any) -> dict[str, Any]:
        receipt = db.execute(
            "SELECT * FROM read_receipts WHERE id=? AND session_id=?",
            (value.read_receipt_id, ctx.session_id),
        ).fetchone()
        ref = value.origin_ref.model_dump(mode="json")
        if receipt is None or json.loads(receipt["resource_ref_json"]) != ref:
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Receipt does not cover the Session reference."
            )
        item = self.item(db, ctx.session_id, receipt["item_id"])
        if self.resource(item) != ref:
            raise DomainError(ErrorCode.STALE_RESOURCE, "Receipt checkpoint was refreshed.")
        loc = value.locator.model_dump(mode="json", exclude_none=True)
        if (
            loc["kind"] != "events"
            or not loc.get("block_id")
            or not loc.get("event_id")
            or loc.get("start_char") is None
            or loc.get("end_char") is None
            or loc["from_seq"] != loc["to_seq"]
        ):
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED,
                "Event evidence requires one block and exact character bounds.",
            )
        segment = next(
            (
                b
                for b in json.loads(receipt["segments_json"])
                if b["block_id"] == loc["block_id"]
                and b["event_id"] == loc["event_id"]
                and b["seq"] == loc["from_seq"]
            ),
            None,
        )
        if (
            segment is None
            or segment["scope"] != item["scope"]
            or segment["section"] not in SCOPES[item["scope"]]
            or loc["start_char"] < segment["start_char"]
            or loc["end_char"] > segment["end_char"]
            or loc["start_char"] >= loc["end_char"]
        ):
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Event interval is not covered by this receipt."
            )
        self.authorize(db, ctx.session_id, segment["dependencies"])
        if loc.get("section") not in (None, segment["section"]):
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Evidence section does not match its block."
            )
        loc["section"] = segment["section"]
        quote = segment["text"][
            loc["start_char"] - segment["start_char"] : loc["end_char"] - segment["start_char"]
        ]
        blob = self.s._store_blob(
            db,
            {
                "text": quote,
                "dependencies": segment["dependencies"],
                "provenance": segment["provenance"],
            },
        )
        eid, digest = str(uuid4()), "sha256:" + hashlib.sha256(quote.encode()).hexdigest()
        db.execute(
            "INSERT INTO evidence(id,session_id,origin_ref_json,locator_json,read_receipt_id,claim,"
            "quote_ref,quote_hash,version_state,support_status,checked_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,'valid','agent_asserted',?,?)",
            (
                eid,
                ctx.session_id,
                self.s._json(ref),
                self.s._json(loc),
                value.read_receipt_id,
                value.claim,
                blob,
                digest,
                self.s._now(),
                self.s._now(),
            ),
        )
        self.s.evidence.bump(db, ctx.session_id)
        result = self.s.evidence.view(
            db, db.execute("SELECT * FROM evidence WHERE id=?", (eid,)).fetchone(), content=False
        )
        self.s._append_event(
            db,
            session_id=ctx.session_id,
            request_id=ctx.request_id,
            event_type="evidence.committed",
            actor_kind=ctx.actor_kind,
            payload={**result, "quote_ref": blob},
        )
        return {"evidence": result}

    def verify_session_resource(
        self, db: sqlite3.Connection, sid: str, row: Any, table: str
    ) -> dict[str, Any]:
        ref = json.loads(row["origin_ref_json"]) if table == "evidence" else self.resource(row)
        try:
            _, state = self.checkpoint(db, sid, ref["session_id"], ref["checkpoint_id"])
            self.authorize(db, sid, self.dependencies(state))
            status, code = "valid", None
            if table == "evidence":
                locator = json.loads(row["locator_json"])
                pinned = {
                    "target_session_id": ref["session_id"],
                    "checkpoint_id": ref["checkpoint_id"],
                    "scope": "full",
                }
                sections = [locator["section"]] if locator.get("section") else list(SCOPES["full"])
                blocks = [b for section in sections for b in self.blocks(db, sid, pinned, section)]
                block = next(
                    (
                        b
                        for b in blocks
                        if b["event_id"] == locator.get("event_id")
                        and b["block_id"] == locator.get("block_id")
                        and b["seq"] == locator["from_seq"] == locator["to_seq"]
                    ),
                    None,
                )
                start, end = locator.get("start_char", 0), locator.get("end_char", 0)
                actual = (
                    block["text"][start:end]
                    if block and 0 <= start < end <= len(block["text"])
                    else ""
                )
                if (
                    not actual
                    or "sha256:" + hashlib.sha256(actual.encode()).hexdigest() != row["quote_hash"]
                ):
                    status, code = "stale", "STALE_RESOURCE"
        except DomainError as exc:
            status = "forbidden" if exc.code == ErrorCode.PERMISSION_DENIED else "unavailable"
            code = exc.code.value
        now = self.s._now()
        db.execute(
            f"UPDATE {table} SET version_state=?,checked_at=? WHERE id=?", (status, now, row["id"])
        )
        result = {
            "id": row["id"],
            "version_state": status,
            "failure_code": code,
            "checked_at": now,
            "current_version": ref["checkpoint_id"],
        }
        if table == "evidence" or status != row["version_state"]:
            self.s._append_event(
                db,
                session_id=sid,
                request_id=str(uuid4()),
                event_type="evidence.verified" if table == "evidence" else "resource.stale",
                payload=result,
                actor_kind="system",
            )
        return result
