"""Authenticated control strategy tasks, inputs, runs and immutable outputs."""

import asyncio
import hashlib
from pathlib import Path

from fastapi import Depends, Request
from fastapi.responses import FileResponse

from packages.adapters.office_limits import file_bytes
from packages.contracts.api import EmptyRequest
from packages.contracts.strategy import (
    StrategyRun,
    StrategySource,
    StrategyStart,
    StrategyTask,
    StrategyTaskCreate,
    StrategyTasks,
    StrategyVersion,
    StrategyVersions,
)
from packages.domain.core import DomainError


def install_strategy_routes(app, identity, writer, write_idempotent):
    prefix = "/api/v1/strategy"

    def engine():
        return app.state.strategy

    @app.post(prefix + "/tasks", response_model=StrategyTask, status_code=201)
    async def create(body: StrategyTaskCreate, auth=Depends(writer)):
        return write_idempotent(
            app.state.db,
            auth[0],
            "strategy/tasks",
            auth[1],
            body,
            lambda conn: engine().create_task(body, auth[0], conn),
        )

    @app.get(prefix + "/tasks", response_model=StrategyTasks)
    async def tasks(user=Depends(identity)):
        rows = sorted(
            engine().store.list(user, kind="task"),
            key=lambda r: r["data"]["public"]["updated_at"],
            reverse=True,
        )
        return StrategyTasks(
            schema_version="1.0", items=[engine().task(r["id"], user) for r in rows[:100]]
        )

    @app.get(prefix + "/tasks/{task_id}", response_model=StrategyTask)
    async def task(task_id: str, user=Depends(identity)):
        return engine().task(task_id, user)

    @app.post(prefix + "/tasks/{task_id}/sources", response_model=StrategySource)
    async def upload(task_id: str, request: Request, auth=Depends(writer)):
        e, user = engine(), auth[0]
        e.task(task_id, user)
        form = await request.form(max_files=1, max_fields=1, max_part_size=file_bytes())
        files = [f for f in form.getlist("files") if hasattr(f, "read")]
        if len(files) != 1:
            raise DomainError("VALIDATION_ERROR", "请选择一份测控需求 Word", 422)
        name = Path(str(files[0].filename).replace("\\", "/")).name
        name = "".join(c for c in name if 32 <= ord(c) != 127)[:160]
        content = await files[0].read(file_bytes() + 1)
        card = await asyncio.to_thread(e.prepare_source, content, name)
        return write_idempotent(
            e.db,
            user,
            f"strategy/{task_id}/sources",
            auth[1],
            {"name": name, "sha256": card.sha256},
            lambda conn: e.register_source(task_id, user, content, name, card, conn),
        )

    @app.get(prefix + "/tasks/{task_id}/sources/{source_id}/download")
    async def source_download(task_id: str, source_id: str, user=Depends(identity)):
        row = engine().store.get(source_id, user, "source")
        if row["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        return FileResponse(
            engine().store.file(task_id, user, row["data"]["relative"]),
            filename=row["data"]["public"]["name"],
        )

    @app.post(prefix + "/tasks/{task_id}/runs", response_model=StrategyRun, status_code=202)
    async def start(task_id: str, body: StrategyStart, auth=Depends(writer)):
        e = engine()
        value = write_idempotent(
            e.db,
            auth[0],
            f"strategy/{task_id}/runs",
            auth[1],
            body,
            lambda conn: e.create_run(task_id, body, auth[0], conn),
        )
        e.wake.set()
        return value

    @app.get(prefix + "/runs/{run_id}", response_model=StrategyRun)
    def run(run_id: str, user=Depends(identity)):
        return engine().run(run_id, user)

    @app.post(prefix + "/runs/{run_id}/recover", response_model=StrategyRun, status_code=202)
    async def recover(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def resume(conn):
            return e.recover_run(run_id, user, conn)

        value = write_idempotent(e.db, user, f"strategy/{run_id}/recover", auth[1], body, resume)
        e.wake.set()
        return value

    @app.post(prefix + "/runs/{run_id}/pause", response_model=StrategyRun)
    async def pause(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        # Pausing keeps model sessions alive; /recover continues from saved checkpoints.
        return await engine().pause(run_id, auth[0])

    @app.post(prefix + "/runs/{run_id}/cancel", response_model=StrategyRun)
    async def cancel(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def request_cancel(conn):
            row = e.store.get(run_id, user, "run", conn)
            current = e.run(run_id, user)
            if current.status in {"completed", "cancelled"}:
                return current
            e.update_run_clock(current, current.status)
            current.cancel_requested = True
            row["data"]["public"] = current.model_dump(mode="json")
            e.store.put(run_id, user, current.task_id, "run", row["data"], current.status, conn)
            return current

        value = StrategyRun.model_validate(
            write_idempotent(e.db, user, f"strategy/{run_id}/cancel", auth[1], body, request_cancel)
        )
        if value.status not in {"completed", "cancelled"}:
            if e.active_id == run_id and e.active_task:
                e.active_task.cancel()
            else:
                await e.abort_pending(run_id)
        return e.run(run_id, user)

    @app.get(prefix + "/tasks/{task_id}/versions", response_model=StrategyVersions)
    async def versions(task_id: str, user=Depends(identity)):
        e = engine()
        e.task(task_id, user)
        rows = e.store.list(user, task_id, "version")
        return StrategyVersions(
            schema_version="1.0",
            items=[
                StrategyVersion.model_validate(r["data"]["public"])
                for r in sorted(rows, key=lambda r: r["data"]["public"]["number"], reverse=True)
            ],
        )

    def version_row(task_id, version_id, user):
        row = engine().store.get(version_id, user, "version")
        if row["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        return row

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}", response_model=StrategyVersion)
    def version(task_id: str, version_id: str, user=Depends(identity)):
        return version_row(task_id, version_id, user)["data"]["public"]

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/download")
    async def download(task_id: str, version_id: str, user=Depends(identity)):
        row = version_row(task_id, version_id, user)
        path = engine().store.file(task_id, user, row["data"]["relative"])
        artifact = row["data"]["public"]["artifact"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != artifact["sha256"]:
            raise DomainError("FILE_UNAVAILABLE", "方案文件校验失败", 404)
        return FileResponse(path, filename=artifact["name"])

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/diagrams/{key}")
    async def diagram(task_id: str, version_id: str, key: str, user=Depends(identity)):
        row = version_row(task_id, version_id, user)
        if key.startswith("loop:"):
            from packages.adapters.strategy_document import diagram_key

            key = diagram_key(key[5:])
        name = row["data"]["diagrams"].get(key)
        if not name:
            raise DomainError("NOT_FOUND", status=404)
        relative = str(Path(row["data"]["relative"]).parent / name)
        return FileResponse(
            engine().store.file(task_id, user, relative),
            media_type="image/svg+xml",
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            },
        )
