"""Authenticated control software tasks, frozen sources and artifacts."""

import asyncio
import hashlib
from pathlib import Path

from fastapi import Depends, Query, Request
from fastapi.responses import FileResponse

from packages.adapters.office_limits import file_bytes
from packages.adapters.software_preview import list_project_files, preview_project_file
from packages.contracts.api import EmptyRequest
from packages.contracts.common import now
from packages.contracts.software import (
    SoftwareFilePreview,
    SoftwareFromDetail,
    SoftwareProjectFiles,
    SoftwareRun,
    SoftwareSource,
    SoftwareStart,
    SoftwareTask,
    SoftwareTaskCreate,
    SoftwareTasks,
    SoftwareVersion,
    SoftwareVersions,
)
from packages.domain.core import DomainError


def install_software_routes(app, identity, writer, write_idempotent):
    prefix = "/api/v1/software"

    def engine():
        return app.state.software

    @app.post(prefix + "/tasks", response_model=SoftwareTask, status_code=201)
    async def create(body: SoftwareTaskCreate, auth=Depends(writer)):
        return write_idempotent(
            app.state.db,
            auth[0],
            "software/tasks",
            auth[1],
            body,
            lambda conn: engine().create_task(body, auth[0], conn),
        )

    @app.get(prefix + "/tasks", response_model=SoftwareTasks)
    async def tasks(user=Depends(identity)):
        rows = sorted(
            engine().store.list(user, kind="task"),
            key=lambda r: r["data"]["public"]["updated_at"],
            reverse=True,
        )
        return SoftwareTasks(
            schema_version="1.0", items=[engine().task(r["id"], user) for r in rows[:100]]
        )

    @app.get(prefix + "/tasks/{task_id}", response_model=SoftwareTask)
    async def task(task_id: str, user=Depends(identity)):
        return engine().task(task_id, user)

    @app.post(prefix + "/tasks/{task_id}/sources", response_model=SoftwareSource)
    async def upload(task_id: str, request: Request, auth=Depends(writer)):
        e, user = engine(), auth[0]
        e.task(task_id, user)
        form = await request.form(max_files=1, max_fields=2, max_part_size=file_bytes())
        files = [f for f in form.getlist("files") if hasattr(f, "read")]
        if len(files) != 1:
            raise DomainError("VALIDATION_ERROR", "请选择一份资料文件", 422)
        name = Path(str(files[0].filename).replace("\\", "/")).name
        name = "".join(c for c in name if 32 <= ord(c) != 127)[:160]
        content = await files[0].read(file_bytes() + 1)
        kind = str(form.get("kind", "design"))
        card = await asyncio.to_thread(e.prepare_source, content, name, kind)
        return write_idempotent(
            e.db,
            user,
            f"software/{task_id}/sources",
            auth[1],
            {"name": name, "sha256": hashlib.sha256(content).hexdigest(), "kind": kind},
            lambda conn: e.register_source(task_id, user, content, name, card, conn, kind),
        )

    @app.post(prefix + "/tasks/{task_id}/from-detail", response_model=SoftwareSource)
    async def from_detail(task_id: str, body: SoftwareFromDetail, auth=Depends(writer)):
        e, user = engine(), auth[0]
        e.task(task_id, user)
        row = app.state.detail.store.get(body.version_id, user, "version")
        name = row["data"]["files"].get("word")
        item = next((a for a in row["data"]["public"]["artifacts"] if a["key"] == "word"), None)
        if not name or not item:
            raise DomainError("FILE_UNAVAILABLE", "该详细设计版本没有Word交付物。", 422)
        path = app.state.detail.store.file(row["task_id"], user, str(Path(row["data"]["relative"])/name))
        content = await asyncio.to_thread(path.read_bytes)
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise DomainError("FILE_UNAVAILABLE", "详细设计Word哈希校验失败。", 409)
        parsed = await asyncio.to_thread(e.prepare_source, content, name, "design")
        return write_idempotent(e.db, user, f"software/{task_id}/from-detail", auth[1], body,
            lambda conn: e.register_source(task_id, user, content, name, parsed, conn))

    @app.get(prefix + "/tasks/{task_id}/sources/{source_id}/download")
    async def source_download(task_id: str, source_id: str, user=Depends(identity)):
        row = engine().store.get(source_id, user, "source")
        if row["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        path = engine().store.file(task_id, user, row["data"]["relative"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != row["data"]["public"]["sha256"]:
            raise DomainError("FILE_UNAVAILABLE", "原件哈希校验失败。", 404)
        return FileResponse(
            path,
            filename=row["data"]["public"]["name"],
        )

    @app.post(prefix + "/tasks/{task_id}/runs", response_model=SoftwareRun, status_code=202)
    async def start(task_id: str, body: SoftwareStart, auth=Depends(writer)):
        e = engine()
        value = write_idempotent(
            e.db,
            auth[0],
            f"software/{task_id}/runs",
            auth[1],
            body,
            lambda conn: e.create_run(task_id, body, auth[0], conn),
        )
        e.wake.set()
        return value

    @app.get(prefix + "/runs/{run_id}", response_model=SoftwareRun)
    def run(run_id: str, user=Depends(identity)):
        return engine().run(run_id, user)

    @app.post(prefix + "/runs/{run_id}/recover", response_model=SoftwareRun, status_code=202)
    async def recover(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def resume(conn):
            return e.recover_run(run_id, user, conn)

        value = write_idempotent(e.db, user, f"software/{run_id}/recover", auth[1], body, resume)
        e.wake.set()
        return value

    @app.post(prefix + "/runs/{run_id}/pause", response_model=SoftwareRun)
    async def pause(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        # Pausing keeps model sessions alive; /recover continues from saved checkpoints.
        return await engine().pause(run_id, auth[0])

    @app.post(prefix + "/runs/{run_id}/cancel", response_model=SoftwareRun)
    async def cancel(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def request_cancel(conn):
            row = e.store.get(run_id, user, "run", conn)
            current = SoftwareRun.model_validate(row["data"]["public"])
            if current.status in {"completed", "cancelled"}:
                return current
            current.cancel_requested, current.updated_at = True, now()
            row["data"]["public"] = current.model_dump(mode="json")
            e.store.put(run_id, user, current.task_id, "run", row["data"], current.status, conn)
            return current

        value = SoftwareRun.model_validate(
            write_idempotent(e.db, user, f"software/{run_id}/cancel", auth[1], body, request_cancel)
        )
        if value.status not in {"completed", "cancelled"}:
            if e.active_id == run_id and e.active_task:
                e.active_task.cancel()
            else:
                await e.abort_pending(run_id)
        return e.run(run_id, user)

    @app.get(prefix + "/tasks/{task_id}/versions", response_model=SoftwareVersions)
    async def versions(task_id: str, user=Depends(identity)):
        e = engine()
        e.task(task_id, user)
        rows = e.store.list(user, task_id, "version")
        return SoftwareVersions(
            schema_version="1.0",
            items=[
                SoftwareVersion.model_validate(r["data"]["public"])
                for r in sorted(rows, key=lambda r: r["data"]["public"]["number"], reverse=True)
            ],
        )

    def version_row(task_id, version_id, user):
        row = engine().store.get(version_id, user, "version")
        if row["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        return row

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}", response_model=SoftwareVersion)
    def version(task_id: str, version_id: str, user=Depends(identity)):
        return version_row(task_id, version_id, user)["data"]["public"]

    def published_artifact(row, user, key):
        item = next((a for a in row["data"]["public"]["artifacts"] if a["key"] == key), None)
        name = row["data"]["files"].get(key)
        if not name or item is None:
            raise DomainError("NOT_FOUND", status=404)
        relative = str(Path(row["data"]["relative"]) / name)
        return name, item, engine().store.file(row["task_id"], user, relative)

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/files", response_model=SoftwareProjectFiles)
    def files(task_id: str, version_id: str, user=Depends(identity)):
        row = version_row(task_id, version_id, user)
        _, source, path = published_artifact(row, user, "source")
        downloads = {a["name"]: a["download_url"] for a in row["data"]["public"]["artifacts"]}
        return list_project_files(path, source["sha256"], downloads)

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/file-preview", response_model=SoftwareFilePreview)
    def file_preview(
        task_id: str, version_id: str, path: str = Query(min_length=1, max_length=1024),
        user=Depends(identity),
    ):
        row = version_row(task_id, version_id, user)
        _, source, archive = published_artifact(row, user, "source")
        return preview_project_file(archive, source["sha256"], path)

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/artifacts/{key}")
    async def artifact(task_id: str, version_id: str, key: str, user=Depends(identity)):
        name, item, path = published_artifact(version_row(task_id, version_id, user), user, key)
        if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise DomainError("FILE_UNAVAILABLE", "交付物哈希校验失败。", 404)
        headers = {
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        }
        return FileResponse(
            path,
            filename=name,
            headers=headers,
            media_type="image/svg+xml" if path.suffix == ".svg" else None,
        )
