"""M4 public retrieval and index operation contracts."""

from typing import Literal

from pydantic import Field

from lychee_rag.contracts.base import ContractModel, UuidString


class Coverage(ContractModel):
    catalog_generation: int
    index_generation: str | None = None
    eligible: int = 0
    indexed: int = 0
    failed: int = 0
    pending: int = 0
    excluded: int = 0
    stale_filtered: int = 0
    coverage: float | None = None
    freshness: Literal["catalog_snapshot"] = "catalog_snapshot"


class IndexState(Coverage):
    status: str
    generation: str | None = None
    last_error_code: str | None = None
    spec_hash: str | None = None
    latest_job: dict[str, object] | None = None


class IndexStatus(ContractModel):
    scan: dict[str, object]
    sparse: IndexState
    dense: IndexState


class ReindexRequest(ContractModel):
    request_id: UuidString
    kinds: list[Literal["sparse", "dense"]] = Field(
        default=["sparse", "dense"], min_length=1, max_length=2
    )
    force: bool = False
    allow_partial: bool = False


class ScanRequest(ContractModel):
    request_id: UuidString
    rebuild: bool = True


class IndexOperation(ContractModel):
    operation_id: UuidString
    status: str
    phase: str | None = None
    progress: list[dict[str, object]] = Field(default_factory=list)
    result: dict[str, object] | None = None
    error: dict[str, object] | None = None
