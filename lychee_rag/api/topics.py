"""Authenticated Human browsing endpoints; no Agent tool or workspace mutation."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Query
from pydantic import Field

from lychee_rag.api.responses import success_envelope
from lychee_rag.api.routes import Service
from lychee_rag.contracts.api import RequestBody
from lychee_rag.contracts.base import Envelope
from lychee_rag.retrieval.topic_plan import MAX_TOPICS, Granularity

router = APIRouter(prefix="/human/sources")
session_router = APIRouter(prefix="/human/sessions")


class TopicBuildRequest(RequestBody):
    paths: list[str] = Field(default_factory=list, max_length=20)
    model_id: str | None = Field(default=None, min_length=1, max_length=100)
    topics: int | None = Field(default=None, ge=2, le=MAX_TOPICS)
    granularity: Granularity = "balanced"
    naming: bool = True
    continue_assignment: bool = False
    review_file_id: str | None = Field(default=None, min_length=1, max_length=100)


class ResearchTopicBuildRequest(RequestBody):
    default_source_id: str | None = None
    topics: int | None = Field(default=None, ge=2, le=MAX_TOPICS)
    granularity: Granularity = "balanced"
    naming: bool = True
    continue_assignment: bool = False
    review_file_id: str | None = Field(default=None, min_length=1, max_length=100)


@router.get("/{source_id}/topics", response_model=Envelope[dict[str, Any]])
def get_topics(
    source_id: str, service: Service, paths: Annotated[list[str] | None, Query()] = None,
    progress_only: bool = False,
) -> dict[str, Any]:
    return success_envelope(
        service.topics.get(source_id, paths or [], progress_only=progress_only),
        request_id=str(uuid4()),
    )


@router.post("/{source_id}/topics", response_model=Envelope[dict[str, Any]])
def build_topics(source_id: str, body: TopicBuildRequest, service: Service) -> dict[str, Any]:
    return success_envelope(
        service.topics.build(
            source_id, body.paths, body.topics, body.granularity, body.naming,
            continue_assignment=body.continue_assignment,
            review_file_id=body.review_file_id,
            model_id=body.model_id,
        ),
        request_id=body.request_id,
    )


@session_router.get("/{session_id}/topics", response_model=Envelope[dict[str, Any]])
def get_research_topics(
    session_id: str, service: Service, default_source_id: str | None = None
) -> dict[str, Any]:
    return success_envelope(
        service.topics.get_research(session_id, default_source_id), request_id=str(uuid4())
    )


@session_router.post("/{session_id}/topics", response_model=Envelope[dict[str, Any]])
def build_research_topics(
    session_id: str, body: ResearchTopicBuildRequest, service: Service
) -> dict[str, Any]:
    return success_envelope(
        service.topics.build(
            "", [], body.topics, body.granularity, body.naming,
            session_id=session_id, default_source_id=body.default_source_id,
            continue_assignment=body.continue_assignment,
            review_file_id=body.review_file_id,
        ),
        request_id=body.request_id,
    )
