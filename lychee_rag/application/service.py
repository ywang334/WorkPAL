"""M1 local application service and transaction boundary."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from lychee_rag.catalog.scanner import SourceScanner
from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.config import Settings
from lychee_rag.contracts.api import BudgetView, DirectoryAdmissionRequest
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.canonical import canonical_hash
from lychee_rag.contracts.models import LinesLocator
from lychee_rag.contracts.tools import (
    FLASH_SEARCH,
    FLASH_SEARCH_LIMIT,
    FLASH_TOOLS,
    FlashEvidenceCommitRequest,
    FlashSearchRequest,
    SourceInventoryRequest,
    SourceListRequest,
    SourceSearchRequest,
    SourceStatRequest,
    SourceTreeRequest,
    ToolRegistry,
    WorkspaceAddRequest,
    WorkspaceDirectoryScopeRequest,
    WorkspaceListRequest,
    WorkspaceReadManyRequest,
    WorkspaceReadRequest,
    WorkspaceRemoveRequest,
    WorkspaceRgRequest,
    WorkspaceSearchRequest,
    WorkspaceStatusRequest,
    WorkspaceTreeRequest,
)
from lychee_rag.domain.errors import DomainError
from lychee_rag.models import ModelRegistry
from lychee_rag.retrieval import RgDocument, search_documents
from lychee_rag.retrieval.rg_search import match_excerpt
from lychee_rag.security import CursorCodec
from lychee_rag.security.agent import AgentCredentials, CallContext
from lychee_rag.storage import apply_migrations, connect_database, journal

JsonDict = dict[str, Any]
ActorKind = Literal["human", "agent", "system"]


@dataclass(frozen=True)
class ToolExecutionResult:
    data: JsonDict
    replayed: bool = False
    returned_chars: int = 0
    charged_chars: int = 0
    through_seq: int = 0
    session_revision: int = 0
    workspace_revision: int = 0


@dataclass(frozen=True)
class _ToolContext:
    session_id: str
    principal_id: str
    actor_kind: ActorKind
    request_id: str
    tool: str
    args_hash: str
    operation_id: str
    tool_call_id: str
    epoch: int
    run_id: str | None = None
    authorization: CallContext | None = None
    flash_turn_id: str | None = None
    validated_files: dict[str, str] | None = None


class LycheeService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.models = ModelRegistry(settings)
        self.credentials = AgentCredentials()
        apply_migrations(settings.database_path, busy_timeout_ms=settings.sqlite_busy_timeout_ms)
        self._session_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._cursor = CursorCodec(self._load_cursor_secret())
        self.read_only_errors: dict[str, str] = {}
        from lychee_rag.application.evidence import EvidenceManager
        from lychee_rag.application.sessions import SessionManager

        self.sessions = SessionManager(self)
        self.evidence = EvidenceManager(self)
        from lychee_rag.application.flash import FlashRetrieval

        self.flash = FlashRetrieval(self)
        self._bootstrap_history()
        from lychee_rag.application.context import ContextManager

        self.context = ContextManager(self)
        from lychee_rag.application.runtime import RunManager

        self.runtime = RunManager(self)
        from lychee_rag.application.indexing import IndexManager

        self.indexing = IndexManager(self)
        from lychee_rag.application.history import HistoryManager

        self.history = HistoryManager(self)
        from lychee_rag.application.inventory import InventoryManager

        self.inventory = InventoryManager(self)
        from lychee_rag.application.topics import TopicNavigation

        self.topics = TopicNavigation(self)

    def _load_cursor_secret(self) -> bytes:
        path = self.settings.cursor_secret_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            secret = path.read_bytes()
            if len(secret) >= 32:
                return secret
        secret = secrets.token_bytes(32)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            existing = path.read_bytes()
            if len(existing) >= 32:
                return existing
            raise DomainError(
                ErrorCode.INTERNAL_ERROR, "The cursor signing secret is invalid."
            ) from None
        try:
            os.write(descriptor, secret)
        finally:
            os.close(descriptor)
        return secret

    @contextmanager
    def _connection(
        self, *, write: bool = False, session_id: str | None = None,
        journal_sessions: bool = True,
        before_commit: Callable[[], None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Scope journaling only when all Session mutations belong to session_id.

        Global and cross-Session writes must leave session_id unset.
        """
        connection = connect_database(
            self.settings.database_path,
            busy_timeout_ms=self.settings.sqlite_busy_timeout_ms,
        )
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            before = self._capture_all(connection, session_id) if write and journal_sessions else {}
            protected = (
                {
                    r[0]
                    for r in connection.execute(
                        "SELECT session_id FROM dataset_sessions WHERE policy != 'restored'"
                    )
                }
                if write
                else set()
            )
            yield connection
            if write and journal_sessions:
                for sid, state in self._capture_all(connection, session_id).items():
                    if before.get(sid) != state:
                        if sid in before and sid in protected:
                            raise DomainError(
                                ErrorCode.INVALID_STATE, "Imported Session is read-only."
                            )
                        if sid in self.read_only_errors:
                            raise DomainError(ErrorCode.INVALID_STATE, self.read_only_errors[sid])
                        self._record_state(connection, sid, state)
            if before_commit is not None:
                before_commit()
            connection.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            if write and connection.in_transaction:
                connection.execute("ROLLBACK")
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise DomainError(
                    ErrorCode.STORAGE_BUSY,
                    "The local database is busy.",
                    retryable=True,
                ) from exc
            raise
        except Exception:
            if write and connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def _capture_all(
        self, connection: sqlite3.Connection, session_id: str | None = None
    ) -> dict[str, JsonDict]:
        return {
            row["id"]: journal.capture(connection, row["id"])
            for row in connection.execute(
                "SELECT id FROM sessions" + (" WHERE id=?" if session_id is not None else ""),
                (session_id,) if session_id is not None else (),
            )
        }

    def _record_state(self, connection: sqlite3.Connection, sid: str, state: JsonDict) -> None:
        connection.execute(
            "INSERT INTO history_baselines(session_id,established) VALUES (?,1) "
            "ON CONFLICT(session_id) DO UPDATE SET established=1",
            (sid,),
        )
        ref = self._store_blob(connection, state)
        self._append_event(
            connection,
            session_id=sid,
            request_id=str(uuid4()),
            event_type="state.committed",
            actor_kind="system",
            payload={
                "state_schema_version": state["state_schema_version"],
                "state_ref": ref,
                "core_hash": canonical_hash(state),
            },
        )

    def _bootstrap_history(self) -> None:
        # Legacy M0/M1 events did not contain complete reconstruction payloads.
        # Preserve them and establish an explicit migration baseline, never invent history.
        with self._connection(write=True) as connection:
            for row in connection.execute(
                "SELECT session_id FROM history_baselines WHERE established=0"
            ).fetchall():
                sid = row["session_id"]
                self._record_state(connection, sid, journal.capture(connection, sid))
        upgrades = []
        with self._connection() as connection:
            for sid, actual in self._capture_all(connection).items():
                try:
                    rebuilt = journal.reconstruct(connection, sid)
                    expected = rebuilt["core_state"]
                    if expected.get("state_schema_version") == 1:
                        if expected != journal.legacy_projection(actual):
                            raise ValueError("Legacy projection mismatch")
                        upgrades.append(sid)
                    elif expected != actual:
                        raise ValueError("Projection mismatch; run offline db repair")
                except (ValueError, KeyError, TypeError):
                    self.read_only_errors[sid] = (
                        "History validation failed. Session is read-only; use offline db repair."
                    )

        for sid in upgrades:
            with self._connection(write=True) as connection:
                self._record_state(connection, sid, journal.capture(connection, sid))

    def _session_lock(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            return self._session_locks.setdefault(session_id, threading.RLock())

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _decode(value: str | bytes | None, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        return json.loads(value)

    def _session_row(self, connection: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Session was not found.")
        return cast(sqlite3.Row, row)

    def _workspace_row(self, connection: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM workspaces WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Workspace was not found.")
        return cast(sqlite3.Row, row)

    def _next_event_seq(self, connection: sqlite3.Connection, session_id: str) -> int:
        row = connection.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM events WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["seq"])

    def _append_event(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        request_id: str,
        event_type: str,
        payload: JsonDict,
        actor_kind: ActorKind,
        epoch: int | None = None,
    ) -> int:
        session = self._session_row(connection, session_id)
        seq = self._next_event_seq(connection, session_id)
        event_epoch = int(session["epoch"]) if epoch is None else epoch
        connection.execute(
            """INSERT INTO events(
                event_id, schema_version, session_id, seq, run_id, epoch,
                actor_json, request_id, type, payload_json, created_at
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid4()),
                session_id,
                seq,
                payload.get("run_id") or session["current_run_id"],
                event_epoch,
                self._json({"kind": actor_kind}),
                request_id,
                event_type,
                self._json(payload),
                self._now(),
            ),
        )
        return seq

    def _store_blob(self, connection: sqlite3.Connection, value: JsonDict) -> str:
        payload = self._json(value).encode("utf-8")
        digest = f"sha256:{hashlib.sha256(payload).hexdigest()}"
        existing = connection.execute(
            "SELECT id FROM content_blobs WHERE sha256 = ?", (digest,)
        ).fetchone()
        if existing is not None:
            return str(existing["id"])
        blob_id = str(uuid4())
        connection.execute(
            """INSERT INTO content_blobs(
                id, sha256, bytes, encoding, dependencies_json, created_at
            ) VALUES (?, ?, ?, 'utf-8-json', '[]', ?)""",
            (blob_id, digest, payload, self._now()),
        )
        return blob_id

    def _load_blob(self, connection: sqlite3.Connection, blob_id: str) -> JsonDict:
        row = connection.execute(
            "SELECT bytes FROM content_blobs WHERE id = ?", (blob_id,)
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.INTERNAL_ERROR, "Stored tool result is unavailable.")
        return cast(JsonDict, self._decode(row["bytes"], {}))

    def create_project(self, *, name: str, request_id: str) -> JsonDict:
        with self._connection(write=True) as connection:
            request_hash, previous = self._cached_creation(
                connection,
                scope_kind="user_management",
                scope_id="local-human",
                request_id=request_id,
                operation="project.create",
                arguments={"name": name},
            )
            if previous is not None:
                return previous
            project_id = str(uuid4())
            created_at = self._now()
            connection.execute(
                "INSERT INTO projects(id, name, settings_json, created_at) VALUES (?, ?, '{}', ?)",
                (project_id, name, created_at),
            )
            result = {"id": project_id, "name": name, "settings": {}, "created_at": created_at}
            self._cache_creation(
                connection, "user_management", "local-human", request_id, request_hash, result
            )
            return result

    def _cached_creation(
        self,
        connection: sqlite3.Connection,
        *,
        scope_kind: Literal["project", "user_management"],
        scope_id: str,
        request_id: str,
        operation: str,
        arguments: JsonDict,
        principal_id: str = "local-human",
    ) -> tuple[str, JsonDict | None]:
        request_hash = canonical_hash({"operation": operation, "arguments": arguments})
        row = connection.execute(
            "SELECT request_hash,status,result_ref FROM idempotency_keys "
            "WHERE principal_id=? AND scope_kind=? AND scope_id=? AND request_id=?",
            (principal_id, scope_kind, scope_id, request_id),
        ).fetchone()
        if row is not None:
            if row["request_hash"] != request_hash:
                raise DomainError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "The request ID was already used with different arguments.",
                )
            if row["status"] != "completed" or row["result_ref"] is None:
                raise DomainError(
                    ErrorCode.REQUEST_IN_PROGRESS,
                    "The original request is still processing.",
                    retryable=True,
                )
            return request_hash, self._load_blob(connection, row["result_ref"])
        return request_hash, None

    def _cache_creation(
        self,
        connection: sqlite3.Connection,
        scope_kind: Literal["project", "user_management"],
        scope_id: str,
        request_id: str,
        request_hash: str,
        result: JsonDict,
        principal_id: str = "local-human",
    ) -> None:
        now = self._now()
        connection.execute(
            "INSERT INTO idempotency_keys(principal_id,scope_kind,scope_id,request_id,"
            "request_hash,status,result_ref,created_at,completed_at) "
            "VALUES (?,?,?,?,?,'completed',?,?,?)",
            (
                principal_id,
                scope_kind,
                scope_id,
                request_id,
                request_hash,
                self._store_blob(connection, result),
                now,
                now,
            ),
        )

    def list_projects(self) -> list[JsonDict]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM projects ORDER BY created_at, id").fetchall()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "settings": self._decode(row["settings_json"], {}),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def register_source(
        self,
        *,
        project_id: str,
        display_name: str,
        root_path: str,
        request_id: str,
    ) -> tuple[JsonDict, int]:
        try:
            root = Path(root_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Source root was not found.") from exc
        if not root.is_dir():
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Source root must be a directory.")
        data_root = self.settings.data_dir.resolve()
        if root == data_root or root in data_root.parents or data_root in root.parents:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT,
                "Source and LycheeRAG data directories cannot overlap.",
            )
        arguments = {"display_name": display_name, "root_path": str(root)}
        with self._connection() as connection:
            if (
                connection.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
                is None
            ):
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Project was not found.")
            request_hash, previous = self._cached_creation(
                connection,
                scope_kind="project",
                scope_id=project_id,
                request_id=request_id,
                operation="source.create",
                arguments=arguments,
            )
            if previous is not None:
                return previous["source"], previous["scanned_files"]
            for row in connection.execute(
                "SELECT root_path FROM sources WHERE project_id = ?", (project_id,)
            ):
                existing = Path(row["root_path"]).resolve()
                if root == existing or root in existing.parents or existing in root.parents:
                    raise DomainError(
                        ErrorCode.INVALID_ARGUMENT,
                        "Source directories cannot overlap within a project.",
                    )

        with SourceScanner(
            root,
            excluded_roots={data_root},
            max_file_bytes=self.settings.max_source_file_bytes,
            document_cache_dir=self.settings.document_cache_dir,
        ) as scanner:
            records = scanner.scan()
        source_id = str(uuid4())
        now = self._now()
        generation = 1
        with self._connection(write=True) as connection:
            request_hash, previous = self._cached_creation(
                connection,
                scope_kind="project",
                scope_id=project_id,
                request_id=request_id,
                operation="source.create",
                arguments=arguments,
            )
            if previous is not None:
                return previous["source"], previous["scanned_files"]
            for row in connection.execute(
                "SELECT root_path FROM sources WHERE project_id=?", (project_id,)
            ):
                existing = Path(row["root_path"]).resolve()
                if root == existing or root in existing.parents or existing in root.parents:
                    raise DomainError(
                        ErrorCode.INVALID_ARGUMENT,
                        "Source directories cannot overlap within a project.",
                    )
            connection.execute(
                """INSERT INTO sources(
                    id, project_id, display_name, root_path, path_key,
                    scan_generation, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'ready', ?)""",
                (source_id, project_id, display_name, str(root), str(root), generation, now),
            )
            for record in records:
                connection.execute(
                    """INSERT INTO files(
                        id, source_id, relative_path, path_key, content_hash, text_hash,
                        size_bytes, mtime_ns, media_type, status, scan_generation,
                        created_at, updated_at, support_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid4()),
                        source_id,
                        record.relative_path,
                        record.path_key,
                        record.content_hash,
                        record.text_hash,
                        record.size_bytes,
                        record.mtime_ns,
                        record.media_type,
                        record.status,
                        generation,
                        now,
                        now,
                        record.support_status,
                    ),
                )
            connection.execute(
                """INSERT INTO source_events(source_id, seq, type, payload_json, created_at)
                VALUES (?, 1, 'source.scanned', ?, ?)""",
                (source_id, self._json({"generation": generation, "files": len(records)}), now),
            )
            source = {
                "id": source_id,
                "project_id": project_id,
                "display_name": display_name,
                "root_name": root.name,
                "scan_generation": generation,
                "status": "ready",
                "created_at": now,
            }
            self._cache_creation(
                connection,
                "project",
                project_id,
                request_id,
                request_hash,
                {"source": source, "scanned_files": len(records)},
            )
            return source, len(records)

    def list_sources(self, project_id: str) -> list[JsonDict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM sources WHERE project_id = ? ORDER BY created_at, id",
                (project_id,),
            ).fetchall()
        return [self._source_view(row) for row in rows]

    @staticmethod
    def _source_view(row: sqlite3.Row) -> JsonDict:
        root_path = row["root_path"]
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "display_name": row["display_name"],
            "root_name": (
                Path(root_path).name
                if not root_path.startswith("/__lychee_unmapped__/")
                else row["display_name"]
            ),
            "scan_generation": row["scan_generation"],
            "status": row["status"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _file_view(row: sqlite3.Row) -> JsonDict:
        return {
            "file_id": row["id"],
            "source_id": row["source_id"],
            "relative_path": row["relative_path"],
            "content_hash": row["content_hash"],
            "size_bytes": row["size_bytes"],
            "mtime_ns": row["mtime_ns"],
            "media_type": row["media_type"],
            "status": row["status"],
        }

    def source_tree(self, source_id: str, *, path: str = "", depth: int = 2) -> list[JsonDict]:
        base = PurePosixPath(path).as_posix().strip("./") if path else ""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM files WHERE source_id = ? AND status!='missing' "
                "ORDER BY relative_path, id",
                (source_id,),
            ).fetchall()
        entries: dict[tuple[str, str], JsonDict] = {}
        for row in rows:
            relative = str(row["relative_path"])
            if base and relative != base and not relative.startswith(base + "/"):
                continue
            remainder = relative[len(base) :].lstrip("/") if base else relative
            parts = PurePosixPath(remainder).parts
            if not parts:
                continue
            max_parts = min(len(parts), depth + 1)
            for index in range(max_parts):
                current_parts = ((*PurePosixPath(base).parts,) if base else ()) + parts[: index + 1]
                current = PurePosixPath(*current_parts).as_posix()
                is_file = index == len(parts) - 1
                entry_type = "file" if is_file else "directory"
                key = (entry_type, current)
                if key not in entries:
                    parent = PurePosixPath(current).parent.as_posix()
                    if parent == ".":
                        parent = ""
                    entries[key] = {
                        "type": entry_type,
                        "relative_path": current,
                        "depth": index,
                        "parent_path": parent,
                        "file_id": row["id"] if is_file else None,
                        "content_hash": row["content_hash"] if is_file else None,
                        "size_bytes": row["size_bytes"] if is_file else None,
                        "media_type": row["media_type"] if is_file else None,
                        "status": row["status"] if is_file else None,
                        "file_count": 0 if entry_type == "directory" else None,
                    }
                if entry_type == "directory":
                    entries[key]["file_count"] += 1
        return list(entries.values())

    @staticmethod
    def _directory_path(path: str) -> str:
        if path and (
            path.startswith("/")
            or (len(path) >= 2 and path[1] == ":")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Directory path must be relative.")
        return path

    def _directory_admission_plan(
        self, connection: sqlite3.Connection, session_id: str, source_id: str, path: str
    ) -> JsonDict:
        path = self._directory_path(path)
        self._assert_source_in_session_project(connection, session_id, source_id)
        workspace = self._workspace_row(connection, session_id)
        rows = connection.execute(
            "SELECT * FROM files WHERE source_id=? AND status!='missing' ORDER BY relative_path,id",
            (source_id,),
        ).fetchall()
        selected = [
            row for row in rows if not path or str(row["relative_path"]).startswith(path + "/")
        ]
        if path and not selected:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Directory was not found.")
        active_rows = connection.execute(
            "SELECT id,file_id,version FROM workspace_items WHERE workspace_id=? "
            "AND resource_type='file' AND removed_at IS NULL",
            (workspace["id"],),
        ).fetchall()
        active = {str(row["file_id"]): row for row in active_rows}
        eligible = [
            row for row in selected if row["status"] == "valid" and row["content_hash"] is not None
        ]
        files = [
            {
                "file_id": str(row["id"]),
                "relative_path": str(row["relative_path"]),
                "content_hash": str(row["content_hash"]),
                "already_admitted": str(row["id"]) in active,
            }
            for row in eligible
        ]
        requested_new = sum(not item["already_admitted"] for item in files)
        return {
            "path": path,
            "snapshot": canonical_hash(
                [
                    [str(row["id"]), str(row["relative_path"]), row["status"], row["content_hash"]]
                    for row in selected
                ]
            ),
            "files": files,
            "total_files": len(selected),
            "eligible_files": len(files),
            "skipped_files": len(selected) - len(files),
            "requested_new": requested_new,
            "active": len(active),
            "capacity": int(workspace["file_capacity"]),
            "remove_at_least": max(
                0, len(active) + requested_new - int(workspace["file_capacity"])
            ),
            "workspace_revision": int(workspace["revision"]),
        }

    def preview_directory_admission(
        self, session_id: str, source_id: str, *, path: str = ""
    ) -> JsonDict:
        with self._connection() as connection:
            return self._directory_admission_plan(connection, session_id, source_id, path)

    def admit_directory(
        self, session_id: str, source_id: str, request: DirectoryAdmissionRequest
    ) -> JsonDict:
        request_data = request.model_dump(mode="json")
        request_hash = canonical_hash(
            {
                "operation": "workspace.add_directory",
                "source_id": source_id,
                "request": request_data,
            }
        )
        with self._connection(write=True) as connection:
            previous = connection.execute(
                "SELECT * FROM idempotency_keys WHERE principal_id='local-human' "
                "AND scope_kind='session' AND scope_id=? AND request_id=?",
                (session_id, request.request_id),
            ).fetchone()
            if previous is not None:
                if previous["request_hash"] != request_hash:
                    raise DomainError(
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        "The request ID was already used with different arguments.",
                    )
                if previous["status"] != "completed" or previous["result_ref"] is None:
                    raise DomainError(
                        ErrorCode.REQUEST_IN_PROGRESS,
                        "The original request is still processing.",
                        retryable=True,
                    )
                return self._load_blob(connection, previous["result_ref"])

            plan = self._directory_admission_plan(connection, session_id, source_id, request.path)
            if plan["workspace_revision"] != request.expected_revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace revision has changed.")
            if plan["snapshot"] != request.expected_snapshot:
                raise DomainError(
                    ErrorCode.STALE_RESOURCE,
                    "Directory contents changed; preview it again.",
                    details={"current_snapshot": plan["snapshot"]},
                )
            workspace = self._workspace_row(connection, session_id)
            active_rows = connection.execute(
                "SELECT id,file_id FROM workspace_items WHERE workspace_id=? "
                "AND resource_type='file' AND removed_at IS NULL",
                (workspace["id"],),
            ).fetchall()
            active = {str(row["id"]): str(row["file_id"]) for row in active_rows}
            remove_ids = list(dict.fromkeys(request.remove_item_ids))
            if invalid := [item_id for item_id in remove_ids if item_id not in active]:
                raise DomainError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Selected Workspace file was not found.",
                    details={"item_ids": invalid},
                )
            remaining_ids = set(active.values()) - {active[item_id] for item_id in remove_ids}
            final_file_ids = remaining_ids | {item["file_id"] for item in plan["files"]}
            if len(final_file_ids) > plan["capacity"]:
                raise DomainError(
                    ErrorCode.CAPACITY_EXCEEDED,
                    "Directory does not fit in Workspace; select files to remove.",
                    details={
                        "capacity": plan["capacity"],
                        "active": plan["active"],
                        "directory_files": plan["eligible_files"],
                        "requested_new": plan["requested_new"],
                        "remove_at_least": len(final_file_ids) - plan["capacity"],
                    },
                )
            context = _ToolContext(
                session_id=session_id,
                principal_id="local-human",
                actor_kind="human",
                request_id=request.request_id,
                tool="workspace.add",
                args_hash=request_hash,
                operation_id=str(uuid4()),
                tool_call_id=str(uuid4()),
                epoch=int(self._session_row(connection, session_id)["epoch"]),
            )
            revision = request.expected_revision
            removed: list[JsonDict] = []
            if remove_ids:
                removal = self._tool_workspace_remove(
                    connection,
                    context,
                    WorkspaceRemoveRequest.model_validate(
                        {
                            "request_id": request.request_id,
                            "expected_revision": revision,
                            "item_ids": remove_ids,
                            "reason": "Make room for Source directory admission",
                        }
                    ),
                )
                removed = removal["removed"]
                revision = removal["workspace_revision"]
            added: list[JsonDict] = []
            unchanged: list[JsonDict] = []
            for offset in range(0, len(plan["files"]), 100):
                batch = plan["files"][offset : offset + 100]
                result = self._tool_workspace_add(
                    connection,
                    context,
                    WorkspaceAddRequest.model_validate(
                        {
                            "request_id": request.request_id,
                            "expected_revision": revision,
                            "items": [
                                {
                                    "type": "file",
                                    "file_id": item["file_id"],
                                    "expected_version": item["content_hash"],
                                }
                                for item in batch
                            ],
                            "reason": f"Added from Source directory: {request.path or '/'}",
                        }
                    ),
                )
                added.extend(result["added"])
                unchanged.extend(result["unchanged"])
                revision = result["workspace_revision"]
            output = {
                "added": added,
                "removed": removed,
                "unchanged": unchanged,
                "workspace_revision": revision,
            }
            now = self._now()
            connection.execute(
                "INSERT INTO idempotency_keys(principal_id,scope_kind,scope_id,request_id,"
                "request_hash,status,result_ref,created_at,completed_at) "
                "VALUES ('local-human','session',?,?,?,'completed',?,?,?)",
                (
                    session_id,
                    request.request_id,
                    request_hash,
                    self._store_blob(connection, output),
                    now,
                    now,
                ),
            )
            return output

    def create_session(
        self,
        *,
        project_id: str,
        title: str | None,
        owner_id: str,
        request_id: str,
        budgets: dict[str, int] | None = None,
        backend: str = "native",
        model_id: str | None = None,
    ) -> JsonDict:
        if backend != "native":
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Unknown Backend.")
        selected_model = self.models.get(model_id).id if backend == "native" else None
        session_id = str(uuid4())
        workspace_id = str(uuid4())
        now = self._now()
        changes = {"file_capacity": 100, **(budgets or {})}
        allowed_budget_keys = {
            "file_capacity",
            "session_capacity",
            "max_read_chars",
            "max_file_read_chars",
            "max_session_read_chars",
            "max_tool_calls",
            "max_retrieval_calls",
            "max_response_chars",
            "tool_timeout_seconds",
        }
        if unknown := set(changes) - allowed_budget_keys:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT,
                "Unknown budget fields.",
                details={"fields": sorted(unknown)},
            )
        if any(value < 0 for value in changes.values()):
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Budget values cannot be negative.")
        if changes.get("max_response_chars", 1) == 0:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "Maximum response characters must be positive."
            )
        if changes.get("tool_timeout_seconds", 1) == 0:
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Tool timeout must be positive.")
        with self._connection(write=True) as connection:
            if (
                connection.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
                is None
            ):
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Project was not found.")
            request_hash, previous = self._cached_creation(
                connection,
                scope_kind="project",
                scope_id=project_id,
                request_id=request_id,
                operation="session.create",
                principal_id=owner_id,
                arguments={
                    "title": title,
                    "budgets": budgets,
                    "backend": backend,
                    "model_id": model_id,
                },
            )
            if previous is not None:
                return previous
            session_title = title or "新的研究"
            connection.execute(
                """INSERT INTO sessions(
                    id, project_id, title, status, task_state_json, default_connector,
                    epoch, revision, created_at, updated_at
                ) VALUES (?, ?, ?, 'idle', ?, ?, 0, 0, ?, ?)""",
                (
                    session_id,
                    project_id,
                    session_title,
                    self._json({"model_id": selected_model}) if selected_model else "{}",
                    backend,
                    now,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO workpal_session_owners(session_id,owner_id) VALUES (?,?)",
                (session_id, owner_id),
            )
            columns = ["id", "session_id", *changes]
            values: list[Any] = [workspace_id, session_id, *changes.values()]
            placeholders = ",".join("?" for _ in columns)
            connection.execute(
                f"INSERT INTO workspaces({','.join(columns)}) VALUES ({placeholders})", values
            )
            self._append_event(
                connection,
                session_id=session_id,
                request_id=request_id,
                event_type="session.created",
                payload={"session_id": session_id, "workspace_id": workspace_id},
                actor_kind="human",
            )
            result = self._session_view(self._session_row(connection, session_id))
            self._cache_creation(
                connection, "project", project_id, request_id, request_hash, result, owner_id
            )
            return result

    @staticmethod
    def session_owner(db: sqlite3.Connection, session_id: str) -> str:
        row = db.execute(
            "SELECT owner_id FROM workpal_session_owners WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Session was not found.")
        return str(row[0])

    def history_target(
        self, db: sqlite3.Connection, session_id: str, target_id: str
    ) -> sqlite3.Row:
        """Resolve a history reference for both human and model-initiated tools."""
        target = db.execute(
            "SELECT t.* FROM sessions s JOIN workpal_session_owners a ON a.session_id=s.id "
            "JOIN workpal_session_owners b ON b.owner_id=a.owner_id "
            "JOIN sessions t ON t.id=b.session_id AND t.project_id=s.project_id "
            "WHERE s.id=? AND t.id=?", (session_id, target_id),
        ).fetchone()
        if target is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Session was not found.")
        return cast(sqlite3.Row, target)

    def list_sessions(self, project_id: str, owner_id: str) -> list[JsonDict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT s.* FROM sessions s JOIN workpal_session_owners o ON o.session_id=s.id "
                "WHERE s.project_id=? AND o.owner_id=? ORDER BY s.updated_at DESC, s.id",
                (project_id, owner_id),
            ).fetchall()
        return [self._session_view(row) for row in rows]

    def delete_session(
        self, session_id: str, *, request_id: str, expected_revision: int
    ) -> JsonDict:
        """Permanently remove an unreferenced, inactive Session and its owned records."""
        request_hash = canonical_hash(
            {
                "operation": "session.delete",
                "expected_revision": expected_revision,
            }
        )
        try:
            with (
                self._session_lock(session_id),
                self._connection(write=True, session_id=session_id) as connection,
            ):
                previous = connection.execute(
                    "SELECT * FROM idempotency_keys WHERE principal_id='local-human' "
                    "AND scope_kind='session' AND scope_id=? AND request_id=?",
                    (session_id, request_id),
                ).fetchone()
                if previous is not None:
                    if previous["request_hash"] != request_hash:
                        raise DomainError(
                            ErrorCode.IDEMPOTENCY_CONFLICT,
                            "The request ID was already used with different arguments.",
                        )
                    if previous["result_ref"] is not None:
                        return self._load_blob(connection, previous["result_ref"])
                    raise DomainError(
                        ErrorCode.REQUEST_IN_PROGRESS,
                        "The original request is still processing.",
                        retryable=True,
                    )

                session = self._session_row(connection, session_id)
                if int(session["revision"]) != expected_revision:
                    raise DomainError(ErrorCode.REVISION_CONFLICT, "Session revision has changed.")
                active_runs = connection.execute(
                    "SELECT COUNT(*) FROM backend_runs WHERE session_id=? "
                    "AND status IN ('starting','running','stopping')",
                    (session_id,),
                ).fetchone()[0]
                active_operations = connection.execute(
                    "SELECT COUNT(*) FROM operations WHERE scope_kind='session' "
                    "AND scope_id=? AND status IN ('queued','running','waiting_for_budget')",
                    (session_id,),
                ).fetchone()[0]
                unconfirmed_stop = connection.execute(
                    "SELECT COUNT(*) FROM run_details WHERE session_id=? "
                    "AND remote_stop_unconfirmed=1",
                    (session_id,),
                ).fetchone()[0]
                if (
                    session["status"] in {"running", "switching"}
                    or session["current_run_id"] is not None
                    or active_runs
                    or active_operations
                    or unconfirmed_stop
                ):
                    raise DomainError(
                        ErrorCode.INVALID_STATE,
                        "Stop the active Session or operation before deleting it.",
                        details={
                            "status": session["status"],
                            "active_runs": active_runs,
                            "active_operations": active_operations,
                            "unconfirmed_stops": unconfirmed_stop,
                        },
                    )

                references = {
                    "forks": connection.execute(
                        "SELECT COUNT(*) FROM sessions WHERE parent_session_id=? AND id!=?",
                        (session_id, session_id),
                    ).fetchone()[0],
                    "history_candidates": connection.execute(
                        "SELECT COUNT(*) FROM candidates WHERE target_session_id=? "
                        "AND session_id!=?",
                        (session_id, session_id),
                    ).fetchone()[0],
                    "workspace_history": connection.execute(
                        "SELECT COUNT(*) FROM workspace_items wi JOIN workspaces w "
                        "ON w.id=wi.workspace_id WHERE wi.target_session_id=? "
                        "AND w.session_id!=?",
                        (session_id, session_id),
                    ).fetchone()[0],
                    "inherited_evidence": connection.execute(
                        "SELECT COUNT(*) FROM evidence child JOIN evidence parent "
                        "ON parent.id=child.parent_evidence_id "
                        "WHERE parent.session_id=? AND child.session_id!=?",
                        (session_id, session_id),
                    ).fetchone()[0],
                }
                if any(references.values()):
                    raise DomainError(
                        ErrorCode.INVALID_STATE,
                        "Other Sessions still reference this Session.",
                        details={"references": references},
                    )

                connection.execute("PRAGMA defer_foreign_keys=ON")
                connection.execute(
                    "INSERT INTO session_deletion_intents(session_id) VALUES (?)", (session_id,)
                )
                for table in (
                    "dataset_sessions",
                    "history_baselines",
                    "backend_events",
                    "run_details",
                    "read_receipts",
                    "evidence",
                    "messages",
                    "events",
                    "handoffs",
                    "checkpoints",
                    "candidates",
                    "tool_calls",
                    "budget_reservations",
                    "turns",
                    "backend_runs",
                ):
                    connection.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
                connection.execute(
                    "DELETE FROM workspace_items WHERE workspace_id IN "
                    "(SELECT id FROM workspaces WHERE session_id=?)",
                    (session_id,),
                )
                connection.execute("DELETE FROM workspaces WHERE session_id=?", (session_id,))
                connection.execute(
                    "DELETE FROM idempotency_keys WHERE scope_kind='session' AND scope_id=?",
                    (session_id,),
                )
                connection.execute(
                    "DELETE FROM operations WHERE scope_kind='session' AND scope_id=?",
                    (session_id,),
                )
                connection.execute("DELETE FROM sessions WHERE id=?", (session_id,))
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DomainError(
                        ErrorCode.INVALID_STATE,
                        "Session deletion would leave a database reference.",
                        details={"references": [list(row) for row in violations]},
                    )
                result = {"deleted_session_id": session_id}
                now = self._now()
                connection.execute(
                    "INSERT INTO idempotency_keys(principal_id,scope_kind,scope_id,request_id,"
                    "request_hash,status,result_ref,created_at,completed_at) "
                    "VALUES ('local-human','session',?,?,?,'completed',?,?,?)",
                    (
                        session_id,
                        request_id,
                        request_hash,
                        self._store_blob(connection, result),
                        now,
                        now,
                    ),
                )
            self.read_only_errors.pop(session_id, None)
            self.sessions.schedule_blob_collection()
            return result
        except sqlite3.IntegrityError as exc:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "Session has a remaining reference and cannot be deleted.",
            ) from exc

    def _session_view(self, row: sqlite3.Row) -> JsonDict:
        return {
            "backend": row["default_connector"],
            "model_id": (
                json.loads(row["task_state_json"]).get("model_id") or self.models.default_id
            )
            if row["default_connector"] == "native"
            else None,
            "parent_session_id": row["parent_session_id"],
            "parent_checkpoint_id": row["parent_checkpoint_id"],
            "id": row["id"],
            "project_id": row["project_id"],
            "title": row["title"],
            "status": row["status"],
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_session_snapshot(self, session_id: str) -> JsonDict:
        with self._connection() as connection:
            session = self._session_row(connection, session_id)
            workspace = self._workspace_data(connection, session_id)
            through = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()["seq"]
            operation = connection.execute(
                "SELECT id,kind,status,phase,error_json FROM operations "
                "WHERE scope_id=? AND kind IN ('turn','stop') ORDER BY created_at DESC,id LIMIT 1",
                (session_id,),
            ).fetchone()
            control = dict(operation) if operation else None
            if control is not None:
                control["error"] = self._decode(control.pop("error_json"), None)
            policy = connection.execute(
                "SELECT policy FROM dataset_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            return {
                "import_policy": policy[0] if policy else None,
                "backend": {
                    "id": session["default_connector"],
                    "model": (
                        self.settings.codex_model
                        if session["default_connector"] == "codex"
                        else self.session_model_name(session)
                        if session["default_connector"] == "native"
                        else None
                    ),
                    "isolation_level": (
                        "external_advisory"
                        if session["default_connector"] == "codex"
                        else "application_managed"
                        if session["default_connector"] == "native"
                        else "mock"
                    ),
                },
                "control_operation": control,
                "session": self._session_view(session),
                "workspace": workspace,
                "through_seq": through,
                "messages": self.sessions.messages_in(connection, session_id, limit=50),
                "task": self._decode(session["task_state_json"], {}),
                "current_run": self.sessions.current_run_in(connection, session_id),
                "recovery_error": self.read_only_errors.get(session_id),
            }

    def session_model_settings(self, session: sqlite3.Row) -> Settings:
        return self.models.runtime_settings(json.loads(session["task_state_json"]).get("model_id"))

    def session_model_name(self, session: sqlite3.Row) -> str | None:
        try:
            return self.models.get(json.loads(session["task_state_json"]).get("model_id")).model
        except DomainError:
            # A removed model must not prevent opening the Session to select a replacement.
            return None

    def select_model(
        self, session_id: str, model_id: str, request_id: str, expected_revision: int
    ) -> JsonDict:
        self.sessions.assert_writable(session_id)
        with self._session_lock(session_id), self._connection(write=True) as db:
            digest, cached = self.sessions._cached(
                db,
                session_id,
                request_id,
                "model.select",
                {"model_id": model_id, "expected_revision": expected_revision},
            )
            if cached:
                return cached
            session = self._session_row(db, session_id)
            if session["revision"] != expected_revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "会话版本已变化，请刷新后重试。")
            if session["default_connector"] != "native":
                raise DomainError(ErrorCode.INVALID_STATE, "此会话未使用 LycheeRAG 智能体。")
            if session["status"] == "running":
                raise DomainError(ErrorCode.RUN_BUSY, "请先暂停当前调查，再切换模型。")
            chosen = self.models.get(model_id)
            task = json.loads(session["task_state_json"])
            previous = task.get("model_id") or self.models.default_id
            if task.get("model_id") != chosen.id:
                task["model_id"] = chosen.id
                db.execute(
                    "UPDATE sessions SET task_state_json=?,revision=revision+1,updated_at=? "
                    "WHERE id=?",
                    (self._json(task), self._now(), session_id),
                )
                self._append_event(
                    db,
                    session_id=session_id,
                    request_id=request_id,
                    event_type="model.selected",
                    payload={
                        "previous_model_id": previous,
                        "model_id": chosen.id,
                        "model": chosen.model,
                    },
                    actor_kind="human",
                )
            result = self._session_view(self._session_row(db, session_id))
            self.sessions._cache(db, session_id, request_id, digest, result)
            return result

    def _workspace_data(self, connection: sqlite3.Connection, session_id: str) -> JsonDict:
        workspace = self._workspace_row(connection, session_id)
        items = connection.execute(
            """SELECT wi.*, f.relative_path
            FROM workspace_items wi
            LEFT JOIN files f ON f.id = wi.file_id
            WHERE wi.workspace_id = ? AND wi.removed_at IS NULL
            ORDER BY wi.admitted_at, wi.id""",
            (workspace["id"],),
        ).fetchall()
        return {
            "id": workspace["id"],
            "session_id": session_id,
            "revision": workspace["revision"],
            "items": [self._workspace_item_view(item) for item in items],
            "directory_scopes": self.inventory.scopes_in(connection, session_id),
            "scope_locked": self.inventory.locked(connection, session_id),
            "budget": BudgetView.model_validate(
                {name: workspace[name] for name in BudgetView.model_fields}
            ).model_dump(mode="json"),
        }

    def get_workspace(self, session_id: str) -> JsonDict:
        with self._connection() as connection:
            return self._workspace_data(connection, session_id)

    @staticmethod
    def _workspace_item_view(row: sqlite3.Row) -> JsonDict:
        return {
            "id": row["id"],
            "resource_type": row["resource_type"],
            "target_session_id": row["target_session_id"],
            "checkpoint_id": row["checkpoint_id"],
            "scope": row["scope"],
            "file_id": row["file_id"],
            "source_id": row["source_id"],
            "relative_path": (
                row["relative_path"] if "relative_path" in frozenset(row.keys()) else None
            ),
            "version": row["version"],
            "reason": row["reason"],
            "actor": json.loads(row["actor_json"]),
            "version_state": row["version_state"],
            "admitted_at": row["admitted_at"],
            "checked_at": row["checked_at"],
        }

    def list_candidates(self, session_id: str) -> list[JsonDict]:
        with self._connection() as connection:
            workspace = self._workspace_row(connection, session_id)
            rows = connection.execute(
                """SELECT c.*, f.relative_path, f.source_id, f.content_hash,
                    f.size_bytes, f.mtime_ns, f.media_type, f.status
                FROM candidates c
                LEFT JOIN files f ON f.id = c.file_id
                WHERE c.session_id = ? ORDER BY c.created_at, c.id""",
                (session_id,),
            ).fetchall()
            active_session_ids = {
                r[0]
                for r in connection.execute(
                    "SELECT target_session_id FROM workspace_items WHERE workspace_id=? "
                    "AND removed_at IS NULL AND resource_type='session'",
                    (workspace["id"],),
                )
            }
            active_file_ids = {
                row["file_id"]
                for row in connection.execute(
                    """SELECT file_id FROM workspace_items
                    WHERE workspace_id = ? AND removed_at IS NULL AND file_id IS NOT NULL""",
                    (workspace["id"],),
                )
            }
        result: list[JsonDict] = []
        for row in rows:
            if row["resource_type"] == "session":
                with self._connection() as db:
                    meta = self.history.metadata(db, session_id, row["target_session_id"])
                    pinned = db.execute(
                        "SELECT through_seq FROM checkpoints WHERE id=?", (row["checkpoint_id"],)
                    ).fetchone()
                    meta["through_seq"] = pinned["through_seq"] if pinned else 0
                meta["checkpoint_id"] = row["checkpoint_id"]
                result.append(
                    {
                        "id": row["id"],
                        "resource_type": "session",
                        "session": meta,
                        "file": None,
                        "directory_path": None,
                        "discoveries": self._decode(row["discoveries_json"], []),
                        "admitted": row["target_session_id"] in active_session_ids,
                        "created_at": row["created_at"],
                    }
                )
                continue
            file_view = None
            if row["file_id"] is not None:
                file_view = {
                    "file_id": row["file_id"],
                    "source_id": row["source_id"],
                    "relative_path": row["relative_path"],
                    "content_hash": row["version"],
                    "size_bytes": row["size_bytes"],
                    "mtime_ns": row["mtime_ns"],
                    "media_type": row["media_type"],
                    "status": row["status"],
                }
            result.append(
                {
                    "id": row["id"],
                    "resource_type": "file" if file_view else "directory",
                    "file": file_view,
                    "directory_path": row["directory_path"],
                    "discoveries": self._decode(row["discoveries_json"], []),
                    "admitted": row["file_id"] in active_file_ids,
                    "created_at": row["created_at"],
                }
            )
        return result

    def human_retrieval_search(
        self,
        session_id: str,
        source_id: str,
        *,
        kind: Literal["sparse", "dense"],
        query: str,
        top_k: int = 5,
    ) -> JsonDict:
        """Read-only retrieval for the UI; admission remains an explicit human action."""
        with self._connection() as connection:
            self._assert_source_in_session_project(connection, session_id, source_id)
            scopes = self.inventory.retrieval_scopes_in(connection, session_id, source_id)
        data = self.indexing.search_readonly(source_id, kind, query, top_k, scopes=scopes)
        with self._connection() as connection:
            workspace = self._workspace_row(connection, session_id)
            active = {
                row["file_id"]
                for row in connection.execute(
                    "SELECT file_id FROM workspace_items WHERE workspace_id=? "
                    "AND removed_at IS NULL AND file_id IS NOT NULL",
                    (workspace["id"],),
                )
            }
        now = self._now()
        candidates = []
        for rank, hit in enumerate(data["candidates"], start=1):
            file = hit["file"]
            candidates.append(
                {
                    "id": str(uuid4()),
                    "resource_type": "file",
                    "file": file,
                    "directory_path": None,
                    "discoveries": [
                        {
                            "method": f"{kind}_search",
                            "query": query,
                            "rank": rank,
                            "raw_score": hit["raw_score"],
                            "score_kind": data["score_kind"],
                            "index_generation": data["generation"],
                        }
                    ],
                    "admitted": file["file_id"] in active,
                    "created_at": now,
                }
            )
        return {"candidates": candidates}

    def _human_preview_file(self, source_id: str, file_id: str) -> sqlite3.Row:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT f.*, s.root_path FROM files f JOIN sources s ON s.id=f.source_id
                WHERE f.id = ? AND f.source_id = ?""",
                (file_id, source_id),
            ).fetchone()
            if row is None:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "File was not found.")
            source = connection.execute(
                "SELECT access_enabled FROM sources WHERE id=?", (source_id,)
            ).fetchone()
            if not source["access_enabled"]:
                raise DomainError(ErrorCode.PERMISSION_DENIED, "Source access was revoked.")
        return row  # type: ignore[no-any-return]

    def human_image_preview(
        self, source_id: str, path: str, *, document_file_id: str | None = None,
        version: str | None = None,
    ) -> tuple[bytes, str]:
        if document_file_id is not None:
            from lychee_rag.document_import import cached_document

            row = self._human_preview_file(source_id, document_file_id)
            if Path(row["relative_path"]).suffix.lower() not in {".pdf", ".docx"}:
                raise DomainError(
                    ErrorCode.UNSUPPORTED_FORMAT, "This file is not a converted document."
                )
            version = version or row["content_hash"]
            if version != row["content_hash"]:
                with self._connection() as db:
                    recorded = db.execute(
                        "SELECT 1 FROM evidence WHERE json_extract(origin_ref_json,'$.file_id')=? "
                        "AND json_extract(origin_ref_json,'$.version')=? LIMIT 1",
                        (document_file_id, version),
                    ).fetchone()
                if recorded is None:
                    raise DomainError(ErrorCode.STALE_RESOURCE, "Document version is unavailable.")
            if not version:
                raise DomainError(ErrorCode.INDEX_NOT_READY, "Document conversion is not ready.")
            root, _, metadata = cached_document(
                self.settings.document_cache_dir, version=version,
                max_file_bytes=self.settings.max_source_file_bytes,
            )
            with SourceAccessor(
                root,
                max_file_bytes=self.settings.max_source_file_bytes,
            ) as accessor:
                canonical = accessor.validate_relative_path(path)
                content, media_type = accessor.read_image(canonical)
            if hashlib.sha256(content).hexdigest() != metadata["files"].get(canonical):
                raise DomainError(ErrorCode.STALE_RESOURCE, "Converted image version changed.")
            return content, media_type
        with self._connection() as connection:
            file = connection.execute(
                "SELECT id FROM files WHERE source_id=? AND relative_path=?", (source_id, path)
            ).fetchone()
        if file is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Image was not found in this Source.")
        row = self._human_preview_file(source_id, file["id"])
        with SourceAccessor(
            Path(row["root_path"]),
            max_file_bytes=self.settings.max_source_file_bytes,
            document_cache_dir=self.settings.document_cache_dir,
        ) as accessor:
            return accessor.read_image(row["relative_path"])

    def human_preview(
        self,
        source_id: str,
        file_id: str,
        *,
        start: int,
        end: int,
        max_chars: int,
        full: bool = False,
    ) -> JsonDict:
        row = self._human_preview_file(source_id, file_id)
        with SourceAccessor(
            Path(row["root_path"]),
            max_file_bytes=self.settings.max_source_file_bytes,
            document_cache_dir=self.settings.document_cache_dir,
        ) as accessor:
            read = accessor.read_lines(
                row["relative_path"],
                start=1 if full else start,
                end=None if full else end,
                max_chars=None if full else max_chars,
            )
        return {
            "file": {**self._file_view(row), "content_hash": read.content_hash},
            "lines": [segment.as_dict() for segment in read.segments],
            "text": read.text,
            "eof": read.eof,
        }

    def update_budgets(
        self,
        session_id: str,
        *,
        request_id: str,
        expected_revision: int,
        changes: dict[str, int],
    ) -> JsonDict:
        allowed = {
            "file_capacity",
            "session_capacity",
            "max_read_chars",
            "max_file_read_chars",
            "max_session_read_chars",
            "max_tool_calls",
            "max_retrieval_calls",
            "max_response_chars",
            "tool_timeout_seconds",
        }
        if not changes or (unknown := set(changes) - allowed):
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT,
                "Budget changes are empty or contain unknown fields.",
                details={"fields": sorted(unknown) if changes else []},
            )
        if any(value < 0 for value in changes.values()):
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Budget values cannot be negative.")
        if changes.get("max_response_chars", 1) == 0:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "Maximum response characters must be positive."
            )
        if changes.get("tool_timeout_seconds", 1) == 0:
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Tool timeout must be positive.")
        with self._session_lock(session_id), self._connection(write=True) as connection:
            session = self._session_row(connection, session_id)
            workspace = self._workspace_row(connection, session_id)
            if int(session["revision"]) != expected_revision:
                raise DomainError(ErrorCode.REVISION_CONFLICT, "Session revision has changed.")
            file_count = connection.execute(
                """SELECT COUNT(*) FROM workspace_items
                WHERE workspace_id=? AND resource_type='file' AND removed_at IS NULL""",
                (workspace["id"],),
            ).fetchone()[0]
            session_count = connection.execute(
                "SELECT COUNT(*) FROM workspace_items WHERE workspace_id=? "
                "AND resource_type='session' AND removed_at IS NULL",
                (workspace["id"],),
            ).fetchone()[0]
            if changes.get("session_capacity", workspace["session_capacity"]) < session_count:
                raise DomainError(ErrorCode.LIMIT_BELOW_USAGE, "Session capacity is below usage.")
            used_plus_reserved = int(workspace["read_chars_used"]) + int(
                workspace["reserved_read_chars"]
            )
            if changes.get("file_capacity", int(workspace["file_capacity"])) < file_count:
                raise DomainError(
                    ErrorCode.LIMIT_BELOW_USAGE,
                    "File capacity cannot be lower than current Workspace usage.",
                )
            if changes.get("max_read_chars", int(workspace["max_read_chars"])) < used_plus_reserved:
                raise DomainError(
                    ErrorCode.LIMIT_BELOW_USAGE,
                    "Read limit cannot be lower than used plus reserved characters.",
                )
            assignments = ", ".join(f"{name}=?" for name in changes)
            connection.execute(
                f"UPDATE workspaces SET {assignments} WHERE id=?",
                (*changes.values(), workspace["id"]),
            )
            new_revision = expected_revision + 1
            connection.execute(
                "UPDATE sessions SET revision=?, updated_at=? WHERE id=?",
                (new_revision, self._now(), session_id),
            )
            self._append_event(
                connection,
                session_id=session_id,
                request_id=request_id,
                event_type="budget.updated",
                payload={"changes": changes, "session_revision": new_revision},
                actor_kind="human",
            )
        return self.get_session_snapshot(session_id)

    def authorize_agent(
        self, context: CallContext, sid: str, connection: sqlite3.Connection | None = None
    ) -> None:
        import time

        if context.session_id != sid or context.expires_at <= time.monotonic():
            raise DomainError(ErrorCode.PERMISSION_DENIED, "Agent binding does not grant access.")
        if connection is None:
            with self._connection() as db:
                self.authorize_agent(context, sid, db)
            return
        row = self._session_row(connection, sid)
        run = connection.execute(
            "SELECT status FROM backend_runs WHERE id=?", (context.run_id,)
        ).fetchone()
        if (
            row["project_id"] != context.project_id
            or row["current_run_id"] != context.run_id
            or row["epoch"] != context.epoch
            or row["status"] != "running"
            or run is None
            or run["status"] != "running"
        ):
            raise DomainError(ErrorCode.RUN_NOT_ACTIVE, "Agent Run is no longer active.")
        self.sessions.authorize_history(connection, sid)

    def dispatch_tool(
        self,
        session_id: str,
        *,
        request_id: str,
        tool: str,
        arguments: JsonDict,
        actor_kind: ActorKind,
        principal_id: str,
        run_id: str | None = None,
        epoch: int | None = None,
        call_context: CallContext | None = None,
    ) -> ToolExecutionResult:
        if call_context is not None:
            self.authorize_agent(call_context, session_id)
            actor_kind, principal_id = "agent", call_context.principal_id
            run_id, epoch = call_context.run_id, call_context.epoch
        flash_turn_id = None
        if actor_kind == "agent":
            with self._connection() as db:
                run = db.execute(
                    "SELECT br.turn_id FROM backend_runs br JOIN sessions s "
                    "ON s.current_run_id=br.id WHERE s.id=? AND br.mode='flash'",
                    (session_id,),
                ).fetchone()
            if run is not None:
                if call_context is None or tool not in FLASH_TOOLS:
                    raise DomainError(ErrorCode.PERMISSION_DENIED, "Tool is unavailable in Flash.")
                flash_turn_id = str(run["turn_id"])
        if tool == FLASH_SEARCH and flash_turn_id is None:
            raise DomainError(
                ErrorCode.PERMISSION_DENIED, "Flash search requires an active Flash Run."
            )
        specs = {spec.name: spec for spec in ToolRegistry.implemented()}
        request_model = ToolRegistry.request_models.get(tool) if tool in specs else None
        if flash_turn_id is not None and tool == "evidence.commit_many":
            request_model = FlashEvidenceCommitRequest
        if request_model is None:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "Tool is not implemented in this milestone."
            )
        try:
            request = request_model.model_validate(
                {**arguments, "request_id": request_id}, context={"session_id": session_id}
            )
        except ValidationError as exc:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT,
                "Tool arguments are invalid.",
                details={"errors": exc.errors(include_url=False)},
            ) from exc
        if tool == "session.fork" and actor_kind != "human":
            raise DomainError(ErrorCode.PERMISSION_DENIED, "Fork requires Human control.")
        normalized = request.model_dump(mode="json", exclude={"request_id"})
        if (
            tool in {"workspace.read_many", "evidence.commit_many"}
            and len(normalized.get("items", [])) > self.settings.harness_batch_max_items
        ):
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT,
                "Batch exceeds the configured Harness item limit.",
                details={"max_items": self.settings.harness_batch_max_items},
            )
        if call_context is not None:
            required = set(specs[tool].required_scopes)
            if (tool == "session.get" and normalized.get("section") != "metadata") or (
                tool == "evidence.list" and normalized.get("include_content")
            ):
                required.add("content:read")
            if not required.issubset(call_context.scopes):
                raise DomainError(ErrorCode.PERMISSION_DENIED, "Tool scope is not granted.")
        args_payload = self._json({"tool": tool, "arguments": normalized}).encode()
        args_hash = f"sha256:{hashlib.sha256(args_payload).hexdigest()}"
        lock = self._session_lock(session_id)
        with lock:
            try:
                self.sessions.assert_writable(session_id, run_id=run_id, epoch=epoch)
                self.evidence.authorize_request(session_id, tool, normalized)
                begun = self._begin_tool(
                    session_id=session_id,
                    principal_id=principal_id,
                    actor_kind=actor_kind,
                    request_id=request_id,
                    tool=tool,
                    args_hash=args_hash,
                    run_id=run_id,
                    authorization=call_context,
                    flash_turn_id=flash_turn_id,
                )
                if isinstance(begun, ToolExecutionResult):
                    return begun
                context = begun
                binding = specs[tool].execution_binding
                if binding == "history":
                    return self.history.execute(context, request)
                if binding == "retrieval":
                    return self.indexing.execute(context, request)
                if binding == "context":
                    return self.context.execute(context, request)
                if binding == "evidence":
                    return self.evidence.execute(context, request)
                if binding == "content":
                    return self._execute_content_tool(context, request)
                if tool == "workspace.add":
                    try:
                        self.evidence.check_admission(session_id, request)
                    except DomainError as exc:
                        self._finish_error(context, exc)
                        raise
                return self._execute_database_tool(context, request)
            except DomainError as exc:
                exc.details = {**exc.details, "request_id": request_id}
                raise

    def _begin_tool(
        self,
        *,
        session_id: str,
        principal_id: str,
        actor_kind: ActorKind,
        request_id: str,
        tool: str,
        args_hash: str,
        run_id: str | None = None,
        authorization: CallContext | None = None,
        flash_turn_id: str | None = None,
    ) -> _ToolContext | ToolExecutionResult:
        with self._connection(write=True, session_id=session_id) as connection:
            session = self._session_row(connection, session_id)
            workspace = self._workspace_row(connection, session_id)
            if authorization is not None:
                self.authorize_agent(authorization, session_id, connection)
            previous = connection.execute(
                """SELECT * FROM idempotency_keys
                WHERE principal_id=? AND scope_kind='session' AND scope_id=? AND request_id=?""",
                (principal_id, session_id, request_id),
            ).fetchone()
            if previous is not None:
                if previous["request_hash"] != args_hash:
                    raise DomainError(
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        "The request ID was already used with different arguments.",
                    )
                if previous["status"] == "processing":
                    raise DomainError(
                        ErrorCode.REQUEST_IN_PROGRESS,
                        "The original request is still processing.",
                        retryable=True,
                    )
                if previous["error_json"]:
                    error = self._decode(previous["error_json"], {})
                    raise DomainError(
                        ErrorCode(error["code"]),
                        error["message"],
                        retryable=bool(error.get("retryable", False)),
                        details=error.get("details", {}),
                    )
                result = self._load_blob(connection, previous["result_ref"])
                if flash_turn_id and tool in FLASH_TOOLS:
                    papers = self.flash.restricted_papers(connection, session_id, flash_turn_id)
                    if papers:
                        refs = (
                            [hit["resource_ref"] for hit in result["hits"]]
                            if tool == FLASH_SEARCH
                            else [card["origin_ref"] for card in result["evidence"]]
                        )
                        if any(ref["file_id"] not in papers for ref in refs):
                            raise DomainError(
                                ErrorCode.QUOTE_NOT_COVERED,
                                "保存的工具结果包含本轮指定原文之外的文件。",
                            )
                self.evidence.authorize_result(connection, session_id, result)
                self.history.authorize_cached(connection, session_id, result)
                if tool in {"source.sparse_search", "source.dense_search"}:
                    for candidate in result.get("candidates", []):
                        file = candidate["file"]
                        current = connection.execute(
                            "SELECT status,content_hash FROM files WHERE id=?",
                            (file["file_id"],),
                        ).fetchone()
                        if (
                            current is None
                            or current["status"] != "valid"
                            or (current["content_hash"] != file["content_hash"])
                        ):
                            raise DomainError(
                                ErrorCode.STALE_RESOURCE,
                                "Cached candidates changed; search again with a new request ID.",
                            )
                if tool in {
                    "workspace.read",
                    "workspace.read_many",
                    "workspace.rg",
                    "workspace.search",
                    FLASH_SEARCH,
                }:
                    self._validate_content_replay(connection, session_id, result)
                if tool == FLASH_SEARCH:
                    for hit in result["hits"]:
                        self.evidence.assert_file_version(
                            connection, session_id, hit["resource_ref"]
                        )
                returned_chars = int(result.pop("returned_chars", 0))
                charged_chars = int(result.pop("charged_chars", 0))
                return ToolExecutionResult(
                    data=result,
                    replayed=True,
                    session_revision=int(session["revision"]),
                    workspace_revision=int(workspace["revision"]),
                    through_seq=self._next_event_seq(connection, session_id) - 1,
                    returned_chars=returned_chars,
                    charged_chars=charged_chars,
                )

            if tool == FLASH_SEARCH:
                counts = connection.execute(
                    "SELECT COUNT(*) FILTER (WHERE tc.tool='flash.search') AS searches, "
                    "COUNT(*) FILTER (WHERE tc.tool='evidence.commit_many' "
                    "AND tc.status='completed') AS committed "
                    "FROM tool_calls tc JOIN backend_runs br ON br.id=tc.run_id "
                    "WHERE br.session_id=? AND br.mode='flash' AND br.turn_id=?",
                    (session_id, flash_turn_id),
                ).fetchone()
                if counts["searches"] >= FLASH_SEARCH_LIMIT:
                    raise DomainError(
                        ErrorCode.RETRIEVAL_BUDGET_EXCEEDED,
                        f"本轮 Flash 已用完 {FLASH_SEARCH_LIMIT} 次检索额度。",
                    )
                if counts["committed"] and flash_turn_id and self.flash.submitted_receipts(
                    connection, session_id, flash_turn_id
                ):
                    raise DomainError(
                        ErrorCode.INVALID_STATE, "本轮 Flash 已提交证据，检索已结束。"
                    )

            spec = next(item for item in ToolRegistry.all() if item.name == tool)
            if actor_kind == "agent":
                if int(workspace["tool_calls_used"]) >= int(workspace["max_tool_calls"]):
                    raise DomainError(
                        ErrorCode.TOOL_BUDGET_EXCEEDED, "Agent tool-call budget is exhausted."
                    )
                retrieval = "retrieval" in spec.budget_category
                if retrieval and int(workspace["retrieval_calls_used"]) >= int(
                    workspace["max_retrieval_calls"]
                ):
                    raise DomainError(
                        ErrorCode.RETRIEVAL_BUDGET_EXCEEDED,
                        "Agent retrieval-call budget is exhausted.",
                    )
                connection.execute(
                    """UPDATE workspaces SET tool_calls_used=tool_calls_used+1,
                    retrieval_calls_used=retrieval_calls_used+? WHERE id=?""",
                    (1 if retrieval else 0, workspace["id"]),
                )

            operation_id = str(uuid4())
            tool_call_id = str(uuid4())
            now = self._now()
            connection.execute(
                """INSERT INTO operations(
                    id, scope_kind, scope_id, request_id, kind, status, phase,
                    created_at, updated_at
                ) VALUES (?, 'session', ?, ?, ?, 'running', 'execute', ?, ?)""",
                (operation_id, session_id, f"{principal_id}:{request_id}", tool, now, now),
            )
            connection.execute(
                """INSERT INTO idempotency_keys(
                    principal_id, scope_kind, scope_id, request_id, request_hash,
                    status, operation_id, created_at
                ) VALUES (?, 'session', ?, ?, ?, 'processing', ?, ?)""",
                (principal_id, session_id, request_id, args_hash, operation_id, now),
            )
            connection.execute(
                """INSERT INTO tool_calls(
                    id, session_id, run_id, epoch, principal_id, request_id, tool,
                    args_hash, status, operation_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'started', ?, ?, ?)""",
                (
                    tool_call_id,
                    session_id,
                    run_id,
                    session["epoch"],
                    principal_id,
                    request_id,
                    tool,
                    args_hash,
                    operation_id,
                    now,
                    now,
                ),
            )
            self._append_event(
                connection,
                session_id=session_id,
                request_id=request_id,
                event_type="tool.started",
                payload={"tool_call_id": tool_call_id, "operation_id": operation_id, "tool": tool},
                actor_kind=actor_kind,
                epoch=int(session["epoch"]),
            )
            return _ToolContext(
                session_id=session_id,
                principal_id=principal_id,
                actor_kind=actor_kind,
                request_id=request_id,
                tool=tool,
                args_hash=args_hash,
                operation_id=operation_id,
                tool_call_id=tool_call_id,
                epoch=int(session["epoch"]),
                run_id=run_id,
                authorization=authorization,
                flash_turn_id=flash_turn_id,
            )

    def _validate_content_replay(
        self, connection: sqlite3.Connection, session_id: str, result: JsonDict
    ) -> None:
        item_ids: set[str] = set()
        if isinstance(result.get("item_id"), str):
            item_ids.add(result["item_id"])
        item_ids.update(
            item_id for item_id in result.get("searched_items", []) if isinstance(item_id, str)
        )
        for read in result.get("reads", []):
            if isinstance(read, dict) and isinstance(read.get("item_id"), str):
                item_ids.add(read["item_id"])
        if not item_ids:
            return
        workspace = self._workspace_row(connection, session_id)
        placeholders = ",".join("?" for _ in item_ids)
        active = connection.execute(
            f"""SELECT COUNT(*) FROM workspace_items
            WHERE workspace_id=? AND removed_at IS NULL AND id IN ({placeholders})""",
            (workspace["id"], *sorted(item_ids)),
        ).fetchone()[0]
        if int(active) != len(item_ids):
            raise DomainError(ErrorCode.NOT_ADMITTED, "The resource is no longer admitted.")

    def _execute_database_tool(
        self, context: _ToolContext, request: BaseModel
    ) -> ToolExecutionResult:
        try:
            if context.tool in {
                "source.tree",
                "source.list",
                "source.stat",
                "source.search_name",
                "source.search_path",
            }:
                context = replace(
                    context,
                    validated_files=self._preflight_source_discovery(context, request),
                )
            with self._connection(write=True, session_id=context.session_id) as connection:
                handler = self._database_handler(context.tool)
                data = handler(connection, context, request)
                trace = None
                if context.tool in {"source.search_name", "source.search_path"}:
                    assert isinstance(request, SourceSearchRequest)
                    trace = self.source_search_trace_details(
                        data,
                        context.request_id,
                        query=request.pattern,
                        mode=request.mode,
                        search_name=context.tool == "source.search_name",
                    )
                return self._finish_success(connection, context, data, trace=trace)
        except DomainError as exc:
            self._finish_error(context, exc)
            raise

    def _database_handler(
        self, tool: str
    ) -> Callable[[sqlite3.Connection, _ToolContext, BaseModel], JsonDict]:
        binding = next(s.execution_binding for s in ToolRegistry.implemented() if s.name == tool)
        assert binding is not None and binding.startswith("database:")
        return cast(
            Callable[[sqlite3.Connection, _ToolContext, BaseModel], JsonDict],
            getattr(self, binding.split(":", 1)[1]),
        )

    def _assert_source_in_session_project(
        self, connection: sqlite3.Connection, session_id: str, source_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """SELECT s.* FROM sources s JOIN sessions se ON se.project_id=s.project_id
            WHERE s.id=? AND se.id=?""",
            (source_id, session_id),
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Source was not found.")
        if not row["access_enabled"] or row["root_path"].startswith("/__lychee_unmapped__/"):
            raise DomainError(ErrorCode.PERMISSION_DENIED, "Source access is revoked or unmapped.")
        return cast(sqlite3.Row, row)

    def _source_entries_page(
        self, tool: str, value: SourceTreeRequest | SourceListRequest
    ) -> tuple[list[JsonDict], str | None]:
        depth = value.depth if isinstance(value, SourceTreeRequest) else 0
        entries = self.source_tree(value.source_id, path=value.path, depth=depth)
        binding = {
            "kind": tool,
            "source_id": value.source_id,
            "path": value.path,
            "depth": depth,
            "snapshot": canonical_hash(entries),
        }
        offset = 0
        if value.cursor:
            cursor = self._cursor.decode(value.cursor)
            if {key: item for key, item in cursor.items() if key != "offset"} != binding:
                raise DomainError(ErrorCode.CURSOR_EXPIRED, "Source listing has changed.")
            offset = cursor.get("offset", -1)
            if not isinstance(offset, int) or offset < 0 or offset >= len(entries):
                raise DomainError(ErrorCode.CURSOR_INVALID, "Source listing cursor is invalid.")
        page = entries[offset : offset + value.limit]
        next_offset = offset + len(page)
        next_cursor = (
            self._cursor.encode({**binding, "offset": next_offset})
            if next_offset < len(entries)
            else None
        )
        return page, next_cursor

    def _matching_source_rows(
        self,
        connection: sqlite3.Connection,
        value: SourceSearchRequest,
        search_name: bool,
        *,
        session_id: str | None = None,
    ) -> list[sqlite3.Row]:
        rows = connection.execute(
            "SELECT * FROM files WHERE source_id=? AND status!='missing' ORDER BY relative_path,id",
            (value.source_id,),
        ).fetchall()
        matched: list[sqlite3.Row] = []
        scopes = (
            self.inventory.retrieval_scopes_in(connection, session_id, value.source_id)
            if session_id
            else None
        )
        pattern = value.pattern.casefold()
        for row in rows:
            if not self.inventory.allows_path(row["relative_path"], scopes, row["id"]):
                continue
            target = (
                PurePosixPath(row["relative_path"]).name if search_name else row["relative_path"]
            )
            folded = target.casefold()
            is_match = (
                pattern in folded
                if value.mode == "literal"
                else fnmatch.fnmatchcase(folded, pattern)
            )
            if is_match:
                matched.append(row)
            if len(matched) >= value.limit:
                break
        return matched

    def preflight_file_admission(
        self, context: _ToolContext, targets: list[tuple[str, str]]
    ) -> dict[str, str]:
        versions = dict(targets)
        if not versions:
            return versions
        with self._connection() as connection:
            workspace = self._workspace_row(connection, context.session_id)
            active = {
                row["file_id"]: row["version"]
                for row in connection.execute(
                    "SELECT file_id,version FROM workspace_items WHERE workspace_id=? "
                    "AND resource_type='file' AND removed_at IS NULL",
                    (workspace["id"],),
                )
            }
            for file_id, version in versions.items():
                if file_id in active and active[file_id] != version:
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE,
                        "A different file version is already admitted; use refresh.",
                    )
            needed = [
                (file_id, version) for file_id, version in versions.items() if file_id not in active
            ]
            available = int(workspace["file_capacity"]) - len(active)
            if len(needed) > available:
                raise DomainError(
                    ErrorCode.CAPACITY_EXCEEDED,
                    "Workspace is full. Remove file items, then repeat this discovery call.",
                    details={
                        "capacity": workspace["file_capacity"],
                        "active": len(active),
                        "requested_new": len(needed),
                        "remove_at_least": len(needed) - available,
                    },
                )
            revision = int(workspace["revision"])
        for start in range(0, len(needed), 100):
            batch = needed[start : start + 100]
            request = WorkspaceAddRequest.model_validate(
                {
                    "request_id": context.request_id,
                    "expected_revision": revision,
                    "items": [
                        {"type": "file", "file_id": file_id, "expected_version": version}
                        for file_id, version in batch
                    ],
                    "reason": "Automatic admission from Source discovery",
                }
            )
            self.evidence.check_admission(context.session_id, request)
        return versions

    def _preflight_source_discovery(
        self, context: _ToolContext, request: BaseModel
    ) -> dict[str, str]:
        with self._connection() as connection:
            arguments = request.model_dump()
            source_id = arguments["source_id"]
            self._assert_source_in_session_project(connection, context.session_id, source_id)
            if context.tool in {"source.tree", "source.list"}:
                assert isinstance(request, (SourceTreeRequest, SourceListRequest))
                entries, _ = self._source_entries_page(context.tool, request)
                file_ids = [
                    entry["file_id"]
                    for entry in entries
                    if entry["type"] == "file" and entry["status"] == "valid"
                ]
                rows = [
                    connection.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
                    for file_id in file_ids
                ]
            elif context.tool == "source.stat":
                row = connection.execute(
                    "SELECT * FROM files WHERE source_id=? AND relative_path=?",
                    (source_id, arguments["path"]),
                ).fetchone()
                rows = [row] if row is not None else []
            else:
                assert isinstance(request, SourceSearchRequest)
                rows = self._matching_source_rows(
                    connection,
                    request,
                    context.tool == "source.search_name",
                    session_id=context.session_id,
                )
            targets = [
                (row["id"], row["content_hash"])
                for row in rows
                if row is not None
                and row["status"] == "valid"
                and row["content_hash"]
                and self.inventory.allows_file(connection, context.session_id, row["id"])
            ]
        return self.preflight_file_admission(context, targets)

    def _record_file_candidate(
        self,
        connection: sqlite3.Connection,
        context: _ToolContext,
        row: sqlite3.Row,
        discovery: JsonDict,
    ) -> JsonDict:
        existing = connection.execute(
            "SELECT * FROM candidates WHERE session_id=? AND file_id=? AND version=?",
            (context.session_id, row["id"], row["content_hash"]),
        ).fetchone()
        candidate_id = existing["id"] if existing else str(uuid4())
        created_at = existing["created_at"] if existing else self._now()
        discoveries = self._decode(existing["discoveries_json"], []) if existing else []
        if not any(item.get("request_id") == context.request_id for item in discoveries):
            discoveries.append(discovery)
            if existing:
                connection.execute(
                    "UPDATE candidates SET discoveries_json=? WHERE id=?",
                    (self._json(discoveries), candidate_id),
                )
            else:
                connection.execute(
                    "INSERT INTO candidates(id,session_id,resource_type,file_id,version,"
                    "discoveries_json,created_at) VALUES (?,?,'file',?,?,?,?)",
                    (
                        candidate_id,
                        context.session_id,
                        row["id"],
                        row["content_hash"],
                        self._json(discoveries),
                        created_at,
                    ),
                )
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="candidate.discovered",
                payload={
                    "candidate_id": candidate_id,
                    "file_id": row["id"],
                    "discovery": discovery,
                },
                actor_kind=context.actor_kind,
                epoch=context.epoch,
            )
        return {
            "id": candidate_id,
            "resource_type": "file",
            "file": self._file_view(row),
            "directory_path": None,
            "discoveries": discoveries,
            "admitted": False,
            "created_at": created_at,
        }

    def admit_discovered_candidates(
        self, connection: sqlite3.Connection, context: _ToolContext, candidates: list[JsonDict]
    ) -> int:
        eligible = [
            candidate
            for candidate in candidates
            if candidate["file"]["status"] == "valid" and candidate["file"]["content_hash"]
        ]
        workspace = self._workspace_row(connection, context.session_id)
        if not eligible:
            return int(workspace["revision"])
        validated = context.validated_files or {}
        for candidate in eligible:
            file = candidate["file"]
            if validated.get(file["file_id"]) != file["content_hash"]:
                raise DomainError(
                    ErrorCode.STALE_RESOURCE, "Source changed during discovery; search again."
                )
        revision = int(workspace["revision"])
        item_ids: dict[str, str] = {}
        for start in range(0, len(eligible), 100):
            batch = eligible[start : start + 100]
            request = WorkspaceAddRequest.model_validate(
                {
                    "request_id": context.request_id,
                    "expected_revision": revision,
                    "items": [
                        {
                            "type": "file",
                            "file_id": candidate["file"]["file_id"],
                            "expected_version": candidate["file"]["content_hash"],
                            "candidate_id": candidate["id"],
                        }
                        for candidate in batch
                    ],
                    "reason": f"Automatically admitted by {context.tool}",
                }
            )
            result = self._tool_workspace_add(connection, context, request)
            revision = int(result["workspace_revision"])
            item_ids.update(
                {item["file_id"]: item["id"] for item in result["added"] + result["unchanged"]}
            )
        for candidate in eligible:
            candidate["admitted"] = True
            candidate["workspace_item_id"] = item_ids[candidate["file"]["file_id"]]
        return revision

    def _tool_source_inventory(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        return self.inventory.query_in(
            connection, context, SourceInventoryRequest.model_validate(request)
        )

    def _tool_source_directory_stats(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        return self.inventory.query_in(
            connection, context, SourceInventoryRequest.model_validate(request), save_scope=False
        )

    def _tool_workspace_scope(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = WorkspaceDirectoryScopeRequest.model_validate(request)
        if (
            self._workspace_row(connection, context.session_id)["revision"]
            != value.expected_revision
        ):
            raise DomainError(ErrorCode.REVISION_CONFLICT, "工作区已更新，请刷新后再选择目录。")
        selections = (
            [
                value.model_copy(update={**target.model_dump(), "targets": None, "replace": True})
                for target in value.targets
            ]
            if value.targets is not None
            else [value]
        )
        proposed = [self.inventory.request_scope(connection, selection) for selection in selections]
        if not value.replace and value.targets is None:
            proposed += self.inventory.scopes_in(connection, context.session_id)
        self.inventory.assert_change_allowed(connection, context.session_id, proposed)
        selected = set()
        catalog: dict[str, list[sqlite3.Row]] = {}
        for selection in selections:
            result = self.inventory.query_in(
                connection,
                context,
                selection,
                replace_existing=False,
                scope_checked=True,
                catalog=catalog,
            )
            selected.add(result["directory_scope"]["id"])
        if value.replace or value.targets is not None:
            for row in connection.execute(
                "SELECT * FROM candidates WHERE session_id=? AND directory_source_id IS NOT NULL",
                (context.session_id,),
            ).fetchall():
                if row["id"] not in selected:
                    self.inventory.mark_removed(connection, row, self._now(), replacement=True)
        return result

    def _tool_source_tree(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = SourceTreeRequest.model_validate(request)
        return self._admitted_source_entries(connection, context, value)

    def _tool_source_list(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = SourceListRequest.model_validate(request)
        return self._admitted_source_entries(connection, context, value)

    def _admitted_source_entries(
        self,
        connection: sqlite3.Connection,
        context: _ToolContext,
        value: SourceTreeRequest | SourceListRequest,
    ) -> JsonDict:
        source = self._assert_source_in_session_project(
            connection, context.session_id, value.source_id
        )
        entries, next_cursor = self._source_entries_page(context.tool, value)
        candidates: list[JsonDict] = []
        for rank, entry in enumerate(entries, 1):
            if entry["type"] == "file" and not self.inventory.allows_file(
                connection, context.session_id, entry["file_id"]
            ):
                entry["admission_status"] = "outside_scope"
                continue
            if entry["type"] != "file" or entry["status"] != "valid":
                if entry["type"] == "file":
                    entry["admission_status"] = "unsupported"
                continue
            row = connection.execute(
                "SELECT * FROM files WHERE id=? AND source_id=?",
                (entry["file_id"], value.source_id),
            ).fetchone()
            if row is None or row["status"] != "valid" or not row["content_hash"]:
                raise DomainError(ErrorCode.STALE_RESOURCE, "Source changed during browsing.")
            candidate = self._record_file_candidate(
                connection,
                context,
                row,
                {
                    "method": "tree" if context.tool == "source.tree" else "list",
                    "query": value.path,
                    "rank": rank,
                    "matched_path": entry["relative_path"],
                    "index_generation": str(source["scan_generation"]),
                    "request_id": context.request_id,
                },
            )
            candidates.append(candidate)
            entry["candidate_id"] = candidate["id"]
        revision = self.admit_discovered_candidates(connection, context, candidates)
        item_ids = {
            candidate["file"]["file_id"]: candidate["workspace_item_id"] for candidate in candidates
        }
        for entry in entries:
            if entry["type"] == "file" and entry["file_id"] in item_ids:
                entry["workspace_item_id"] = item_ids[entry["file_id"]]
        return {
            "entries": entries,
            "scan_complete": next_cursor is None,
            "next_cursor": next_cursor,
            "workspace_revision": revision,
        }

    def _tool_source_stat(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = SourceStatRequest.model_validate(request)
        self._assert_source_in_session_project(connection, context.session_id, value.source_id)
        row = connection.execute(
            "SELECT * FROM files WHERE source_id=? AND relative_path=?",
            (value.source_id, value.path),
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "File was not found.")
        entry = self._file_view(row)
        if row["status"] != "valid":
            entry["admission_status"] = "unsupported"
            workspace = self._workspace_row(connection, context.session_id)
            return {
                "entry": entry,
                "workspace_revision": int(workspace["revision"]),
            }
        candidate = self._record_file_candidate(
            connection,
            context,
            row,
            {"method": "stat", "query": value.path, "rank": 1, "request_id": context.request_id},
        )
        revision = self.admit_discovered_candidates(connection, context, [candidate])
        entry["candidate_id"] = candidate["id"]
        entry["workspace_item_id"] = candidate["workspace_item_id"]
        return {"entry": entry, "workspace_revision": revision}

    def _tool_source_search(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = SourceSearchRequest.model_validate(request)
        source = self._assert_source_in_session_project(
            connection, context.session_id, value.source_id
        )
        matched = self._matching_source_rows(
            connection, value, context.tool == "source.search_name", session_id=context.session_id
        )
        search_name = context.tool == "source.search_name"
        candidates: list[JsonDict] = []
        for rank, row in enumerate(matched, 1):
            discovery = {
                "method": "name_search" if search_name else "path_search",
                "query": value.pattern,
                "rank": rank,
                "matched_path": row["relative_path"],
                "index_generation": str(source["scan_generation"]),
                "request_id": context.request_id,
            }
            candidates.append(self._record_file_candidate(connection, context, row, discovery))
        revision = self.admit_discovered_candidates(connection, context, candidates)
        return {"candidates": candidates, "workspace_revision": revision}

    @staticmethod
    def source_search_trace_details(
        result: JsonDict,
        request_id: str,
        *,
        query: str | None = None,
        mode: str | None = None,
        search_name: bool | None = None,
    ) -> JsonDict:
        raw_candidates = result.get("candidates")
        candidates: list[Any] = raw_candidates if isinstance(raw_candidates, list) else []
        hits: list[JsonDict] = []
        inferred_search_name = search_name
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            file = candidate.get("file")
            discoveries = candidate.get("discoveries")
            current_discovery: JsonDict | None = None
            if isinstance(discoveries, list):
                for discovery in discoveries:
                    if isinstance(discovery, dict) and discovery.get("request_id") == request_id:
                        current_discovery = discovery
                        break
            if current_discovery is not None:
                if query is None and isinstance(current_discovery.get("query"), str):
                    query = current_discovery["query"]
                if inferred_search_name is None:
                    inferred_search_name = current_discovery.get("method") == "name_search"
            relative_path = file.get("relative_path") if isinstance(file, dict) else None
            if isinstance(relative_path, str):
                hits.append(
                    {
                        "relative_path": relative_path,
                        "match_kind": "File name"
                        if inferred_search_name is not False
                        else "Source path",
                    }
                )
            if len(hits) >= 20:
                break
        return {
            "query": query,
            "match_mode": mode,
            "result_count": len(candidates),
            "hits": hits,
            "hits_truncated": len(candidates) > len(hits),
        }

    def _tool_workspace_add(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = WorkspaceAddRequest.model_validate(request)
        workspace = self._workspace_row(connection, context.session_id)
        if int(workspace["revision"]) != value.expected_revision:
            raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace revision has changed.")
        session = self._session_row(connection, context.session_id)
        resolved: list[tuple[Any, sqlite3.Row]] = []
        seen: set[str] = set()
        for target in value.items:
            if target.type != "file":
                raise DomainError(ErrorCode.INVALID_ARGUMENT, "M1 only admits file resources.")
            if target.file_id in seen:
                continue
            seen.add(target.file_id)
            row = connection.execute(
                """SELECT f.* FROM files f JOIN sources s ON s.id=f.source_id
                WHERE f.id=? AND s.project_id=?""",
                (target.file_id, session["project_id"]),
            ).fetchone()
            if row is None:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "File was not found.")
            self._assert_source_in_session_project(connection, context.session_id, row["source_id"])
            if row["status"] != "valid" or row["content_hash"] is None:
                raise DomainError(ErrorCode.UNSUPPORTED_FORMAT, "File content is not readable.")
            if target.expected_version and target.expected_version != row["content_hash"]:
                raise DomainError(ErrorCode.STALE_RESOURCE, "Candidate file version has changed.")
            resolved.append((target, row))
        active_rows = connection.execute(
            """SELECT * FROM workspace_items
            WHERE workspace_id=? AND resource_type='file' AND removed_at IS NULL""",
            (workspace["id"],),
        ).fetchall()
        active = {row["file_id"]: row for row in active_rows}
        needed = [pair for pair in resolved if pair[1]["id"] not in active]
        if len(active) + len(needed) > int(workspace["file_capacity"]):
            raise DomainError(
                ErrorCode.CAPACITY_EXCEEDED,
                "Workspace file capacity would be exceeded.",
                details={
                    "capacity": workspace["file_capacity"],
                    "active": len(active),
                    "requested_new": len(needed),
                },
            )
        added: list[JsonDict] = []
        unchanged: list[JsonDict] = []
        next_revision = int(workspace["revision"])
        for target, row in resolved:
            if row["id"] in active:
                if active[row["id"]]["version"] != row["content_hash"]:
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE,
                        "A different file version is already admitted; use refresh.",
                    )
                unchanged.append(self._workspace_item_view(active[row["id"]]))
                continue
            item_id = str(uuid4())
            admitted_at = self._now()
            actor = {"kind": context.actor_kind}
            connection.execute(
                """INSERT INTO workspace_items(
                    id, workspace_id, resource_type, file_id, source_id, version,
                    reason, actor_json, candidate_id, version_state, checked_at, admitted_at
                ) VALUES (?, ?, 'file', ?, ?, ?, ?, ?, ?, 'valid', ?, ?)""",
                (
                    item_id,
                    workspace["id"],
                    row["id"],
                    row["source_id"],
                    row["content_hash"],
                    value.reason,
                    self._json(actor),
                    target.candidate_id,
                    admitted_at,
                    admitted_at,
                ),
            )
            next_revision += 1
            item = {
                "id": item_id,
                "resource_type": "file",
                "file_id": row["id"],
                "source_id": row["source_id"],
                "relative_path": row["relative_path"],
                "version": row["content_hash"],
                "reason": value.reason,
                "actor": actor,
                "version_state": "valid",
                "admitted_at": admitted_at,
            }
            added.append(item)
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="workspace.item_added",
                payload={
                    "item": item,
                    "before_revision": next_revision - 1,
                    "after_revision": next_revision,
                },
                actor_kind=context.actor_kind,
                epoch=context.epoch,
            )
        if added:
            connection.execute(
                "UPDATE workspaces SET revision=? WHERE id=?", (next_revision, workspace["id"])
            )
            connection.execute(
                "UPDATE sessions SET revision=revision+1, updated_at=? WHERE id=?",
                (self._now(), context.session_id),
            )
        return {"added": added, "unchanged": unchanged, "workspace_revision": next_revision}

    def _tool_workspace_remove(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = WorkspaceRemoveRequest.model_validate(request)
        workspace = self._workspace_row(connection, context.session_id)
        if int(workspace["revision"]) != value.expected_revision:
            raise DomainError(ErrorCode.REVISION_CONFLICT, "Workspace revision has changed.")
        rows: list[sqlite3.Row] = []
        directory_rows: list[sqlite3.Row] = []
        for item_id in dict.fromkeys(value.item_ids):
            row = connection.execute(
                "SELECT * FROM workspace_items WHERE id=? AND workspace_id=?",
                (item_id, workspace["id"]),
            ).fetchone()
            if row is None:
                directory = connection.execute(
                    "SELECT * FROM candidates WHERE id=? AND session_id=? "
                    "AND directory_source_id IS NOT NULL",
                    (item_id, context.session_id),
                ).fetchone()
                if directory is None or self.inventory.scope_from_candidate(directory) is None:
                    raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Workspace item was not found.")
                directory_rows.append(directory)
                continue
            rows.append(row)
        removed: list[JsonDict] = []
        unchanged: list[JsonDict] = []
        next_revision = int(workspace["revision"])
        for row in rows:
            if row["removed_at"] is not None:
                unchanged.append({"id": row["id"]})
                continue
            removed_at = self._now()
            connection.execute(
                "UPDATE workspace_items SET removed_at=? WHERE id=?", (removed_at, row["id"])
            )
            next_revision += 1
            removed.append({"id": row["id"], "removed_at": removed_at})
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="workspace.item_removed",
                payload={
                    "item_id": row["id"],
                    "removed_at": removed_at,
                    "reason": value.reason,
                    "before_revision": next_revision - 1,
                    "after_revision": next_revision,
                },
                actor_kind=context.actor_kind,
                epoch=context.epoch,
            )
        for directory in directory_rows:
            scope = self.inventory.scope_from_candidate(directory)
            assert scope is not None
            if scope["removed_at"] is not None:
                unchanged.append({"id": directory["id"]})
                continue
            removed_at = self._now()
            self.inventory.mark_removed(connection, directory, removed_at)
            next_revision += 1
            removed.append({"id": directory["id"], "removed_at": removed_at})
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="workspace.directory_removed",
                actor_kind=context.actor_kind,
                epoch=context.epoch,
                payload={
                    "item_id": directory["id"],
                    "removed_at": removed_at,
                    "reason": value.reason,
                    "before_revision": next_revision - 1,
                    "after_revision": next_revision,
                },
            )
        if removed:
            connection.execute(
                "UPDATE workspaces SET revision=? WHERE id=?", (next_revision, workspace["id"])
            )
            connection.execute(
                "UPDATE sessions SET revision=revision+1, updated_at=? WHERE id=?",
                (self._now(), context.session_id),
            )
        return {"removed": removed, "unchanged": unchanged, "workspace_revision": next_revision}

    def _tool_workspace_list(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = WorkspaceListRequest.model_validate(request)
        data = self._workspace_data(connection, context.session_id)
        items = [i for i in data["items"] if value.item_type in ("all", i["resource_type"])]
        binding = {
            "kind": "workspace.list",
            "sid": context.session_id,
            "principal": context.principal_id,
            "revision": data["revision"],
            "type": value.item_type,
        }
        offset = self.history.offset(value.cursor, binding)
        page = items[offset : offset + value.limit]
        return {
            "items": page,
            "directory_scopes": data["directory_scopes"] if value.item_type == "all" else [],
            "next_cursor": self._cursor.encode({**binding, "offset": offset + len(page)})
            if offset + len(page) < len(items)
            else None,
        }

    def _tool_workspace_status(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        WorkspaceStatusRequest.model_validate(request)
        data = self._workspace_data(connection, context.session_id)
        file_count = sum(item["resource_type"] == "file" for item in data["items"])
        session_count = sum(item["resource_type"] == "session" for item in data["items"])
        return {
            "budget": data["budget"],
            "workspace_revision": data["revision"],
            "active_file_count": file_count,
            "remaining_file_capacity": max(0, int(data["budget"]["file_capacity"]) - file_count),
            "active_session_count": session_count,
            "remaining_session_capacity": max(
                0, int(data["budget"]["session_capacity"]) - session_count
            ),
        }

    def _tool_workspace_tree(
        self, connection: sqlite3.Connection, context: _ToolContext, request: BaseModel
    ) -> JsonDict:
        value = WorkspaceTreeRequest.model_validate(request)
        workspace = self._workspace_row(connection, context.session_id)
        rows = connection.execute(
            """SELECT wi.id AS item_id, f.* FROM workspace_items wi
            JOIN files f ON f.id=wi.file_id
            WHERE wi.workspace_id=? AND wi.removed_at IS NULL
            AND (? IS NULL OR wi.source_id=?) ORDER BY f.relative_path, f.id LIMIT ?""",
            (workspace["id"], value.source_id, value.source_id, value.limit),
        ).fetchall()
        return {"entries": [{"item_id": row["item_id"], **self._file_view(row)} for row in rows]}

    def _finish_success(
        self,
        connection: sqlite3.Connection,
        context: _ToolContext,
        data: JsonDict,
        *,
        returned_chars: int = 0,
        charged_chars: int = 0,
        trace: JsonDict | None = None,
    ) -> ToolExecutionResult:
        if context.authorization is not None:
            self.authorize_agent(context.authorization, context.session_id, connection)
        session_now = self._session_row(connection, context.session_id)
        if int(session_now["epoch"]) != context.epoch or (
            context.run_id is not None and session_now["current_run_id"] != context.run_id
        ):
            raise DomainError(ErrorCode.RUN_NOT_ACTIVE, "Run authorization has changed.")
        try:
            data = (
                ToolRegistry.output_models[context.tool]
                .model_validate(data)
                .model_dump(mode="json")
            )
        except ValidationError as exc:
            raise DomainError(
                ErrorCode.INTERNAL_ERROR, "Tool output violated its contract."
            ) from exc
        if len(self._json(data).encode()) > 250_000:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT,
                "Result exceeds the response limit; request a smaller page.",
            )
        stored = {**data, "returned_chars": returned_chars, "charged_chars": charged_chars}
        result_ref = self._store_blob(connection, stored)
        now = self._now()
        connection.execute(
            "UPDATE tool_calls SET status='completed', result_ref=?, updated_at=? WHERE id=?",
            (result_ref, now, context.tool_call_id),
        )
        connection.execute(
            "UPDATE operations SET status='succeeded', result_json=?, updated_at=? WHERE id=?",
            (self._json(data), now, context.operation_id),
        )
        connection.execute(
            """UPDATE idempotency_keys SET status='completed', result_ref=?, completed_at=?
            WHERE principal_id=? AND scope_kind='session' AND scope_id=? AND request_id=?""",
            (
                result_ref,
                now,
                context.principal_id,
                context.session_id,
                context.request_id,
            ),
        )
        seq = self._append_event(
            connection,
            session_id=context.session_id,
            request_id=context.request_id,
            event_type="tool.completed",
            payload={
                "tool_call_id": context.tool_call_id,
                "operation_id": context.operation_id,
                "result_ref": result_ref,
                "charged_chars": charged_chars,
                **({"trace": trace} if trace else {}),
            },
            actor_kind=context.actor_kind,
            epoch=context.epoch,
        )
        session = self._session_row(connection, context.session_id)
        workspace = self._workspace_row(connection, context.session_id)
        return ToolExecutionResult(
            data=data,
            returned_chars=returned_chars,
            charged_chars=charged_chars,
            through_seq=seq,
            session_revision=int(session["revision"]),
            workspace_revision=int(workspace["revision"]),
        )

    def _finish_error(
        self, context: _ToolContext, error: DomainError, *, trace: JsonDict | None = None
    ) -> None:
        with self._connection(write=True, session_id=context.session_id) as connection:
            existing = connection.execute(
                "SELECT status FROM operations WHERE id=?", (context.operation_id,)
            ).fetchone()
            if existing is None or existing["status"] != "running":
                return
            payload = {
                "code": error.code.value,
                "message": error.message,
                "retryable": error.retryable,
                "details": error.details,
            }
            now = self._now()
            connection.execute(
                "UPDATE tool_calls SET status='failed', updated_at=? WHERE id=?",
                (now, context.tool_call_id),
            )
            connection.execute(
                "UPDATE operations SET status='failed', error_json=?, updated_at=? WHERE id=?",
                (self._json(payload), now, context.operation_id),
            )
            connection.execute(
                """UPDATE idempotency_keys SET status='completed', error_json=?, completed_at=?
                WHERE principal_id=? AND scope_kind='session' AND scope_id=? AND request_id=?""",
                (
                    self._json(payload),
                    now,
                    context.principal_id,
                    context.session_id,
                    context.request_id,
                ),
            )
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="tool.failed",
                payload={
                    "tool_call_id": context.tool_call_id,
                    "operation_id": context.operation_id,
                    "error": payload,
                    **({"trace": trace} if trace else {}),
                },
                actor_kind=context.actor_kind,
                epoch=context.epoch,
            )

    def _execute_content_tool(
        self, context: _ToolContext, request: BaseModel
    ) -> ToolExecutionResult:
        if context.tool == "workspace.read":
            with self._connection() as db:
                item = db.execute(
                    "SELECT resource_type FROM workspace_items WHERE id=?",
                    (WorkspaceReadRequest.model_validate(request).item_id,),
                ).fetchone()
            if item is not None and item["resource_type"] == "session":
                return self.history.execute(context, request)
            return self._content_read(context, WorkspaceReadRequest.model_validate(request))
        if context.tool == "workspace.read_many":
            return self._content_read_many(
                context, WorkspaceReadManyRequest.model_validate(request)
            )
        if context.tool in {"workspace.rg", "workspace.search"}:
            return self._content_search(context, request)
        if context.tool == FLASH_SEARCH:
            return self.flash.search(context, FlashSearchRequest.model_validate(request))
        raise AssertionError("unknown content tool")

    def _settle_search_receipts(
        self,
        connection: sqlite3.Connection,
        context: _ToolContext,
        reservation_id: str,
        result_hits: list[JsonDict],
    ) -> int:
        used = sum(len(hit["text"]) for hit in result_hits)
        reservation = connection.execute(
            "SELECT * FROM budget_reservations WHERE id=? AND status='reserved'",
            (reservation_id,),
        ).fetchone()
        if reservation is None:
            raise DomainError(ErrorCode.INTERNAL_ERROR, "Search reservation was lost.")
        workspace = self._workspace_row(connection, context.session_id)
        connection.execute(
            """UPDATE workspaces SET
            reserved_read_chars=reserved_read_chars-?,
            read_chars_used=read_chars_used+?,
            file_read_chars_used=file_read_chars_used+? WHERE id=?""",
            (reservation["amount"], used, used, workspace["id"]),
        )
        connection.execute(
            """UPDATE budget_reservations
            SET status='settled', amount=?, updated_at=? WHERE id=?""",
            (used, self._now(), reservation_id),
        )
        for result in result_hits:
            current = self._active_file_item(connection, context.session_id, result["item_id"])
            if current["version"] != result["resource_ref"]["version"]:
                raise DomainError(ErrorCode.STALE_RESOURCE, "Version changed during search.")
            connection.execute(
                """INSERT INTO read_receipts(
                    id, session_id, run_id, epoch, request_id, tool_call_id,
                    resource_ref_json, item_id, locator_json, segments_json,
                    returned_text_hash, charged_chars, content_dependencies_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    result["receipt_id"],
                    context.session_id,
                    context.run_id,
                    context.epoch,
                    context.request_id,
                    context.tool_call_id,
                    self._json(result["resource_ref"]),
                    result["item_id"],
                    self._json(result["locator"]),
                    self._json(result["segments"]),
                    f"sha256:{hashlib.sha256(result['text'].encode()).hexdigest()}",
                    len(result["text"]),
                    self._json([result["resource_ref"]]),
                    self._now(),
                ),
            )
        self._append_event(
            connection,
            session_id=context.session_id,
            request_id=context.request_id,
            event_type="budget.settled",
            payload={
                "reservation_id": reservation_id,
                "category": "file_read",
                "delta": used,
            },
            actor_kind=context.actor_kind,
            epoch=context.epoch,
        )
        return used

    def _reserve_read_budget(self, context: _ToolContext, requested: int) -> tuple[str, int]:
        with self._connection(write=True, session_id=context.session_id) as connection:
            workspace = self._workspace_row(connection, context.session_id)
            total_remaining = (
                int(workspace["max_read_chars"])
                - int(workspace["read_chars_used"])
                - int(workspace["reserved_read_chars"])
            )
            file_remaining = (
                int(workspace["max_file_read_chars"])
                - int(workspace["file_read_chars_used"])
                - int(workspace["reserved_read_chars"])
            )
            amount = min(
                requested,
                int(workspace["max_response_chars"]),
                total_remaining,
                file_remaining,
            )
            if amount <= 0:
                raise DomainError(
                    ErrorCode.READ_BUDGET_EXCEEDED, "File reading budget is exhausted."
                )
            reservation_id = str(uuid4())
            now = self._now()
            connection.execute(
                "UPDATE workspaces SET reserved_read_chars=reserved_read_chars+? WHERE id=?",
                (amount, workspace["id"]),
            )
            connection.execute(
                """INSERT INTO budget_reservations(
                    id, session_id, operation_id, category, amount, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'file_read', ?, 'reserved', ?, ?)""",
                (reservation_id, context.session_id, context.operation_id, amount, now, now),
            )
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="budget.reserved",
                payload={
                    "reservation_id": reservation_id,
                    "category": "file_read",
                    "delta": amount,
                },
                actor_kind=context.actor_kind,
                epoch=context.epoch,
            )
            return reservation_id, amount

    def _release_reservation(self, context: _ToolContext, reservation_id: str) -> None:
        with self._connection(write=True, session_id=context.session_id) as connection:
            row = connection.execute(
                "SELECT * FROM budget_reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None or row["status"] != "reserved":
                return
            workspace = self._workspace_row(connection, context.session_id)
            connection.execute(
                "UPDATE workspaces SET reserved_read_chars=reserved_read_chars-? WHERE id=?",
                (row["amount"], workspace["id"]),
            )
            connection.execute(
                "UPDATE budget_reservations SET status='released', updated_at=? WHERE id=?",
                (self._now(), reservation_id),
            )
            self._append_event(
                connection,
                session_id=context.session_id,
                request_id=context.request_id,
                event_type="budget.released",
                payload={"reservation_id": reservation_id, "delta": -int(row["amount"])},
                actor_kind=context.actor_kind,
                epoch=context.epoch,
            )

    def _active_file_item(
        self, connection: sqlite3.Connection, session_id: str, item_id: str
    ) -> sqlite3.Row:
        workspace = self._workspace_row(connection, session_id)
        row = connection.execute(
            """SELECT wi.*, f.relative_path, f.content_hash AS current_hash,
                f.status AS file_status, s.root_path
            FROM workspace_items wi JOIN files f ON f.id=wi.file_id
            JOIN sources s ON s.id=f.source_id
            WHERE wi.id=? AND wi.workspace_id=? AND wi.removed_at IS NULL
            AND wi.resource_type='file'""",
            (item_id, workspace["id"]),
        ).fetchone()
        if row is None:
            raise DomainError(ErrorCode.NOT_ADMITTED, "The file is not admitted to Workspace.")
        self._assert_source_in_session_project(connection, session_id, row["source_id"])
        self.inventory.assert_file_allowed(connection, session_id, row["file_id"])
        if row["version_state"] != "valid" or row["file_status"] != "valid":
            raise DomainError(ErrorCode.STALE_RESOURCE, "The admitted file is not current.")
        return cast(sqlite3.Row, row)

    def _content_read(
        self, context: _ToolContext, request: WorkspaceReadRequest
    ) -> ToolExecutionResult:
        if request.locator.kind != "lines":
            error = DomainError(ErrorCode.INVALID_ARGUMENT, "M1 only supports file line locators.")
            self._finish_error(context, error)
            raise error
        reservation_id = ""
        try:
            with self._connection() as connection:
                item = self._active_file_item(connection, context.session_id, request.item_id)
            reservation_id, reserved = self._reserve_read_budget(context, request.max_chars)
            with SourceAccessor(
                Path(item["root_path"]),
                max_file_bytes=self.settings.max_source_file_bytes,
                document_cache_dir=self.settings.document_cache_dir,
            ) as accessor:
                read = accessor.read_lines(
                    item["relative_path"],
                    start=request.locator.start,
                    # A signed continuation cursor already binds the original
                    # line range. Models often repeat or revise locator values
                    # while paging; let the cursor remain authoritative.
                    end=None if request.cursor is not None else request.locator.end,
                    max_chars=reserved,
                    cursor=request.cursor,
                    start_char=request.locator.start_char,
                    expected_hash=item["version"],
                )
            if not read.segments:
                raise DomainError(
                    ErrorCode.RANGE_INVALID,
                    "File is empty; there is no body text to read or cite.",
                    details={"empty_file": True, "relative_path": item["relative_path"]},
                )
            data = {
                "item_id": request.item_id,
                "resource_ref": {
                    "type": "file",
                    "file_id": item["file_id"],
                    "source_id": item["source_id"],
                    "version": item["version"],
                },
                "segments": [segment.as_dict() for segment in read.segments],
                "receipt_id": str(uuid4()),
                "actual_locator": read.locator,
                "version": item["version"],
                "checkpoint_id": None,
                "eof": read.eof,
                "truncated": read.truncated,
                "next_cursor": read.next_cursor,
                "text": read.text,
            }
            charged = len(read.text)
            with self._connection(write=True, session_id=context.session_id) as connection:
                current = self._active_file_item(connection, context.session_id, request.item_id)
                if current["version"] != item["version"]:
                    raise DomainError(ErrorCode.STALE_RESOURCE, "File version changed during read.")
                reservation = connection.execute(
                    "SELECT * FROM budget_reservations WHERE id=? AND status='reserved'",
                    (reservation_id,),
                ).fetchone()
                if reservation is None:
                    raise DomainError(ErrorCode.INTERNAL_ERROR, "Read reservation was lost.")
                workspace = self._workspace_row(connection, context.session_id)
                connection.execute(
                    """UPDATE workspaces SET
                    reserved_read_chars=reserved_read_chars-?,
                    read_chars_used=read_chars_used+?,
                    file_read_chars_used=file_read_chars_used+? WHERE id=?""",
                    (reservation["amount"], charged, charged, workspace["id"]),
                )
                connection.execute(
                    """UPDATE budget_reservations
                    SET status='settled', amount=?, updated_at=? WHERE id=?""",
                    (charged, self._now(), reservation_id),
                )
                connection.execute(
                    """INSERT INTO read_receipts(
                        id, session_id, run_id, epoch, request_id, tool_call_id,
                        resource_ref_json, item_id, locator_json, segments_json,
                        returned_text_hash, charged_chars, content_dependencies_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        data["receipt_id"],
                        context.session_id,
                        context.run_id,
                        context.epoch,
                        context.request_id,
                        context.tool_call_id,
                        self._json(
                            {
                                "type": "file",
                                "file_id": item["file_id"],
                                "source_id": item["source_id"],
                                "version": item["version"],
                            }
                        ),
                        request.item_id,
                        self._json(read.locator),
                        self._json(data["segments"]),
                        f"sha256:{hashlib.sha256(read.text.encode()).hexdigest()}",
                        charged,
                        self._json(
                            [
                                {
                                    "source_id": item["source_id"],
                                    "file_id": item["file_id"],
                                    "version": item["version"],
                                }
                            ]
                        ),
                        self._now(),
                    ),
                )
                self._append_event(
                    connection,
                    session_id=context.session_id,
                    request_id=context.request_id,
                    event_type="budget.settled",
                    payload={
                        "reservation_id": reservation_id,
                        "category": "file_read",
                        "delta": charged,
                    },
                    actor_kind=context.actor_kind,
                    epoch=context.epoch,
                )
                return self._finish_success(
                    connection,
                    context,
                    data,
                    returned_chars=charged,
                    charged_chars=charged,
                )
        except DomainError as exc:
            if exc.code in {ErrorCode.STALE_RESOURCE, ErrorCode.RESOURCE_MISSING}:
                self.evidence.check_versions(context.session_id, scoped=True)
            if reservation_id:
                self._release_reservation(context, reservation_id)
            self._finish_error(context, exc)
            raise

    def _content_read_many(
        self, context: _ToolContext, request: WorkspaceReadManyRequest
    ) -> ToolExecutionResult:
        """Read several admitted files under one tool call and one budget reservation."""
        reservation_id = ""
        try:
            for index, value in enumerate(request.items):
                if value.locator.kind != "lines":
                    raise DomainError(
                        ErrorCode.INVALID_ARGUMENT,
                        "Batch reading only supports file line locators.",
                        details={"batch_index": index, "item_id": value.item_id},
                    )
            with self._connection() as connection:
                source_items = [
                    self._active_file_item(connection, context.session_id, value.item_id)
                    for value in request.items
                ]

            requested_chars = sum(value.max_chars for value in request.items)
            reservation_id, reserved = self._reserve_read_budget(context, requested_chars)
            if reserved < len(request.items):
                raise DomainError(
                    ErrorCode.READ_BUDGET_EXCEEDED,
                    "Remaining read budget cannot cover every batch item.",
                    details={"required_items": len(request.items), "reserved_chars": reserved},
                )

            reads: list[dict[str, Any]] = []
            remaining = reserved
            for index, (value, item) in enumerate(zip(request.items, source_items, strict=True)):
                items_left = len(request.items) - index
                allocation = min(value.max_chars, max(1, remaining // items_left))
                locator = cast(LinesLocator, value.locator)
                try:
                    with SourceAccessor(
                        Path(item["root_path"]),
                        max_file_bytes=self.settings.max_source_file_bytes,
                        document_cache_dir=self.settings.document_cache_dir,
                    ) as accessor:
                        read = accessor.read_lines(
                            item["relative_path"],
                            start=locator.start,
                            # Continue the server-bound range even when the
                            # model repeats a conflicting locator alongside
                            # the opaque cursor.
                            end=None if value.cursor is not None else locator.end,
                            max_chars=allocation,
                            cursor=value.cursor,
                            start_char=locator.start_char,
                            expected_hash=item["version"],
                        )
                    if not read.segments:
                        raise DomainError(
                            ErrorCode.RANGE_INVALID,
                            "File is empty; there is no body text to read or cite.",
                            details={"empty_file": True, "relative_path": item["relative_path"]},
                        )
                except DomainError as exc:
                    exc.details = {
                        **exc.details,
                        "batch_index": index,
                        "item_id": value.item_id,
                    }
                    raise
                remaining -= allocation
                reads.append(
                    {
                        "item_id": value.item_id,
                        "resource_ref": {
                            "type": "file",
                            "file_id": item["file_id"],
                            "source_id": item["source_id"],
                            "version": item["version"],
                        },
                        "segments": [segment.as_dict() for segment in read.segments],
                        "receipt_id": str(uuid4()),
                        "actual_locator": read.locator,
                        "version": item["version"],
                        "checkpoint_id": None,
                        "eof": read.eof,
                        "truncated": read.truncated,
                        "next_cursor": read.next_cursor,
                        "text": read.text,
                    }
                )

            charged = sum(len(read["text"]) for read in reads)
            with self._connection(write=True, session_id=context.session_id) as connection:
                for value, item in zip(request.items, source_items, strict=True):
                    current = self._active_file_item(connection, context.session_id, value.item_id)
                    if current["version"] != item["version"]:
                        raise DomainError(
                            ErrorCode.STALE_RESOURCE, "File version changed during batch read."
                        )
                reservation = connection.execute(
                    "SELECT * FROM budget_reservations WHERE id=? AND status='reserved'",
                    (reservation_id,),
                ).fetchone()
                if reservation is None:
                    raise DomainError(ErrorCode.INTERNAL_ERROR, "Read reservation was lost.")
                workspace = self._workspace_row(connection, context.session_id)
                connection.execute(
                    """UPDATE workspaces SET
                    reserved_read_chars=reserved_read_chars-?,
                    read_chars_used=read_chars_used+?,
                    file_read_chars_used=file_read_chars_used+? WHERE id=?""",
                    (reservation["amount"], charged, charged, workspace["id"]),
                )
                connection.execute(
                    """UPDATE budget_reservations
                    SET status='settled', amount=?, updated_at=? WHERE id=?""",
                    (charged, self._now(), reservation_id),
                )
                for data in reads:
                    ref = data["resource_ref"]
                    connection.execute(
                        """INSERT INTO read_receipts(
                            id, session_id, run_id, epoch, request_id, tool_call_id,
                            resource_ref_json, item_id, locator_json, segments_json,
                            returned_text_hash, charged_chars, content_dependencies_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            data["receipt_id"],
                            context.session_id,
                            context.run_id,
                            context.epoch,
                            context.request_id,
                            context.tool_call_id,
                            self._json(ref),
                            data["item_id"],
                            self._json(data["actual_locator"]),
                            self._json(data["segments"]),
                            f"sha256:{hashlib.sha256(data['text'].encode()).hexdigest()}",
                            len(data["text"]),
                            self._json(
                                [
                                    {
                                        "source_id": ref["source_id"],
                                        "file_id": ref["file_id"],
                                        "version": ref["version"],
                                    }
                                ]
                            ),
                            self._now(),
                        ),
                    )
                self._append_event(
                    connection,
                    session_id=context.session_id,
                    request_id=context.request_id,
                    event_type="budget.settled",
                    payload={
                        "reservation_id": reservation_id,
                        "category": "file_read",
                        "delta": charged,
                    },
                    actor_kind=context.actor_kind,
                    epoch=context.epoch,
                )
                return self._finish_success(
                    connection,
                    context,
                    {"reads": reads},
                    returned_chars=charged,
                    charged_chars=charged,
                )
        except DomainError as exc:
            if exc.code in {ErrorCode.STALE_RESOURCE, ErrorCode.RESOURCE_MISSING}:
                self.evidence.check_versions(context.session_id, scoped=True)
            if reservation_id:
                self._release_reservation(context, reservation_id)
            self._finish_error(context, exc)
            raise

    def _content_search(self, context: _ToolContext, request: BaseModel) -> ToolExecutionResult:
        if context.tool == "workspace.search":
            search = WorkspaceSearchRequest.model_validate(request)
            rg_request = WorkspaceRgRequest(
                request_id=search.request_id,
                pattern=search.query,
                item_ids=search.item_ids,
                regex=False,
                case_sensitive=False,
                context_lines=0,
                limit=search.limit,
                max_chars=search.max_chars,
                cursor=search.cursor,
            )
        else:
            rg_request = WorkspaceRgRequest.model_validate(request)
        reservation_id = ""
        try:
            with self._connection() as connection:
                workspace = self._workspace_row(connection, context.session_id)
                for scope in self.inventory.scopes_in(connection, context.session_id):
                    self.inventory.validate_scope(connection, context.session_id, scope)
                if rg_request.item_ids is not None:
                    rows = [
                        self._active_file_item(connection, context.session_id, item_id)
                        for item_id in dict.fromkeys(rg_request.item_ids)
                    ]
                else:
                    rows = connection.execute(
                        """SELECT wi.*, f.relative_path, f.content_hash AS current_hash,
                            f.status AS file_status, s.root_path
                        FROM workspace_items wi JOIN files f ON f.id=wi.file_id
                        JOIN sources s ON s.id=f.source_id
                        WHERE wi.workspace_id=? AND wi.removed_at IS NULL
                        AND wi.resource_type='file' ORDER BY f.relative_path, wi.id""",
                        (workspace["id"],),
                    ).fetchall()
                    rows = [
                        row
                        for row in rows
                        if self.inventory.allows_file(
                            connection, context.session_id, row["file_id"]
                        )
                    ]
            reservation_id, reserved = self._reserve_read_budget(context, rg_request.max_chars)
            documents: list[RgDocument] = []
            rows_by_item: dict[str, sqlite3.Row] = {}
            skipped: list[JsonDict] = []
            for row in rows:
                if row["version_state"] != "valid" or row["file_status"] != "valid":
                    skipped.append({"item_id": row["id"], "reason": "stale_or_unavailable"})
                    continue
                try:
                    with self._connection() as connection:
                        self._assert_source_in_session_project(
                            connection, context.session_id, row["source_id"]
                        )
                    with SourceAccessor(
                        Path(row["root_path"]),
                        max_file_bytes=self.settings.max_source_file_bytes,
                        document_cache_dir=self.settings.document_cache_dir,
                    ) as accessor:
                        loaded = accessor.load(row["relative_path"], expected_hash=row["version"])
                except DomainError as exc:
                    if rg_request.item_ids is not None or exc.code not in {
                        ErrorCode.STALE_RESOURCE,
                        ErrorCode.RESOURCE_MISSING,
                        ErrorCode.PERMISSION_DENIED,
                    }:
                        raise
                    skipped.append({"item_id": row["id"], "reason": exc.code.value})
                    continue
                documents.append(RgDocument(item_id=row["id"], text=loaded.text))
                rows_by_item[row["id"]] = row
            if skipped:
                self.evidence.check_versions(context.session_id, scoped=True)
            hits = search_documents(
                documents,
                pattern=rg_request.pattern,
                regex=rg_request.regex,
                case_sensitive=rg_request.case_sensitive,
                context_lines=rg_request.context_lines,
                limit=rg_request.limit,
                timeout_seconds=15,
                cache_dir=self.settings.data_dir / "cache",
            )
            result_hits: list[JsonDict] = []
            used = 0
            receipts: list[str] = []
            for hit in hits:
                if used >= reserved:
                    break
                text = hit.text[: reserved - used]
                if not text:
                    break
                used += len(text)
                segments = self.evidence.text_segments(text, hit.context_start, full_text=hit.text)
                receipt_id = str(uuid4())
                receipts.append(receipt_id)
                row = rows_by_item[hit.item_id]
                result_hits.append(
                    {
                        "item_id": hit.item_id,
                        "relative_path": row["relative_path"],
                        "actor": {"kind": context.actor_kind},
                        "resource_ref": {
                            "type": "file",
                            "file_id": row["file_id"],
                            "source_id": row["source_id"],
                            "version": row["version"],
                        },
                        "locator": self.evidence.segments_locator(segments),
                        "segments": segments,
                        "text": text,
                        "match_spans": [list(span) for span in hit.match_spans],
                        "receipt_id": receipt_id,
                    }
                )
            data = {
                "query": rg_request.pattern,
                "hits": result_hits,
                "receipts": receipts,
                "searched_items": list(rows_by_item),
                "skipped_items": skipped,
                "incomplete": bool(skipped) or len(hits) > len(result_hits),
            }
            with self._connection(write=True, session_id=context.session_id) as connection:
                reservation = connection.execute(
                    "SELECT * FROM budget_reservations WHERE id=? AND status='reserved'",
                    (reservation_id,),
                ).fetchone()
                if reservation is None:
                    raise DomainError(ErrorCode.INTERNAL_ERROR, "Search reservation was lost.")
                workspace = self._workspace_row(connection, context.session_id)
                connection.execute(
                    """UPDATE workspaces SET
                    reserved_read_chars=reserved_read_chars-?,
                    read_chars_used=read_chars_used+?,
                    file_read_chars_used=file_read_chars_used+? WHERE id=?""",
                    (reservation["amount"], used, used, workspace["id"]),
                )
                connection.execute(
                    """UPDATE budget_reservations
                    SET status='settled', amount=?, updated_at=? WHERE id=?""",
                    (used, self._now(), reservation_id),
                )
                for result in result_hits:
                    current = self._active_file_item(
                        connection, context.session_id, result["item_id"]
                    )
                    if current["version"] != result["resource_ref"]["version"]:
                        raise DomainError(
                            ErrorCode.STALE_RESOURCE, "Version changed during search."
                        )
                    connection.execute(
                        """INSERT INTO read_receipts(
                            id, session_id, run_id, epoch, request_id, tool_call_id,
                            resource_ref_json, item_id, locator_json, segments_json,
                            returned_text_hash, charged_chars, content_dependencies_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            result["receipt_id"],
                            context.session_id,
                            context.run_id,
                            context.epoch,
                            context.request_id,
                            context.tool_call_id,
                            self._json(result["resource_ref"]),
                            result["item_id"],
                            self._json(result["locator"]),
                            self._json(result["segments"]),
                            f"sha256:{hashlib.sha256(result['text'].encode()).hexdigest()}",
                            len(result["text"]),
                            self._json([result["resource_ref"]]),
                            self._now(),
                        ),
                    )
                self._append_event(
                    connection,
                    session_id=context.session_id,
                    request_id=context.request_id,
                    event_type="budget.settled",
                    payload={
                        "reservation_id": reservation_id,
                        "category": "file_read",
                        "delta": used,
                    },
                    actor_kind=context.actor_kind,
                    epoch=context.epoch,
                )
                trace_hits = []
                for result in result_hits[:20]:
                    snippet, spans = match_excerpt(result["text"], result["match_spans"])
                    trace_hits.append(
                        {
                            "item_id": result["item_id"],
                            "relative_path": result["relative_path"],
                            "resource_ref": result["resource_ref"],
                            "locator": result["locator"],
                            "text": snippet,
                            "match_spans": spans,
                            "receipt_id": result["receipt_id"],
                        }
                    )
                return self._finish_success(
                    connection,
                    context,
                    data,
                    returned_chars=used,
                    charged_chars=used,
                    trace={
                        "query": rg_request.pattern,
                        "regex": rg_request.regex,
                        "hit_count": len(result_hits),
                        "searched_item_count": len(rows_by_item),
                        "returned_chars": used,
                        "incomplete": data["incomplete"],
                        "hits": trace_hits,
                        "hits_truncated": len(result_hits) > len(trace_hits),
                    },
                )
        except DomainError as exc:
            if exc.code in {ErrorCode.STALE_RESOURCE, ErrorCode.RESOURCE_MISSING}:
                self.evidence.check_versions(context.session_id, scoped=True)
            if reservation_id:
                self._release_reservation(context, reservation_id)
            self._finish_error(context, exc)
            raise
