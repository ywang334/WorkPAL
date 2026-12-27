"""Receipt-backed evidence and explicit live-file version checks."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.models import FileResourceRef, TaskState
from lychee_rag.contracts.tools import (
    FLASH_SEARCH,
    EvidenceCommitManyRequest,
    EvidenceCommitRequest,
    EvidenceListRequest,
    EvidenceVerifyRequest,
    FlashEvidenceCommitRequest,
    SessionCheckpointRequest,
    TaskUpdateRequest,
    WorkspaceAddRequest,
    WorkspaceRefreshRequest,
)
from lychee_rag.domain.errors import DomainError
from lychee_rag.domain.source_numbers import missing_decimal_literals
from lychee_rag.domain.table import neighboring_table_literals, requested_table_number

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService, ToolExecutionResult, _ToolContext


class EvidenceManager:
    def __init__(self, service: LycheeService) -> None:
        self.s = service

    def authorize_request(self, sid: str, tool: str, args: dict[str, Any]) -> None:
        with self.s._connection() as db:
            if tool.startswith("evidence."):
                self.s.sessions.authorize_history(db, sid)
            if source := args.get("source_id"):
                self.s._assert_source_in_session_project(db, sid, source)

    def authorize_result(self, db: sqlite3.Connection, sid: str, result: Any) -> None:
        if isinstance(result, dict):
            if source := result.get("source_id"):
                self.s._assert_source_in_session_project(db, sid, source)
            if item_id := result.get("item_id"):
                item = db.execute(
                    "SELECT wi.*,w.session_id FROM workspace_items wi JOIN workspaces w "
                    "ON w.id=wi.workspace_id WHERE wi.id=?",
                    (item_id,),
                ).fetchone()
                if item and item["session_id"] == sid:
                    if item["resource_type"] == "file":
                        self.s._assert_source_in_session_project(db, sid, item["source_id"])
                        self.s.inventory.assert_file_allowed(db, sid, item["file_id"])
                    version = result.get("version") or result.get("resource_ref", {}).get("version")
                    if version and version != item["version"]:
                        raise DomainError(
                            ErrorCode.STALE_RESOURCE, "Cached content belongs to an old version."
                        )
            if file_id := result.get("file_id"):
                self.s.inventory.assert_file_allowed(db, sid, file_id)
            for value in result.values():
                self.authorize_result(db, sid, value)
        elif isinstance(result, list):
            for value in result:
                self.authorize_result(db, sid, value)

    def file_row(self, db: sqlite3.Connection, sid: str, file_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT f.*,s.root_path,s.access_enabled FROM files f JOIN sources s "
            "ON s.id=f.source_id JOIN sessions se ON se.project_id=s.project_id "
            "WHERE f.id=? AND se.id=?",
            (file_id, sid),
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "File was not found.")
        self.s._assert_source_in_session_project(db, sid, row["source_id"])
        return row  # type: ignore[no-any-return]

    def check_admission(self, sid: str, request: BaseModel) -> None:
        value = WorkspaceAddRequest.model_validate(request)
        for target in value.items:
            if target.type != "file":
                continue
            with self.s._connection() as db:
                row = self.file_row(db, sid, target.file_id)
                self.s.inventory.assert_file_allowed(db, sid, target.file_id)
            with SourceAccessor(
                Path(row["root_path"]),
                max_file_bytes=self.s.settings.max_source_file_bytes,
                document_cache_dir=self.s.settings.document_cache_dir,
            ) as accessor:
                accessor.load(
                    row["relative_path"],
                    expected_hash=target.expected_version or row["content_hash"],
                )

    @staticmethod
    def text_segments(
        text: str, start: int, *, full_text: str | None = None, start_offset: int = 0
    ) -> list[dict[str, Any]]:
        segments = []
        full = text if full_text is None else full_text
        position, through = 0, start_offset + len(text)
        for offset, complete in enumerate(re.findall(r"[^\n]*\n|[^\n]+$", full)):
            lo, hi = max(0, start_offset - position), min(len(complete), through - position)
            position += len(complete)
            if hi <= lo:
                continue
            line = complete[lo:hi]
            newline = line.endswith("\n")
            value: dict[str, Any] = {
                "line": start + offset,
                "text": line[:-1] if newline else line,
                "has_newline": newline,
            }
            if lo or hi < len(complete):
                value.update(start_char=lo, end_char=hi - int(newline))
            segments.append(value)
            if position >= through:
                break
        return segments

    @staticmethod
    def segments_locator(segments: list[dict[str, Any]]) -> dict[str, Any]:
        first, last = segments[0], segments[-1]
        result: dict[str, Any] = {"kind": "lines", "start": first["line"], "end": last["line"]}
        if "start_char" in first:
            result["start_char"] = first["start_char"]
        if "end_char" in last:
            result["end_char"] = last["end_char"]
        return result

    @staticmethod
    def quote(segments: list[dict[str, Any]], locator: dict[str, Any]) -> str:
        if locator["kind"] != "lines":
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Only file receipts are supported in M2."
            )
        by_line = {s["line"]: s for s in segments if "line" in s}
        chunks = []
        for line in range(locator["start"], locator["end"] + 1):
            seg = by_line.get(line)
            if seg is None:
                raise DomainError(
                    ErrorCode.QUOTE_NOT_COVERED,
                    "Receipt does not cover every requested line; use the read's actual_locator.",
                    details={"covered_lines": sorted(by_line)},
                )
            base = seg.get("start_char", 0)
            end = seg.get("end_char", base + len(seg["text"]))
            lo = locator.get("start_char") if line == locator["start"] else None
            hi = locator.get("end_char") if line == locator["end"] else None
            if lo is None:
                if base:
                    raise DomainError(
                        ErrorCode.QUOTE_NOT_COVERED, "Receipt only covers part of this line."
                    )
                lo = 0
            if hi is None:
                # A continuation can start mid-line and still include its newline.
                # Interior lines then reach their real end; the locator only puts
                # end_char on the final line. Truncated tails still need a bound.
                if "end_char" in seg and (line == locator["end"] or not seg["has_newline"]):
                    raise DomainError(
                        ErrorCode.QUOTE_NOT_COVERED, "A partial line requires character bounds."
                    )
                hi = end
            if lo < base or hi > end or hi < lo:
                raise DomainError(
                    ErrorCode.QUOTE_NOT_COVERED, "Character interval is outside the receipt."
                )
            chunks.append(seg["text"][lo - base : hi - base])
            if (
                seg["has_newline"]
                and hi == end
                and (line != locator["end"] or locator.get("end_char") is None)
            ):
                chunks.append("\n")
        quote = "".join(chunks)
        if not quote:
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Evidence cannot quote an empty interval."
            )
        return quote

    def view(
        self, db: sqlite3.Connection, row: sqlite3.Row, *, content: bool = True
    ) -> dict[str, Any]:
        ref = json.loads(row["origin_ref_json"])
        file = db.execute(
            "SELECT relative_path FROM files WHERE id=?", (ref.get("file_id"),)
        ).fetchone()
        value = {
            k: row[k]
            for k in (
                "id",
                "session_id",
                "read_receipt_id",
                "quote_hash",
                "parent_evidence_id",
                "version_state",
                "support_status",
                "checked_at",
                "created_at",
            )
        }
        value.update(
            origin_ref=ref,
            locator=json.loads(row["locator_json"]),
            relative_path=file["relative_path"] if file else None,
        )
        value["lineage"] = (
            self.s.history.lineage(db, row["parent_evidence_id"])
            if row["parent_evidence_id"]
            else []
        )
        if content:
            value.update(claim=row["claim"], quote=self.s._load_blob(db, row["quote_ref"])["text"])
        return value

    def list_human(
        self, sid: str, *, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        with self.s._connection() as db:
            self.s.sessions.authorize_history(db, sid)
            rows = db.execute(
                "SELECT * FROM evidence WHERE session_id=? ORDER BY created_at,id", (sid,)
            ).fetchall()
            offset = 0
            if cursor:
                decoded = self.s._cursor.decode(cursor)
                if decoded.get("sid") != sid or decoded.get("kind") != "evidence":
                    raise DomainError(
                        ErrorCode.CURSOR_INVALID, "Evidence cursor has a different scope."
                    )
                offset = int(decoded["offset"])
            values: list[dict[str, Any]] = []
            size = 0
            for row in rows[offset : offset + limit]:
                value = self.view(db, row)
                size += len(self.s._json(value).encode())
                if values and size > 120_000:
                    break
                values.append(value)
            next_offset = offset + len(values)
            return {
                "evidence": values,
                "next_cursor": self.s._cursor.encode(
                    {"kind": "evidence", "sid": sid, "offset": next_offset}
                )
                if next_offset < len(rows)
                else None,
            }

    def check_versions(
        self, sid: str, evidence_ids: list[str] | None = None, *, scoped: bool = False
    ) -> dict[str, Any]:
        with self.s._session_lock(sid):
            with self.s._connection() as db:
                self.s._session_row(db, sid)
                items = db.execute(
                    "SELECT wi.* FROM workspace_items wi JOIN workspaces w ON w.id=wi.workspace_id "
                    "WHERE w.session_id=? AND wi.removed_at IS NULL",
                    (sid,),
                ).fetchall()
                evidence = db.execute(
                    "SELECT * FROM evidence WHERE session_id=?", (sid,)
                ).fetchall()
                if scoped:
                    items = [
                        row
                        for row in items
                        if row["resource_type"] != "file"
                        or self.s.inventory.allows_file(db, sid, row["file_id"])
                    ]
                    if evidence_ids:
                        for row in evidence:
                            if row["id"] in evidence_ids and (
                                ref := json.loads(row["origin_ref_json"])
                            ).get("file_id"):
                                self.s.inventory.assert_file_allowed(db, sid, ref["file_id"])
                    evidence = [
                        row
                        for row in evidence
                        if not (ref := json.loads(row["origin_ref_json"])).get("file_id")
                        or self.s.inventory.allows_file(db, sid, ref["file_id"])
                    ]
                if evidence_ids and set(evidence_ids) - {r["id"] for r in evidence}:
                    raise DomainError(
                        ErrorCode.RESOURCE_NOT_FOUND, "Evidence was not found in this Session."
                    )
                refs = {r["file_id"] for r in items if r["file_id"]}
                refs.update(
                    ref["file_id"]
                    for r in evidence
                    if (ref := json.loads(r["origin_ref_json"])).get("file_id")
                )
            loaded: dict[str, Any] = {}
            states: dict[str, str] = {}
            for fid in refs:
                try:
                    with self.s._connection() as db:
                        row = self.file_row(db, sid, fid)
                    with SourceAccessor(
                        Path(row["root_path"]),
                        max_file_bytes=self.s.settings.max_source_file_bytes,
                        document_cache_dir=self.s.settings.document_cache_dir,
                    ) as accessor:
                        loaded[fid] = accessor.load(row["relative_path"])
                    states[fid] = "valid"
                except DomainError as exc:
                    states[fid] = (
                        "forbidden"
                        if exc.code in {ErrorCode.PERMISSION_DENIED, ErrorCode.PATH_OUTSIDE_SOURCE}
                        else "missing"
                        if exc.code in {ErrorCode.RESOURCE_MISSING, ErrorCode.RESOURCE_NOT_FOUND}
                        else "unavailable"
                    )
            results = []
            with self.s._connection(write=True) as db:
                now = self.s._now()
                changed = False
                for fid, value in loaded.items():
                    db.execute(
                        "UPDATE files SET"
                        " content_hash=?,text_hash=?,size_bytes=?,mtime_ns=?,"
                        "status='valid',updated_at=? WHERE id=?",
                        (
                            value.content_hash,
                            value.text_hash,
                            value.size_bytes,
                            value.mtime_ns,
                            now,
                            fid,
                        ),
                    )
                for table, rows in (("workspace_items", items), ("evidence", evidence)):
                    for row in rows:
                        if (table == "workspace_items" and row["resource_type"] == "session") or (
                            table == "evidence"
                            and json.loads(row["origin_ref_json"])["type"] == "session"
                        ):
                            result = self.s.history.verify_session_resource(db, sid, row, table)
                            results.append(result)
                            changed = changed or result["version_state"] != row["version_state"]
                            continue
                        ref = (
                            json.loads(row["origin_ref_json"])
                            if table == "evidence"
                            else {"file_id": row["file_id"], "version": row["version"]}
                        )
                        fid = ref["file_id"]
                        state = states[fid]
                        if state == "valid" and loaded[fid].content_hash != ref["version"]:
                            state = "stale"
                        if table == "evidence" and state == "valid":
                            actual = self.text_segments(loaded[fid].text, 1)
                            try:
                                quote = self.quote(actual, json.loads(row["locator_json"]))
                                if (
                                    "sha256:" + hashlib.sha256(quote.encode()).hexdigest()
                                    != row["quote_hash"]
                                ):
                                    state = "stale"
                            except DomainError:
                                state = "stale"
                        if row["version_state"] != state:
                            changed = True
                        db.execute(
                            f"UPDATE {table} SET version_state=?,checked_at=? WHERE id=?",
                            (state, now, row["id"]),
                        )
                        result = {
                            "id": row["id"],
                            "version_state": state,
                            "checked_at": now,
                            "current_version": loaded[fid].content_hash if fid in loaded else None,
                            "failure_code": None
                            if state == "valid"
                            else {
                                "stale": "STALE_RESOURCE",
                                "missing": "RESOURCE_MISSING",
                                "forbidden": "PERMISSION_DENIED",
                                "unavailable": "HISTORICAL_CONTENT_UNAVAILABLE",
                            }[state],
                        }
                        results.append(result)
                        if table == "evidence" or state != row["version_state"]:
                            self.s._append_event(
                                db,
                                session_id=sid,
                                request_id=str(uuid4()),
                                event_type="evidence.verified"
                                if table == "evidence"
                                else "resource.stale",
                                payload=result,
                                actor_kind="system",
                            )
                if changed:
                    db.execute(
                        "UPDATE sessions SET revision=revision+1,updated_at=? WHERE id=?",
                        (now, sid),
                    )
            return {"results": [r for r in results if not evidence_ids or r["id"] in evidence_ids]}

    def execute(self, context: _ToolContext, request: BaseModel) -> ToolExecutionResult:
        try:
            deadline = None
            if isinstance(request, FlashEvidenceCommitRequest):
                assert context.authorization is not None
                deadline = (
                    context.authorization.expires_at - self.s.settings.flash_answer_reserve_seconds
                )
                self._check_commit_deadline(deadline)
                request = self._flash_batch(context, request)
            if context.tool == "workspace.refresh":
                with self.s._connection() as db:
                    item = self.s.history.item(
                        db,
                        context.session_id,
                        WorkspaceRefreshRequest.model_validate(request).item_id,
                    )
                if item["resource_type"] == "session":
                    return self.s.history.execute(context, request)
                return self.refresh(context, WorkspaceRefreshRequest.model_validate(request))
            if context.tool == "evidence.verify":
                value = EvidenceVerifyRequest.model_validate(request)
                with self.s._connection() as db:
                    self.revision(db, context.session_id, value.expected_revision)
                data = self.check_versions(context.session_id, value.evidence_ids, scoped=True)
                with self.s._connection(write=True, session_id=context.session_id) as db:
                    return self.s._finish_success(db, context, data)
            verified: dict[tuple[str, str, str], FileResourceRef] = {}
            if context.tool in {"evidence.commit", "evidence.commit_many"}:
                if context.tool == "evidence.commit":
                    single = EvidenceCommitRequest.model_validate(request)
                    refs = (
                        [single.origin_ref]
                        if single.origin_ref.type == "file" and not single.parent_evidence_id
                        else []
                    )
                else:
                    batch_request = EvidenceCommitManyRequest.model_validate(request)
                    refs = [item.origin_ref for item in batch_request.items]
                for ref in refs:
                    key = (ref.source_id, ref.file_id, ref.version)
                    if key in verified:
                        continue
                    read = partial(self._verify_commit_file, context.session_id, ref, deadline)
                    if deadline is None:
                        read()
                    else:
                        self.s.indexing.readonly_until(deadline, read)
                    verified[key] = ref
            check_deadline = (
                partial(self._check_commit_deadline, deadline) if deadline is not None else None
            )
            with self.s._connection(
                write=True, session_id=context.session_id, before_commit=check_deadline
            ) as db:
                self._check_commit_deadline(deadline)
                if context.tool == "evidence.commit":
                    data = self.commit(db, context, EvidenceCommitRequest.model_validate(request))
                elif context.tool == "evidence.commit_many":
                    data = self.commit_many(
                        db, context, EvidenceCommitManyRequest.model_validate(request)
                    )
                    if deadline is not None:
                        # An earlier file may change while a later version is being read.
                        for ref in verified.values():
                            self._check_commit_deadline(deadline)
                            self.assert_file_version(
                                db, context.session_id, ref.model_dump(), deadline=deadline
                            )
                elif context.tool == "evidence.list":
                    return self.list_tool(db, context, EvidenceListRequest.model_validate(request))
                elif context.tool == "session.checkpoint":
                    value_cp = SessionCheckpointRequest.model_validate(request)
                    self.revision(db, context.session_id, value_cp.expected_revision)
                    self.bump(db, context.session_id)
                    data = self.s.sessions.checkpoint_in(db, context.session_id, context.request_id)
                else:
                    value_task = TaskUpdateRequest.model_validate(request)
                    self.revision(db, context.session_id, value_task.expected_revision)
                    session = self.s._session_row(db, context.session_id)
                    if context.actor_kind == "agent" and value_task.objective is not None:
                        raise DomainError(
                            ErrorCode.PERMISSION_DENIED,
                            "The user objective cannot be changed by an Agent.",
                        )
                    task = json.loads(session["task_state_json"])
                    task.update(
                        value_task.model_dump(
                            exclude={"request_id", "expected_revision"}, exclude_none=True
                        )
                    )
                    try:
                        task = TaskState.model_validate(task).model_dump(mode="json")
                    except ValidationError as exc:
                        raise DomainError(
                            ErrorCode.INVALID_ARGUMENT, "Invalid TaskState fields."
                        ) from exc
                    for conclusion in task["conclusions"]:
                        if (
                            context.actor_kind == "agent"
                            and value_task.conclusions is not None
                            and conclusion["source"] != "agent"
                        ):
                            raise DomainError(
                                ErrorCode.PERMISSION_DENIED,
                                "Agent conclusions must retain Agent provenance.",
                            )
                        for eid in conclusion["evidence_ids"]:
                            if not db.execute(
                                "SELECT 1 FROM evidence WHERE id=? AND session_id=?",
                                (eid, context.session_id),
                            ).fetchone():
                                raise DomainError(
                                    ErrorCode.RESOURCE_NOT_FOUND,
                                    "Conclusion evidence is outside this Session.",
                                )
                    db.execute(
                        "UPDATE sessions SET task_state_json=? WHERE id=?",
                        (self.s._json(task), context.session_id),
                    )
                    self.bump(db, context.session_id)
                    # Agent receives only its submitted fields, never free historical context.
                    visible_task = (
                        task
                        if context.actor_kind == "human"
                        else {
                            key: task[key]
                            for key in value_task.model_fields_set
                            if key not in {"request_id", "expected_revision"}
                            and getattr(value_task, key) is not None
                        }
                    )
                    data = {
                        "task_state": visible_task,
                        "session_revision": value_task.expected_revision + 1,
                    }
                    self.s._append_event(
                        db,
                        session_id=context.session_id,
                        request_id=context.request_id,
                        event_type="task.updated",
                        payload={
                            "task_state": task,
                            "before_session_revision": value_task.expected_revision,
                            "session_revision": value_task.expected_revision + 1,
                        },
                        actor_kind=context.actor_kind,
                    )
                result = self.s._finish_success(db, context, data)
                self._check_commit_deadline(deadline)
                return result
        except DomainError as exc:
            self.s._finish_error(context, exc)
            raise

    @staticmethod
    def _check_commit_deadline(deadline: float | None) -> None:
        if deadline is not None and monotonic() >= deadline:
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "Evidence verification timed out.")

    def _verify_commit_file(
        self, sid: str, ref: FileResourceRef, deadline: float | None
    ) -> None:
        with self.s._connection() as db:
            row = self.file_row(db, sid, ref.file_id)
            self.s.inventory.assert_file_allowed(db, sid, ref.file_id)
            if row["source_id"] != ref.source_id:
                raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "File belongs to another source.")
        self._check_commit_deadline(deadline)
        with SourceAccessor(
            Path(row["root_path"]),
            max_file_bytes=self.s.settings.max_source_file_bytes,
            document_cache_dir=self.s.settings.document_cache_dir,
        ) as accessor:
            self._check_commit_deadline(deadline)
            accessor.load(row["relative_path"], expected_hash=ref.version)

    def _flash_batch(
        self, ctx: _ToolContext, request: FlashEvidenceCommitRequest
    ) -> EvidenceCommitManyRequest:
        assert ctx.flash_turn_id is not None
        # Preserve model order and the request index of each distinct claim for validation errors.
        claims_by_receipt: dict[str, dict[str, int]] = {}
        for index, item in enumerate(request.items):
            claims_by_receipt.setdefault(item.read_receipt_id, {}).setdefault(item.claim, index)
        with self.s._connection() as db:
            submitted = self.s.flash.submitted_receipts(db, ctx.session_id, ctx.flash_turn_id)
            papers = self.s.flash.restricted_papers(db, ctx.session_id, ctx.flash_turn_id)
            items = []
            for receipt_id, claims in claims_by_receipt.items():
                index = next(iter(claims.values()))
                if receipt_id in submitted:
                    raise DomainError(
                        ErrorCode.INVALID_ARGUMENT,
                        "本轮 Flash 已在先前批次提交该回执，不能再次使用。",
                        details={"batch_index": index, "read_receipt_id": receipt_id},
                    )
                receipt = db.execute(
                    "SELECT r.resource_ref_json,r.locator_json,r.item_id,r.segments_json,"
                    "r.returned_text_hash,tc.result_ref "
                    "FROM read_receipts r JOIN tool_calls tc ON tc.id=r.tool_call_id "
                    "AND tc.run_id=r.run_id AND tc.epoch=r.epoch "
                    "AND tc.session_id=r.session_id AND tc.request_id=r.request_id "
                    "JOIN backend_runs br ON br.id=tc.run_id AND br.epoch=tc.epoch "
                    "WHERE r.id=? AND r.session_id=? AND br.session_id=r.session_id "
                    "AND br.mode='flash' AND br.turn_id=? AND tc.tool=? "
                    "AND tc.status='completed' AND tc.result_ref IS NOT NULL",
                    (receipt_id, ctx.session_id, ctx.flash_turn_id, FLASH_SEARCH),
                ).fetchone()
                result = self.s._load_blob(db, receipt["result_ref"]) if receipt is not None else {}
                delivered = next(
                    (hit for hit in result.get("hits", []) if hit["receipt_id"] == receipt_id),
                    None,
                )
                if delivered is None:
                    raise DomainError(
                        ErrorCode.QUOTE_NOT_COVERED,
                        "回执必须来自本轮 Flash 检索交付的正文。",
                        details={"batch_index": index, "read_receipt_id": receipt_id},
                    )
                assert receipt is not None
                text = delivered["text"]
                locator = json.loads(receipt["locator_json"])
                ref = json.loads(receipt["resource_ref_json"])
                if papers and ref["file_id"] not in papers:
                    raise DomainError(
                        ErrorCode.QUOTE_NOT_COVERED,
                        "回执必须来自用户本轮指定的原文。",
                        details={"batch_index": index, "read_receipt_id": receipt_id},
                    )
                if (
                    delivered["resource_ref"] != ref
                    or delivered["item_id"] != receipt["item_id"]
                    or delivered["locator"] != locator
                    or self.quote(json.loads(receipt["segments_json"]), locator) != text
                    or "sha256:" + hashlib.sha256(text.encode()).hexdigest()
                    != receipt["returned_text_hash"]
                ):
                    raise DomainError(
                        ErrorCode.QUOTE_NOT_COVERED,
                        "Flash receipt does not match the delivered original.",
                        details={"batch_index": index, "read_receipt_id": receipt_id},
                    )
                # Validate separately so claims about different tables cannot hide a bad value.
                query_table = requested_table_number(result.get("query") or "")
                # The first line cannot establish a gutter if the receipt starts mid-line.
                original = text.partition("\n")[2] if locator.get("start_char") else text
                for claim, index in claims.items():
                    details = {"batch_index": index, "read_receipt_id": receipt_id}
                    number = requested_table_number(claim) or query_table
                    if number and (
                        misplaced := neighboring_table_literals(original, number, claim)
                    ):
                        raise DomainError(
                            ErrorCode.INVALID_ARGUMENT,
                            f"本批未保存: {', '.join(misplaced)} 只出现在表 {number} 的相邻栏。"
                            "请在目标表所在栏核对分组标签、模型行和列头；找不到时只标注原文位置。",
                            details=details,
                        )
                    if missing := missing_decimal_literals(claim, [text]):
                        raise DomainError(
                            ErrorCode.INVALID_ARGUMENT,
                            "本批未保存: 论点中的数值不在所选回执原文内。请改选本轮已交付的"
                            "回执或删除不支持的数值；表格需核对模型行、表头和条件。",
                            details={
                                **details,
                                "missing_decimal_literals": missing,
                                "literal_consistency_only": True,
                            },
                        )
                items.append(
                    {
                        "read_receipt_id": receipt_id,
                        "claim": "\n".join(claims),
                        "origin_ref": ref,
                        "locator": locator,
                    }
                )
            try:
                return EvidenceCommitManyRequest.model_validate(
                    {
                        "request_id": request.request_id,
                        "expected_revision": self.s._session_row(db, ctx.session_id)["revision"],
                        "items": items,
                    }
                )
            except ValidationError as exc:
                raise DomainError(
                    ErrorCode.INVALID_ARGUMENT,
                    "本批未保存: 归并后的证据不符合提交约束，请缩短论点。",
                    details={"errors": exc.errors(include_url=False, include_input=False)},
                ) from exc

    def revision(self, db: sqlite3.Connection, sid: str, expected: int) -> None:
        if self.s._session_row(db, sid)["revision"] != expected:
            raise DomainError(ErrorCode.REVISION_CONFLICT, "Session revision has changed.")

    def assert_valid(self, db: sqlite3.Connection, sid: str, eid: str) -> sqlite3.Row:
        """Validate stored provenance without rereading the original source body."""
        row = db.execute(
            "SELECT * FROM evidence WHERE id=? AND session_id=?", (eid, sid)
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Evidence is outside this Session.")
        if row["version_state"] != "valid" or row["support_status"] == "inherited_unverified":
            raise DomainError(
                ErrorCode.STALE_RESOURCE, "Conclusion Evidence requires verification."
            )
        ref = json.loads(row["origin_ref_json"])
        if ref["type"] != "file":
            raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Flash Evidence must be file-backed.")
        self.assert_file_version(db, sid, ref)
        stored = self.s._load_blob(db, row["quote_ref"])
        self.s.evidence.authorize_result(db, sid, stored.get("dependencies", []))
        quote = stored["text"]
        if "sha256:" + hashlib.sha256(quote.encode()).hexdigest() != row["quote_hash"]:
            raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Evidence quote hash mismatch.")
        if not row["parent_evidence_id"] and ref["type"] == "file":
            receipt = db.execute(
                "SELECT * FROM read_receipts WHERE id=? AND session_id=?",
                (row["read_receipt_id"], sid),
            ).fetchone()
            if receipt is None or json.loads(receipt["resource_ref_json"]) != ref:
                raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Evidence receipt is unavailable.")
            segments = json.loads(receipt["segments_json"])
            if segments and "line" not in segments[0]:
                old = segments[0]
                segments = self.text_segments(old["text"], old["start"])
                if segments and not old["text"].endswith("\n"):
                    segments[-1].update(start_char=0, end_char=len(segments[-1]["text"]))
            returned = "".join(
                part["text"] + ("\n" if part.get("has_newline") else "") for part in segments
            )
            if (
                "sha256:" + hashlib.sha256(returned.encode()).hexdigest()
                != receipt["returned_text_hash"]
            ):
                raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Evidence receipt hash mismatch.")
            if self.quote(segments, json.loads(row["locator_json"])) != quote:
                raise DomainError(ErrorCode.QUOTE_NOT_COVERED, "Evidence is outside its receipt.")
        return row  # type: ignore[no-any-return]

    def assert_file_version(
        self,
        db: sqlite3.Connection,
        sid: str,
        ref: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> None:
        file = self.file_row(db, sid, ref["file_id"])
        self.s.inventory.assert_file_allowed(db, sid, ref["file_id"])
        if file["status"] != "valid" or file["content_hash"] != ref["version"]:
            raise DomainError(ErrorCode.STALE_RESOURCE, "Evidence version changed.")
        # The optional worker uses the catalog row already read under the writer lock.
        # It can finish after rollback without accessing the transaction.
        def verify_stat() -> None:
            with SourceAccessor(
                Path(file["root_path"]),
                max_file_bytes=self.s.settings.max_source_file_bytes,
                document_cache_dir=self.s.settings.document_cache_dir,
            ) as accessor:
                stat = accessor.stat(file["relative_path"])
            if stat.size_bytes != file["size_bytes"] or stat.mtime_ns != file["mtime_ns"]:
                raise DomainError(ErrorCode.STALE_RESOURCE, "Verify changed Evidence before reuse.")

        if deadline is None:
            verify_stat()
        else:
            self.s.indexing.readonly_until(deadline, verify_stat)

    def bump(self, db: sqlite3.Connection, sid: str) -> None:
        db.execute(
            "UPDATE sessions SET revision=revision+1,updated_at=? WHERE id=?", (self.s._now(), sid)
        )

    def commit(
        self, db: sqlite3.Connection, ctx: _ToolContext, value: EvidenceCommitRequest
    ) -> dict[str, Any]:
        self.revision(db, ctx.session_id, value.expected_revision)
        if value.parent_evidence_id:
            return self.s.history.inherit(db, ctx, value)
        if value.origin_ref.type == "session":
            return self.s.history.commit_event(db, ctx, value)
        result = self._commit_file(db, ctx, value)
        self.bump(db, ctx.session_id)
        return result

    def commit_many(
        self, db: sqlite3.Connection, ctx: _ToolContext, value: EvidenceCommitManyRequest
    ) -> dict[str, Any]:
        """Atomically commit several file-backed Evidence records with one revision bump."""
        self.revision(db, ctx.session_id, value.expected_revision)
        committed: list[dict[str, Any]] = []
        for item in value.items:
            request = EvidenceCommitRequest(
                request_id=value.request_id,
                expected_revision=value.expected_revision,
                **item.model_dump(mode="json"),
            )
            record = self._commit_file(db, ctx, request)["evidence"]
            if ctx.flash_turn_id is not None:
                # A reused card can have been created with a different receipt.
                record["submitted_receipt_id"] = item.read_receipt_id
            committed.append(record)
        self.bump(db, ctx.session_id)
        return {"evidence": committed}

    def _commit_file(
        self, db: sqlite3.Connection, ctx: _ToolContext, value: EvidenceCommitRequest
    ) -> dict[str, Any]:
        receipt = db.execute(
            "SELECT * FROM read_receipts WHERE id=? AND session_id=?",
            (value.read_receipt_id, ctx.session_id),
        ).fetchone()
        ref = value.origin_ref.model_dump(mode="json")
        if receipt is None or json.loads(receipt["resource_ref_json"]) != ref:
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED, "Receipt does not cover this resource and version."
            )
        item = self.s._active_file_item(db, ctx.session_id, receipt["item_id"])
        if item["version"] != ref["version"]:
            raise DomainError(
                ErrorCode.STALE_RESOURCE, "Receipt belongs to the pre-refresh version."
            )
        segments = json.loads(receipt["segments_json"])
        # M1 rg receipts had a text+locator representation. Convert only delivered bytes.
        if segments and "line" not in segments[0]:
            old = segments[0]
            segments = self.text_segments(old["text"], old["start"])
            if segments and not old["text"].endswith("\n"):
                segments[-1].update(start_char=0, end_char=len(segments[-1]["text"]))
        locator = value.locator.model_dump(mode="json", exclude_none=True)
        quote = self.quote(segments, locator)
        if not quote.strip():
            raise DomainError(
                ErrorCode.QUOTE_NOT_COVERED,
                "Evidence cannot quote only whitespace; select non-blank text in this receipt.",
                details={"nonempty_lines": [s["line"] for s in segments if s["text"].strip()]},
            )
        digest = "sha256:" + hashlib.sha256(quote.encode()).hexdigest()
        existing = db.execute(
            "SELECT * FROM evidence WHERE session_id=? AND origin_ref_json=? "
            "AND locator_json=? AND quote_hash=? AND claim=? AND parent_evidence_id IS NULL "
            "ORDER BY created_at,id LIMIT 1",
            (ctx.session_id, self.s._json(ref), self.s._json(locator), digest, value.claim),
        ).fetchone()
        if existing is not None:
            return {
                "evidence": {
                    **self.view(db, existing, content=False),
                    "claim": value.claim,
                    "reused": True,
                }
            }
        eid, now = str(uuid4()), self.s._now()
        quote_ref = self.s._store_blob(db, {"text": quote, "dependencies": [ref]})
        db.execute(
            "INSERT INTO evidence(id,session_id,origin_ref_json,locator_json,read_receipt_id,claim,"
            "quote_ref,quote_hash,version_state,support_status,checked_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,'valid',?,?,?)",
            (
                eid,
                ctx.session_id,
                self.s._json(ref),
                self.s._json(locator),
                value.read_receipt_id,
                value.claim,
                quote_ref,
                digest,
                "agent_asserted" if ctx.actor_kind == "agent" else "unreviewed",
                now,
                now,
            ),
        )
        row = db.execute("SELECT * FROM evidence WHERE id=?", (eid,)).fetchone()
        result = self.view(db, row, content=False)
        result["claim"] = value.claim
        self.s._append_event(
            db,
            session_id=ctx.session_id,
            request_id=ctx.request_id,
            event_type="evidence.committed",
            payload={**result, "quote_ref": quote_ref},
            actor_kind=ctx.actor_kind,
        )
        return {"evidence": result}

    def list_tool(
        self, db: sqlite3.Connection, ctx: _ToolContext, value: EvidenceListRequest
    ) -> ToolExecutionResult:
        self.s.sessions.authorize_history(db, ctx.session_id)
        rows = db.execute(
            "SELECT * FROM evidence WHERE session_id=? AND (? IS NULL OR version_state=?) "
            "ORDER BY id",
            (ctx.session_id, value.version_state, value.version_state),
        ).fetchall()
        offset = 0
        if value.cursor:
            cursor = self.s._cursor.decode(value.cursor)
            if cursor.get("sid") != ctx.session_id or cursor.get("filter") != value.version_state:
                raise DomainError(
                    ErrorCode.CURSOR_INVALID, "Evidence cursor does not match the query."
                )
            offset = cursor["offset"]
        workspace = self.s._workspace_row(db, ctx.session_id)
        limits = self.s.history.available(db, ctx.session_id, workspace["max_response_chars"])
        items: list[dict[str, Any]] = []
        costs = {"file": 0, "session": 0}
        charged = 0
        for row in rows[offset : offset + value.limit]:
            ref = json.loads(row["origin_ref_json"])
            if ref.get("file_id") and not self.s.inventory.allows_file(
                db, ctx.session_id, ref["file_id"]
            ):
                continue
            item = self.view(db, row, content=value.include_content)
            cost = len(item.get("quote", "")) + len(item.get("claim", ""))
            category = item["origin_ref"]["type"]
            if charged + cost > limits["total"] or costs[category] + cost > limits[category]:
                if not items:
                    raise DomainError(
                        ErrorCode.READ_BUDGET_EXCEEDED,
                        "Evidence exceeds the read budget; use metadata or Human view.",
                    )
                break
            charged += cost
            costs[category] += cost
            items.append(item)
        if charged:
            self.s.history.charge(db, ctx, costs)
        next_offset = offset + len(items)
        data = {
            "evidence": items,
            "next_cursor": self.s._cursor.encode(
                {"sid": ctx.session_id, "filter": value.version_state, "offset": next_offset}
            )
            if next_offset < len(rows)
            else None,
        }
        return self.s._finish_success(db, ctx, data, charged_chars=charged, returned_chars=charged)

    def refresh(self, ctx: _ToolContext, value: WorkspaceRefreshRequest) -> ToolExecutionResult:
        if not value.target_version or value.checkpoint_id or value.scope:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "File refresh requires an explicit target_version."
            )
        with self.s._connection() as db:
            workspace = self.s._workspace_row(db, ctx.session_id)
            if workspace["revision"] != value.expected_revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace revision has changed.")
            item = db.execute(
                "SELECT * FROM workspace_items WHERE id=? AND workspace_id=? AND"
                " removed_at IS NULL",
                (value.item_id, workspace["id"]),
            ).fetchone()
            if item is None:
                raise DomainError(ErrorCode.NOT_ADMITTED, "Item is not admitted.")
            row = self.file_row(db, ctx.session_id, item["file_id"])
        with SourceAccessor(
            Path(row["root_path"]),
            max_file_bytes=self.s.settings.max_source_file_bytes,
            document_cache_dir=self.s.settings.document_cache_dir,
        ) as accessor:
            loaded = accessor.load(row["relative_path"], expected_hash=value.target_version)
        with self.s._connection(write=True) as db:
            self.s._assert_source_in_session_project(db, ctx.session_id, row["source_id"])
            workspace = self.s._workspace_row(db, ctx.session_id)
            if workspace["revision"] != value.expected_revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace changed during refresh.")
            now = self.s._now()
            db.execute(
                "UPDATE workspace_items SET"
                " version=?,version_state='valid',checked_at=?,reason=? WHERE id=?",
                (loaded.content_hash, now, value.reason, value.item_id),
            )
            db.execute(
                "UPDATE files SET"
                " content_hash=?,text_hash=?,status='valid',size_bytes=?,mtime_ns=?,"
                "updated_at=? WHERE id=?",
                (
                    loaded.content_hash,
                    loaded.text_hash,
                    loaded.size_bytes,
                    loaded.mtime_ns,
                    now,
                    row["id"],
                ),
            )
            db.execute("UPDATE workspaces SET revision=revision+1 WHERE id=?", (workspace["id"],))
            self.bump(db, ctx.session_id)
            updated = self.s._workspace_data(db, ctx.session_id)
            new_item = next(i for i in updated["items"] if i["id"] == value.item_id)
            self.s._append_event(
                db,
                session_id=ctx.session_id,
                request_id=ctx.request_id,
                event_type="workspace.item_refreshed",
                actor_kind=ctx.actor_kind,
                payload={
                    "item_id": value.item_id,
                    "old_version": item["version"],
                    "new_version": loaded.content_hash,
                    "reason": value.reason,
                    "before_revision": value.expected_revision,
                    "after_revision": updated["revision"],
                },
            )
            result = self.s._finish_success(
                db, ctx, {"item": new_item, "workspace_revision": updated["revision"]}
            )
        self.check_versions(ctx.session_id)
        return result

    def preview(self, sid: str, eid: str) -> dict[str, Any]:
        with self.s._connection() as db:
            evidence = db.execute(
                "SELECT * FROM evidence WHERE session_id=? AND id=?", (sid, eid)
            ).fetchone()
            if evidence is None:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Evidence was not found.")
            ref = json.loads(evidence["origin_ref_json"])
            if ref["type"] == "session":
                _, state = self.s.history.checkpoint(
                    db, sid, ref["session_id"], ref["checkpoint_id"]
                )
                self.s.history.authorize(db, sid, self.s.history.dependencies(state))
                return {
                    "evidence_id": eid,
                    "relative_path": None,
                    "locator": json.loads(evidence["locator_json"]),
                    "checkpoint_id": ref["checkpoint_id"],
                    "text": self.s._load_blob(db, evidence["quote_ref"])["text"],
                }
            row = self.file_row(db, sid, ref["file_id"])
            locator = json.loads(evidence["locator_json"])
        try:
            with SourceAccessor(
                Path(row["root_path"]),
                max_file_bytes=self.s.settings.max_source_file_bytes,
                document_cache_dir=self.s.settings.document_cache_dir,
            ) as accessor:
                loaded = accessor.load(row["relative_path"], expected_hash=ref["version"])
        except DomainError as exc:
            if exc.code in (ErrorCode.STALE_RESOURCE, ErrorCode.RESOURCE_MISSING):
                if Path(row["relative_path"]).suffix.lower() in {".pdf", ".docx"}:
                    from lychee_rag.document_import import cached_document

                    _, loaded, _ = cached_document(
                        self.s.settings.document_cache_dir, version=ref["version"],
                        max_file_bytes=self.s.settings.max_source_file_bytes,
                    )
                else:
                    raise DomainError(
                        ErrorCode.HISTORICAL_CONTENT_UNAVAILABLE,
                        "Original version is unavailable. The recorded quote remains in Evidence.",
                    ) from exc
            else:
                raise
        quote = self.quote(self.text_segments(loaded.text, 1), locator)
        return {
            "evidence_id": eid,
            "relative_path": row["relative_path"],
            "locator": locator,
            "version": ref["version"],
            "text": quote,
            "full_text": loaded.text,
        }
