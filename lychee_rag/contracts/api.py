"""REST request and response DTOs for the M1 local vertical slice."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from lychee_rag.contracts.base import ContractModel, Revision, Sha256, UtcTimestamp, UuidString
from lychee_rag.contracts.models import DirectoryScope


class RequestBody(ContractModel):
    request_id: UuidString


class ProjectCreate(RequestBody):
    name: str = Field(min_length=1, max_length=200)


class SourceCreate(RequestBody):
    display_name: str = Field(min_length=1, max_length=200)
    root_path: str = Field(min_length=1)


class SessionCreate(RequestBody):
    title: str | None = Field(default=None, max_length=200)
    backend: Literal["native"] = "native"
    budgets: dict[str, int] | None = None
    model_id: str | None = Field(default=None, max_length=100)


class ModelSelect(RequestBody):
    expected_revision: Revision
    model_id: str = Field(min_length=1, max_length=100)


class ModelView(ContractModel):
    id: str
    name: str
    model: str
    available: bool
    error: str | None = None


class ModelListData(ContractModel):
    default_model_id: str
    models: list[ModelView]


class ProjectView(ContractModel):
    id: UuidString
    name: str
    settings: dict[str, Any]
    created_at: UtcTimestamp


class SourceView(ContractModel):
    id: UuidString
    project_id: UuidString
    display_name: str
    root_name: str | None = None
    scan_generation: int = Field(ge=0)
    status: str
    created_at: UtcTimestamp


class FileView(ContractModel):
    file_id: UuidString
    source_id: UuidString
    relative_path: str
    content_hash: Sha256 | None
    size_bytes: int = Field(ge=0)
    mtime_ns: int = Field(ge=0)
    media_type: str
    status: str


class TreeEntry(ContractModel):
    type: Literal["file", "directory"]
    relative_path: str
    depth: int = Field(ge=0)
    parent_path: str
    file_id: UuidString | None = None
    content_hash: Sha256 | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    media_type: str | None = None
    status: str | None = None
    file_count: int | None = Field(default=None, ge=0)


class ProjectListData(ContractModel):
    projects: list[ProjectView]


class SourceListData(ContractModel):
    sources: list[SourceView]


class SessionView(ContractModel):
    parent_session_id: UuidString | None = None
    parent_checkpoint_id: UuidString | None = None
    backend: str = "mock"
    model_id: str | None = None
    id: UuidString
    project_id: UuidString
    title: str
    status: str
    revision: Revision
    created_at: UtcTimestamp
    updated_at: UtcTimestamp


class SessionListData(ContractModel):
    sessions: list[SessionView]


class TreeData(ContractModel):
    entries: list[TreeEntry]
    scan_complete: bool


class DirectoryAdmissionFile(ContractModel):
    file_id: UuidString
    relative_path: str
    content_hash: Sha256
    already_admitted: bool


class DirectoryAdmissionPreview(ContractModel):
    path: str
    snapshot: Sha256
    files: list[DirectoryAdmissionFile]
    total_files: int = Field(ge=0)
    eligible_files: int = Field(ge=0)
    skipped_files: int = Field(ge=0)
    requested_new: int = Field(ge=0)
    active: int = Field(ge=0)
    capacity: int = Field(ge=0)
    remove_at_least: int = Field(ge=0)
    workspace_revision: Revision


class DirectoryAdmissionRequest(RequestBody):
    path: str = ""
    expected_revision: Revision
    expected_snapshot: Sha256
    remove_item_ids: list[UuidString] = Field(default_factory=list)


class DirectoryScopeRemoveRequest(RequestBody):
    expected_revision: Revision
    reason: str = Field(default="用户移出目录检索范围", min_length=1, max_length=2000)


class SourceCreatedData(ContractModel):
    index_operation_id: UuidString | None = None
    source: SourceView
    scanned_files: int = Field(ge=0)


class ForkSessionRequest(ContractModel):
    request_id: UuidString
    expected_revision: Revision
    checkpoint_id: UuidString
    title: str | None = Field(default=None, min_length=1, max_length=200)
    backend: Literal["mock", "codex", "native"] | None = None
    start: bool = False


class WorkspaceItemView(ContractModel):
    target_session_id: UuidString | None = None
    checkpoint_id: UuidString | None = None
    scope: str | None = None
    id: UuidString
    resource_type: Literal["file", "session"]
    file_id: UuidString | None = None
    source_id: UuidString | None = None
    relative_path: str | None = None
    version: Sha256 | None = None
    reason: str
    actor: dict[str, Any]
    version_state: str
    admitted_at: UtcTimestamp
    checked_at: UtcTimestamp | None = None


class DirectoryAdmissionResult(ContractModel):
    added: list[WorkspaceItemView]
    removed: list[dict[str, Any]]
    unchanged: list[WorkspaceItemView]
    workspace_revision: Revision


class BudgetView(ContractModel):
    file_capacity: int
    session_capacity: int
    max_read_chars: int
    max_file_read_chars: int
    max_session_read_chars: int
    max_tool_calls: int
    max_retrieval_calls: int
    max_response_chars: int
    tool_timeout_seconds: int
    read_chars_used: int
    file_read_chars_used: int
    session_read_chars_used: int
    tool_calls_used: int
    retrieval_calls_used: int
    reserved_read_chars: int


class WorkspaceData(ContractModel):
    id: UuidString
    session_id: UuidString
    revision: Revision
    items: list[WorkspaceItemView]
    directory_scopes: list[DirectoryScope] = Field(default_factory=list)
    scope_locked: bool = False
    budget: BudgetView


class SessionSnapshotData(ContractModel):
    import_policy: Literal["pending_mapping", "read_only_import", "restored"] | None = None
    backend: dict[str, Any] = Field(default_factory=dict)
    control_operation: dict[str, Any] | None = None
    session: SessionView
    workspace: WorkspaceData
    through_seq: int = Field(ge=0)
    messages: dict[str, Any] = Field(default_factory=dict)
    task: dict[str, Any] = Field(default_factory=dict)
    current_run: dict[str, Any] | None = None
    recovery_error: str | None = None


class CandidateView(ContractModel):
    id: UuidString
    resource_type: Literal["file", "directory", "session"]
    session: dict[str, Any] | None = None
    file: FileView | None = None
    directory_path: str | None = None
    discoveries: list[dict[str, Any]]
    admitted: bool
    created_at: UtcTimestamp


class CandidateListData(ContractModel):
    candidates: list[CandidateView]


class PreviewData(ContractModel):
    file: FileView
    lines: list[dict[str, Any]]
    text: str
    eof: bool


class ToolCallBody(ContractModel):
    request_id: UuidString
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class BudgetPatch(RequestBody):
    expected_revision: Revision
    changes: dict[str, int]


class MockInvestigateRequest(RequestBody):
    expected_revision: Revision
    query: str = Field(min_length=1, max_length=2000)


class MockStep(ContractModel):
    tool: str
    request_id: UuidString
    ok: bool
    summary: str


class MockInvestigationData(ContractModel):
    answer: str
    steps: list[MockStep]
    workspace_revision: Revision
    read_receipt_ids: list[UuidString]


class SessionControl(RequestBody):
    expected_revision: Revision


class SessionDeletedData(ContractModel):
    deleted_session_id: UuidString


TurnMode = Literal["agent", "flash"]


class MessageCreate(SessionControl):
    mode: TurnMode = "agent"
    content: str = Field(min_length=1, max_length=32000)


class SourceAccessPatch(RequestBody):
    access_enabled: bool


class MessageView(ContractModel):
    mode: TurnMode | None = None
    id: UuidString
    session_id: UuidString
    run_id: UuidString | None = None
    turn_id: UuidString | None = None
    role: str
    status: str
    created_at: str
    completed_seq: int
    content_blocks: list[dict[str, Any]]


class MessagePage(ContractModel):
    messages: list[MessageView]
    next_after_seq: int | None = None


class EvidenceView(ContractModel):
    lineage: list[dict[str, Any]] = Field(default_factory=list)
    id: UuidString
    session_id: UuidString
    origin_ref: dict[str, Any]
    locator: dict[str, Any]
    read_receipt_id: UuidString | None
    quote_hash: Sha256
    parent_evidence_id: UuidString | None
    version_state: str
    support_status: str
    checked_at: str | None
    created_at: str
    relative_path: str | None
    claim: str
    quote: str


class EvidencePage(ContractModel):
    evidence: list[EvidenceView]
    next_cursor: str | None = None


class DatasetExportRequest(RequestBody):
    mode: Literal["local_backup", "share_redacted"] = "share_redacted"
    session_ids: list[UuidString] = Field(default_factory=list, max_length=1000)
    include_private_content: bool = False


class DatasetMapRequest(RequestBody):
    sources: dict[UuidString, str] = Field(max_length=1000)
