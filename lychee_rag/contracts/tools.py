"""Frozen tool request contracts and the transport-neutral tool registry."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from lychee_rag.contracts.base import (
    ContractModel,
    Envelope,
    Revision,
    RevisionRef,
    SessionRevisionRef,
    Sha256,
    UtcTimestamp,
    UuidString,
    WorkspaceRevisionRef,
)
from lychee_rag.contracts.models import (
    DirectoryScope,
    FileResourceRef,
    Locator,
    ResourceRef,
    SessionScope,
)
from lychee_rag.contracts.retrieval import Coverage, IndexStatus


class RetryPolicy(StrEnum):
    SAME_REQUEST_ID_ONLY = "same_request_id_only"


class ToolRequest(ContractModel):
    request_id: UuidString


FLASH_SEARCH = "flash.search"
FLASH_TOOLS = frozenset({FLASH_SEARCH, "evidence.commit_many"})
FLASH_SEARCH_LIMIT = 5
FLASH_MAX_HITS = 10
FLASH_MAX_QUERY_CHARS = 2000
FLASH_DEFAULT_READ_CHARS = 6000


class FlashSearchRequest(ToolRequest):
    query: str = Field(min_length=1, max_length=FLASH_MAX_QUERY_CHARS)
    top_k: int = Field(default=5, ge=1, le=FLASH_MAX_HITS)
    max_chars: int = Field(default=FLASH_DEFAULT_READ_CHARS, ge=1, le=12_000)

    @field_validator("query")
    @classmethod
    def nonblank_query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Query must contain non-whitespace text.")
        return value


class RevisionedToolRequest(ToolRequest):
    revision_scope: ClassVar[Literal["session", "workspace"]] = "session"
    expected_revision: Revision = Field(
        description="Copy the complete meta.revision_refs.session object from the latest tool "
        "result. Do not invent or increment a revision. Legacy integers remain accepted."
    )

    @field_validator(
        "expected_revision", mode="before", json_schema_input_type=Revision | SessionRevisionRef
    )
    @classmethod
    def copied_revision(cls, value: Any, info: ValidationInfo) -> Any:
        return _copied_revision(value, info, cls.revision_scope)


def _copied_revision(value: Any, info: ValidationInfo, scope: str) -> Any:
    if isinstance(value, dict):
        ref = RevisionRef.model_validate(value)
        if ref.scope != scope:
            raise ValueError(f"Copy meta.revision_refs.{scope}; this tool uses {scope} revision.")
        if not info.context or ref.session_id != info.context.get("session_id"):
            raise ValueError("Revision reference must belong to the current bound Session.")
        return ref.revision
    return value


class WorkspaceRevisionedToolRequest(RevisionedToolRequest):
    revision_scope: ClassVar[Literal["session", "workspace"]] = "workspace"
    expected_revision: Revision = Field(
        description="Copy the complete meta.revision_refs.workspace object from the latest tool "
        "result. Do not use the session revision or increment a number. Legacy integers remain "
        "accepted."
    )

    @field_validator(
        "expected_revision", mode="before", json_schema_input_type=Revision | WorkspaceRevisionRef
    )
    @classmethod
    def copied_revision(cls, value: Any, info: ValidationInfo) -> Any:
        return _copied_revision(value, info, cls.revision_scope)


class SourceTreeRequest(ToolRequest):
    source_id: UuidString
    path: str = ""
    depth: int = Field(default=2, ge=0, le=5)
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class SourceListRequest(ToolRequest):
    source_id: UuidString
    path: str = ""
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class SourceInventoryRequest(ToolRequest):
    source_id: UuidString
    path: str = Field(default="", max_length=2000)
    recursive: bool = True
    suffixes: list[str] = Field(default_factory=list, max_length=50)
    limit: int = Field(default=20, ge=1, le=500)
    cursor: str | None = None

    @field_validator("suffixes")
    @classmethod
    def normalized_suffixes(cls, value: list[str]) -> list[str]:
        result = []
        for suffix in value:
            normalized = "." + suffix.lower().lstrip(".")
            if len(normalized) > 30 or not normalized[1:].isalnum():
                raise ValueError("Use file suffixes such as .pdf or .txt, not path patterns.")
            result.append(normalized)
        return sorted(set(result))


class WorkspaceScopeTarget(ContractModel):
    source_id: UuidString
    path: str = Field(default="", max_length=2000)
    file_id: UuidString | None = None
    expected_version: Sha256 | None = None


class WorkspaceDirectoryScopeRequest(SourceInventoryRequest, WorkspaceRevisionedToolRequest):
    file_id: UuidString | None = None
    expected_version: Sha256 | None = None
    replace: bool = False
    targets: list[WorkspaceScopeTarget] | None = Field(default=None, min_length=1, max_length=1000)


class SourceStatRequest(ToolRequest):
    source_id: UuidString
    path: str


class SourceSearchRequest(ToolRequest):
    source_id: UuidString
    pattern: str = Field(min_length=1, max_length=2000)
    mode: Literal["literal", "glob"] = "literal"
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None


class SourceContentSearchRequest(ToolRequest):
    source_id: UuidString
    query: str = Field(min_length=1, max_length=2000)
    top_k: Literal[5, 10, 15, 20] = 5
    directory_path: str | None = Field(default=None, max_length=2000)
    recursive: bool = True


class SourceIndexStatusRequest(ToolRequest):
    source_id: UuidString


class FileAdmissionTarget(ContractModel):
    type: Literal["file"]
    file_id: UuidString
    expected_version: Sha256 | None = None
    candidate_id: UuidString | None = None


class SessionAdmissionTarget(ContractModel):
    type: Literal["session"]
    session_id: UuidString
    checkpoint_id: UuidString
    scope: SessionScope = SessionScope.EVIDENCE
    candidate_id: UuidString | None = None


AdmissionTarget = Annotated[
    FileAdmissionTarget | SessionAdmissionTarget, Field(discriminator="type")
]


class WorkspaceAddRequest(WorkspaceRevisionedToolRequest):
    items: list[AdmissionTarget] = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=1000)


class WorkspaceRemoveRequest(WorkspaceRevisionedToolRequest):
    item_ids: list[UuidString] = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=1000)


class WorkspaceRefreshRequest(WorkspaceRevisionedToolRequest):
    item_id: UuidString
    target_version: Sha256 | None = None
    checkpoint_id: UuidString | None = None
    scope: SessionScope | None = None
    reason: str = Field(min_length=1, max_length=1000)


class WorkspaceListRequest(ToolRequest):
    item_type: Literal["all", "file", "session"] = "all"
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class WorkspaceTreeRequest(ToolRequest):
    source_id: UuidString | None = None
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class WorkspaceStatusRequest(ToolRequest):
    pass


class WorkspaceReadRequest(ToolRequest):
    item_id: UuidString
    locator: Locator
    section: str | None = None
    max_chars: int = Field(default=12_000, ge=1, le=12_000)
    cursor: str | None = None


class WorkspaceReadManyItem(ContractModel):
    item_id: UuidString
    locator: Locator
    section: str | None = None
    max_chars: int = Field(default=2400, ge=1, le=4000)
    cursor: str | None = None


class WorkspaceReadManyRequest(ToolRequest):
    items: list[WorkspaceReadManyItem] = Field(min_length=1, max_length=20)


class WorkspaceRgRequest(ToolRequest):
    pattern: str = Field(min_length=1, max_length=2000)
    item_ids: list[UuidString] | None = Field(default=None, min_length=1, max_length=100)
    regex: bool = False
    case_sensitive: bool = True
    context_lines: int = Field(default=0, ge=0, le=5)
    limit: int = Field(default=100, ge=1, le=500)
    max_chars: int = Field(default=12_000, ge=1, le=12_000)
    cursor: str | None = None


def _default_item_types() -> list[Literal["file", "session"]]:
    return ["file", "session"]


class WorkspaceSearchRequest(ToolRequest):
    query: str = Field(min_length=1, max_length=2000)
    item_types: list[Literal["file", "session"]] = Field(default_factory=_default_item_types)
    item_ids: list[UuidString] | None = Field(default=None, min_length=1, max_length=100)
    limit: int = Field(default=20, ge=1, le=100)
    max_chars: int = Field(default=12_000, ge=1, le=12_000)
    cursor: str | None = None


class SessionFilters(ContractModel):
    project_id: UuidString | None = None
    backend: Literal["mock", "codex", "native"] | None = None
    status: Literal["idle", "running", "switching", "paused", "error", "archived"] | None = None
    from_time: UtcTimestamp | None = Field(default=None, alias="from")
    to: UtcTimestamp | None = None


class SessionListRequest(ToolRequest):
    filters: SessionFilters = Field(default_factory=SessionFilters)
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class SessionSearchRequest(ToolRequest):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=20, ge=1, le=100)


class SessionGetRequest(ToolRequest):
    session_id: UuidString
    section: Literal[
        "metadata", "task", "summary", "messages", "activity", "evidence", "workspace_manifest"
    ] = "metadata"
    locator: Locator | None = None
    max_chars: int = Field(default=12_000, ge=1, le=12_000)
    cursor: str | None = None


class SessionAttachRequest(WorkspaceRevisionedToolRequest):
    session_id: UuidString
    checkpoint_id: UuidString
    scope: SessionScope = SessionScope.EVIDENCE
    reason: str = Field(min_length=1, max_length=1000)


class SessionCheckpointRequest(RevisionedToolRequest):
    pass


class SessionResumeRequest(ToolRequest):
    mode: Literal["context"] = "context"


class SessionForkRequest(RevisionedToolRequest):
    checkpoint_id: UuidString
    title: str | None = Field(default=None, min_length=1, max_length=200)
    backend: Literal["mock", "codex", "native"] | None = None


class TaskUpdateRequest(RevisionedToolRequest):
    objective: str | None = None
    steps: list[dict[str, Any]] | None = None
    open_questions: list[str] | None = None
    conclusions: list[dict[str, Any]] | None = None


class EvidenceCommitRequest(RevisionedToolRequest):
    origin_ref: ResourceRef
    locator: Locator
    read_receipt_id: UuidString
    claim: str = Field(min_length=1, max_length=4000)
    parent_evidence_id: UuidString | None = None


class FlashEvidenceItem(ContractModel):
    read_receipt_id: UuidString
    claim: str = Field(min_length=1, max_length=4000)


class FlashEvidenceCommitRequest(ToolRequest):
    items: list[FlashEvidenceItem] = Field(min_length=1, max_length=20)


class EvidenceCommitManyItem(ContractModel):
    origin_ref: FileResourceRef
    locator: Locator
    read_receipt_id: UuidString
    claim: str = Field(min_length=1, max_length=4000)


class EvidenceCommitManyRequest(RevisionedToolRequest):
    items: list[EvidenceCommitManyItem] = Field(min_length=1, max_length=20)


class EvidenceListRequest(ToolRequest):
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None
    version_state: str | None = None
    include_content: bool = False


class EvidenceVerifyRequest(RevisionedToolRequest):
    evidence_ids: list[UuidString] = Field(min_length=1, max_length=100)


class EntriesResult(ContractModel):
    entries: list[dict[str, Any]]
    scan_complete: bool | None = None
    next_cursor: str | None = None
    workspace_revision: Revision | None = None


class SourceStatResult(ContractModel):
    entry: dict[str, Any]
    workspace_revision: Revision | None = None


class SourceDirectoryStatsResult(ContractModel):
    query_id: UuidString
    source_id: UuidString
    path: str
    recursive: bool
    suffixes: list[str]
    count_scope: Literal["catalog_snapshot"]
    total_files: int = Field(ge=0)
    status_counts: dict[str, int]
    restricted_files: int = Field(ge=0)
    scan_generation: int = Field(ge=0)
    source_status: str
    scan_complete: bool
    directory_status: Literal["catalogued", "empty_or_unindexed"] = "catalogued"
    entries: list[dict[str, Any]]
    page_complete: bool
    next_cursor: str | None


class SourceInventoryResult(SourceDirectoryStatsResult):
    directory_scope: DirectoryScope
    workspace_revision: Revision


class CandidateSearchResult(ContractModel):
    candidates: list[dict[str, Any]]
    workspace_revision: Revision | None = None


class RetrievalSearchResult(CandidateSearchResult):
    generation: str
    score_kind: Literal["fts5_bm25", "bm25s", "cosine_max"]
    coverage: Coverage


class IndexStatusResult(IndexStatus):
    pass


class WorkspaceAddResult(ContractModel):
    added: list[dict[str, Any]]
    unchanged: list[dict[str, Any]]
    workspace_revision: Revision


class WorkspaceRemoveResult(ContractModel):
    removed: list[dict[str, Any]]
    unchanged: list[dict[str, Any]]
    workspace_revision: Revision


class WorkspaceRefreshResult(ContractModel):
    item: dict[str, Any]
    workspace_revision: Revision


class WorkspaceListResult(ContractModel):
    next_cursor: str | None = None
    items: list[dict[str, Any]]
    directory_scopes: list[DirectoryScope] = Field(default_factory=list)


class WorkspaceStatusResult(ContractModel):
    budget: dict[str, Any]
    workspace_revision: Revision
    active_file_count: int = Field(ge=0)
    remaining_file_capacity: int = Field(ge=0)
    active_session_count: int = Field(ge=0)
    remaining_session_capacity: int = Field(ge=0)


class WorkspaceReadResult(ContractModel):
    item_id: UuidString
    resource_ref: ResourceRef | None = None
    segments: list[dict[str, Any]]
    receipt_id: UuidString
    actual_locator: Locator
    version: Sha256 | None = None
    checkpoint_id: UuidString | None = None
    eof: bool | None = None
    text: str = ""
    truncated: bool = False
    next_cursor: str | None = None


class WorkspaceReadManyResult(ContractModel):
    reads: list[WorkspaceReadResult]


class WorkspaceRgResult(ContractModel):
    query: str | None = None
    hits: list[dict[str, Any]]
    receipts: list[UuidString]
    searched_items: list[UuidString]
    skipped_items: list[dict[str, Any]]
    incomplete: bool = False


class WorkspaceSearchResult(WorkspaceRgResult):
    next_cursor: str | None = None
    truncated: bool = False


class FlashIncompleteSource(ContractModel):
    source_id: UuidString
    display_name: str
    reason: Literal["deadline", "indexes_unavailable"]


class FlashSearchResult(WorkspaceRgResult):
    method: Literal["dense", "sparse", "mixed"]
    fallback_reason: str | None = None
    incomplete_sources: list[FlashIncompleteSource] = Field(default_factory=list)
    truncated: bool = False
    read_budget_exhausted: bool = False


class SessionListResult(ContractModel):
    next_cursor: str | None = None
    sessions: list[dict[str, Any]]


class SessionGetResult(ContractModel):
    session_id: UuidString
    section: str
    content: dict[str, Any] | list[dict[str, Any]]
    next_cursor: str | None = None


class SessionCheckpointResult(ContractModel):
    checkpoint_id: UuidString
    through_seq: int = Field(ge=0)
    core_hash: Sha256


class SessionResumeResult(ContractModel):
    handoff_id: UuidString
    context: dict[str, Any]


class AsyncOperationResult(ContractModel):
    operation_id: UuidString


class TaskUpdateResult(ContractModel):
    task_state: dict[str, Any]
    session_revision: Revision


class EvidenceCommitResult(ContractModel):
    evidence: dict[str, Any]


class EvidenceCommitManyResult(ContractModel):
    evidence: list[dict[str, Any]]


class EvidenceListResult(ContractModel):
    evidence: list[dict[str, Any]]
    next_cursor: str | None = None


class EvidenceVerifyResult(ContractModel):
    results: list[dict[str, Any]]


class ToolSpec(ContractModel):
    name: str
    implemented: bool = False
    execution_binding: str | None = None
    mcp_name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    required_scopes: list[str]
    conditional_scopes: dict[str, str] = Field(default_factory=dict)
    mutation: bool
    budget_category: list[Literal["tool", "retrieval", "read"]]
    timeout_ms: int = Field(ge=1)
    retry_policy: RetryPolicy = RetryPolicy.SAME_REQUEST_ID_ONLY


class ToolRegistry:
    """Single schema registry consumed later by REST and MCP adapters."""

    _specs: ClassVar[dict[str, ToolSpec]] = {}
    request_models: ClassVar[dict[str, type[BaseModel]]] = {}
    output_models: ClassVar[dict[str, type[BaseModel]]] = {}

    @classmethod
    def implemented(cls) -> tuple[ToolSpec, ...]:
        return tuple(s for s in cls.all() if s.implemented)

    @classmethod
    def register(
        cls,
        name: str,
        request_model: type[BaseModel],
        output_model: type[BaseModel],
        scopes: list[str],
        *,
        mutation: bool = False,
        budget: list[Literal["tool", "retrieval", "read"]] | None = None,
        conditional_scopes: dict[str, str] | None = None,
        timeout_ms: int = 15_000,
    ) -> None:
        mcp_name = name.replace(".", "_")
        if mcp_name in {item.mcp_name for item in cls._specs.values()}:
            raise ValueError(f"MCP tool name collision: {mcp_name}")
        cls.request_models[name] = request_model
        cls.output_models[name] = output_model
        cls._specs[name] = ToolSpec(
            name=name,
            mcp_name=mcp_name,
            input_schema=request_model.model_json_schema(),
            # Pydantic accepts a runtime model class as a generic parameter; mypy
            # intentionally cannot treat this registry value as a static type alias.
            output_schema=Envelope[output_model].model_json_schema(),  # type: ignore[valid-type]
            required_scopes=scopes,
            conditional_scopes=conditional_scopes or {},
            mutation=mutation,
            budget_category=["tool"] if budget is None else budget,
            timeout_ms=timeout_ms,
        )

    @classmethod
    def all(cls) -> tuple[ToolSpec, ...]:
        return tuple(cls._specs[name] for name in sorted(cls._specs))


def _build_registry() -> None:
    discovery = ["discovery:read"]
    metadata = ["metadata:read"]
    content = ["content:read"]
    workspace_write = ["workspace:write"]

    file_discovery_tools: tuple[tuple[str, type[BaseModel], type[BaseModel]], ...] = (
        ("source.tree", SourceTreeRequest, EntriesResult),
        ("source.list", SourceListRequest, EntriesResult),
        ("source.search_name", SourceSearchRequest, CandidateSearchResult),
        ("source.search_path", SourceSearchRequest, CandidateSearchResult),
        ("source.sparse_search", SourceContentSearchRequest, RetrievalSearchResult),
        ("source.dense_search", SourceContentSearchRequest, RetrievalSearchResult),
    )
    for name, request_model, output_model in file_discovery_tools:
        ToolRegistry.register(
            name,
            request_model,
            output_model,
            [*discovery, *workspace_write],
            mutation=True,
            budget=["tool", "retrieval"],
        )

    session_discovery_tools: tuple[tuple[str, type[BaseModel], type[BaseModel]], ...] = (
        ("session.list", SessionListRequest, SessionListResult),
        ("session.search", SessionSearchRequest, CandidateSearchResult),
    )
    for name, request_model, output_model in session_discovery_tools:
        ToolRegistry.register(
            name,
            request_model,
            output_model,
            discovery,
            budget=["tool", "retrieval"],
        )

    metadata_tools: tuple[tuple[str, type[BaseModel], type[BaseModel]], ...] = (
        ("source.index_status", SourceIndexStatusRequest, IndexStatusResult),
        ("workspace.list", WorkspaceListRequest, WorkspaceListResult),
        ("workspace.tree", WorkspaceTreeRequest, EntriesResult),
        ("workspace.status", WorkspaceStatusRequest, WorkspaceStatusResult),
    )
    for name, request_model, output_model in metadata_tools:
        ToolRegistry.register(name, request_model, output_model, metadata)
    ToolRegistry.register(
        "source.inventory",
        SourceInventoryRequest,
        SourceInventoryResult,
        [*metadata, *discovery, *workspace_write],
        mutation=True,
    )
    ToolRegistry.register(
        "source.directory_stats", SourceInventoryRequest, SourceDirectoryStatsResult, metadata
    )
    ToolRegistry.register(
        "workspace.scope",
        WorkspaceDirectoryScopeRequest,
        SourceInventoryResult,
        [*metadata, *workspace_write],
        mutation=True,
    )
    ToolRegistry.register(
        "source.stat",
        SourceStatRequest,
        SourceStatResult,
        [*metadata, *workspace_write],
        mutation=True,
    )

    content_tools: tuple[tuple[str, type[BaseModel], type[BaseModel]], ...] = (
        ("workspace.read", WorkspaceReadRequest, WorkspaceReadResult),
        ("workspace.read_many", WorkspaceReadManyRequest, WorkspaceReadManyResult),
        ("workspace.rg", WorkspaceRgRequest, WorkspaceRgResult),
        ("workspace.search", WorkspaceSearchRequest, WorkspaceSearchResult),
    )
    for name, request_model, output_model in content_tools:
        ToolRegistry.register(name, request_model, output_model, content, budget=["tool", "read"])

    ToolRegistry.register(
        FLASH_SEARCH,
        FlashSearchRequest,
        FlashSearchResult,
        [*content, *workspace_write],
        mutation=True,
        budget=["tool", "retrieval", "read"],
    )

    ToolRegistry.register(
        "session.get",
        SessionGetRequest,
        SessionGetResult,
        metadata,
        budget=["tool", "read"],
        conditional_scopes={"section!=metadata": "content:read"},
    )
    ToolRegistry.register(
        "evidence.list",
        EvidenceListRequest,
        EvidenceListResult,
        metadata,
        budget=["tool", "read"],
        conditional_scopes={"include_content=true": "content:read"},
    )

    workspace_tools: tuple[tuple[str, type[BaseModel], type[BaseModel]], ...] = (
        ("workspace.add", WorkspaceAddRequest, WorkspaceAddResult),
        ("workspace.remove", WorkspaceRemoveRequest, WorkspaceRemoveResult),
        ("workspace.refresh", WorkspaceRefreshRequest, WorkspaceRefreshResult),
        ("session.attach", SessionAttachRequest, WorkspaceAddResult),
    )
    for name, request_model, output_model in workspace_tools:
        ToolRegistry.register(name, request_model, output_model, workspace_write, mutation=True)

    ToolRegistry.register(
        "task.update",
        TaskUpdateRequest,
        TaskUpdateResult,
        ["task:write"],
        mutation=True,
    )
    ToolRegistry.register(
        "evidence.commit",
        EvidenceCommitRequest,
        EvidenceCommitResult,
        ["evidence:write"],
        mutation=True,
    )
    ToolRegistry.register(
        "evidence.commit_many",
        EvidenceCommitManyRequest,
        EvidenceCommitManyResult,
        ["evidence:write"],
        mutation=True,
    )
    ToolRegistry.register(
        "evidence.verify",
        EvidenceVerifyRequest,
        EvidenceVerifyResult,
        ["evidence:write"],
        mutation=True,
    )
    ToolRegistry.register(
        "session.checkpoint",
        SessionCheckpointRequest,
        SessionCheckpointResult,
        ["session:checkpoint"],
        mutation=True,
    )
    ToolRegistry.register(
        "session.resume",
        SessionResumeRequest,
        SessionResumeResult,
        ["session:context"],
        budget=["tool", "read"],
    )
    ToolRegistry.register(
        "session.fork",
        SessionForkRequest,
        AsyncOperationResult,
        ["human_control"],
        mutation=True,
        budget=[],
    )


_build_registry()


# The binding is the single implemented-tool allowlist consumed by every adapter.
EXECUTION_BINDINGS = {
    "source.inventory": "database:_tool_source_inventory",
    "source.directory_stats": "database:_tool_source_directory_stats",
    "workspace.scope": "database:_tool_workspace_scope",
    "source.tree": "database:_tool_source_tree",
    "source.list": "database:_tool_source_list",
    "source.stat": "database:_tool_source_stat",
    "source.search_name": "database:_tool_source_search",
    "source.search_path": "database:_tool_source_search",
    "workspace.add": "history",
    "session.attach": "history",
    "session.list": "history",
    "session.search": "history",
    "session.fork": "history",
    "workspace.remove": "database:_tool_workspace_remove",
    "workspace.list": "database:_tool_workspace_list",
    "workspace.tree": "database:_tool_workspace_tree",
    "workspace.status": "database:_tool_workspace_status",
    FLASH_SEARCH: "content",
    **dict.fromkeys(("workspace.read", "workspace.read_many", "workspace.rg"), "content"),
    "workspace.search": "history",
    **dict.fromkeys(
        (
            "workspace.refresh",
            "evidence.commit",
            "evidence.commit_many",
            "evidence.verify",
            "evidence.list",
            "task.update",
            "session.checkpoint",
        ),
        "evidence",
    ),
    **dict.fromkeys(("session.resume", "session.get"), "context"),
    **dict.fromkeys(
        ("source.index_status", "source.sparse_search", "source.dense_search"), "retrieval"
    ),
}
for _name, _binding in EXECUTION_BINDINGS.items():
    ToolRegistry._specs[_name].implemented = True
    ToolRegistry._specs[_name].execution_binding = _binding
