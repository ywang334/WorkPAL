"""Account, resource, conversation and file HTTP endpoints."""

import hashlib
import hmac
import os
import secrets
import time
from typing import Literal

from fastapi import Depends, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import select

from packages.adapters import personal_storage
from packages.adapters.platform_store import (
    conversations,
    executions,
    files,
    messages,
    user_public,
    users,
)
from packages.adapters.resource_library import GENERAL_AGENT
from packages.contracts.common import now, uid
from packages.contracts.office import (
    AgentWrite,
    AuthInfo,
    ConversationCreate,
    ConversationInfo,
    ConversationList,
    ConversationMessages,
    ConversationRename,
    Credentials,
    ExecutionInfo,
    FileInfo,
    MessageCreate,
    PasswordChange,
    Registration,
    ResourceInfo,
    ResourceList,
    ResourceState,
    SkillWrite,
    StorageDelete,
    StoragePage,
    StorageUsage,
    UserInfo,
    UserUpdate,
)
from packages.domain.core import DomainError
from packages.workpal import configuration


def install_routes(app, identity, writer, write_idempotent, lan_peer_allowed):
    def limits():
        return {
            **{
                key: configuration()["tools"][key]
                for key in (
                    "agent_examples",
                    "agent_skills",
                    "skill_chars",
                    "skill_field_chars",
                    "example_chars",
                )
            },
            "file_bytes": int(
                os.getenv("OFFICE_MAX_FILE_BYTES", str(configuration()["uploads"]["file_bytes"]))
            ),
            "attachments": int(
                os.getenv("OFFICE_MAX_ATTACHMENTS", str(configuration()["uploads"]["attachments"]))
            ),
        }

    def anonymous_csrf(request, nonce):
        return hmac.new(app.state.csrf_secret, ("anon:" + nonce).encode(), "sha256").hexdigest()

    def auth_network(request):
        if not lan_peer_allowed(request.client.host if request.client else ""):
            raise DomainError("UNAUTHENTICATED", "客户端不在允许访问的网段内", 401)

    def auth_write(request):
        auth_network(request)
        if not app.state.origin_allowed(request.headers.get("origin")):
            raise DomainError("CSRF_REJECTED", status=403)
        session = app.state.platform.session(request.cookies.get("office_session"))
        expected = (
            session[1]
            if session
            else anonymous_csrf(request, request.cookies.get("office_anon", ""))
        )
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), expected):
            raise DomainError("CSRF_REJECTED", status=403)

    def admin(user):
        if not app.state.platform.get_user(user)["is_admin"]:
            raise DomainError("FORBIDDEN", "此操作需要管理员权限", 403)

    @app.get("/api/v1/auth/me", response_model=AuthInfo)
    async def me(request: Request, response: Response):
        auth_network(request)
        session = app.state.platform.session(request.cookies.get("office_session"))
        if session:
            return dict(
                schema_version="1.0",
                user=user_public(session[0]),
                csrf_token=session[1],
                initialized=True,
                default_effort=configuration()["preferences"]["default_effort"],
                limits=limits(),
                modules=configuration()["modules"],
            )
        nonce = request.cookies.get("office_anon") or secrets.token_urlsafe(32)
        response.set_cookie(
            "office_anon",
            nonce,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=43200,
        )
        return dict(
            schema_version="1.0",
            user=None,
            csrf_token=anonymous_csrf(request, nonce),
            initialized=app.state.platform.initialized(),
            default_effort=configuration()["preferences"]["default_effort"],
            limits=limits(),
            modules=configuration()["modules"],
        )

    @app.post("/api/v1/auth/register", response_model=UserInfo, status_code=201)
    async def register(body: Registration, request: Request):
        auth_write(request)
        if not app.state.platform.initialized():
            raise DomainError(
                "SETUP_REQUIRED", "请管理员先执行 deploy.sh init-admin 初始化账号", 409
            )
        return app.state.platform.create_user(body.username, body.display_name, body.password)

    @app.post("/api/v1/auth/login", response_model=AuthInfo)
    async def login(body: Credentials, request: Request, response: Response):
        auth_write(request)
        key = (request.client.host, body.username.strip().lower())
        attempts = app.state.auth_rate.setdefault(key, [])
        attempts[:] = [t for t in attempts if t > time.monotonic() - 300]
        if len(attempts) >= 10:
            raise DomainError("RATE_LIMITED", "登录尝试过于频繁，请稍后重试", 429)
        attempts.append(time.monotonic())
        token, csrf, user = app.state.platform.login(body.username, body.password)
        attempts.clear()
        response.set_cookie(
            "office_session",
            token,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=43200,
        )
        return dict(
            schema_version="1.0",
            user=user,
            csrf_token=csrf,
            initialized=True,
            default_effort=configuration()["preferences"]["default_effort"],
            limits=limits(),
            modules=configuration()["modules"],
        )

    @app.post("/api/v1/auth/logout")
    async def logout(request: Request, response: Response):
        auth_write(request)
        app.state.platform.logout(request.cookies.get("office_session", ""))
        response.delete_cookie("office_session")
        return {"ok": True}

    @app.post("/api/v1/auth/password")
    async def password(
        body: PasswordChange, request: Request, response: Response, user=Depends(identity)
    ):
        auth_write(request)
        app.state.platform.change_password(user, body.current_password, body.new_password)
        response.delete_cookie("office_session")
        return {"ok": True}

    @app.get("/api/v1/admin/users", response_model=list[UserInfo])
    async def list_users(user=Depends(identity)):
        admin(user)
        with app.state.db.engine.connect() as c:
            return [
                user_public(r)
                for r in c.execute(select(users).order_by(users.c.created_at)).mappings()
            ]

    @app.patch("/api/v1/admin/users/{user_id}", response_model=UserInfo)
    async def change_user(user_id: str, body: UserUpdate, auth=Depends(writer)):
        admin(auth[0])
        if user_id == auth[0] and body.password is not None:
            raise DomainError("SELF_PASSWORD_RESET", "请在账号设置中修改自己的密码", 409)
        return app.state.platform.update_user(user_id, **body.model_dump(exclude_none=True))

    @app.get("/api/v1/skills", response_model=ResourceList)
    async def list_skills(user=Depends(identity)):
        return dict(schema_version="1.0", items=app.state.chat.resources.list("skill", user))

    @app.post("/api/v1/skills", response_model=ResourceInfo, status_code=201)
    async def create_skill(body: SkillWrite, auth=Depends(writer)):
        # Resource writes use a single store transaction; replay maps to the original resource ID.
        return resource_create("skill", body, auth)

    @app.get("/api/v1/agents", response_model=ResourceList)
    async def list_agents(user=Depends(identity)):
        return dict(schema_version="1.0", items=app.state.chat.resources.list("agent", user))

    @app.post("/api/v1/agents", response_model=ResourceInfo, status_code=201)
    async def create_agent(body: AgentWrite, auth=Depends(writer)):
        return resource_create("agent", body, auth)

    def resource_create(kind, body, auth):
        user, key = auth
        resource_id = str(
            __import__("uuid").UUID(hashlib.sha256((user + kind + key).encode()).hexdigest()[:32])
        )
        service = app.state.chat.resources
        content = body.model_dump(exclude={"visibility", "publish"})
        if service.exists(resource_id):
            old = service.get(resource_id, user)
            with app.state.db.engine.connect() as c:
                content = service.normalize(kind, content, user, c)
            if old.content.model_dump() != content or (
                body.visibility is not None and body.visibility != old.visibility
            ):
                raise DomainError("IDEMPOTENCY_CONFLICT", status=409)
            return old
        return service.create(
            kind,
            user,
            content,
            resource_id,
            visibility=body.visibility or "private",
            publish=body.publish,
        )

    # Separate typed handlers keep generated frontend contracts accurate.
    @app.put("/api/v1/skills/{resource_id}", response_model=ResourceInfo)
    async def update_skill(resource_id: str, body: SkillWrite, auth=Depends(writer)):
        if app.state.chat.resources.get(resource_id, auth[0]).kind != "skill":
            raise DomainError("NOT_FOUND", status=404)
        return app.state.chat.resources.update(
            resource_id,
            auth[0],
            body.model_dump(exclude={"visibility", "publish"}),
            body.visibility,
            body.publish,
            auth[1],
        )

    @app.put("/api/v1/agents/{resource_id}", response_model=ResourceInfo)
    async def update_agent(resource_id: str, body: AgentWrite, auth=Depends(writer)):
        if app.state.chat.resources.get(resource_id, auth[0]).kind != "agent":
            raise DomainError("NOT_FOUND", status=404)
        return app.state.chat.resources.update(
            resource_id,
            auth[0],
            body.model_dump(exclude={"visibility", "publish"}),
            body.visibility,
            body.publish,
            auth[1],
        )

    def delete_resource(kind, resource_id, auth):
        if app.state.chat.resources.get(resource_id, auth[0]).kind != kind:
            raise DomainError("NOT_FOUND", status=404)
        app.state.chat.resources.delete(resource_id, auth[0])
        return {"deleted": resource_id}

    @app.delete("/api/v1/skills/{resource_id}", response_model=dict[str, str])
    async def delete_skill(resource_id: str, auth=Depends(writer)):
        return delete_resource("skill", resource_id, auth)

    @app.delete("/api/v1/agents/{resource_id}", response_model=dict[str, str])
    async def delete_agent(resource_id: str, auth=Depends(writer)):
        return delete_resource("agent", resource_id, auth)

    @app.get("/api/v1/skills/{resource_id}", response_model=ResourceInfo)
    @app.get("/api/v1/agents/{resource_id}", response_model=ResourceInfo)
    async def resource_detail(request: Request, resource_id: str, user=Depends(identity)):
        resource = app.state.chat.resources.get(resource_id, user)
        if request.url.path.split("/")[-2] != resource.kind + "s":
            raise DomainError("NOT_FOUND", status=404)
        return resource

    @app.post("/api/v1/skills/{resource_id}/publish", response_model=ResourceInfo)
    @app.post("/api/v1/agents/{resource_id}/publish", response_model=ResourceInfo)
    async def publish_resource(resource_id: str, auth=Depends(writer)):
        user, key = auth
        # A deterministic per-request release marker prevents duplicate publish clicks.
        from packages.adapters.storage import idempotency

        marker = hashlib.sha256((user + "/publish/" + resource_id + key).encode()).hexdigest()
        with app.state.db.engine.connect() as c:
            old = c.execute(
                select(idempotency.c.data).where(idempotency.c.key == marker)
            ).scalar_one_or_none()
        if old:
            return app.state.chat.resources.get(resource_id, user)
        result = app.state.chat.resources.publish(resource_id, user)
        with app.state.db.engine.begin() as c:
            c.execute(
                idempotency.insert().values(
                    key=marker, hash=marker, data={"version": result.published_version}
                )
            )
        return result

    @app.patch("/api/v1/skills/{resource_id}", response_model=ResourceInfo)
    @app.patch("/api/v1/agents/{resource_id}", response_model=ResourceInfo)
    async def resource_state(resource_id: str, body: ResourceState, auth=Depends(writer)):
        return app.state.chat.resources.state(
            resource_id, auth[0], **body.model_dump(exclude_none=True)
        )

    @app.get("/api/v1/storage", response_model=StorageUsage)
    async def storage_usage(user=Depends(identity)):
        with app.state.db.engine.connect() as c:
            return personal_storage.usage(c, user)

    @app.get("/api/v1/storage/files", response_model=StoragePage)
    async def stored_files(
        origin: Literal["all", "uploaded", "generated"] = "all",
        sort: Literal["recent", "size"] = "recent",
        search: str = Query("", max_length=256),
        offset: int = Query(0, ge=0, le=2147483647),
        limit: int = Query(50, ge=1, le=200),
        user=Depends(identity),
    ):
        with app.state.db.engine.connect() as c:
            return personal_storage.list_files(
                c, user, app.state.chat.files.info, origin, search, sort, offset, limit
            )

    @app.post("/api/v1/storage/delete")
    async def remove_files(body: StorageDelete, auth=Depends(writer)):
        user, key = auth
        result = write_idempotent(
            app.state.db, user, "storage/delete", key, body,
            lambda c: app.state.chat.sessions.delete_files(c, user, body.file_ids),
        )
        app.state.chat.cleanup_requested.set()
        return result

    @app.post("/api/v1/files", response_model=FileInfo, status_code=201)
    async def upload_file(file: UploadFile, auth=Depends(writer)):
        try:
            return await app.state.chat.files.upload(file, auth[0], auth[1])
        finally:
            await file.close()

    @app.get("/api/v1/files/{file_id}", response_model=FileInfo)
    async def file_info(file_id: str, user=Depends(identity)):
        row, _ = app.state.chat.files.require(file_id, user)
        return app.state.chat.files.info(row)

    @app.get("/api/v1/files/{file_id}/download")
    async def download(file_id: str, user=Depends(identity)):
        row, path = app.state.chat.files.require(file_id, user)
        with path.open("rb") as handle:
            checksum = hashlib.file_digest(handle, "sha256").hexdigest()
        if checksum != row["data"]["sha256"]:
            raise DomainError("FILE_INTEGRITY_ERROR", "文件校验失败", 503)
        return FileResponse(path, filename=row["data"]["name"], media_type=row["data"]["mime"])

    @app.post("/api/v1/conversations", response_model=ConversationInfo, status_code=201)
    async def create_conversation(body: ConversationCreate, auth=Depends(writer)):
        user, key = auth
        snapshot = app.state.chat.resources.snapshot(body.agent_id, body.version, user)

        def action(c):
            d = dict(
                id=uid(),
                title="新任务",
                agent_id=body.agent_id,
                agent_version=snapshot["version"],
                agent_title=snapshot["content"]["title"],
                greeting=snapshot["content"].get("greeting", ""),
                examples=snapshot["content"].get("examples", []),
                created_at=now(),
            )
            c.execute(conversations.insert().values(id=d["id"], owner_id=user, data=d))
            return d

        return write_idempotent(app.state.db, user, "office/conversations", key, body, action)

    @app.get("/api/v1/conversations", response_model=ConversationList)
    async def list_conversations(user=Depends(identity)):
        with app.state.db.engine.connect() as c:
            rows = [
                r
                for r in c.execute(
                    select(conversations.c.data).where(conversations.c.owner_id == user)
                ).scalars()
            ]
        return dict(
            schema_version="1.0",
            items=sorted(rows, key=lambda r: r.get("updated_at") or r["created_at"], reverse=True),
        )

    @app.patch("/api/v1/conversations/{conversation_id}", response_model=ConversationInfo)
    async def rename_conversation(
        conversation_id: str, body: ConversationRename, auth=Depends(writer)
    ):
        with app.state.db.engine.begin() as c:
            d = app.state.chat.conversation(conversation_id, auth[0], c)
            d["title"] = body.title
            c.execute(
                conversations.update().where(conversations.c.id == conversation_id).values(data=d)
            )
        return d

    @app.delete("/api/v1/conversations/{conversation_id}")
    async def delete_conversation(conversation_id: str, auth=Depends(writer)):
        with app.state.db.engine.begin() as c:
            app.state.chat.conversation(conversation_id, auth[0], c)
            app.state.chat.sessions.delete(c, conversation_id, auth[0])
        app.state.chat.cleanup_requested.set()
        return {"ok": True}

    @app.get("/api/v1/conversations/{conversation_id}/messages", response_model=ConversationMessages)
    async def list_messages(conversation_id: str, user=Depends(identity)):
        with app.state.db.engine.connect() as c:
            app.state.chat.conversation(conversation_id, user, c)
            rows = (
                c.execute(
                    select(messages.c.data).where(messages.c.conversation_id == conversation_id)
                )
                .scalars()
                .all()
            )
        return dict(
            schema_version="1.0",
            items=sorted(rows, key=lambda m: (m["created_at"], m["id"])),
        )

    @app.post(
        "/api/v1/conversations/{conversation_id}/messages",
        response_model=ExecutionInfo,
        status_code=202,
    )
    async def send_message(conversation_id: str, body: MessageCreate, auth=Depends(writer)):
        user, key = auth
        if len(body.attachment_ids) > limits()["attachments"]:
            raise DomainError("TOO_MANY_ATTACHMENTS", "超过本次消息的附件数量上限", 422)
        with app.state.db.engine.connect() as c:
            conversation = app.state.chat.conversation(conversation_id, user, c)
        selected_skill = body.skill.model_dump() if body.skill else None
        snapshot = app.state.chat.resources.snapshot(
            conversation["agent_id"],
            None if conversation["agent_id"] == GENERAL_AGENT else conversation["agent_version"],
            user, selected_skill,
        )
        attachments = [
            app.state.chat.files.info(app.state.chat.files.require(i, user)[0]).model_dump()
            for i in body.attachment_ids
        ]
        if not app.state.client.ready:
            raise DomainError(
                "DEPENDENCY_NOT_READY", "模型尚未就绪，请稍后重试或切换模型服务。", 503
            )

        def action(c):
            pending = (
                select(executions.c.id)
                .where(
                    executions.c.owner_id == user,
                    executions.c.data["conversation_id"].as_string() == conversation_id,
                    executions.c.status.in_(("queued", "running")),
                )
                .limit(1)
            )
            if c.execute(pending).first():
                raise DomainError("TASK_BUSY", "本对话有请求正在处理", 409)
            execution_id = app.state.chat.create(
                user,
                "agent",
                dict(
                    agent_id=conversation["agent_id"],
                    version=snapshot["version"],
                    skill=selected_skill,
                    effort=body.effort,
                ),
                conversation_id,
                c,
                attachments=attachments,
            )
            message = dict(
                id=uid(),
                role="user",
                skill={**selected_skill, "title": snapshot["skills"][-1]["title"]}
                if selected_skill
                else None,
                content=body.content,
                files=attachments,
                execution_id=execution_id,
                created_at=now(),
            )
            c.execute(
                messages.insert().values(
                    id=message["id"], conversation_id=conversation_id, data=message
                )
            )
            for file_id in body.attachment_ids:
                c.execute(
                    files.update()
                    .where(files.c.id == file_id, files.c.owner_id == user, files.c.execution_id.is_(None))
                    .values(conversation_id=conversation_id)
                )
            current = app.state.chat.conversation(conversation_id, user, c)
            current["agent_version"] = snapshot["version"]
            current["updated_at"] = message["created_at"]
            if current["title"] == "新任务":
                current["title"] = body.content[:40]
            c.execute(
                conversations.update()
                .where(conversations.c.id == conversation_id)
                .values(data=current)
            )
            return {"id": execution_id}

        # Hash only selected options so absent and empty selections are equivalent.
        request_body = body.model_dump(
            exclude=({"skill"} if body.skill is None else set())
        )
        result = write_idempotent(
            app.state.db, user, "office/messages/" + conversation_id, key, request_body, action
        )
        app.state.chat.wake.set()
        return app.state.chat.info(result["id"], user)

    @app.get("/api/v1/executions/{execution_id}", response_model=ExecutionInfo)
    async def execution_info(execution_id: str, user=Depends(identity)):
        return app.state.chat.info(execution_id, user)

    @app.get("/api/v1/executions/{execution_id}/output")
    async def execution_stream(execution_id: str, request: Request, user=Depends(identity)):
        app.state.chat.get_row(execution_id, user)

        def authorized():
            session = app.state.platform.session(request.cookies.get("office_session"))
            return session and session[0]["id"] == user and not session[0]["must_change_password"]

        events = app.state.chat.feed.events(
            execution_id, user, app.state.chat.output, authorized
        )
        return StreamingResponse(
            events,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/executions", response_model=list[ExecutionInfo])
    async def list_executions(conversation_id: str | None = None, user=Depends(identity)):
        with app.state.db.engine.connect() as c:
            query = (
                select(executions)
                .where(executions.c.owner_id == user)
                .order_by(
                    executions.c.data["created_at"].as_string().desc(), executions.c.id.desc()
                )
            )
            if conversation_id:
                app.state.chat.conversation(conversation_id, user, c)
                query = query.where(
                    executions.c.data["conversation_id"].as_string() == conversation_id
                )
            else:
                query = query.limit(200)
            rows = c.execute(query).mappings().all()
            file_query = select(files).where(
                files.c.owner_id == user,
                files.c.execution_id.in_(query.with_only_columns(executions.c.id)),
            )
            by_execution = {}
            for file in c.execute(file_query).mappings():
                by_execution.setdefault(file["execution_id"], []).append(
                    app.state.chat.files.info(file)
                )
        return [
            app.state.chat.execution_info(row, by_execution.get(row["id"], [])) for row in rows
        ]

    @app.post("/api/v1/executions/{execution_id}/cancel", response_model=ExecutionInfo)
    async def cancel_execution(execution_id: str, auth=Depends(writer)):
        return await app.state.chat.cancel(execution_id, auth[0])

