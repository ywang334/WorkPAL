"""Shared validation and response primitives for every LycheeRAG transport."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
    model_validator,
)

from lychee_rag.constants import MAX_SAFE_INTEGER, SCHEMA_VERSION

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"

UuidString = Annotated[str, Field(pattern=UUID_PATTERN)]
Sha256 = Annotated[str, Field(pattern=SHA256_PATTERN)]
Revision = Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]
Sequence = Annotated[int, Field(ge=1, le=MAX_SAFE_INTEGER)]
Epoch = Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


UtcTimestamp = Annotated[
    datetime, PlainSerializer(_utc_timestamp, return_type=str, when_used="json")
]


class ContractModel(BaseModel):
    """Strict base class used by persisted and public contract models."""

    model_config = ConfigDict(extra="forbid", use_enum_values=False, validate_default=True)

    @field_validator("*", mode="after", check_fields=False)
    @classmethod
    def validate_datetime_fields(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("timestamp must include a timezone")
            return value.astimezone(UTC)
        return value


class TimestampedModel(ContractModel):
    created_at: UtcTimestamp


class ErrorCode(StrEnum):
    UNAUTHENTICATED = "UNAUTHENTICATED"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    INVALID_PATTERN = "INVALID_PATTERN"
    CURSOR_INVALID = "CURSOR_INVALID"
    CURSOR_EXPIRED = "CURSOR_EXPIRED"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
    NOT_ADMITTED = "NOT_ADMITTED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    PATH_OUTSIDE_SOURCE = "PATH_OUTSIDE_SOURCE"
    CAPACITY_EXCEEDED = "CAPACITY_EXCEEDED"
    LIMIT_BELOW_USAGE = "LIMIT_BELOW_USAGE"
    READ_BUDGET_EXCEEDED = "READ_BUDGET_EXCEEDED"
    TOOL_BUDGET_EXCEEDED = "TOOL_BUDGET_EXCEEDED"
    RETRIEVAL_BUDGET_EXCEEDED = "RETRIEVAL_BUDGET_EXCEEDED"
    STALE_RESOURCE = "STALE_RESOURCE"
    RESOURCE_MISSING = "RESOURCE_MISSING"
    HISTORICAL_CONTENT_UNAVAILABLE = "HISTORICAL_CONTENT_UNAVAILABLE"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    RANGE_INVALID = "RANGE_INVALID"
    QUOTE_NOT_COVERED = "QUOTE_NOT_COVERED"
    LINEAGE_TOO_DEEP = "LINEAGE_TOO_DEEP"
    INDEX_NOT_READY = "INDEX_NOT_READY"
    REVISION_CONFLICT = "REVISION_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    REQUEST_IN_PROGRESS = "REQUEST_IN_PROGRESS"
    RUN_NOT_ACTIVE = "RUN_NOT_ACTIVE"
    RUN_BUSY = "RUN_BUSY"
    INVALID_STATE = "INVALID_STATE"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
    STORAGE_BUSY = "STORAGE_BUSY"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ErrorDetail(ContractModel):
    code: ErrorCode
    message: str = Field(min_length=1)
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class RevisionSet(ContractModel):
    session: Revision
    workspace: Revision


class RevisionRef(ContractModel):
    """Copyable optimistic-concurrency precondition, not an access credential."""

    session_id: UuidString
    scope: Literal["session", "workspace"]
    revision: Annotated[int, Field(strict=True, ge=0, le=MAX_SAFE_INTEGER)]


class SessionRevisionRef(RevisionRef):
    scope: Literal["session"]


class WorkspaceRevisionRef(RevisionRef):
    scope: Literal["workspace"]


class RevisionRefs(ContractModel):
    session: SessionRevisionRef
    workspace: WorkspaceRevisionRef


class ResponseMeta(ContractModel):
    request_id: UuidString
    duration_ms: int = Field(ge=0)
    returned_chars: int = Field(default=0, ge=0)
    charged_chars: int = Field(default=0, ge=0)
    truncated: bool = False
    incomplete: bool = False
    stop_reason: str | None = None
    next_cursor: str | None = None
    coverage: float | None = Field(default=None, ge=0, le=1)
    budget_remaining: dict[str, int] = Field(default_factory=dict)
    revisions: RevisionSet | None = None
    revision_refs: RevisionRefs | None = None
    through_seq: int = Field(default=0, ge=0, le=MAX_SAFE_INTEGER)
    replayed: bool = False
    operation_id: UuidString | None = None


DataT = TypeVar("DataT")


class Envelope(ContractModel, Generic[DataT]):
    schema_version: int = Field(default=SCHEMA_VERSION, ge=1)
    ok: bool
    data: DataT | None
    meta: ResponseMeta
    error: ErrorDetail | None

    @model_validator(mode="after")
    def require_consistent_status(self) -> Envelope[DataT]:
        if self.ok and self.error is not None:
            raise ValueError("successful envelopes cannot contain an error")
        if not self.ok and self.error is None:
            raise ValueError("failed envelopes require an error")
        return self


class HealthData(ContractModel):
    status: str
    schema_version: int = SCHEMA_VERSION
    version: str


HealthResponse = Envelope[HealthData]
