from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.canonical import canonical_hash
from lychee_rag.contracts.models import DirectoryScope
from lychee_rag.contracts.tools import (
    SourceDirectoryStatsResult,
    SourceInventoryRequest,
    SourceInventoryResult,
    WorkspaceDirectoryScopeRequest,
)
from lychee_rag.domain.errors import DomainError

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService, _ToolContext


class InventoryManager:
    def __init__(self, service: LycheeService) -> None:
        self.s = service

    @staticmethod
    def scope_from_candidate(row: Any) -> dict[str, Any] | None:
        for discovery in reversed(json.loads(row["discoveries_json"])):
            if discovery.get("method") == "inventory" and discovery.get("directory_scope"):
                return DirectoryScope.model_validate(discovery["directory_scope"]).model_dump(
                    mode="json"
                )
        return None

    @classmethod
    def scope_views(cls, rows: Any) -> list[dict[str, Any]]:
        scopes = []
        for row in rows:
            scope = cls.scope_from_candidate(row)
            if scope is not None and scope["removed_at"] is None:
                scopes.append(scope)
        return scopes

    def scopes_in(self, db: sqlite3.Connection, sid: str) -> list[dict[str, Any]]:
        return self.scope_views(
            db.execute(
                "SELECT * FROM candidates WHERE session_id=? AND directory_source_id IS NOT NULL "
                "ORDER BY created_at,id",
                (sid,),
            ).fetchall()
        )

    def result(self, sid: str, query_id: str) -> dict[str, Any]:
        with self.s._connection() as db:
            self.s._session_row(db, sid)
            row = db.execute(
                "SELECT result_ref FROM tool_calls WHERE session_id=? AND request_id=? "
                "AND tool IN ('source.inventory','source.directory_stats','workspace.scope') "
                "AND status='completed'",
                (sid, query_id),
            ).fetchone()
            if row is None or not row["result_ref"]:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Inventory query was not found.")
            data = self.s._load_blob(db, row["result_ref"])
            data.pop("returned_chars", None)
            data.pop("charged_chars", None)
            self.s.evidence.authorize_result(db, sid, data)
            model = (
                SourceInventoryResult if "directory_scope" in data else SourceDirectoryStatsResult
            )
            return model.model_validate(data).model_dump(mode="json")

    def retrieval_scopes_in(
        self, db: sqlite3.Connection, sid: str, source_id: str
    ) -> list[dict[str, Any]] | None:
        scopes = self.scopes_in(db, sid)
        if not scopes:
            return None
        exclusive = [scope for scope in scopes if scope["exclusive"]]
        if exclusive:
            scopes = exclusive
        for scope in scopes:
            self.validate_scope(db, sid, scope)
        return [scope for scope in scopes if scope["directory_ref"]["source_id"] == source_id]

    def assert_change_allowed(
        self, db: sqlite3.Connection, sid: str, proposed: list[dict[str, Any]] | None = None
    ) -> None:
        if self.s._session_row(db, sid)["status"] == "running":
            raise DomainError(ErrorCode.INVALID_STATE, "调查正在运行，暂不可修改研究范围。")
        if not self.locked(db, sid):
            return
        previous = self.scopes_in(db, sid)
        previous = [scope for scope in previous if scope["exclusive"]] or previous
        if not previous:
            previous = [
                {
                    "directory_ref": {"source_id": row[0], "relative_path": ""},
                    "recursive": True,
                    "suffixes": [],
                }
                for row in db.execute(
                    "SELECT id FROM sources WHERE access_enabled=1 AND project_id="
                    "(SELECT project_id FROM sessions WHERE id=?)",
                    (sid,),
                )
            ]
        if proposed is None or any(
            not any(self.covers(new, old) for new in proposed) for old in previous
        ):
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "研究开始后只能扩大范围，不能缩小。",
            )

    @classmethod
    def covers(cls, new: dict[str, Any], old: dict[str, Any]) -> bool:
        new_ref, old_ref = new["directory_ref"], old["directory_ref"]
        if new_ref["source_id"] != old_ref["source_id"]:
            return False
        if new.get("file_ref"):
            return bool(new["file_ref"] == old.get("file_ref"))
        if old.get("file_ref"):
            return cls.matches_path(
                old_ref["relative_path"], new_ref["relative_path"], new["recursive"]
            ) and (
                not new["suffixes"]
                or old_ref["relative_path"].lower().endswith(tuple(new["suffixes"]))
            )
        same = new_ref["relative_path"] == old_ref["relative_path"]
        ancestor = not new_ref["relative_path"] or old_ref["relative_path"].startswith(
            new_ref["relative_path"] + "/"
        )
        return (
            (same and (new["recursive"] or not old["recursive"])) or (ancestor and new["recursive"])
        ) and (
            not new["suffixes"]
            or (bool(old["suffixes"]) and set(old["suffixes"]).issubset(new["suffixes"]))
        )

    def request_scope(
        self, db: sqlite3.Connection, value: WorkspaceDirectoryScopeRequest
    ) -> dict[str, Any]:
        ref = None
        path = self.s._directory_path(value.path)
        if value.file_id:
            row = db.execute(
                "SELECT * FROM files WHERE source_id=? AND id=?", (value.source_id, value.file_id)
            ).fetchone()
            if row is None:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "所选研究文件不存在于此资料源。")
            path = row["relative_path"]
            ref = {
                "type": "file",
                "source_id": value.source_id,
                "file_id": value.file_id,
                "version": value.expected_version or row["content_hash"],
            }
        return {
            "directory_ref": {"source_id": value.source_id, "relative_path": path},
            "recursive": value.recursive,
            "suffixes": value.suffixes,
            "file_ref": ref,
        }

    def locked(self, db: sqlite3.Connection, sid: str) -> bool:
        session = self.s._session_row(db, sid)
        return bool(
            session["status"] == "running"
            or db.execute(
                "SELECT 1 FROM messages WHERE session_id=? AND role='user' LIMIT 1", (sid,)
            ).fetchone()
        )

    def validate_scope(self, db: sqlite3.Connection, sid: str, scope: dict[str, Any]) -> None:
        ref = scope["directory_ref"]
        source = self.s._assert_source_in_session_project(db, sid, ref["source_id"])
        with SourceAccessor(
            Path(source["root_path"]),
            max_file_bytes=self.s.settings.max_source_file_bytes,
            document_cache_dir=self.s.settings.document_cache_dir,
        ) as accessor:
            stat = accessor.stat(ref["relative_path"])
        file_ref = scope.get("file_ref")
        if file_ref:
            row = db.execute(
                "SELECT * FROM files WHERE source_id=? AND id=?",
                (file_ref["source_id"], file_ref["file_id"]),
            ).fetchone()
            if row is None or row["status"] == "missing":
                raise DomainError(ErrorCode.RESOURCE_MISSING, "所选研究文件已不存在。")
            if row["status"] == "forbidden":
                raise DomainError(ErrorCode.PERMISSION_DENIED, "所选研究文件无访问权限。")
            if row["status"] == "unavailable" or not row["content_hash"]:
                raise DomainError(
                    ErrorCode.UNSUPPORTED_FORMAT,
                    "所选文件没有可读取的正文版本，不能单独设为研究范围。",
                    details={"relative_path": row["relative_path"]},
                )
            if (
                row["status"] != "valid"
                or row["content_hash"] != file_ref["version"]
                or row["relative_path"] != ref["relative_path"]
                or stat.is_directory
                or stat.size_bytes != row["size_bytes"]
                or stat.mtime_ns != row["mtime_ns"]
            ):
                raise DomainError(
                    ErrorCode.STALE_RESOURCE,
                    "所选研究文件已变化或失效，请新建研究重新选择。",
                    details={"relative_path": row["relative_path"]},
                )
        elif not stat.is_directory:
            raise DomainError(ErrorCode.RESOURCE_MISSING, "所选研究目录已不存在。")

    def allows_file(self, db: sqlite3.Connection, sid: str, file_id: str) -> bool:
        row = db.execute(
            "SELECT source_id,relative_path FROM files WHERE id=?", (file_id,)
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "File was not found.")
        return self.allows_path(
            row["relative_path"], self.retrieval_scopes_in(db, sid, row["source_id"]), file_id
        )

    def assert_file_allowed(self, db: sqlite3.Connection, sid: str, file_id: str) -> None:
        if not self.allows_file(db, sid, file_id):
            raise DomainError(ErrorCode.PERMISSION_DENIED, "该文件不在当前研究范围内。")

    def allows_dependencies(
        self, db: sqlite3.Connection, sid: str, dependencies: list[dict[str, Any]]
    ) -> bool:
        scopes = self.scopes_in(db, sid)
        if not scopes:
            return True
        scopes = [scope for scope in scopes if scope["exclusive"]] or scopes
        return all(
            self.allows_file(db, sid, dep["file_id"])
            if dep.get("file_id")
            else any(
                scope["directory_ref"] == {"source_id": dep.get("source_id"), "relative_path": ""}
                and not scope.get("file_ref")
                and scope["recursive"]
                and not scope["suffixes"]
                for scope in scopes
            )
            for dep in dependencies
        )

    @staticmethod
    def matches_path(relative_path: str, path: str, recursive: bool) -> bool:
        prefix = path + "/" if path else ""
        if not relative_path.startswith(prefix):
            return False
        return recursive or "/" not in relative_path[len(prefix) :]

    @classmethod
    def allows_path(
        cls, relative_path: str, scopes: list[dict[str, Any]] | None, file_id: str | None = None
    ) -> bool:
        if scopes is None:
            return True
        return any(
            (
                scope["file_ref"]["file_id"] == file_id
                if scope.get("file_ref")
                else cls.matches_path(
                    relative_path, scope["directory_ref"]["relative_path"], scope["recursive"]
                )
            )
            and (not scope["suffixes"] or relative_path.lower().endswith(tuple(scope["suffixes"])))
            for scope in scopes
        )

    def query_in(
        self,
        db: sqlite3.Connection,
        ctx: _ToolContext,
        value: SourceInventoryRequest,
        *,
        save_scope: bool = True,
        replace_existing: bool = True,
        scope_checked: bool = False,
        catalog: dict[str, list[sqlite3.Row]] | None = None,
    ) -> dict[str, Any]:
        path = self.s._directory_path(value.path)
        source = self.s._assert_source_in_session_project(db, ctx.session_id, value.source_id)
        selection = value if isinstance(value, WorkspaceDirectoryScopeRequest) else None
        if save_scope and not scope_checked:
            self.assert_change_allowed(db, ctx.session_id)
            existing_scopes = self.scopes_in(db, ctx.session_id)
            if not selection and any(scope["exclusive"] for scope in existing_scopes):
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    "研究范围已选择；目录统计请使用 source.directory_stats。",
                )
        file_ref = None
        if selection and selection.file_id:
            row = db.execute(
                "SELECT * FROM files WHERE source_id=? AND id=?",
                (value.source_id, selection.file_id),
            ).fetchone()
            if row is None:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "所选研究文件不存在于此资料源。")
            path = row["relative_path"]
            file_ref = {
                "type": "file",
                "source_id": value.source_id,
                "file_id": row["id"],
                "version": selection.expected_version or row["content_hash"],
            }
            self.validate_scope(
                db,
                ctx.session_id,
                {
                    "directory_ref": {"source_id": value.source_id, "relative_path": path},
                    "file_ref": file_ref,
                },
            )
        if not file_ref:
            with SourceAccessor(
                Path(source["root_path"]),
                max_file_bytes=self.s.settings.max_source_file_bytes,
                document_cache_dir=self.s.settings.document_cache_dir,
            ) as accessor:
                if not accessor.stat(path).is_directory:
                    raise DomainError(
                        ErrorCode.INVALID_ARGUMENT, "Inventory scope must be a directory."
                    )
        rows = catalog.get(value.source_id) if catalog is not None else None
        if rows is None:
            rows = db.execute(
                "SELECT id,relative_path,media_type,status,scan_generation FROM files "
                "WHERE source_id=? AND status!='missing' ORDER BY relative_path,id",
                (value.source_id,),
            ).fetchall()
            if catalog is not None:
                catalog[value.source_id] = rows
        scopes = (
            self.retrieval_scopes_in(db, ctx.session_id, value.source_id)
            if not save_scope
            else None
        )
        matching = []
        prefix = path + "/" if path else ""
        for row in rows:
            relative = str(row["relative_path"])
            if not self.allows_path(relative, scopes, row["id"]):
                continue
            if file_ref:
                if row["id"] == file_ref["file_id"]:
                    matching.append(row)
                continue
            if not relative.startswith(prefix):
                continue
            remaining = relative[len(prefix) :]
            if not value.recursive and "/" in remaining:
                continue
            if value.suffixes and not relative.lower().endswith(tuple(value.suffixes)):
                continue
            matching.append(row)
        restricted = sum(row["status"] == "forbidden" for row in matching)
        visible = [row for row in matching if row["status"] != "forbidden"]
        binding = {
            "kind": "source.inventory",
            "sid": ctx.session_id,
            "principal": ctx.principal_id,
            "source_id": value.source_id,
            "path": path,
            "recursive": value.recursive,
            "suffixes": value.suffixes,
            "generation": source["scan_generation"],
            "snapshot": canonical_hash([dict(row) for row in matching]),
        }
        offset = self.s.history.offset(value.cursor, binding)
        if offset < 0 or (value.cursor and offset >= len(visible)):
            raise DomainError(ErrorCode.CURSOR_INVALID, "Inventory cursor is out of range.")
        page = visible[offset : offset + value.limit]
        next_offset = offset + len(page)
        next_cursor = (
            self.s._cursor.encode({**binding, "offset": next_offset})
            if next_offset < len(visible)
            else None
        )
        status_counts: dict[str, int] = {}
        for row in visible:
            status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
        scan_complete = source["status"] == "ready" and not restricted
        catalogued = bool(file_ref) or any(
            self.matches_path(row["relative_path"], path, True) for row in rows
        )
        if not save_scope and not catalogued:
            scan_complete = False
        result = {
            "query_id": ctx.request_id,
            "source_id": value.source_id,
            "path": path,
            "recursive": value.recursive,
            "suffixes": value.suffixes,
            "count_scope": "catalog_snapshot",
            "total_files": len(visible),
            "status_counts": status_counts,
            "restricted_files": restricted,
            "scan_generation": source["scan_generation"],
            "source_status": source["status"],
            "scan_complete": scan_complete,
            "directory_status": "catalogued" if catalogued else "empty_or_unindexed",
            "page_complete": next_cursor is None,
            "entries": [
                {
                    "type": "file",
                    "file_id": row["id"],
                    "relative_path": row["relative_path"],
                    "media_type": row["media_type"],
                    "status": row["status"],
                }
                for row in page
            ],
            "next_cursor": next_cursor,
        }
        if not save_scope:
            return result
        existing = db.execute(
            "SELECT * FROM candidates WHERE session_id=? AND directory_source_id=? "
            "AND directory_path=? ORDER BY created_at,id LIMIT 1",
            (ctx.session_id, value.source_id, path),
        ).fetchone()
        scope_id = existing["id"] if existing is not None else str(uuid4())
        now = self.s._now()
        scope = DirectoryScope(
            id=scope_id,
            directory_ref={"source_id": value.source_id, "relative_path": path},
            file_ref=file_ref,
            exclusive=bool(selection and selection.replace),
            recursive=False if file_ref else value.recursive,
            suffixes=value.suffixes,
            query_id=ctx.request_id,
            total_files=len(visible),
            scan_generation=source["scan_generation"],
            scan_complete=scan_complete,
            reason="目录检索范围；不准入或读取正文文件",
            actor={"kind": ctx.actor_kind, "principal_id": ctx.principal_id},
            queried_at=now,
        ).model_dump(mode="json")
        if selection and selection.replace and replace_existing:
            for previous in db.execute(
                "SELECT * FROM candidates WHERE session_id=? AND directory_source_id IS NOT NULL",
                (ctx.session_id,),
            ).fetchall():
                if previous["id"] != scope_id:
                    self.mark_removed(db, previous, now, replacement=True)
        discoveries = self.s._decode(existing["discoveries_json"], []) if existing else []
        discoveries = [item for item in discoveries if item.get("method") != "inventory"]
        discoveries.append(
            {
                "method": "inventory",
                "query": path,
                "request_id": ctx.request_id,
                "index_generation": str(source["scan_generation"]),
                "directory_scope": scope,
            }
        )
        if existing is None:
            db.execute(
                "INSERT INTO candidates(id,session_id,directory_source_id,directory_path,"
                "discoveries_json,created_at) VALUES (?,?,?,?,?,?)",
                (scope_id, ctx.session_id, value.source_id, path, self.s._json(discoveries), now),
            )
        else:
            db.execute(
                "UPDATE candidates SET discoveries_json=? WHERE id=?",
                (self.s._json(discoveries), scope_id),
            )
        workspace = self.s._workspace_row(db, ctx.session_id)
        revision = int(workspace["revision"]) + 1
        db.execute("UPDATE workspaces SET revision=? WHERE id=?", (revision, workspace["id"]))
        db.execute(
            "UPDATE sessions SET revision=revision+1,updated_at=? WHERE id=?", (now, ctx.session_id)
        )
        self.s._append_event(
            db,
            session_id=ctx.session_id,
            request_id=ctx.request_id,
            event_type="workspace.directory_queried",
            actor_kind=ctx.actor_kind,
            epoch=ctx.epoch,
            payload={
                "directory_scope": scope,
                "before_revision": revision - 1,
                "after_revision": revision,
            },
        )
        return {**result, "directory_scope": scope, "workspace_revision": revision}

    def mark_removed(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        removed_at: str,
        *,
        replacement: bool = False,
    ) -> None:
        scope = self.scope_from_candidate(row)
        if scope and not replacement:
            self.assert_change_allowed(db, row["session_id"])
        discoveries = self.s._decode(row["discoveries_json"], [])
        for discovery in reversed(discoveries):
            if discovery.get("method") == "inventory" and discovery.get("directory_scope"):
                discovery["directory_scope"]["removed_at"] = removed_at
                break
        db.execute(
            "UPDATE candidates SET discoveries_json=? WHERE id=?",
            (self.s._json(discoveries), row["id"]),
        )
