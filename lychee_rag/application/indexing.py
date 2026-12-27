"""Single-worker generation builds, immutable artifacts and metadata-only discovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import uuid4

import bm25s  # type: ignore[import-untyped]
import numpy as np
from pydantic import BaseModel

from lychee_rag.catalog.scanner import SourceScanner
from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.retrieval import ReindexRequest, ScanRequest
from lychee_rag.domain.errors import DomainError
from lychee_rag.retrieval.embedding import (
    EmbeddingProvider,
    LocalEmbeddingProvider,
    Matrix,
    validate_vectors,
)
from lychee_rag.retrieval.sparse import tokenize as sparse_tokenize
from lychee_rag.retrieval.vector import ExactVectorIndex, VectorRecord

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService, ToolExecutionResult, _ToolContext


_ReadResult = TypeVar("_ReadResult")
_READ_WORKERS = 4
_DENSE_CACHE_BYTES = 128 * 1024 * 1024


class IndexManager:
    def __init__(self, service: LycheeService) -> None:
        self.s = service
        self.root = service.settings.data_dir / "indexes"
        self.root.mkdir(parents=True, exist_ok=True)
        self.provider: EmbeddingProvider | None = (
            LocalEmbeddingProvider(
                service.settings.embedding_url,
                index_timeout_seconds=service.settings.embedding_index_timeout_seconds,
            )
            if service.settings.embedding_url
            else None
        )
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lychee-index")
        self._readers = ThreadPoolExecutor(
            max_workers=_READ_WORKERS, thread_name_prefix="lychee-read"
        )
        self._read_slots = threading.BoundedSemaphore(_READ_WORKERS)
        self._dense_cache: OrderedDict[
            tuple[str, str, str], tuple[tuple[VectorRecord, ...], int]
        ] = OrderedDict()
        self._dense_loads: dict[tuple[str, str, str], Future[tuple[VectorRecord, ...]]] = {}
        self._dense_cache_lock = threading.Lock()
        self._dense_cache_bytes = 0
        self.guard = threading.Lock()
        self.stopping = threading.Event()
        self._recover()
        self._pending_changes: dict[str, tuple[tuple[str, int, int], ...]] = {}
        self.watcher: threading.Thread | None = None
        if service.settings.source_scan_interval_seconds:
            self.watcher = threading.Thread(
                target=self._watch_sources, name="lychee-source-watch", daemon=True
            )
            self.watcher.start()

    def _event(
        self, db: sqlite3.Connection, source: str, kind: str, payload: dict[str, Any]
    ) -> None:
        seq = db.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM source_events WHERE source_id=?", (source,)
        ).fetchone()[0]
        db.execute(
            "INSERT INTO source_events VALUES (?,?,?,?,?)",
            (source, seq, kind, self.s._json(payload), self.s._now()),
        )

    def _source(self, db: sqlite3.Connection, source: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM sources WHERE id=?", (source,)).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Source was not found.")
        if not row["access_enabled"]:
            raise DomainError(ErrorCode.PERMISSION_DENIED, "Source access was revoked.")
        return row  # type: ignore[no-any-return]

    def _recover(self) -> None:
        with self.s._connection(write=True) as db:
            for row in db.execute("SELECT * FROM index_jobs WHERE status IN ('queued','running')"):
                self._event(db, row["source_id"], "index.interrupted", {"job_id": row["id"]})
            db.execute(
                "UPDATE index_jobs SET status='failed',error_code='INDEX_NOT_READY' "
                "WHERE status IN ('queued','running')"
            )
            db.execute(
                "UPDATE index_generations SET status='failed' WHERE status IN ('queued','running')"
            )
            db.execute(
                "UPDATE operations SET status='failed',error_json=? WHERE id IN "
                "(SELECT operation_id FROM index_requests) AND status IN ('queued','running')",
                (
                    self.s._json(
                        {
                            "code": "INDEX_NOT_READY",
                            "message": "Build interrupted; retry explicitly.",
                        }
                    ),
                ),
            )
            referenced = {
                r[0]
                for r in db.execute(
                    "SELECT id FROM index_generations WHERE status IN ('ready','partial')"
                )
            }
        for path in self.root.iterdir():
            if path.is_dir() and (path.name.startswith(".tmp-") or path.name not in referenced):
                shutil.rmtree(path)

    def close(self) -> None:
        self.stopping.set()
        with self._dense_cache_lock:
            self._dense_cache.clear()
            self._dense_cache_bytes = 0
        if self.watcher is not None:
            self.watcher.join(timeout=5)
        self._readers.shutdown(wait=False, cancel_futures=True)
        self.worker.shutdown(wait=True, cancel_futures=True)

    def _watch_sources(self) -> None:
        while not self.stopping.wait(self.s.settings.source_scan_interval_seconds):
            try:
                self._poll_sources()
            except Exception:
                logging.getLogger(__name__).exception("Automatic Source check failed")

    def _poll_sources(self) -> None:
        """Compare metadata only; two stable observations debounce files being copied."""
        with self.s._connection() as db:
            sources = db.execute("SELECT * FROM sources WHERE access_enabled=1").fetchall()
        for source in sources:
            if self.stopping.is_set():
                return
            try:
                with self.s._connection() as db:
                    busy = db.execute(
                        "SELECT 1 FROM operations o JOIN index_requests r ON r.operation_id=o.id "
                        "WHERE r.source_id=? AND o.status IN ('queued','running')",
                        (source["id"],),
                    ).fetchone()
                    if busy:
                        continue
                    catalog = tuple(
                        (row["relative_path"], row["size_bytes"], row["mtime_ns"])
                        for row in db.execute(
                            "SELECT relative_path,size_bytes,mtime_ns FROM files "
                            "WHERE source_id=? AND status!='missing' ORDER BY relative_path",
                            (source["id"],),
                        )
                    )
                with SourceScanner(
                    source["root_path"], hash_supported=False,
                    max_file_bytes=self.s.settings.max_source_file_bytes,
                    document_cache_dir=self.s.settings.document_cache_dir,
                ) as scanner:
                    current = tuple(
                        (item.relative_path, item.size_bytes, item.mtime_ns)
                        for item in scanner.scan()
                    )
                if current == catalog:
                    self._pending_changes.pop(source["id"], None)
                elif self._pending_changes.get(source["id"]) != current:
                    self._pending_changes[source["id"]] = current
                elif not self.stopping.is_set():
                    self.submit(
                        source["id"],
                        ReindexRequest(
                            request_id=str(uuid4()),
                            kinds=["sparse", "dense"] if self.provider else ["sparse"],
                        ),
                    )
                    self._pending_changes.pop(source["id"], None)
            except DomainError:
                # Revocation, inaccessible roots and a concurrent manual build remain authoritative.
                continue

    def submit(self, source: str, request: ReindexRequest | ScanRequest) -> dict[str, Any]:
        value = request.model_dump(mode="json")
        digest = hashlib.sha256(self.s._json(value).encode()).hexdigest()
        kind = "source.reindex" if isinstance(request, ReindexRequest) else "source.scan"
        with self.guard, self.s._connection(write=True) as db:
            row = self._source(db, source)
            old = db.execute(
                "SELECT o.*,r.request_hash,r.source_id FROM operations o JOIN "
                "index_requests r ON r.operation_id=o.id WHERE o.scope_id=? "
                "AND o.request_id=?",
                (row["project_id"], request.request_id),
            ).fetchone()
            if old:
                if (
                    old["request_hash"] != digest
                    or old["source_id"] != source
                    or old["kind"] != kind
                ):
                    raise DomainError(ErrorCode.IDEMPOTENCY_CONFLICT, "Index request ID conflicts.")
                return {"operation_id": old["id"], "status": old["status"]}
            busy = db.execute(
                "SELECT 1 FROM operations o JOIN index_requests r ON "
                "r.operation_id=o.id WHERE r.source_id=? AND o.status IN ('queued','running')",
                (source,),
            ).fetchone()
            if busy:
                raise DomainError(
                    ErrorCode.REQUEST_IN_PROGRESS, "Source already has an index operation."
                )
            operation = str(uuid4())
            now = self.s._now()
            db.execute(
                "INSERT INTO operations(id,scope_kind,scope_id,request_id,kind,status,"
                "phase,created_at,updated_at) VALUES (?,'project',?,?,?,'queued','scan',?,?)",
                (operation, row["project_id"], request.request_id, kind, now, now),
            )
            db.execute(
                "INSERT INTO index_requests(operation_id,source_id,request_hash) VALUES (?,?,?)",
                (operation, source, digest),
            )
            self._event(db, source, "index.queued", {"operation_id": operation})
        self.worker.submit(self._run, source, operation, request)
        return {"operation_id": operation, "status": "queued"}

    def operation(self, operation: str) -> dict[str, Any]:
        with self.s._connection() as db:
            row = db.execute(
                "SELECT o.*,r.source_id FROM operations o JOIN index_requests r "
                "ON r.operation_id=o.id WHERE o.id=?",
                (operation,),
            ).fetchone()
            if row is None:
                raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Index operation was not found.")
            self._source(db, row["source_id"])
            jobs = [
                dict(r)
                for r in db.execute(
                    "SELECT id,kind,status,error_code,progress_json FROM index_jobs WHERE "
                    "operation_id=? ORDER BY created_at,id",
                    (operation,),
                )
            ]
        return {
            "operation_id": operation,
            "status": row["status"],
            "phase": row["phase"],
            "progress": [
                {
                    **{k: v for k, v in j.items() if k != "progress_json"},
                    "counts": json.loads(j["progress_json"]),
                }
                for j in jobs
            ],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": json.loads(row["error_json"]) if row["error_json"] else None,
        }

    def cancel(self, operation: str) -> dict[str, Any]:
        self.operation(operation)
        with self.s._connection(write=True) as db:
            db.execute(
                "UPDATE index_requests SET cancel_requested=1 WHERE operation_id=?", (operation,)
            )
        return self.operation(operation)

    def _check(self, db: sqlite3.Connection, source: str, operation: str) -> None:
        self._source(db, source)
        row = db.execute(
            "SELECT cancel_requested FROM index_requests WHERE operation_id=?", (operation,)
        ).fetchone()
        if self.stopping.is_set() or row[0]:
            raise DomainError(ErrorCode.INVALID_STATE, "Index operation cancelled.")

    def _run(self, source: str, operation: str, request: ReindexRequest | ScanRequest) -> None:
        result: dict[str, Any] = {}
        error = None
        try:
            with self.s._connection(write=True) as db:
                self._check(db, source, operation)
                db.execute(
                    "UPDATE operations SET status='running',updated_at=? WHERE id=?",
                    (self.s._now(), operation),
                )
            self.scan(source, operation)
            build_request = (
                request
                if isinstance(request, ReindexRequest)
                else ReindexRequest(
                    request_id=request.request_id,
                    kinds=["sparse", "dense"] if self.provider else ["sparse"],
                )
                if request.rebuild
                else None
            )
            if build_request is not None:
                for kind in dict.fromkeys(build_request.kinds):
                    try:
                        result[kind] = asyncio.run(
                            self._build(source, operation, kind, build_request)
                        )
                    except DomainError as exc:
                        if exc.code == ErrorCode.INVALID_STATE:
                            raise
                        result[kind] = {"status": "failed", "error_code": exc.code.value}
                        error = {"code": exc.code.value, "message": exc.message}
            status = "failed" if error else "succeeded"
        except Exception as exc:
            status = (
                "cancelled"
                if isinstance(exc, DomainError) and exc.code == ErrorCode.INVALID_STATE
                else "failed"
            )
            error = {
                "code": exc.code.value if isinstance(exc, DomainError) else "INTERNAL_ERROR",
                "message": (
                    exc.message
                    if isinstance(exc, DomainError)
                    else "Index operation did not complete."
                ),
            }
        with self.s._connection(write=True) as db:
            db.execute(
                "UPDATE operations SET status=?,result_json=?,error_json=?,updated_at=? WHERE id=?",
                (
                    status,
                    self.s._json(result),
                    self.s._json(error) if error else None,
                    self.s._now(),
                    operation,
                ),
            )
            self._event(
                db,
                source,
                "index.operation_completed",
                {"operation_id": operation, "status": status},
            )

    def scan(self, source: str, operation: str) -> None:
        with self.s._connection() as db:
            row = self._source(db, source)
        versions = None
        conversion_errors = []

        def prepare_document(path: str) -> None:
            nonlocal versions
            from lychee_rag.document_import import _versions, import_documents

            with self.s._connection(write=True) as db:
                self._check(db, source, operation)
                db.execute("UPDATE operations SET phase='parsing' WHERE id=?", (operation,))
            try:
                python = self.s.settings.document_import_python or sys.executable
                if versions is None:
                    versions = _versions(python)
                import_documents(
                    Path(row["root_path"]) / path,
                    cache_dir=self.s.settings.document_cache_dir,
                    output_dir=self.s.settings.data_dir / "document-sources",
                    python=python,
                    max_file_bytes=self.s.settings.max_source_file_bytes,
                    versions=versions,
                )
            except DomainError as exc:
                conversion_errors.append(exc)
                raise

        with SourceScanner(
            row["root_path"],
            max_file_bytes=self.s.settings.max_source_file_bytes,
            document_cache_dir=self.s.settings.document_cache_dir,
            prepare_document=prepare_document,
        ) as scanner:
            records = scanner.scan()
        with self.s._connection(write=True) as db:
            self._check(db, source, operation)
            generation = self._source(db, source)["scan_generation"] + 1
            now = self.s._now()
            for record in records:
                db.execute(
                    """INSERT INTO files(id,source_id,relative_path,path_key,content_hash,
                    text_hash,size_bytes,mtime_ns,media_type,status,scan_generation,created_at,
                    updated_at,support_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(source_id,path_key) DO UPDATE SET
                    content_hash=excluded.content_hash,
                    text_hash=excluded.text_hash,size_bytes=excluded.size_bytes,
                    mtime_ns=excluded.mtime_ns,
                    status=excluded.status,scan_generation=excluded.scan_generation,
                    updated_at=excluded.updated_at,support_status=excluded.support_status""",
                    (
                        str(uuid4()),
                        source,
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
            db.execute(
                "UPDATE files SET status='missing',updated_at=? WHERE source_id=? AND "
                "scan_generation!=?",
                (now, source, generation),
            )
            db.execute(
                "UPDATE sources SET scan_generation=?,status='ready' WHERE id=?",
                (generation, source),
            )
            self._event(
                db, source, "source.scanned", {"generation": generation, "files": len(records)}
            )
            # Mark fixed Workspace/Evidence references, without replacing their versions.
            for item in db.execute(
                "SELECT wi.*,w.session_id,f.status AS file_status,f.content_hash "
                "FROM workspace_items wi JOIN workspaces w ON wi.workspace_id=w.id "
                "JOIN files f ON f.id=wi.file_id WHERE wi.source_id=? AND wi.removed_at IS NULL",
                (source,),
            ).fetchall():
                state = (
                    item["file_status"]
                    if item["file_status"] != "valid"
                    else ("valid" if item["version"] == item["content_hash"] else "stale")
                )
                if state != item["version_state"]:
                    db.execute(
                        "UPDATE workspace_items SET version_state=?,checked_at=? WHERE id=?",
                        (state, now, item["id"]),
                    )
                    db.execute(
                        "UPDATE sessions SET revision=revision+1 WHERE id=?", (item["session_id"],)
                    )
                    self.s._append_event(
                        db,
                        session_id=item["session_id"],
                        request_id=str(uuid4()),
                        event_type="resource.stale",
                        payload={"item_id": item["id"], "version_state": state},
                        actor_kind="system",
                    )

            for evidence in db.execute(
                "SELECT e.*,f.status AS file_status,f.content_hash FROM evidence e "
                "JOIN files f ON f.id=json_extract(e.origin_ref_json,'$.file_id') "
                "WHERE f.source_id=?",
                (source,),
            ).fetchall():
                ref = json.loads(evidence["origin_ref_json"])
                state = (
                    evidence["file_status"]
                    if evidence["file_status"] != "valid"
                    else ("valid" if ref["version"] == evidence["content_hash"] else "stale")
                )
                if state != evidence["version_state"]:
                    db.execute(
                        "UPDATE evidence SET version_state=?,checked_at=? WHERE id=?",
                        (state, now, evidence["id"]),
                    )
                    db.execute(
                        "UPDATE sessions SET revision=revision+1 WHERE id=?",
                        (evidence["session_id"],),
                    )
                    self.s._append_event(
                        db,
                        session_id=evidence["session_id"],
                        request_id=str(uuid4()),
                        event_type="resource.stale",
                        payload={"evidence_id": evidence["id"], "version_state": state},
                        actor_kind="system",
                    )

        if conversion_errors:
            raise conversion_errors[0]

    def _active(self, db: sqlite3.Connection, source: str, kind: str) -> sqlite3.Row | None:
        return cast(
            sqlite3.Row | None,
            db.execute(
                "SELECT * FROM index_generations WHERE source_id=? AND kind=? AND is_active=1",
                (source, kind),
            ).fetchone(),
        )

    def _artifact(self, generation: sqlite3.Row) -> Path:
        path = self.root / str(generation["id"])
        manifest = json.loads(generation["manifest_json"])
        try:
            for name, digest in manifest["artifacts"].items():
                if hashlib.sha256((path / name).read_bytes()).hexdigest() != digest:
                    raise ValueError("artifact checksum")
        except (OSError, ValueError, KeyError) as exc:
            raise DomainError(
                ErrorCode.INDEX_NOT_READY, "Index artifacts are missing or damaged."
            ) from exc
        return path

    def _vectors(self, path: Path) -> list[VectorRecord]:
        metadata = json.loads((path / "chunks.json").read_text())
        vectors = np.load(path / "vectors.npy", allow_pickle=False)
        if len(metadata) != len(vectors):
            raise DomainError(ErrorCode.INDEX_NOT_READY, "Vector manifest is inconsistent.")
        vectors.setflags(write=False)
        return [VectorRecord(vector=vectors[i], **r) for i, r in enumerate(metadata)]

    async def _dense_records(self, generation: sqlite3.Row) -> tuple[VectorRecord, ...]:
        key = (generation["source_id"], generation["id"], generation["spec_hash"])
        with self._dense_cache_lock:
            if key in self._dense_cache:
                self._dense_cache.move_to_end(key)
                return self._dense_cache[key][0]
            pending = self._dense_loads.get(key)
            owns_load = pending is None
            if pending is None:
                pending = Future()
                # The loader owns completion. An individual waiter's deadline may cancel
                # its asyncio wrapper on another reader loop while the disk read continues.
                pending.set_running_or_notify_cancel()
                self._dense_loads[key] = pending
        if not owns_load:
            return await asyncio.wrap_future(pending)

        try:
            records = self._load_dense_records(generation, key)
        except BaseException as exc:
            with self._dense_cache_lock:
                del self._dense_loads[key]
            pending.set_exception(exc)
            raise
        with self._dense_cache_lock:
            del self._dense_loads[key]
        pending.set_result(records)
        return records

    def _load_dense_records(
        self, generation: sqlite3.Row, key: tuple[str, str, str]
    ) -> tuple[VectorRecord, ...]:
        # Published generations are immutable. Keep disk I/O outside the cache lock so a
        # slow cold load cannot prevent an unrelated search from using its warm generation.
        records = tuple(self._vectors(self._artifact(generation)))
        # Include chunk objects, their field dictionaries, NumPy row views, backing bytes,
        # and an allowance for the entry, key, and array header. Shared scalars overcount.
        size = sys.getsizeof(records) + 1024 + sum(
            sys.getsizeof(record)
            + sys.getsizeof(vars(record))
            + sum(sys.getsizeof(value) for value in vars(record).values())
            + record.vector.nbytes
            for record in records
        )
        if size > _DENSE_CACHE_BYTES:
            return records
        with self._dense_cache_lock:
            if not self.stopping.is_set():
                while self._dense_cache_bytes + size > _DENSE_CACHE_BYTES:
                    _, (_, evicted) = self._dense_cache.popitem(last=False)
                    self._dense_cache_bytes -= evicted
                self._dense_cache[key] = (records, size)
                self._dense_cache_bytes += size
        return records

    async def _build(
        self, source: str, operation: str, kind: str, request: ReindexRequest
    ) -> dict[str, Any]:
        started = monotonic()
        generation, job = str(uuid4()), str(uuid4())
        spec = None
        spec_hash = f"bm25s-{bm25s.__version__}-han-ngram-v1:utf8-bom-crlf-v1"
        with self.s._connection() as db:
            source_row = self._source(db, source)
            files = db.execute(
                "SELECT * FROM files WHERE source_id=? AND status!='missing' ORDER BY id", (source,)
            ).fetchall()
            old = self._active(db, source, kind)
        excluded = [
            r
            for r in files
            if r["support_status"]
            in {"unsupported_format", "invalid_encoding", "too_large", "excluded_sensitive"}
        ]
        eligible = [r for r in files if r not in excluded]
        counts = {
            "eligible": len(eligible),
            "indexed": 0,
            "failed": 0,
            "pending": len(eligible),
            "excluded": len(excluded),
            "reused": 0,
            "encoded": 0,
        }
        with self.s._connection(write=True) as db:
            self._check(db, source, operation)
            db.execute("UPDATE operations SET phase=? WHERE id=?", (kind, operation))
            db.execute(
                "INSERT INTO "
                "index_generations(id,source_id,kind,scan_generation,status,created_at) VALUES "
                "(?,?,?,?,'running',?)",
                (generation, source, kind, source_row["scan_generation"], self.s._now()),
            )
            db.execute(
                "INSERT INTO "
                "index_jobs(id,"
                "source_id,generation_id,kind,status,created_at,updated_at,operation_id) VALUES "
                "(?,?,?,?,'running',?,?,?)",
                (job, source, generation, kind, self.s._now(), self.s._now(), operation),
            )
        temp = self.root / (".tmp-" + generation)
        temp.mkdir()
        sparse: sqlite3.Connection | None = None
        previous: sqlite3.Connection | None = None
        records: list[VectorRecord] = []
        reused_vectors: dict[tuple[str, str], list[VectorRecord]] = {}
        failures: list[dict[str, str]] = []
        manifest_files = []
        try:
            if kind == "dense":
                if self.provider is None:
                    raise DomainError(
                        ErrorCode.BACKEND_UNAVAILABLE, "Dense embedding is not configured."
                    )
                spec = await self.provider.prepare()
                spec_hash = spec.spec_hash
            old_path = None
            if old and old["spec_hash"] == spec_hash and not request.force:
                # Corrupt derived data can be rebuilt from Source.
                with suppress(DomainError):
                    old_path = self._artifact(old)
            if kind == "sparse":
                sparse = sqlite3.connect(temp / "sparse.sqlite")
                sparse.execute(
                    "CREATE TABLE docs(file_id TEXT NOT NULL,version TEXT NOT NULL,"
                    "body TEXT NOT NULL,PRIMARY KEY(file_id,version))"
                )
                if old_path:
                    previous = sqlite3.connect(f"file:{old_path}/sparse.sqlite?mode=ro", uri=True)
            elif old_path:
                for record in self._vectors(old_path):
                    reused_vectors.setdefault((record.file_id, record.version), []).append(record)
            for row in eligible:
                with self.s._connection() as db:
                    self._check(db, source, operation)
                try:
                    key = (row["id"], row["content_hash"])
                    reused = False
                    cached = (
                        previous.execute(
                            "SELECT body FROM docs WHERE file_id=? AND version=?", key
                        ).fetchone()
                        if previous
                        else None
                    )
                    if sparse is not None and cached is not None:
                        sparse.execute("INSERT INTO docs VALUES (?,?,?)", (*key, cached[0]))
                        reused = True
                    elif kind == "dense" and key in reused_vectors:
                        records.extend(reused_vectors[key])
                        reused = True
                    else:
                        with SourceAccessor(
                            source_row["root_path"],
                            max_file_bytes=self.s.settings.max_source_file_bytes,
                            document_cache_dir=self.s.settings.document_cache_dir,
                        ) as accessor:
                            loaded = accessor.load(
                                row["relative_path"], expected_hash=row["content_hash"]
                            )
                        if not row["content_hash"] or row["status"] != "valid":
                            raise DomainError(
                                ErrorCode.STALE_RESOURCE, "File is not in a valid scan snapshot."
                            )
                        if sparse is not None:
                            sparse.execute("INSERT INTO docs VALUES (?,?,?)", (*key, loaded.text))
                        else:
                            assert self.provider is not None and spec is not None
                            chunks = await self.provider.chunks(loaded.text)
                            file_records = []
                            covered = 0
                            for c in chunks:
                                if not (
                                    0 <= c["start"] <= covered
                                    and c["start"] <= c["end"] <= len(loaded.text)
                                ):
                                    raise DomainError(
                                        ErrorCode.BACKEND_UNAVAILABLE, "Invalid chunk offsets."
                                    )
                                covered = max(covered, c["end"])
                            if covered != len(loaded.text) or not chunks:
                                raise DomainError(
                                    ErrorCode.BACKEND_UNAVAILABLE, "Incomplete chunk coverage."
                                )
                            for offset in range(0, len(chunks), 16):
                                batch = chunks[offset : offset + 16]
                                texts = [loaded.text[c["start"] : c["end"]] for c in batch]
                                vectors = validate_vectors(
                                    await self.provider.encode_documents(texts), len(texts), spec
                                )
                                for i, (c, vector) in enumerate(zip(batch, vectors, strict=True)):
                                    file_records.append(
                                        VectorRecord(
                                            row["id"],
                                            row["content_hash"],
                                            offset + i,
                                            vector,
                                            c["start"],
                                            c["end"],
                                            loaded.text.count("\n", 0, c["start"]) + 1,
                                            loaded.text.count(
                                                "\n", 0, max(c["start"], c["end"] - 1)
                                            )
                                            + 1,
                                        )
                                    )
                            records.extend(file_records)
                            counts["encoded"] += len(file_records)
                    counts["indexed"] += 1
                    counts["reused"] += int(reused)
                    manifest_files.append({"file_id": row["id"], "version": row["content_hash"]})
                except DomainError as exc:
                    counts["failed"] += 1
                    failures.append({"file_id": row["id"], "error_code": exc.code.value})
                counts["pending"] -= 1
                # Index progress changes no Session state; avoid snapshotting every investigation.
                with self.s._connection(write=True, journal_sessions=False) as db:
                    db.execute(
                        "UPDATE index_jobs SET progress_json=?,updated_at=? WHERE id=?",
                        (self.s._json(counts), self.s._now(), job),
                    )
            if sparse is not None:
                sparse.commit()
                bodies = [
                    row[0]
                    for row in sparse.execute("SELECT body FROM docs ORDER BY file_id,version")
                ]
                sparse.close()
                sparse = None
                if bodies:
                    retriever = bm25s.BM25()
                    retriever.index([sparse_tokenize(body) for body in bodies], show_progress=False)
                    retriever.save(temp, show_progress=False)
            else:
                assert spec is not None
                np.save(
                    temp / "vectors.npy",
                    np.stack([r.vector for r in records])
                    if records
                    else np.empty((0, spec.dimension), dtype=np.float32),
                    allow_pickle=False,
                )
                (temp / "chunks.json").write_text(
                    self.s._json(
                        [{k: v for k, v in r.__dict__.items() if k != "vector"} for r in records]
                    )
                )
            artifacts = {}
            for file in temp.iterdir():
                with file.open("rb") as stream:
                    os.fsync(stream.fileno())
                artifacts[file.name] = hashlib.sha256(file.read_bytes()).hexdigest()
            manifest = {
                "files": manifest_files,
                "failures": failures,
                "artifacts": artifacts,
                "spec": spec.model_dump() if spec else None,
                "counts": counts,
                "duration_ms": round((monotonic() - started) * 1000),
            }
            state = "partial" if counts["failed"] else "ready"
            activate = state == "ready" or request.allow_partial
            os.replace(temp, self.root / generation)
            fd = os.open(self.root, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            self._before_activate(generation)
            with self.s._connection(write=True) as db:
                self._check(db, source, operation)
                if self._source(db, source)["scan_generation"] != source_row["scan_generation"]:
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE, "Catalog changed during index build."
                    )
                if activate:
                    db.execute(
                        "UPDATE index_generations SET is_active=0 WHERE source_id=? AND kind=?",
                        (source, kind),
                    )
                db.execute(
                    "UPDATE index_generations SET "
                    "status=?,"
                    "spec_hash=?,"
                    "eligible_count=?,"
                    "indexed_count=?,"
                    "failed_count=?,"
                    "pending_count=?,excluded_count=?,manifest_json=?,is_active=?,activated_at=? "
                    "WHERE id=?",
                    (
                        state,
                        spec_hash,
                        counts["eligible"],
                        counts["indexed"],
                        counts["failed"],
                        counts["pending"],
                        counts["excluded"],
                        self.s._json(manifest),
                        int(activate),
                        self.s._now() if activate else None,
                        generation,
                    ),
                )
                db.execute(
                    "UPDATE index_jobs SET status=?,error_code=?,updated_at=? WHERE id=?",
                    (state, failures[0]["error_code"] if failures else None, self.s._now(), job),
                )
                self._event(
                    db,
                    source,
                    "index.completed",
                    {
                        "generation": generation,
                        "kind": kind,
                        "status": state,
                        "activated": activate,
                        "counts": counts,
                    },
                )
            return {
                "generation": generation,
                "status": state,
                "activated": activate,
                **counts,
                "duration_ms": manifest["duration_ms"],
            }
        except Exception as exc:
            code = exc.code.value if isinstance(exc, DomainError) else "INTERNAL_ERROR"
            failed_state = "cancelled" if code == "INVALID_STATE" else "failed"
            with self.s._connection(write=True) as db:
                db.execute(
                    "UPDATE index_generations SET status=? WHERE id=?", (failed_state, generation)
                )
                db.execute(
                    "UPDATE index_jobs SET "
                    "status=?,error_code=?,progress_json=?,updated_at=? WHERE id=?",
                    (failed_state, code, self.s._json(counts), self.s._now(), job),
                )
                self._event(
                    db, source, "index.failed", {"generation": generation, "error_code": code}
                )
            if isinstance(exc, DomainError):
                raise
            raise DomainError(ErrorCode.INTERNAL_ERROR, "Index build failed.") from exc
        finally:
            if sparse is not None:
                sparse.close()
            if previous is not None:
                previous.close()
            if temp.exists():
                shutil.rmtree(temp)

    def _before_activate(self, generation: str) -> None:
        """Fault-injection seam after durable rename, before pointer commit."""

    def _coverage(
        self, db: sqlite3.Connection, source: sqlite3.Row, generation: sqlite3.Row | None
    ) -> dict[str, Any]:
        files = db.execute(
            "SELECT * FROM files WHERE source_id=? AND status!='missing'", (source["id"],)
        ).fetchall()
        excluded = sum(
            r["support_status"]
            in {"unsupported_format", "invalid_encoding", "too_large", "excluded_sensitive"}
            for r in files
        )
        eligible = len(files) - excluded
        valid = {(r["id"], r["content_hash"]) for r in files if r["status"] == "valid"}
        manifest = json.loads(generation["manifest_json"]) if generation else {}
        indexed_files = {(f["file_id"], f["version"]) for f in manifest.get("files", [])}
        indexed = len(indexed_files & valid)
        failed = (
            generation["failed_count"]
            if generation and generation["scan_generation"] == source["scan_generation"]
            else 0
        )
        failed = min(failed, eligible - indexed)
        return {
            "catalog_generation": source["scan_generation"],
            "index_generation": generation["id"] if generation else None,
            "eligible": eligible,
            "indexed": indexed,
            "failed": failed,
            "pending": eligible - indexed - failed,
            "excluded": excluded,
            "stale_filtered": len(indexed_files - valid),
            "coverage": indexed / eligible if eligible else None,
            "freshness": "catalog_snapshot",
        }

    def status(self, source: str) -> dict[str, Any]:
        with self.s._connection() as db:
            row = self._source(db, source)
            file_count = db.execute(
                "SELECT COUNT(*) FROM files WHERE source_id=? AND status!='missing'",
                (source,),
            ).fetchone()[0]
            result: dict[str, Any] = {
                "scan": {
                    "status": row["status"],
                    "generation": row["scan_generation"],
                    "files": file_count,
                }
            }
            for kind in ("sparse", "dense"):
                generation = self._active(db, source, kind)
                job = db.execute(
                    "SELECT id,status,error_code,progress_json FROM index_jobs WHERE source_id=? "
                    "AND kind=? ORDER BY created_at DESC,id DESC LIMIT 1",
                    (source, kind),
                ).fetchone()
                state = (
                    generation["status"]
                    if generation
                    else (
                        "not_configured"
                        if kind == "dense" and self.provider is None
                        else "not_ready"
                    )
                )
                if kind == "dense" and self.provider is None:
                    state = "not_configured"
                error = job["error_code"] if job else None
                if (
                    kind == "sparse"
                    and generation
                    and not str(generation["spec_hash"] or "").startswith("bm25s-")
                ):
                    state, error = "not_ready", "INDEX_NOT_READY"
                if generation:
                    try:
                        self._artifact(generation)
                    except DomainError:
                        state, error = "not_ready", "INDEX_NOT_READY"
                result[kind] = {
                    **self._coverage(db, row, generation),
                    "status": state,
                    "generation": generation["id"] if generation else None,
                    "spec_hash": generation["spec_hash"] if generation else None,
                    "last_error_code": error,
                    "latest_job": (
                        {
                            "id": job["id"],
                            "status": job["status"],
                            "counts": json.loads(job["progress_json"]),
                        }
                        if job
                        else None
                    ),
                }
        return result

    def execute(self, ctx: _ToolContext, request: BaseModel) -> ToolExecutionResult:
        value = request.model_dump()
        source = value["source_id"]
        try:
            with self.s._connection() as db:
                self.s._assert_source_in_session_project(db, ctx.session_id, source)
                scopes = self.s.inventory.retrieval_scopes_in(db, ctx.session_id, source)
            if ctx.tool == "source.index_status":
                data = self.status(source)
            else:
                data = asyncio.run(
                    asyncio.wait_for(
                        self._search(
                            source,
                            ctx.tool.split(".")[1].split("_")[0],
                            value["query"],
                            value["top_k"],
                            scopes=scopes,
                            directory_path=value.get("directory_path"),
                            recursive=value.get("recursive", True),
                        ),
                        timeout=14,
                    )
                )
            if "candidates" in data:
                ctx = replace(
                    ctx,
                    validated_files=self.s.preflight_file_admission(
                        ctx,
                        [
                            (hit["file"]["file_id"], hit["file"]["content_hash"])
                            for hit in data["candidates"]
                        ],
                    ),
                )
            with self.s._connection(write=True, session_id=ctx.session_id) as db:
                self.s._assert_source_in_session_project(db, ctx.session_id, source)
                if "candidates" in data:
                    self._save_candidates(db, ctx, data, value["query"])
                return self.s._finish_success(
                    db,
                    ctx,
                    data,
                    trace={"query": value.get("query"), "top_k": value.get("top_k")}
                    if "candidates" in data
                    else None,
                )
        except TimeoutError as exc:
            error = DomainError(ErrorCode.TOOL_TIMEOUT, "Retrieval timed out.")
            self.s._finish_error(ctx, error)
            raise error from exc
        except DomainError as exc:
            self.s._finish_error(ctx, exc)
            raise

    def readonly_until(
        self, deadline: float, read: Callable[[], _ReadResult], *, start_before: float | None = None
    ) -> _ReadResult:
        """Bound waiting; unless already running, a read cannot use the finishing grace."""
        start_deadline = deadline if start_before is None else min(deadline, start_before)
        remaining = start_deadline - monotonic()
        if remaining <= 0 or not self._read_slots.acquire(timeout=remaining):
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "Retrieval timed out.")

        def run() -> _ReadResult:
            if monotonic() >= start_deadline:
                raise TimeoutError
            return read()

        try:
            future = self._readers.submit(run)
        except BaseException:
            self._read_slots.release()
            raise
        # A timed-out synchronous read still occupies its slot until it actually exits.
        future.add_done_callback(lambda _: self._read_slots.release())
        try:
            result = future.result(timeout=max(0.0, deadline - monotonic()))
        except Exception as exc:
            if not isinstance(exc, TimeoutError) and monotonic() < deadline:
                raise
            future.cancel()
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "Retrieval timed out.") from exc
        if monotonic() >= deadline:
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "Retrieval timed out.")
        return result

    def search_readonly(
        self,
        source: str,
        kind: str,
        query: str,
        top_k: int = 5,
        *,
        scopes: list[dict[str, Any]] | None = None,
        directory_path: str | None = None,
        recursive: bool = True,
        chunk_level: bool = False,
        timeout_seconds: float = 14,
        query_vectors: dict[tuple[str, str], Matrix] | None = None,
    ) -> dict[str, Any]:
        """Search an active index without recording candidates or admitting files."""
        if kind not in {"sparse", "dense"}:
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Unknown retrieval kind.")
        deadline = monotonic() + timeout_seconds

        async def search() -> dict[str, Any]:
            return await asyncio.wait_for(
                self._search(
                    source,
                    kind,
                    query,
                    top_k,
                    scopes=scopes,
                    directory_path=directory_path,
                    recursive=recursive,
                    chunk_level=chunk_level,
                    query_vectors=query_vectors,
                ),
                timeout=deadline - monotonic(),
            )

        return self.readonly_until(deadline, lambda: asyncio.run(search()))

    async def _search(
        self,
        source: str,
        kind: str,
        query: str,
        top_k: int,
        *,
        scopes: list[dict[str, Any]] | None = None,
        directory_path: str | None = None,
        recursive: bool = True,
        chunk_level: bool = False,
        query_vectors: dict[tuple[str, str], Matrix] | None = None,
    ) -> dict[str, Any]:
        if not query.strip():
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Query must contain non-whitespace text.")
        if directory_path is not None:
            directory_path = self.s._directory_path(directory_path)
        with self.s._connection() as db:
            source_row = self._source(db, source)
            generation = self._active(db, source, kind)
            if generation is None:
                code = (
                    ErrorCode.BACKEND_UNAVAILABLE
                    if kind == "dense" and self.provider is None
                    else ErrorCode.INDEX_NOT_READY
                )
                raise DomainError(
                    code,
                    "No active retrieval index.",
                    details={"coverage": self._coverage(db, source_row, None)},
                )
            coverage = self._coverage(db, source_row, generation)
            files = {
                r["id"]: r
                for r in db.execute(
                    "SELECT * FROM files WHERE source_id=? AND status='valid'", (source,)
                )
            }
        files = {
            file_id: row
            for file_id, row in files.items()
            if self.s.inventory.allows_path(row["relative_path"], scopes, file_id)
            and (
                directory_path is None
                or self.s.inventory.matches_path(row["relative_path"], directory_path, recursive)
            )
        }
        allowed = {(r["id"], r["content_hash"]) for r in files.values()}
        scores = []
        chunks = []
        if kind == "sparse":
            path = self._artifact(generation)
            if not str(generation["spec_hash"] or "").startswith("bm25s-"):
                raise DomainError(
                    ErrorCode.INDEX_NOT_READY, "Rebuild the old Sparse index with BM25S."
                )
            with sqlite3.connect(f"file:{path}/sparse.sqlite?mode=ro", uri=True) as db:
                mapping = [
                    (r[0], r[1])
                    for r in db.execute("SELECT file_id,version FROM docs ORDER BY file_id,version")
                ]
            if mapping:
                retriever = bm25s.BM25.load(path, mmap=True, show_progress=False)
                indexes, raw_scores = retriever.retrieve(
                    [sparse_tokenize(query)], k=len(mapping), show_progress=False
                )
                scores = sorted(
                    (
                        (mapping[int(index)][0], mapping[int(index)][1], float(score))
                        for index, score in zip(indexes[0], raw_scores[0], strict=True)
                        if score > 0 and mapping[int(index)] in allowed
                    ),
                    key=lambda row: (-row[2], row[0]),
                )[:top_k]
        else:
            if self.provider is None:
                raise DomainError(
                    ErrorCode.BACKEND_UNAVAILABLE, "Dense embedding is not configured."
                )
            # A damaged generation can fall back before spending the query's time on encoding.
            records: Sequence[VectorRecord] = await self._dense_records(generation)
            spec = await self.provider.prepare()
            if spec.spec_hash != generation["spec_hash"]:
                raise DomainError(
                    ErrorCode.INDEX_NOT_READY, "Embedding specification changed; rebuild Dense."
                )
            query_key = (spec.spec_hash, query)
            vector = query_vectors.get(query_key) if query_vectors is not None else None
            if vector is None:
                vector = validate_vectors(await self.provider.encode_queries([query]), 1, spec)[0]
                if query_vectors is not None:
                    query_vectors[query_key] = vector
            if chunk_level:
                records = [
                    r for r in records if (r.file_id, r.version) in allowed and r.end > r.start
                ]
                if not records:
                    raise DomainError(ErrorCode.INDEX_NOT_READY, "Dense has no current chunks.")
            index = ExactVectorIndex(generation["id"], spec.spec_hash, records)
            if chunk_level:
                hits = await index.search(generation["id"], spec.spec_hash, vector, allowed, top_k)
                for hit in hits:
                    record = index.records[(hit.file_id, hit.version, hit.chunk_id)]
                    chunks.append(
                        (self.s._file_view(files[hit.file_id]), record.start, record.end, hit.score)
                    )
            else:
                hits = await index.search_files_max(
                    generation["id"], spec.spec_hash, vector, allowed, top_k
                )
                scores = [(h.file_id, h.version, h.score) for h in hits]
        return {
            **({"chunks": chunks} if chunk_level else {}),
            "candidates": [
                {"file": self.s._file_view(files[fid]), "raw_score": score}
                for fid, version, score in scores
            ],
            "generation": generation["id"],
            "coverage": coverage,
            "score_kind": "bm25s" if kind == "sparse" else "cosine_max",
        }

    def _save_candidates(
        self, db: sqlite3.Connection, ctx: _ToolContext, data: dict[str, Any], query: str
    ) -> None:
        result: list[dict[str, Any]] = []
        for hit in data["candidates"]:
            file = hit["file"]
            current = db.execute("SELECT * FROM files WHERE id=?", (file["file_id"],)).fetchone()
            if (
                current is None
                or current["status"] != "valid"
                or current["content_hash"] != file["content_hash"]
            ):
                data["coverage"]["stale_filtered"] += 1
                continue
            discovery = {
                "method": ctx.tool.split(".")[1],
                "query": query,
                "rank": len(result) + 1,
                "raw_score": hit["raw_score"],
                "score_kind": data["score_kind"],
                "index_generation": data["generation"],
                "request_id": ctx.request_id,
            }
            result.append(self.s._record_file_candidate(db, ctx, current, discovery))
        data["workspace_revision"] = self.s.admit_discovered_candidates(db, ctx, result)
        data["candidates"] = result
