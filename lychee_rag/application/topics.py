"""Human-only topic browsing. Cached indexes never alter a Session or retrieval scope."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

from lychee_rag.application.topic_assignment import MAX_DOCUMENTS as ASSIGNMENT_DOCUMENTS
from lychee_rag.application.topic_assignment import MAX_SECONDS as ASSIGNMENT_SECONDS
from lychee_rag.application.topic_assignment import PROMPT_VERSION as ASSIGNMENT_PROMPT_VERSION
from lychee_rag.application.topic_assignment import assign_unclassified
from lychee_rag.application.topic_names import PROMPT_VERSION as NAMING_PROMPT_VERSION
from lychee_rag.application.topic_names import name_topics
from lychee_rag.application.topic_partitions import merge_partitions, plan_partitions
from lychee_rag.application.topic_refinement import PROMPT_VERSION as REFINEMENT_PROMPT_VERSION
from lychee_rag.application.topic_refinement import refine_weak_topics
from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError
from lychee_rag.retrieval.topic_plan import (
    CACHE_VERSION,
    MAX_TOPICS,
    Granularity,
    recommended_counts,
)
from lychee_rag.retrieval.topic_text import has_encoding_damage

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService

MAX_TOPIC_BUILD_DOCUMENTS = 100_000
MAX_TOPIC_SOURCE_BYTES = 8 * 1024 * 1024 * 1024
MAX_FULL_FIT_BYTES = 32 * 1024 * 1024
MAX_SAMPLE_BYTES = 64 * 1024 * 1024
TOPIC_PROJECTION_BATCH = 256
TOPIC_PROJECTION_BYTES = 32 * 1024 * 1024


class TopicNavigation:
    def __init__(self, service: LycheeService) -> None:
        self.s = service
        self.root = service.settings.data_dir / "topic-navigation"
        self.guard = threading.Lock()
        self._progress: dict[str, Any] | None = None

    def _report(self, target: Path, stage: str, percent: float, **counts: Any) -> None:
        previous = self._progress or {}
        self._progress = {
            **previous, **counts, "target": str(target), "stage": stage,
            "percent": max(previous.get("percent", 0), min(99, int(percent))),
            "_stage_started": (previous["_stage_started"]
                               if previous.get("stage") == stage else perf_counter()),
        }

    def _progress_for(self, target: Path) -> dict[str, Any] | None:
        progress = self._progress
        if progress is None or progress["target"] != str(target):
            return None
        return {
            **{key: value for key, value in progress.items()
               if key != "target" and not key.startswith("_")},
            "stage_seconds": max(0, int(perf_counter() - progress["_stage_started"])),
        }

    def _snapshot(self, source_id: str, paths: list[str]) -> tuple[dict[str, Any], list[Any]]:
        for path in paths:
            self.s._directory_path(path)
        with self.s._connection() as db:
            source = self.s.indexing._source(db, source_id)
            rows = db.execute(
                "SELECT * FROM files WHERE source_id=? AND status='valid' "
                "ORDER BY relative_path,id",
                (source_id,),
            ).fetchall()
        selected = [
            r
            for r in rows
            if Path(r["relative_path"]).suffix.lower() in {".md", ".txt", ".pdf", ".docx"}
            and Path(r["relative_path"]).name.lower() != "readme.md"
            and (not paths or any(r["relative_path"].startswith(path + "/") for path in paths))
        ]
        return dict(source), selected

    def _research_snapshot(
        self, session_id: str, default_source_id: str | None = None
    ) -> tuple[str, dict[str, dict[str, Any]], list[Any], list[dict[str, Any]] | None]:
        with self.s._connection() as db:
            session = self.s._session_row(db, session_id)
            project_id = session["project_id"]
            scopes = self.s.inventory.scopes_in(db, session_id)
            if scopes:
                scopes = [scope for scope in scopes if scope["exclusive"]] or scopes
                for scope in scopes:
                    self.s.inventory.validate_scope(db, session_id, scope)
                source_ids = sorted({scope["directory_ref"]["source_id"] for scope in scopes})
                key = sorted(
                    [
                        {
                            "directory_ref": scope["directory_ref"],
                            "file_ref": scope.get("file_ref"),
                            "recursive": scope["recursive"],
                            "suffixes": sorted(scope["suffixes"]),
                        }
                        for scope in scopes
                    ],
                    key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False),
                )
            else:
                if not self.s.inventory.locked(db, session_id):
                    if default_source_id:
                        source_ids = [default_source_id]
                    else:
                        first = db.execute(
                            "SELECT id FROM sources WHERE project_id=? "
                            "ORDER BY created_at,id LIMIT 1",
                            (project_id,),
                        ).fetchone()
                        source_ids = [first["id"]] if first else []
                    key = [
                        {
                            "directory_ref": {"source_id": sid, "relative_path": ""},
                            "file_ref": None,
                            "recursive": True,
                            "suffixes": [],
                        }
                        for sid in source_ids
                    ]
                else:
                    source_ids = [
                        row["id"]
                        for row in db.execute(
                            "SELECT id FROM sources WHERE project_id=? "
                            "AND access_enabled=1 ORDER BY id",
                            (project_id,),
                        )
                    ]
                    key = None
            sources = {
                source_id: dict(self.s._assert_source_in_session_project(db, session_id, source_id))
                for source_id in source_ids
            }
            rows = []
            for source_id in source_ids:
                source_scopes = (
                    [scope for scope in scopes if scope["directory_ref"]["source_id"] == source_id]
                    if scopes
                    else None
                )
                for row in db.execute(
                    "SELECT * FROM files WHERE source_id=? AND status='valid' "
                    "ORDER BY relative_path,id",
                    (source_id,),
                ):
                    path = Path(row["relative_path"])
                    if (
                        path.suffix.lower() in {".md", ".txt", ".pdf", ".docx"}
                        and path.name.lower() != "readme.md"
                        and self.s.inventory.allows_path(
                            row["relative_path"], source_scopes, row["id"]
                        )
                    ):
                        rows.append(row)
        return project_id, sources, rows, key

    @staticmethod
    def _fingerprint(rows: list[Any]) -> str:
        values = [(r["id"], r["relative_path"], r["content_hash"]) for r in rows]
        return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()

    def _path(self, source_id: str, paths: list[str]) -> Path:
        key = hashlib.sha256(json.dumps([source_id, sorted(set(paths))]).encode()).hexdigest()
        return self.root / (key + ".json")

    def _research_path(self, project_id: str, scopes: list[dict[str, Any]] | None) -> Path:
        value = json.dumps(["research", project_id, scopes], ensure_ascii=False, sort_keys=True)
        return self.root / (hashlib.sha256(value.encode()).hexdigest() + ".json")

    @staticmethod
    def _source_scopes(source_id: str, paths: list[str]) -> list[dict[str, Any]]:
        return [
            {"directory_ref": {"source_id": source_id, "relative_path": path},
             "file_ref": None, "recursive": True, "suffixes": []}
            for path in sorted(set(paths)) or [""]
        ]

    @staticmethod
    def _scope_recommendations(
        data: dict[str, Any], rows: list[Any], scopes: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        if data.get("status") == "ready":
            return data
        documents = [{"file_id": row["id"], "source_id": row["source_id"],
                      "relative_path": row["relative_path"]} for row in rows]
        groups = plan_partitions(documents, scopes, "balanced", None)
        if groups:
            data["recommendations"] = {
                mode: min(MAX_TOPICS, sum(recommended_counts(len(group))[mode]
                                          for group, _ in groups))
                for mode in ("overview", "balanced", "detailed")
            }
        return data

    def _run_worker(
        self, documents: list[dict[str, Any]], topics: int | None, granularity: Granularity
    ) -> dict[str, Any]:
        return self._worker_request({"documents": documents}, topics, granularity)

    def _run_sampled_worker(
        self, path: Path, topics: int | None, granularity: Granularity
    ) -> dict[str, Any]:
        return self._worker_request({
            "documents_path": str(path), "sample_limit": self.s.settings.topic_sample_limit,
            "batch_size": TOPIC_PROJECTION_BATCH, "sample_bytes": MAX_SAMPLE_BYTES,
            "batch_bytes": TOPIC_PROJECTION_BYTES,
        }, topics, granularity, timeout=self.s.settings.topic_sampled_timeout_seconds)

    def _worker_request(
        self, source: dict[str, Any], topics: int | None, granularity: Granularity,
        *, timeout: int = 120,
    ) -> dict[str, Any]:
        try:
            process = subprocess.run(
                [sys.executable, "-m", "lychee_rag.retrieval.topics"],
                input=json.dumps({
                    **source, "topics": topics, "granularity": granularity,
                    "cache": str(self.root / "tokenizer-cache"),
                }),
                text=True, encoding="utf-8", capture_output=True, timeout=timeout,
                env={
                    **os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8:strict",
                    "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
                },
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "Topic generation timed out.") from exc
        if process.returncode:
            raise DomainError(ErrorCode.BACKEND_UNAVAILABLE, "Topic generation failed; retry.")
        payload = json.loads(process.stdout)
        if payload.get("error"):
            raise DomainError(ErrorCode(payload["error"]["code"]), payload["error"]["message"])
        return payload["data"]  # type: ignore[no-any-return]

    @staticmethod
    def _publish(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)

    def get(
        self, source_id: str, paths: list[str], *, progress_only: bool = False
    ) -> dict[str, Any]:
        _, rows = self._snapshot(source_id, paths)
        target = self._path(source_id, paths)
        progress = self._progress_for(target)
        if progress_only:
            return {"progress": progress}
        data = self._scope_recommendations(
            self._get(target, rows, paths),
            rows, self._source_scopes(source_id, paths),
        )
        return {**data, "progress": progress} if progress else data

    def get_research(self, session_id: str, default_source_id: str | None = None) -> dict[str, Any]:
        project_id, _, rows, scopes = self._research_snapshot(session_id, default_source_id)
        return self._scope_recommendations(
            self._get(self._research_path(project_id, scopes), rows, []), rows, scopes,
        )

    def _get(self, path: Path, rows: list[Any], paths: list[str]) -> dict[str, Any]:
        empty = {
            "status": "not_built",
            "topics": [],
            "documents": [],
            "paths": paths,
            "eligible_documents": len(rows),
            "recommendations": recommended_counts(len(rows)),
        }
        try:
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return empty
        except UnicodeError:
            return {**empty, "status": "stale", "stale_reason": "invalid_text"}
        # Validate against the current source catalog on every read, including revoked
        # files. Do not return cached titles/excerpts after access has changed.
        if data.get("fingerprint") != self._fingerprint(rows):
            return {**empty, "status": "stale"}
        if data.get("cache_version") != CACHE_VERSION:
            return {**empty, "status": "stale", "stale_reason": "method_updated"}
        if any(
            has_encoding_damage(item.get(field, ""))
            for collection, fields in (
                ("topics", ("label", "description")),
                ("hierarchy", ("label", "description")),
                ("documents", ("title",)),
            )
            for item in data.get(collection, [])
            for field in fields
        ):
            return {**empty, "status": "stale", "stale_reason": "invalid_text"}
        return data

    def build(
        self,
        source_id: str,
        paths: list[str],
        topics: int | None = None,
        granularity: Granularity = "balanced",
        naming: bool = True,
        *,
        session_id: str | None = None,
        default_source_id: str | None = None,
        continue_assignment: bool = False,
        review_file_id: str | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.guard.acquire(blocking=False):
            raise DomainError(ErrorCode.REQUEST_IN_PROGRESS, "A topic build is already running.")
        try:
            return self._build(
                source_id, paths, topics, granularity, naming, session_id, default_source_id,
                continue_assignment, review_file_id, model_id,
            )
        finally:
            self._progress = None
            self.guard.release()

    def _build(
        self,
        source_id: str,
        paths: list[str],
        topics: int | None,
        granularity: Granularity,
        naming: bool,
        session_id: str | None,
        default_source_id: str | None,
        continue_assignment: bool,
        review_file_id: str | None,
        model_id: str | None,
    ) -> dict[str, Any]:
        started = perf_counter()
        if session_id:
            project_id, sources, rows, scopes = self._research_snapshot(
                session_id, default_source_id
            )
            target = self._research_path(project_id, scopes)
        else:
            source, rows = self._snapshot(source_id, paths)
            sources = {source_id: source}
            target = self._path(source_id, paths)
        self._report(target, "reading", 0, total_documents=len(rows),
                     processed_documents=0, completed_groups=0, total_groups=1)
        if (len(rows) > MAX_TOPIC_BUILD_DOCUMENTS
                or sum(r["size_bytes"] or 0 for r in rows) > MAX_TOPIC_SOURCE_BYTES):
            raise DomainError(
                ErrorCode.CAPACITY_EXCEEDED, "Choose a smaller scope for topic navigation."
            )
        if continue_assignment and review_file_id:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "Choose continuation or one document review."
            )
        special = continue_assignment or review_file_id is not None
        sampled = (len(rows) > self.s.settings.topic_full_nmf_limit
                   or sum(r["size_bytes"] or 0 for r in rows) > MAX_FULL_FIT_BYTES)
        available = self._get(target, rows, paths)
        if special and (
            not naming or available.get("status") != "ready"
            or available.get("naming", {}).get("status") not in {"ready", "not_needed"}
        ):
            raise DomainError(
                ErrorCode.STALE_RESOURCE, "Build a current model-named directory first."
            )
        settings = None
        if naming:
            if session_id:
                with self.s._connection() as db:
                    settings = self.s.session_model_settings(self.s._session_row(db, session_id))
            else:
                settings = self.s.models.runtime_settings(model_id)
        self._report(target, "reading", 0,
                     model=(settings.harness_model or settings.codex_model) if settings else None)
        sampling_options = {
            "sampling": "stratified_projection_v2",
            "sample_limit": self.s.settings.topic_sample_limit,
            "sample_bytes": MAX_SAMPLE_BYTES,
        }
        build_options = {
            "topics": topics, "granularity": granularity, "naming": naming,
            "cache_version": CACHE_VERSION, "naming_prompt": NAMING_PROMPT_VERSION,
            "assignment_prompt": ASSIGNMENT_PROMPT_VERSION,
            "refinement_prompt": REFINEMENT_PROMPT_VERSION,
            "model": (settings.harness_model or settings.codex_model) if settings else None,
            "endpoint": settings.model_base_url if settings else None,
            "context": settings.harness_context_tokens if settings else None,
            "extra": settings.model_extra_body if settings else None,
            **(sampling_options if sampled else {}),
        }
        build_key = hashlib.sha256(
            json.dumps(build_options, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        variant = self.root / "variants" / f"{target.stem}-{build_key}.json"

        def reusable(value: dict[str, Any]) -> bool:
            return (
                value.get("status") == "ready" and value.get("build_key") == build_key
                and value.get("naming", {}).get("status")
                in ({"ready", "not_needed"} if naming else {"disabled"})
            )

        stable = (
            not special and reusable(available)
        )
        variant_data = self._get(variant, rows, paths) if not special and not stable else None
        from_variant = variant_data is not None and reusable(variant_data)
        cached = available if special or stable else variant_data if from_variant else None
        documents: list[dict[str, Any]] = []
        sampled_data: dict[str, Any] | None = None
        parsed_bytes = 0
        if sampled:
            self.root.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            temporary = (
                stack.enter_context(tempfile.TemporaryDirectory(dir=self.root)) if sampled else None
            )
            spool_path = Path(temporary) / "documents.jsonl" if temporary else None
            spool = (
                stack.enter_context(spool_path.open("w", encoding="utf-8")) if spool_path else None
            )
            accessors = {
                sid: stack.enter_context(
                    SourceAccessor(
                        Path(source["root_path"]),
                        max_file_bytes=self.s.settings.max_source_file_bytes,
                        document_cache_dir=self.s.settings.document_cache_dir,
                    )
                )
                for sid, source in sources.items()
            }
            for index, row in enumerate(rows):
                parsed = accessors[row["source_id"]].load(row["relative_path"])
                if parsed.content_hash != row["content_hash"]:
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE, "Source files changed; scan the source first."
                    )
                document = {
                    "file_id": row["id"],
                    "source_id": row["source_id"],
                    **(
                        {"source_name": sources[row["source_id"]]["display_name"]}
                        if session_id
                        else {}
                    ),
                    "relative_path": row["relative_path"],
                    "content_hash": parsed.content_hash,
                    "text": parsed.text,
                }
                parsed_bytes += len(parsed.text.encode("utf-8"))
                if parsed_bytes > MAX_TOPIC_SOURCE_BYTES:
                    raise DomainError(
                        ErrorCode.CAPACITY_EXCEEDED, "Choose a smaller scope for topic navigation."
                    )
                if spool is None and parsed_bytes > MAX_FULL_FIT_BYTES:
                    # Converted documents can expand well beyond their source size.
                    # Switch to the same bounded sampling path before NMF is fitted.
                    sampled = True
                    self.root.mkdir(parents=True, exist_ok=True)
                    temporary = stack.enter_context(tempfile.TemporaryDirectory(dir=self.root))
                    spool_path = Path(temporary) / "documents.jsonl"
                    spool = stack.enter_context(spool_path.open("w", encoding="utf-8"))
                    for previous in documents:
                        spool.write(json.dumps(previous, ensure_ascii=False) + "\n")
                    documents.clear()
                if spool is None:
                    documents.append(document)
                else:
                    spool.write(json.dumps(document, ensure_ascii=False) + "\n")
                self._report(target, "reading", 15 * (index + 1) / max(1, len(rows)),
                             processed_documents=index + 1)
            if spool is not None and spool_path is not None:
                spool.close()
                if "sampling" not in build_options:
                    build_options.update(sampling_options)
                    build_key = hashlib.sha256(
                        json.dumps(build_options, sort_keys=True, ensure_ascii=False).encode()
                    ).hexdigest()
                    variant = self.root / "variants" / f"{target.stem}-{build_key}.json"
                    stable = not special and reusable(available)
                    variant_data = (
                        self._get(variant, rows, paths) if not special and not stable else None
                    )
                    from_variant = variant_data is not None and reusable(variant_data)
                    cached = (
                        available if special or stable else variant_data if from_variant else None
                    )
                if cached is None:
                    self._report(target, "grouping", 15)
                    sampled_data = self._run_sampled_worker(spool_path, topics, granularity)
                current = sampled_data if sampled_data is not None else cached
                if naming and current is not None:
                    missing = [
                        doc for doc in current["documents"] if not doc["memberships"]["top1"]
                    ]
                    missing.sort(key=lambda doc: bool(doc.get("assignment_attempted")))
                    needed = {doc["file_id"] for doc in missing[:ASSIGNMENT_DOCUMENTS]}
                    if review_file_id:
                        needed.add(review_file_id)
                    with spool_path.open(encoding="utf-8") as stream:
                        for line in stream:
                            item = json.loads(line)
                            if item["file_id"] in needed:
                                documents.append(item)
        fingerprint = self._fingerprint(rows)

        def validate_snapshot() -> None:
            if session_id:
                current_project, _, current, current_scopes = self._research_snapshot(
                    session_id, default_source_id
                )
                if current_project != project_id or current_scopes != scopes:
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE, "Research scope changed; retry the build."
                    )
            else:
                _, current = self._snapshot(source_id, paths)
            if self._fingerprint(current) != fingerprint:
                raise DomainError(
                    ErrorCode.STALE_RESOURCE, "Source catalog changed; retry the build."
                )

        if stable or from_variant:
            validate_snapshot()
            assert cached is not None
            if from_variant:
                self._publish(target, cached)
            return cached

        pending: list[tuple[Path, dict[str, Any]]] = []
        partitioned = False
        if cached is None:
            group_scopes = scopes if session_id else self._source_scopes(source_id, paths)
            plan = [] if sampled else plan_partitions(documents, group_scopes, granularity, topics)
            if plan:
                partitioned = True
                self._report(target, "grouping", 15, total_groups=len(plan))
                rows_by_id = {row["id"]: row for row in rows}
                parts = []
                assignment_budget = ASSIGNMENT_SECONDS
                for index, (part_documents, allocation) in enumerate(plan):
                    base = 15 + 80 * index / len(plan)
                    step = 80 / len(plan)
                    self._report(target, "grouping", base)
                    part_rows = [rows_by_id[doc["file_id"]] for doc in part_documents]
                    part_fingerprint = self._fingerprint(part_rows)
                    part_key = hashlib.sha256(
                        f"{part_fingerprint}:{build_key}:{allocation}".encode()
                    ).hexdigest()
                    part_path = self.root / "partitions" / (part_key + ".json")
                    part = self._get(part_path, part_rows, [])
                    reused = (
                        part.get("status") == "ready" and part.get("build_key") == build_key
                        and part.get("naming", {}).get("status")
                        in ({"ready", "not_needed"} if naming else {"disabled"})
                    )
                    if not reused:
                        part = self._run_worker(part_documents, allocation, granularity)
                        if settings:
                            self._report(target, "naming", base + step * .25,
                                         topic_count=len(part["topics"]))
                            refined = topics is None and refine_weak_topics(
                                part, part_documents, settings
                            )
                            if not refined:
                                name_topics(part, settings)
                                extra_calls = part.get("refinement", {}).get("calls", 0)
                                if extra_calls:
                                    if "naming" in part:
                                        part["naming"]["calls"] += extra_calls
                                    part["model_api_calls"] += extra_calls
                            validate_snapshot()
                            if part.get("naming", {}).get("status") in {"ready", "not_needed"}:
                                self._report(target, "assigning", base + step * .75)
                                before_assignment = perf_counter()
                                if assignment_budget > 0:
                                    assign_unclassified(
                                        part, part_documents, settings,
                                        max_seconds=assignment_budget,
                                    )
                                assignment_budget -= perf_counter() - before_assignment
                                validate_snapshot()
                        else:
                            part["naming"] = {"status": "disabled", "calls": 0}
                        part.update(
                            status="ready", fingerprint=part_fingerprint,
                            eligible_documents=len(part_rows), paths=[],
                            cache_version=CACHE_VERSION, build_key=build_key,
                        )
                        if part["naming"]["status"] in {"ready", "not_needed", "disabled"}:
                            pending.append((part_path, part))
                    parts.append((part_key, part, reused))
                    self._report(target, "grouping", base + step, completed_groups=index + 1)
                data = merge_partitions(parts, documents, topics, granularity)
            else:
                self._report(target, "grouping", 15)
                if sampled:
                    assert sampled_data is not None
                    data = sampled_data
                else:
                    data = self._run_worker(documents, topics, granularity)
        else:
            data = cached

        if naming:
            assert settings is not None
            if cached is None and not partitioned:
                self._report(target, "naming", 35, topic_count=len(data["topics"]))
                refined = (
                    not sampled and topics is None and refine_weak_topics(data, documents, settings)
                )
                if not refined:
                    name_topics(data, settings)
                    extra_calls = data.get("refinement", {}).get("calls", 0)
                    if extra_calls:
                        if "naming" in data:
                            data["naming"]["calls"] += extra_calls
                        data["model_api_calls"] += extra_calls
            validate_snapshot()
            if data.get("naming", {}).get("status") in {"ready", "not_needed"}:
                self._report(target, "assigning", 75)
                if review_file_id:
                    doc = next((item for item in data["documents"]
                                if item["file_id"] == review_file_id), None)
                    if doc is None:
                        raise DomainError(
                            ErrorCode.INVALID_ARGUMENT, "Document is outside the topic scope."
                        )
                    previous_memberships = doc["memberships"]
                    previous_assignment = doc.pop("assignment", None)
                    previous_status = data.get("assignment")
                    doc["memberships"] = {rule: [] for rule in ("top1", "top2", "conditional")}
                    assign_unclassified(data, documents, settings, only_file_id=review_file_id)
                    review_status = data.pop("assignment")
                    if not doc["memberships"]["top1"]:
                        doc["memberships"] = previous_memberships
                        if previous_assignment:
                            doc["assignment"] = previous_assignment
                    if previous_status is not None:
                        previous_status["remaining"] = sum(
                            not item["memberships"]["top1"] for item in data["documents"]
                        )
                        previous_status["status"] = (
                            "partial" if previous_status["remaining"] else "ready"
                        )
                        data["assignment"] = previous_status
                    data["review"] = {
                        "file_id": review_file_id,
                        "status": "ready" if review_status["assigned"] else "partial",
                        "assigned": bool(review_status["assigned"]),
                    }
                elif not partitioned:
                    assign_unclassified(data, documents, settings)
        elif not partitioned:
            data["naming"] = {"status": "disabled", "calls": 0}
        validate_snapshot()
        data.update(
            status="ready",
            paths=paths,
            fingerprint=fingerprint,
            eligible_documents=len(rows),
            cache_version=CACHE_VERSION,
            build_key=available.get("build_key") if special else build_key,
        )
        if cached is None:
            data.update(built_at=self.s._now(), build_seconds=round(perf_counter() - started, 4))
        else:
            data["assignment_updated_at"] = self.s._now()
            data["assignment_seconds"] = round(perf_counter() - started, 4)
        # Atomic cache publication; a failed build leaves the previous index intact.
        self._report(target, "publishing", 95, completed_groups=(len(plan) if partitioned else 1))
        for part_path, part in pending:
            self._publish(part_path, part)
        if data.get("naming", {}).get("status") in {"ready", "not_needed", "disabled"}:
            stored_key = data.get("build_key")
            if stored_key:
                self._publish(self.root / "variants" / f"{target.stem}-{stored_key}.json", data)
        self._publish(target, data)
        return data
