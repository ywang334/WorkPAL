"""M1 REST routes backed by the shared application service."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from time import monotonic, perf_counter
from typing import Annotated, Any, Literal, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from lychee_rag.api.responses import success_envelope
from lychee_rag.application import LycheeService
from lychee_rag.contracts.api import (
    BudgetPatch,
    CandidateListData,
    DirectoryAdmissionPreview,
    DirectoryAdmissionRequest,
    DirectoryAdmissionResult,
    DirectoryScopeRemoveRequest,
    EvidencePage,
    ForkSessionRequest,
    MessageCreate,
    MessagePage,
    ModelListData,
    ModelSelect,
    PreviewData,
    ProjectListData,
    SessionControl,
    SessionCreate,
    SessionDeletedData,
    SessionListData,
    SessionSnapshotData,
    SessionView,
    SourceListData,
    ToolCallBody,
    TreeData,
    WorkspaceData,
)
from lychee_rag.contracts.base import Envelope, ErrorCode
from lychee_rag.contracts.retrieval import IndexOperation, IndexStatus, ReindexRequest, ScanRequest
from lychee_rag.contracts.tools import (
    SourceDirectoryStatsResult,
    SourceInventoryResult,
    WorkspaceDirectoryScopeRequest,
)
from lychee_rag.domain.errors import DomainError

router = APIRouter()


def get_service(request: Request) -> LycheeService:
    return cast(LycheeService, request.app.state.lychee_service)


Service = Annotated[LycheeService, Depends(get_service)]


@router.get("/projects", response_model=Envelope[ProjectListData])
def list_projects(service: Service) -> dict[str, Any]:
    request_id = str(uuid4())
    return success_envelope({"projects": service.list_projects()}, request_id=request_id)


@router.get("/projects/{project_id}/sources", response_model=Envelope[SourceListData])
def list_sources(project_id: str, service: Service) -> dict[str, Any]:
    request_id = str(uuid4())
    return success_envelope({"sources": service.list_sources(project_id)}, request_id=request_id)


@router.get("/sources/{source_id}/tree", response_model=Envelope[TreeData])
def source_tree(
    source_id: str,
    service: Service,
    path: str = "",
    depth: int = Query(default=2, ge=0, le=5),
) -> dict[str, Any]:
    request_id = str(uuid4())
    return success_envelope(
        {
            "entries": service.source_tree(source_id, path=path, depth=depth),
            "scan_complete": True,
        },
        request_id=request_id,
    )


@router.get(
    "/sessions/{session_id}/sources/{source_id}/directory-admission",
    response_model=Envelope[DirectoryAdmissionPreview],
)
def preview_directory_admission(
    session_id: str, source_id: str, service: Service, path: str = ""
) -> dict[str, Any]:
    request_id = str(uuid4())
    data = service.preview_directory_admission(session_id, source_id, path=path)
    return success_envelope(data, request_id=request_id)


@router.post(
    "/sessions/{session_id}/sources/{source_id}/directory-admission",
    response_model=Envelope[DirectoryAdmissionResult],
)
def admit_directory(
    session_id: str, source_id: str, body: DirectoryAdmissionRequest, service: Service
) -> dict[str, Any]:
    started = perf_counter()
    data = service.admit_directory(session_id, source_id, body)
    snapshot = service.get_session_snapshot(session_id)
    return success_envelope(
        data,
        request_id=body.request_id,
        started_at=started,
        revisions={
            "session": snapshot["session"]["revision"],
            "workspace": snapshot["workspace"]["revision"],
        },
        revision_session_id=session_id,
    )


@router.get(
    "/human/sources/{source_id}/image",
    response_class=Response,
    responses={
        200: {
            "content": {
                kind: {"schema": {"type": "string", "format": "binary"}}
                for kind in ("image/jpeg", "image/png", "image/webp", "image/gif")
            }
        }
    },
)
def human_image_preview(
    source_id: str, path: str, service: Service,
    document_file_id: str | None = None, version: str | None = None,
) -> Response:
    content, media_type = service.human_image_preview(
        source_id, path, document_file_id=document_file_id, version=version
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/human/sources/{source_id}/preview", response_model=Envelope[PreviewData])
def human_preview(
    source_id: str,
    service: Service,
    file_id: str,
    start: int = Query(default=1, ge=1),
    end: int = Query(default=80, ge=1),
    max_chars: int = Query(default=12_000, ge=1, le=12_000),
    full: bool = False,
) -> dict[str, Any]:
    request_id = str(uuid4())
    data = service.human_preview(
        source_id, file_id, start=start, end=end, max_chars=max_chars, full=full
    )
    return success_envelope(data, request_id=request_id, returned_chars=len(data["text"]))


@router.get(
    "/human/sessions/{session_id}/sources/{source_id}/search",
    response_model=Envelope[CandidateListData],
)
def human_retrieval_search(
    session_id: str,
    source_id: str,
    service: Service,
    kind: Literal["sparse", "dense"],
    query: str = Query(min_length=1),
    top_k: int = Query(default=5, ge=1, le=20),
) -> dict[str, Any]:
    request_id = str(uuid4())
    return success_envelope(
        service.human_retrieval_search(session_id, source_id, kind=kind, query=query, top_k=top_k),
        request_id=request_id,
    )


@router.get("/projects/{project_id}/sessions", response_model=Envelope[SessionListData])
def list_sessions(project_id: str, service: Service, request: Request) -> dict[str, Any]:
    request_id = str(uuid4())
    sessions = service.list_sessions(project_id, request.state.lychee_owner)
    return success_envelope({"sessions": sessions}, request_id=request_id)


@router.post(
    "/projects/{project_id}/sessions",
    response_model=Envelope[SessionView],
    status_code=status.HTTP_201_CREATED,
)
def create_session(
    project_id: str, body: SessionCreate, service: Service, request: Request
) -> dict[str, Any]:
    data = service.create_session(
        project_id=project_id,
        title=body.title,
        owner_id=request.state.lychee_owner,
        request_id=body.request_id,
        budgets=body.budgets,
        backend=body.backend,
        model_id=body.model_id,
    )
    return success_envelope(data, request_id=body.request_id)


@router.get("/models", response_model=Envelope[ModelListData])
async def models(service: Service) -> dict[str, Any]:
    return success_envelope(await service.models.status(), request_id=str(uuid4()))


@router.post("/sessions/{session_id}/model", response_model=Envelope[SessionView])
def select_session_model(session_id: str, body: ModelSelect, service: Service) -> dict[str, Any]:
    data = service.select_model(session_id, body.model_id, body.request_id, body.expected_revision)
    return success_envelope(data, request_id=body.request_id)


@router.get("/sessions/{session_id}", response_model=Envelope[SessionSnapshotData])
def session_snapshot(session_id: str, service: Service) -> dict[str, Any]:
    request_id = str(uuid4())
    snapshot = service.get_session_snapshot(session_id)
    return success_envelope(
        snapshot,
        request_id=request_id,
        revisions={
            "session": snapshot["session"]["revision"],
            "workspace": snapshot["workspace"]["revision"],
        },
        through_seq=snapshot["through_seq"],
    )


@router.delete("/sessions/{session_id}", response_model=Envelope[SessionDeletedData])
def delete_session(session_id: str, body: SessionControl, service: Service) -> dict[str, Any]:
    started = perf_counter()
    data = service.delete_session(
        session_id,
        request_id=body.request_id,
        expected_revision=body.expected_revision,
    )
    return success_envelope(data, request_id=body.request_id, started_at=started)


@router.get("/sessions/{session_id}/workspace", response_model=Envelope[WorkspaceData])
def workspace(session_id: str, service: Service) -> dict[str, Any]:
    request_id = str(uuid4())
    data = service.get_workspace(session_id)
    snapshot = service.get_session_snapshot(session_id)
    return success_envelope(
        data,
        request_id=request_id,
        revisions={
            "session": snapshot["session"]["revision"],
            "workspace": data["revision"],
        },
        through_seq=snapshot["through_seq"],
    )


@router.get("/sessions/{session_id}/candidates", response_model=Envelope[CandidateListData])
def candidates(session_id: str, service: Service) -> dict[str, Any]:
    request_id = str(uuid4())
    return success_envelope(
        {"candidates": service.list_candidates(session_id)}, request_id=request_id
    )


@router.get(
    "/sessions/{session_id}/inventory/{query_id}",
    response_model=Envelope[SourceInventoryResult | SourceDirectoryStatsResult],
)
def inventory_result(session_id: str, query_id: str, service: Service) -> dict[str, Any]:
    return success_envelope(service.inventory.result(session_id, query_id), request_id=str(uuid4()))


@router.get("/sessions/{session_id}/workspace/scopes", response_model=Envelope[dict[str, Any]])
def directory_scopes(session_id: str, service: Service) -> dict[str, Any]:
    workspace = service.get_workspace(session_id)
    return success_envelope(
        {"scopes": workspace["directory_scopes"], "workspace_revision": workspace["revision"]},
        request_id=str(uuid4()),
    )


@router.post(
    "/sessions/{session_id}/workspace/scopes", response_model=Envelope[SourceInventoryResult]
)
def select_directory_scope(
    session_id: str, body: WorkspaceDirectoryScopeRequest, service: Service, request: Request
) -> dict[str, Any]:
    return call_tool(
        session_id,
        ToolCallBody(
            request_id=body.request_id,
            tool="workspace.scope",
            arguments=body.model_dump(mode="json", exclude={"request_id"}),
        ),
        service,
        request,
    )


@router.delete(
    "/sessions/{session_id}/workspace/scopes/{scope_id}",
    response_model=Envelope[dict[str, Any]],
)
def remove_directory_scope(
    session_id: str,
    scope_id: str,
    body: DirectoryScopeRemoveRequest,
    service: Service,
    request: Request,
) -> dict[str, Any]:
    with service._connection() as connection:
        row = connection.execute(
            "SELECT * FROM candidates WHERE id=? AND session_id=? "
            "AND directory_source_id IS NOT NULL",
            (scope_id, session_id),
        ).fetchone()
        if row is None or service.inventory.scope_from_candidate(row) is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "当前会话中不存在此目录检索范围。")
    return call_tool(
        session_id,
        ToolCallBody(
            request_id=body.request_id,
            tool="workspace.remove",
            arguments={
                "item_ids": [scope_id],
                "expected_revision": body.expected_revision,
                "reason": body.reason,
            },
        ),
        service,
        request,
    )


@router.post("/sessions/{session_id}/tool-calls", response_model=Envelope[dict[str, Any]])
def call_tool(
    session_id: str, body: ToolCallBody, service: Service, request: Request
) -> dict[str, Any]:
    started = perf_counter()
    context = (
        service.credentials.authenticate(request.headers["authorization"])
        if request.headers.get("authorization")
        else None
    )
    result = service.dispatch_tool(
        session_id,
        request_id=body.request_id,
        tool=body.tool,
        arguments=body.arguments,
        actor_kind="human",
        principal_id="local-human",
        call_context=context,
    )
    return success_envelope(
        result.data,
        request_id=body.request_id,
        started_at=started,
        returned_chars=result.returned_chars,
        charged_chars=result.charged_chars,
        replayed=result.replayed,
        revisions={
            "session": result.session_revision,
            "workspace": result.workspace_revision,
        },
        through_seq=result.through_seq,
        revision_session_id=session_id,
    )


@router.patch("/sessions/{session_id}/budgets", response_model=Envelope[SessionSnapshotData])
def patch_budgets(session_id: str, body: BudgetPatch, service: Service) -> dict[str, Any]:
    data = service.update_budgets(
        session_id,
        request_id=body.request_id,
        expected_revision=body.expected_revision,
        changes=body.changes,
    )
    return success_envelope(
        data,
        request_id=body.request_id,
        revisions={
            "session": data["session"]["revision"],
            "workspace": data["workspace"]["revision"],
        },
        through_seq=data["through_seq"],
    )


@router.get("/sessions/{session_id}/messages", response_model=Envelope[MessagePage])
def messages(
    session_id: str,
    service: Service,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> dict[str, Any]:
    return success_envelope(
        service.sessions.messages(session_id, after_seq, limit), request_id=str(uuid4())
    )


@router.post(
    "/sessions/{session_id}/messages", response_model=Envelope[dict[str, Any]], status_code=202
)
def send_message(session_id: str, body: MessageCreate, service: Service) -> dict[str, Any]:
    result = service.sessions.start(
        session_id,
        request_id=body.request_id,
        expected_revision=body.expected_revision,
        content=body.content,
        mode=body.mode,
    )
    service.sessions.schedule(session_id, result)
    return success_envelope(result, request_id=body.request_id)


@router.post("/sessions/{session_id}/resume", response_model=Envelope[dict[str, Any]])
def resume(session_id: str, body: SessionControl, service: Service) -> dict[str, Any]:
    service.evidence.check_versions(session_id)
    # Checking version status can advance the revision. Preserve optimistic control semantics.
    result = service.sessions.start(
        session_id,
        request_id=body.request_id,
        expected_revision=body.expected_revision,
        resume=True,
    )
    service.sessions.schedule(session_id, result)
    return success_envelope(result, request_id=body.request_id)


@router.post("/sessions/{session_id}/stop", response_model=Envelope[dict[str, Any]])
def stop(session_id: str, body: SessionControl, service: Service) -> dict[str, Any]:
    return success_envelope(
        service.sessions.stop(session_id, body.request_id, body.expected_revision),
        request_id=body.request_id,
    )


@router.get("/sessions/{session_id}/events", response_model=Envelope[dict[str, Any]])
def events(
    session_id: str,
    service: Service,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    return success_envelope(
        service.sessions.events(session_id, after_seq, limit), request_id=str(uuid4())
    )


@router.get("/sessions/{session_id}/events/stream")
async def stream_events(
    session_id: str, request: Request, service: Service, after_seq: int = Query(0, ge=0)
) -> StreamingResponse:
    try:
        cursor = int(request.headers.get("last-event-id", str(after_seq)))
    except ValueError as exc:
        raise DomainError(ErrorCode.CURSOR_INVALID, "Invalid Last-Event-ID.") from exc
    await run_in_threadpool(service.sessions.events, session_id, cursor, 1)

    async def frames() -> AsyncIterator[str]:
        current = cursor
        live_cursor = 0
        heartbeat = monotonic()
        # Flush the stream through proxies even when there are no events to replay.
        yield ": connected\n\n"
        while not await request.is_disconnected():
            try:
                page = await run_in_threadpool(service.sessions.events, session_id, current, 100)
            except DomainError:
                return
            # No notification/subscription race: the database is polled from the last committed seq.
            for event in page["events"]:
                frame = (
                    f"id: {event['seq']}\nevent: lychee.event\n"
                    f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                )
                if len(frame.encode()) > 1_000_000:
                    return
                yield frame
                current = event["seq"]
            for delta in service.runtime.live(session_id, live_cursor):
                yield f"event: lychee.delta\ndata: {json.dumps(delta, ensure_ascii=False)}\n\n"
                live_cursor = delta["live_seq"]
            if monotonic() - heartbeat >= 15:
                if not await run_in_threadpool(request.state.lychee_session_active):
                    return
                yield ": heartbeat\n\n"
                heartbeat = monotonic()
            if current >= page["through_seq"]:
                await asyncio.sleep(0.25)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/sessions/{session_id}/evidence", response_model=Envelope[EvidencePage])
def evidence(
    session_id: str,
    service: Service,
    limit: int = Query(100, ge=1, le=100),
    cursor: str | None = None,
) -> dict[str, Any]:
    return success_envelope(
        service.evidence.list_human(session_id, limit=limit, cursor=cursor), request_id=str(uuid4())
    )


@router.get(
    "/sessions/{session_id}/evidence/{evidence_id}/preview", response_model=Envelope[dict[str, Any]]
)
def evidence_preview(session_id: str, evidence_id: str, service: Service) -> dict[str, Any]:
    return success_envelope(
        service.evidence.preview(session_id, evidence_id), request_id=str(uuid4())
    )


@router.post("/sessions/{session_id}/check-versions", response_model=Envelope[dict[str, Any]])
def check_versions(session_id: str, body: SessionControl, service: Service) -> dict[str, Any]:
    service.sessions.assert_writable(session_id)
    with service._connection() as db:
        service.evidence.revision(db, session_id, body.expected_revision)
    return success_envelope(service.evidence.check_versions(session_id), request_id=body.request_id)


@router.get("/sessions/{session_id}/checkpoints", response_model=Envelope[dict[str, Any]])
def checkpoints(session_id: str, service: Service) -> dict[str, Any]:
    return success_envelope(service.sessions.checkpoints(session_id), request_id=str(uuid4()))


@router.get("/sessions/{session_id}/replay", response_model=Envelope[dict[str, Any]])
def replay(
    session_id: str,
    service: Service,
    through_seq: int | None = Query(None, ge=0),
    after_seq: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> dict[str, Any]:
    result = service.sessions.replay(session_id, through_seq)
    # The full reconstruction is available offline; HTTP pages only Human view data.
    result.pop("core_state")
    result.pop("session")
    messages = sorted(result["messages"], key=lambda m: m["completed_seq"] or 0)
    result["message_count"] = len(messages)
    messages = [m for m in messages if (m["completed_seq"] or 0) > after_seq]
    page: list[dict[str, Any]] = []
    size = 0
    for message in messages[:limit]:
        view = {k: v for k, v in message.items() if k not in {"content_blocks_json", "content_ref"}}
        size += len(json.dumps(view, ensure_ascii=False).encode())
        if page and size > 120_000:
            break
        page.append(view)
    result["messages"] = page
    result["next_after_seq"] = (
        page[-1]["completed_seq"] if page and len(messages) > len(page) else None
    )
    result["workspace_item_count"] = len(result.pop("workspace_items"))
    result["evidence_count"] = len(result.pop("evidence"))
    return success_envelope(result, request_id=str(uuid4()))


@router.get("/operations/{operation_id}", response_model=Envelope[dict[str, Any]])
def operation(operation_id: str, service: Service, request: Request) -> dict[str, Any]:
    with service._connection() as db:
        row = db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Operation was not found.")
        if row["kind"] in {"source.reindex", "source.scan"}:
            return success_envelope(
                service.indexing.operation(operation_id), request_id=str(uuid4())
            )
        if (
            row["scope_kind"] != "session"
            or service.session_owner(db, row["scope_id"]) != request.state.lychee_owner
        ):
            raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Operation was not found.")
        service.sessions.authorize_history(db, row["scope_id"])
        data = {k: row[k] for k in ("id", "kind", "status", "phase")}
        data.update(
            result=json.loads(row["result_json"]) if row["result_json"] else None,
            error=json.loads(row["error_json"]) if row["error_json"] else None,
        )
    return success_envelope(data, request_id=str(uuid4()))


# Human index management; Agent discovery uses the shared Dispatcher above.
@router.get("/sources/{source_id}/index-status", response_model=Envelope[IndexStatus])
def index_status(source_id: str, service: Service) -> dict[str, Any]:
    return success_envelope(service.indexing.status(source_id), request_id=str(uuid4()))


@router.post(
    "/sources/{source_id}/reindex", response_model=Envelope[IndexOperation], status_code=202
)
def reindex(
    source_id: str, body: ReindexRequest, service: Service, response: Response
) -> dict[str, Any]:
    data = service.indexing.submit(source_id, body)
    response.headers["Location"] = f"/api/v1/lychee/operations/{data['operation_id']}"
    return success_envelope(data, request_id=body.request_id)


@router.post("/sources/{source_id}/scan", response_model=Envelope[IndexOperation], status_code=202)
def scan_source(
    source_id: str, body: ScanRequest, service: Service, response: Response
) -> dict[str, Any]:
    data = service.indexing.submit(source_id, body)
    response.headers["Location"] = f"/api/v1/lychee/operations/{data['operation_id']}"
    return success_envelope(data, request_id=body.request_id)


@router.post("/operations/{operation_id}/cancel", response_model=Envelope[IndexOperation])
def cancel_index(operation_id: str, body: ScanRequest, service: Service) -> dict[str, Any]:
    return success_envelope(service.indexing.cancel(operation_id), request_id=body.request_id)


@router.post(
    "/sessions/{session_id}/fork", response_model=Envelope[dict[str, Any]], status_code=202
)
def fork_session(
    session_id: str, body: ForkSessionRequest, response: Response, service: Service
) -> dict[str, Any]:
    result = service.history.fork(session_id, body.model_dump(mode="json"))
    response.headers["Location"] = f"/api/v1/lychee/operations/{result['operation_id']}"
    if body.start:
        child = result["session_id"]
        with service._connection() as db:
            _, pinned = service.history.checkpoint(db, session_id, session_id, body.checkpoint_id)
            objective = json.loads(pinned["tables"]["sessions"][0]["task_state_json"]).get(
                "objective", ""
            )
        if objective:
            from uuid import NAMESPACE_URL, uuid5

            started = service.sessions.start(
                child,
                request_id=str(uuid5(NAMESPACE_URL, body.request_id + ":start")),
                expected_revision=0,
                content=objective,
            )
            service.sessions.schedule(child, started)
            result = {**result, "start_operation_id": started["operation_id"]}
    return success_envelope(result, request_id=body.request_id)
