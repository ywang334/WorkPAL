"""Float32 exact search. Every operation binds both generation and embedding spec."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError
from lychee_rag.retrieval.embedding import Matrix


@dataclass(frozen=True)
class VectorRecord:
    file_id: str
    version: str
    chunk_id: int
    vector: Matrix
    start: int = 0
    end: int = 0
    start_line: int = 1
    end_line: int = 1
    context_start_line: int | None = None
    context_end_line: int | None = None


@dataclass(frozen=True)
class VectorHit:
    file_id: str
    version: str
    chunk_id: int
    score: float


class VectorIndex(Protocol):
    async def upsert(
        self, generation_id: str, spec_hash: str, records: list[VectorRecord]
    ) -> None: ...
    async def delete_file(self, generation_id: str, spec_hash: str, file_id: str) -> None: ...
    async def search(
        self,
        generation_id: str,
        spec_hash: str,
        vector: Matrix,
        allowed_file_versions: set[tuple[str, str]],
        limit: int,
    ) -> list[VectorHit]: ...
    async def search_files_max(
        self,
        generation_id: str,
        spec_hash: str,
        vector: Matrix,
        allowed_file_versions: set[tuple[str, str]],
        top_k: int,
    ) -> list[VectorHit]: ...


class ExactVectorIndex:
    def __init__(
        self, generation_id: str, spec_hash: str, records: Sequence[VectorRecord] | None = None
    ) -> None:
        self.generation_id, self.spec_hash = generation_id, spec_hash
        self.records = {(r.file_id, r.version, r.chunk_id): r for r in records or []}

    def _check(self, generation_id: str, spec_hash: str) -> None:
        if (generation_id, spec_hash) != (self.generation_id, self.spec_hash):
            raise DomainError(ErrorCode.INDEX_NOT_READY, "Index specification does not match.")

    async def upsert(self, generation_id: str, spec_hash: str, records: list[VectorRecord]) -> None:
        self._check(generation_id, spec_hash)
        for r in records:
            self.records[(r.file_id, r.version, r.chunk_id)] = r

    async def delete_file(self, generation_id: str, spec_hash: str, file_id: str) -> None:
        self._check(generation_id, spec_hash)
        self.records = {k: r for k, r in self.records.items() if r.file_id != file_id}

    def _hits(self, vector: Matrix, allowed: set[tuple[str, str]]) -> list[VectorHit]:
        records = [r for r in self.records.values() if (r.file_id, r.version) in allowed]
        hits: list[VectorHit] = []
        for offset in range(0, len(records), 1024):
            batch = records[offset : offset + 1024]
            scores = np.stack([r.vector for r in batch]) @ vector
            hits.extend(
                VectorHit(r.file_id, r.version, r.chunk_id, float(s))
                for r, s in zip(batch, scores, strict=True)
            )
        return hits

    async def search(
        self,
        generation_id: str,
        spec_hash: str,
        vector: Matrix,
        allowed_file_versions: set[tuple[str, str]],
        limit: int,
    ) -> list[VectorHit]:
        self._check(generation_id, spec_hash)
        return sorted(
            self._hits(vector, allowed_file_versions),
            key=lambda h: (-h.score, h.file_id, h.chunk_id),
        )[:limit]

    async def search_files_max(
        self,
        generation_id: str,
        spec_hash: str,
        vector: Matrix,
        allowed_file_versions: set[tuple[str, str]],
        top_k: int,
    ) -> list[VectorHit]:
        self._check(generation_id, spec_hash)
        best: dict[str, VectorHit] = {}
        for hit in self._hits(vector, allowed_file_versions):
            if hit.file_id not in best or hit.score > best[hit.file_id].score:
                best[hit.file_id] = hit
        return sorted(best.values(), key=lambda h: (-h.score, h.file_id))[:top_k]
