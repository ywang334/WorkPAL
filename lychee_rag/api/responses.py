"""Envelope construction and stable HTTP mapping for domain errors."""

from __future__ import annotations

from time import perf_counter
from typing import Any
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse

from lychee_rag.contracts.base import Envelope, ErrorCode, ErrorDetail, ResponseMeta
from lychee_rag.domain.errors import DomainError

ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.RUN_NOT_ACTIVE: 409,
    ErrorCode.RUN_BUSY: 409,
    ErrorCode.INVALID_STATE: 409,
    ErrorCode.INDEX_NOT_READY: 409,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.PERMISSION_DENIED: 403,
    ErrorCode.PATH_OUTSIDE_SOURCE: 403,
    ErrorCode.NOT_ADMITTED: 403,
    ErrorCode.RESOURCE_NOT_FOUND: 404,
    ErrorCode.REVISION_CONFLICT: 409,
    ErrorCode.STALE_RESOURCE: 409,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.REQUEST_IN_PROGRESS: 409,
    ErrorCode.CURSOR_EXPIRED: 409,
    ErrorCode.CURSOR_INVALID: 400,
    ErrorCode.INVALID_PATTERN: 400,
    ErrorCode.RESOURCE_MISSING: 410,
    ErrorCode.HISTORICAL_CONTENT_UNAVAILABLE: 410,
    ErrorCode.INVALID_ARGUMENT: 422,
    ErrorCode.UNSUPPORTED_FORMAT: 422,
    ErrorCode.RANGE_INVALID: 422,
    ErrorCode.CAPACITY_EXCEEDED: 422,
    ErrorCode.LIMIT_BELOW_USAGE: 422,
    ErrorCode.QUOTE_NOT_COVERED: 422,
    ErrorCode.READ_BUDGET_EXCEEDED: 429,
    ErrorCode.TOOL_BUDGET_EXCEEDED: 429,
    ErrorCode.RETRIEVAL_BUDGET_EXCEEDED: 429,
    ErrorCode.STORAGE_BUSY: 503,
    ErrorCode.BACKEND_UNAVAILABLE: 503,
    ErrorCode.TOOL_TIMEOUT: 504,
}


def request_id_or_new(value: str | None = None) -> str:
    return value or str(uuid4())


def success_envelope(
    data: Any,
    *,
    request_id: str,
    started_at: float | None = None,
    returned_chars: int = 0,
    charged_chars: int = 0,
    replayed: bool = False,
    revisions: dict[str, int] | None = None,
    revision_session_id: str | None = None,
    through_seq: int = 0,
) -> dict[str, Any]:
    duration_ms = 0 if started_at is None else max(0, int((perf_counter() - started_at) * 1000))
    meta: dict[str, Any] = {
        "request_id": request_id,
        "duration_ms": duration_ms,
        "returned_chars": returned_chars,
        "charged_chars": charged_chars,
        "replayed": replayed,
        "through_seq": through_seq,
    }
    if revisions is not None:
        meta["revisions"] = revisions
        if revision_session_id is not None:
            meta["revision_refs"] = {
                scope: {"session_id": revision_session_id, "scope": scope, "revision": revision}
                for scope, revision in revisions.items()
            }
    return Envelope[dict[str, Any]](
        ok=True,
        data=data,
        meta=ResponseMeta.model_validate(meta),
        error=None,
    ).model_dump(mode="json")


async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
    details = dict(exc.details)
    request_id = str(details.pop("request_id", str(uuid4())))
    payload = Envelope[dict[str, Any]](
        ok=False,
        data=None,
        meta=ResponseMeta(request_id=request_id, duration_ms=0),
        error=ErrorDetail(
            code=exc.code,
            message=exc.message,
            retryable=exc.retryable,
            details=details,
        ),
    )
    return JSONResponse(
        status_code=ERROR_HTTP_STATUS.get(exc.code, 500),
        content=payload.model_dump(mode="json"),
    )
