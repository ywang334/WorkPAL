"""Public contracts shared by REST, MCP, CLI, storage, and the web client."""

from lychee_rag.contracts.base import (
    Envelope,
    ErrorCode,
    ErrorDetail,
    HealthResponse,
    ResponseMeta,
)
from lychee_rag.contracts.canonical import (
    CANONICAL_JSON_ALGORITHM,
    canonical_hash,
    canonical_json,
)
from lychee_rag.contracts.models import (
    BackendRun,
    Candidate,
    Checkpoint,
    Event,
    EvidenceRef,
    FileRef,
    FileResourceRef,
    Project,
    ResourceRef,
    Session,
    SessionRef,
    SessionResourceRef,
    Source,
    WorkspaceItem,
    WorkspaceState,
)

__all__ = [
    "CANONICAL_JSON_ALGORITHM",
    "BackendRun",
    "Candidate",
    "Checkpoint",
    "Envelope",
    "ErrorCode",
    "ErrorDetail",
    "Event",
    "EvidenceRef",
    "FileRef",
    "FileResourceRef",
    "HealthResponse",
    "Project",
    "ResourceRef",
    "ResponseMeta",
    "Session",
    "SessionRef",
    "SessionResourceRef",
    "Source",
    "WorkspaceItem",
    "WorkspaceState",
    "canonical_hash",
    "canonical_json",
]
