"""Version 1 public domain contracts frozen for the M0 milestone."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator

from lychee_rag.contracts.base import (
    ContractModel,
    Epoch,
    Revision,
    Sequence,
    Sha256,
    TimestampedModel,
    UtcTimestamp,
    UuidString,
)


class SourceStatus(StrEnum):
    PENDING = "pending"
    SCANNING = "scanning"
    READY = "ready"
    PARTIAL = "partial"
    FAILED = "failed"


class ResourceStatus(StrEnum):
    VALID = "valid"
    STALE = "stale"
    MISSING = "missing"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"


class SessionStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    SWITCHING = "switching"
    PAUSED = "paused"
    ERROR = "error"
    ARCHIVED = "archived"


class BackendRunStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class MessageStatus(StrEnum):
    CREATED = "created"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"


class SessionScope(StrEnum):
    OVERVIEW = "overview"
    MESSAGES = "messages"
    ACTIVITY = "activity"
    EVIDENCE = "evidence"
    FULL = "full"


class SupportStatus(StrEnum):
    AGENT_ASSERTED = "agent_asserted"
    UNREVIEWED = "unreviewed"


class Project(TimestampedModel):
    id: UuidString
    name: str = Field(min_length=1, max_length=200)
    settings: dict[str, Any] = Field(default_factory=dict)


class Source(TimestampedModel):
    id: UuidString
    project_id: UuidString
    display_name: str = Field(min_length=1, max_length=200)
    root_path: str = Field(min_length=1, description="Server-only; never expose to an agent")
    scan_generation: int = Field(default=0, ge=0)
    status: SourceStatus = SourceStatus.PENDING


class FileRef(ContractModel):
    file_id: UuidString
    source_id: UuidString
    relative_path: str = Field(min_length=1)
    content_hash: Sha256 | None = None
    size_bytes: int = Field(ge=0)
    mtime_ns: int = Field(ge=0)
    media_type: str
    status: ResourceStatus = ResourceStatus.VALID


class SessionRef(ContractModel):
    session_id: UuidString
    checkpoint_id: UuidString
    title: str
    project_id: UuidString


class FileResourceRef(ContractModel):
    type: Literal["file"]
    file_id: UuidString
    source_id: UuidString
    version: Sha256


class SessionResourceRef(ContractModel):
    type: Literal["session"]
    session_id: UuidString
    checkpoint_id: UuidString


ResourceRef = Annotated[
    FileResourceRef | SessionResourceRef,
    Field(discriminator="type"),
]


class DirectoryRef(ContractModel):
    source_id: UuidString
    relative_path: str


class DirectoryScope(ContractModel):
    id: UuidString
    directory_ref: DirectoryRef
    file_ref: FileResourceRef | None = None
    exclusive: bool = False
    recursive: bool
    suffixes: list[str]
    query_id: UuidString
    total_files: int = Field(ge=0)
    scan_generation: int = Field(ge=0)
    scan_complete: bool
    reason: str
    actor: dict[str, Any]
    queried_at: UtcTimestamp
    removed_at: UtcTimestamp | None = None


class Discovery(ContractModel):
    method: str = Field(min_length=1)
    query: str | None = None
    raw_score: float | None = Field(default=None, allow_inf_nan=False)
    score_kind: Literal["fts5_bm25", "bm25s", "cosine_max"] | None = None
    request_id: UuidString | None = None
    rank: int | None = Field(default=None, ge=1)
    matched_path: str | None = None
    index_generation: str | None = None
    directory_scope: DirectoryScope | None = None


class Candidate(TimestampedModel):
    id: UuidString
    resource_ref: ResourceRef | None = None
    directory_ref: DirectoryRef | None = None
    discoveries: list[Discovery] = Field(default_factory=list)
    admitted: bool = False

    @field_validator("directory_ref")
    @classmethod
    def validate_candidate_target(
        cls, value: DirectoryRef | None, info: Any
    ) -> DirectoryRef | None:
        if value is None and info.data.get("resource_ref") is None:
            raise ValueError("candidate requires resource_ref or directory_ref")
        if value is not None and info.data.get("resource_ref") is not None:
            raise ValueError("candidate cannot target both a resource and a directory")
        return value


class BudgetState(ContractModel):
    file_capacity: int = Field(default=100, ge=0)
    session_capacity: int = Field(default=5, ge=0)
    max_read_chars: int = Field(default=400_000, ge=0)
    max_file_read_chars: int = Field(default=300_000, ge=0)
    max_session_read_chars: int = Field(default=100_000, ge=0)
    max_tool_calls: int = Field(default=200, ge=0)
    max_retrieval_calls: int = Field(default=30, ge=0)
    max_response_chars: int = Field(default=12_000, ge=1)
    tool_timeout_seconds: int = Field(default=15, ge=1)
    read_chars_used: int = Field(default=0, ge=0)
    file_read_chars_used: int = Field(default=0, ge=0)
    session_read_chars_used: int = Field(default=0, ge=0)
    tool_calls_used: int = Field(default=0, ge=0)
    retrieval_calls_used: int = Field(default=0, ge=0)
    reserved_read_chars: int = Field(default=0, ge=0)


class WorkspaceItem(TimestampedModel):
    id: UuidString
    workspace_id: UuidString
    resource_ref: ResourceRef
    reason: str = Field(min_length=1, max_length=1000)
    actor: dict[str, Any]
    candidate_id: UuidString | None = None
    admitted_at: UtcTimestamp
    version_state: ResourceStatus
    checked_at: UtcTimestamp
    scope: SessionScope | None = None
    removed_at: UtcTimestamp | None = None


class WorkspaceState(ContractModel):
    id: UuidString
    session_id: UuidString
    revision: Revision = 0
    items: list[WorkspaceItem] = Field(default_factory=list)
    directory_scopes: list[DirectoryScope] = Field(default_factory=list)
    budget: BudgetState = Field(default_factory=BudgetState)


class TaskStep(ContractModel):
    id: UuidString
    description: str = Field(min_length=1)
    status: Literal["pending", "in_progress", "completed", "blocked"]


class TaskConclusion(ContractModel):
    text: str = Field(min_length=1)
    source: Literal["user", "agent", "system"]
    evidence_ids: list[UuidString] = Field(default_factory=list)


class TaskState(ContractModel):
    model_id: str | None = Field(default=None, max_length=100, json_schema_extra={"readOnly": True})
    objective: str = ""
    steps: list[TaskStep] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    conclusions: list[TaskConclusion] = Field(default_factory=list)


class Session(TimestampedModel):
    id: UuidString
    project_id: UuidString
    title: str
    status: SessionStatus = SessionStatus.IDLE
    current_run_id: UuidString | None = None
    task_state: TaskState = Field(default_factory=TaskState)
    parent_session_id: UuidString | None = None
    revision: Revision = 0


class BackendCapabilities(ContractModel):
    tool_events_visible: bool
    cancellation: bool
    native_resume: bool
    context_injection: str
    usage_reporting: str
    isolation_level: Literal["strict", "external_advisory", "mock"]
    tool_execution_mode: Literal["dispatcher", "mcp"]


class BackendRun(TimestampedModel):
    id: UuidString
    session_id: UuidString
    connector: str
    model: str | None = None
    native_session_id: str | None = None
    epoch: Epoch
    status: BackendRunStatus
    checkpoint_id: UuidString | None = None
    capabilities: BackendCapabilities


class ContentDependency(ContractModel):
    source_id: UuidString
    file_id: UuidString | None = None
    version: Sha256 | None = None


class ContentBlock(ContractModel):
    type: Literal["text"] = "text"
    text: str
    dependencies: list[ContentDependency] = Field(default_factory=list)
    provenance: dict[str, Any] = Field(default_factory=dict)


class Message(TimestampedModel):
    id: UuidString
    session_id: UuidString
    run_id: UuidString | None = None
    role: Literal["user", "assistant", "system", "tool"]
    content_blocks: list[ContentBlock]
    status: MessageStatus


class LinesLocator(ContractModel):
    kind: Literal["lines"]
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    start_char: int | None = Field(default=None, ge=0)
    end_char: int | None = Field(default=None, ge=0)

    @field_validator("end")
    @classmethod
    def end_not_before_start(cls, value: int, info: Any) -> int:
        if "start" in info.data and value < info.data["start"]:
            raise ValueError("end must not be less than start")
        return value


class EventsLocator(ContractModel):
    kind: Literal["events"]
    from_seq: Sequence
    to_seq: Sequence
    section: str | None = None
    event_id: UuidString | None = None
    block_id: str | None = None
    start_char: int | None = Field(default=None, ge=0)
    end_char: int | None = Field(default=None, ge=0)

    @field_validator("to_seq")
    @classmethod
    def to_not_before_from(cls, value: int, info: Any) -> int:
        if "from_seq" in info.data and value < info.data["from_seq"]:
            raise ValueError("to_seq must not be less than from_seq")
        return value


Locator = Annotated[LinesLocator | EventsLocator, Field(discriminator="kind")]


class EvidenceRef(TimestampedModel):
    id: UuidString
    session_id: UuidString
    origin_ref: ResourceRef
    locator: Locator
    read_receipt_id: UuidString | None = None
    claim: str = Field(min_length=1, max_length=4000)
    quote_hash: Sha256
    parent_evidence_id: UuidString | None = None
    version_state: ResourceStatus
    support_status: SupportStatus


class Checkpoint(TimestampedModel):
    id: UuidString
    session_id: UuidString
    through_seq: int = Field(ge=0)
    schema_version: int = Field(default=1, ge=1)
    core_state: dict[str, Any]
    core_hash: Sha256


class EventActor(ContractModel):
    kind: Literal["human", "agent", "system"]
    backend: str | None = None


class Event(TimestampedModel):
    schema_version: int = 1
    event_id: UuidString
    session_id: UuidString
    seq: Sequence
    run_id: UuidString | None = None
    epoch: Epoch
    actor: EventActor
    request_id: UuidString
    type: str = Field(min_length=1)
    payload: dict[str, Any]
