"""Mount the native LycheeRAG workspace in WorkPAL's authenticated HTTP service."""

import json
from contextlib import asynccontextmanager, closing
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import SecretStr

from lychee_rag.api import routes, topics
from lychee_rag.api.responses import domain_error_handler, success_envelope
from lychee_rag.application import LycheeService
from lychee_rag.config import Settings
from lychee_rag.constants import SCHEMA_VERSION, __version__
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.retrieval import ReindexRequest
from lychee_rag.domain.errors import DomainError
from lychee_rag.storage import connect_database
from lychee_rag.storage.lock import DataDirectoryLock
from packages.workpal import configuration


def lychee_settings(config):
    options = configuration()["lychee"]
    identifier = options["model_service"] or config.default_model_service
    selected = next((s for s in config.model_services if s.id == identifier), None)
    if selected is None:
        return None
    model = selected.connection
    name = model.api_model or model.model
    effort = model.extra_body.get("reasoningEffort") or model.extra_body.get("reasoning_effort")
    return Settings(
        data_dir=config.state_dir / "lychee",
        default_backend="native",
        harness_model=name,
        codex_model=name,
        harness_context_tokens=model.context_tokens,
        model_base_url=model.base_url,
        model_api_key=SecretStr(model.api_key),
        model_extra_body={"reasoning_effort": effort} if effort else {},
        # Hosted GLM may take over 90s across retrieval, evidence and answer calls.
        flash_timeout_seconds=180 if name == "glm-5.3-flash" else 90,
        embedding_url=options["embedding_url"],
        document_import_python=options.get("document_import_python") or None,
        embedding_index_timeout_seconds=120,
    )


def _expand_llm_source(service: LycheeService, source_id: str, corpus: Path) -> bool:
    """Promote the original WorkPAL source in place so existing citations keep their file IDs."""
    with service._connection(write=True) as db:
        changed = db.execute(
            "UPDATE sources SET root_path=?, path_key=?, display_name=? "
            "WHERE id=? AND root_path=? AND display_name='llm' AND access_enabled=1",
            (str(corpus), str(corpus), corpus.name, source_id, str(corpus / "llm")),
        )
        if not changed.rowcount:
            return False
        # Move deeper paths first in case both x.md and llm/x.md already exist.
        files = db.execute(
            "SELECT id FROM files WHERE source_id=? ORDER BY length(path_key) DESC",
            (source_id,),
        ).fetchall()
        db.executemany(
            "UPDATE files SET relative_path='llm/' || relative_path, path_key='llm/' || path_key "
            "WHERE id=?",
            files,
        )
        # An empty path means all material. Keep explicit selections on their original files.
        scopes = db.execute(
            "SELECT id, directory_path, discoveries_json FROM candidates "
            "WHERE directory_source_id=? AND directory_path<>''",
            (source_id,),
        ).fetchall()
        for row in scopes:
            path = "llm/" + row["directory_path"]
            discoveries = json.loads(row["discoveries_json"])
            for item in discoveries:
                if item.get("method") == "inventory" and item.get("directory_scope"):
                    item["query"] = path
                    item["directory_scope"]["directory_ref"]["relative_path"] = path
            db.execute(
                "UPDATE candidates SET directory_path=?, discoveries_json=? WHERE id=?",
                (path, json.dumps(discoveries, ensure_ascii=False), row["id"]),
            )
        db.execute(
            "UPDATE projects SET name=? WHERE name='LLM' AND id="
            "(SELECT project_id FROM sources WHERE id=?)",
            (corpus.name, source_id),
        )
    return True


def initialize_corpus(service: LycheeService, state_dir: Path):
    """Watch files at the corpus root and in every subdirectory, including llm/."""
    corpus = state_dir / "lychee-corpus"
    if not corpus.is_dir() or corpus.is_symlink():
        return
    corpus = corpus.resolve()
    projects = service.list_projects()
    project = projects[0] if projects else service.create_project(name=corpus.name, request_id=str(uuid4()))
    sources = service.list_sources(project["id"])
    if sources:
        if len(sources) != 1 or sources[0]["root_name"] != "llm":
            return
        source = sources[0]
        if not _expand_llm_source(service, source["id"], corpus):
            return
    else:
        source, _ = service.register_source(
            project_id=project["id"], display_name=corpus.name, root_path=str(corpus),
            request_id=str(uuid4()),
        )
    kinds = ["sparse", "dense"] if service.indexing.provider else ["sparse"]
    service.indexing.submit(source["id"], ReindexRequest(request_id=str(uuid4()), kinds=kinds))


def install_lychee(app, config, identity, writer):
    @asynccontextmanager
    async def lifespan(application):
        settings = lychee_settings(config)
        if settings is None:
            # A removed model must never silently select a different endpoint.
            application.state.lychee_service = None
            yield
            return
        with (
            closing(DataDirectoryLock(settings.data_dir)),
            closing(connect_database(settings.database_path)) as keeper,
        ):
            service = LycheeService(settings)
            try:
                keeper.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
                service.sessions.recover()
                initialize_corpus(service, config.state_dir)
                application.state.lychee_service = service
                application.state.chat.research.service = service
                yield
            finally:
                application.state.chat.research.service = None
                service.sessions.close()
                service.indexing.close()

    async def authorize(request: Request, owner=Depends(identity)):
        if request.method not in ("GET", "HEAD"):
            await writer(request, owner)
        if request.headers.get("authorization") or request.headers.get("sec-fetch-site") == "cross-site":
            raise DomainError(ErrorCode.PERMISSION_DENIED, "请从 WorkPAL 进入资料库。")
        service = request.app.state.lychee_service
        if service is None:
            raise DomainError(ErrorCode.BACKEND_UNAVAILABLE, "LycheeRAG 配置的模型服务未启用。")
        request.state.lychee_owner = owner
        if sid := request.path_params.get("session_id"):
            with service._connection() as db:
                if service.session_owner(db, sid) != owner:
                    raise DomainError(ErrorCode.RESOURCE_NOT_FOUND, "Session was not found.")

        def session_active():
            session = app.state.platform.session(request.cookies.get("office_session"))
            return bool(session and session[0]["id"] == owner and not session[0]["must_change_password"])

        request.state.lychee_session_active = session_active
        if sid and request.method == "POST" and request.url.path.rstrip("/").endswith(("/messages","/resume")):
            with app.state.chat.research.reserve(owner,sid):
                yield
        else:
            if sid and request.method == "DELETE" and request.url.path.rstrip("/").endswith("/"+sid):
                from packages.adapters.token_usage import research_usage
                research_usage(app.state.db.engine, service, sid)
            yield

    router = APIRouter(
        prefix="/api/v1/lychee", dependencies=[Depends(authorize)],
        lifespan=lifespan, include_in_schema=False,
    )

    @router.get("/ui")
    async def page():
        path = app.state.dashboard_dist / "assets/lychee/index.html"
        if not path.is_file():
            raise DomainError(ErrorCode.BACKEND_UNAVAILABLE, "请先构建 LycheeRAG 页面。")
        return FileResponse(path)

    @router.get("/health")
    async def health():
        return success_envelope(
            {"status": "ok", "version": __version__, "schema_version": SCHEMA_VERSION},
            request_id=str(uuid4()),
        )

    router.include_router(routes.router)
    router.include_router(topics.router)
    router.include_router(topics.session_router)
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(router)
