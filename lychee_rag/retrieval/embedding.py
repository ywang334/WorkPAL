"""Versioned local embedding protocol; model dependencies live in a separate process."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
import numpy as np
from numpy.typing import NDArray
from pydantic import Field

from lychee_rag.contracts.base import ContractModel, ErrorCode
from lychee_rag.domain.errors import DomainError

Matrix = NDArray[np.float32]


class EmbeddingSpec(ContractModel):
    model_id: str
    revision: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    dimension: int = Field(gt=0)
    tokenizer: str
    query_instruction: str
    document_instruction: str
    normalize: bool = True
    max_tokens: int = Field(default=512, gt=0)
    special_tokens: int = Field(ge=0)
    chunk_tokens: int = Field(default=512, gt=0)
    overlap_tokens: int = Field(default=64, ge=0)
    chunking_version: str = "offsets-recount-v1"
    parser_version: str = "utf8-bom-crlf-v1"

    @property
    def spec_hash(self) -> str:
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()
        return "sha256:" + hashlib.sha256(raw).hexdigest()


def validate_vectors(values: Any, count: int, spec: EmbeddingSpec) -> Matrix:
    matrix = np.asarray(values, dtype=np.float32)
    if count == 0 and matrix.size == 0:
        return np.empty((0, spec.dimension), dtype=np.float32)
    if matrix.shape != (count, spec.dimension) or not np.isfinite(matrix).all():
        raise DomainError(ErrorCode.BACKEND_UNAVAILABLE, "Invalid embedding shape or values.")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or (norms <= 0).any():
        raise DomainError(ErrorCode.BACKEND_UNAVAILABLE, "Embedding contains zero vectors.")
    if spec.normalize:
        matrix = matrix / norms
    return np.asarray(matrix, dtype=np.float32)


class EmbeddingProvider(Protocol):
    def describe(self) -> EmbeddingSpec: ...
    async def prepare(self) -> EmbeddingSpec: ...
    async def chunks(self, text: str) -> list[dict[str, Any]]: ...
    async def encode_queries(self, texts: list[str]) -> Matrix: ...
    async def encode_documents(self, texts: list[str]) -> Matrix: ...


class LocalEmbeddingProvider:
    def __init__(self, url: str, *, index_timeout_seconds: float = 12) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Embedding service must be a local HTTP endpoint.")
        self.url = url.rstrip("/")
        self.index_timeout_seconds = index_timeout_seconds
        self.spec: EmbeddingSpec | None = None

    def describe(self) -> EmbeddingSpec:
        if self.spec is None:
            raise DomainError(ErrorCode.INDEX_NOT_READY, "Embedding provider is not prepared.")
        return self.spec

    async def _call(
        self, path: str, body: dict[str, Any] | None = None, *, timeout_seconds: float = 12
    ) -> Any:
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds, trust_env=False) as client:
                response = await (
                    client.get(self.url + path)
                    if body is None
                    else client.post(self.url + path, json=body)
                )
                response.raise_for_status()
                return response.json()
        except httpx.TimeoutException as exc:
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "Embedding service timed out.") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise DomainError(
                ErrorCode.BACKEND_UNAVAILABLE, "Local embedding service is unavailable or invalid."
            ) from exc

    async def prepare(self) -> EmbeddingSpec:
        try:
            self.spec = EmbeddingSpec.model_validate(await self._call("/spec"))
        except ValueError as exc:
            raise DomainError(
                ErrorCode.BACKEND_UNAVAILABLE, "Invalid embedding specification."
            ) from exc
        return self.spec

    async def chunks(self, text: str) -> list[dict[str, Any]]:
        result = await self._call(
            "/chunks",
            {"text": text, "spec_hash": self.describe().spec_hash},
            timeout_seconds=self.index_timeout_seconds,
        )
        return list(result["chunks"])

    async def _encode(self, texts: list[str], kind: str) -> Matrix:
        spec = self.describe()
        if not texts:
            return validate_vectors([], 0, spec)
        result = await self._call(
            "/encode",
            {
                "texts": texts,
                "kind": kind,
                "spec_hash": spec.spec_hash,
            },
            timeout_seconds=self.index_timeout_seconds if kind == "document" else 12,
        )
        if result.get("spec_hash") != spec.spec_hash:
            raise DomainError(ErrorCode.INDEX_NOT_READY, "Embedding specification changed.")
        return validate_vectors(result["vectors"], len(texts), spec)

    async def encode_queries(self, texts: list[str]) -> Matrix:
        return await self._encode(texts, "query")

    async def encode_documents(self, texts: list[str]) -> Matrix:
        return await self._encode(texts, "document")
