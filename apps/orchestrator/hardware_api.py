"""Authenticated physical hardware tasks, inputs, runs and immutable outputs."""

import asyncio
import hashlib
from pathlib import Path

from fastapi import Depends, Request
from fastapi.responses import FileResponse

from packages.adapters.office_limits import file_bytes
from packages.contracts.api import EmptyRequest
from packages.contracts.common import now
from packages.contracts.hardware import (
    HardwareRun,
    HardwareSource,
    HardwareStart,
    HardwareTask,
    HardwareTaskCreate,
    HardwareTasks,
    HardwareVersion,
    HardwareVersions,
)
from packages.domain.core import DomainError


def install_hardware_routes(app, identity, writer, write_idempotent):
    prefix = "/api/v1/hardware"

    def engine():
        return app.state.hardware

    @app.post(prefix + "/tasks", response_model=HardwareTask, status_code=201)
    async def create(body: HardwareTaskCreate, auth=Depends(writer)):
        return write_idempotent(
            app.state.db,
            auth[0],
            "hardware/tasks",
            auth[1],
            body,
            lambda conn: engine().create_task(body, auth[0], conn),
        )

    @app.get(prefix + "/tasks", response_model=HardwareTasks)
    async def tasks(user=Depends(identity)):
        rows = sorted(
            engine().store.list(user, kind="task"),
            key=lambda r: r["data"]["public"]["updated_at"],
            reverse=True,
        )
        return HardwareTasks(
            schema_version="1.0", items=[engine().task(r["id"], user) for r in rows[:100]]
        )

    @app.get(prefix + "/tasks/{task_id}", response_model=HardwareTask)
    async def task(task_id: str, user=Depends(identity)):
        return engine().task(task_id, user)

    @app.post(prefix + "/tasks/{task_id}/sources", response_model=HardwareSource)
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
        kind = str(form.get("kind", "strategy"))
        card = await asyncio.to_thread(e.prepare_source, content, name, kind)
        return write_idempotent(
            e.db,
            user,
            f"hardware/{task_id}/sources",
            auth[1],
            {"name": name, "sha256": hashlib.sha256(content).hexdigest(), "kind": kind},
            lambda conn: e.register_source(task_id, user, content, name, card, conn, kind),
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

    @app.get(prefix + "/tasks/{task_id}/sources/{source_id}/interfaces-template")
    async def source_template(task_id: str, source_id: str, user=Depends(identity)):
        from fastapi.responses import Response

        from packages.adapters.hardware_input import template
        from packages.contracts.hardware import HardwareInput

        row = engine().store.get(source_id, user, "source")
        if row["task_id"] != task_id or row["data"]["public"]["kind"] != "strategy":
            raise DomainError("NOT_FOUND", status=404)
        card = HardwareInput.model_validate(row["data"]["input"])
        return Response(
            template("interfaces", card.signals),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="physical-interfaces.xlsx"'},
        )

    @app.post(prefix + "/tasks/{task_id}/runs", response_model=HardwareRun, status_code=202)
    async def start(task_id: str, body: HardwareStart, auth=Depends(writer)):
        e = engine()
        value = write_idempotent(
            e.db,
            auth[0],
            f"hardware/{task_id}/runs",
            auth[1],
            body,
            lambda conn: e.create_run(task_id, body, auth[0], conn),
        )
        e.wake.set()
        return value

    @app.get(prefix + "/runs/{run_id}", response_model=HardwareRun)
    def run(run_id: str, user=Depends(identity)):
        return engine().run(run_id, user)

    @app.post(prefix + "/runs/{run_id}/recover", response_model=HardwareRun, status_code=202)
    async def recover(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def resume(conn):
            return e.recover_run(run_id, user, conn)

        value = write_idempotent(e.db, user, f"hardware/{run_id}/recover", auth[1], body, resume)
        e.wake.set()
        return value

    @app.post(prefix + "/runs/{run_id}/pause", response_model=HardwareRun)
    async def pause(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        # Pausing keeps model sessions alive; /recover continues from saved checkpoints.
        return await engine().pause(run_id, auth[0])

    @app.post(prefix + "/runs/{run_id}/cancel", response_model=HardwareRun)
    async def cancel(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def request_cancel(conn):
            row = e.store.get(run_id, user, "run", conn)
            current = HardwareRun.model_validate(row["data"]["public"])
            if current.status in {"completed", "cancelled"}:
                return current
            current.cancel_requested, current.updated_at = True, now()
            row["data"]["public"] = current.model_dump(mode="json")
            e.store.put(run_id, user, current.task_id, "run", row["data"], current.status, conn)
            return current

        value = HardwareRun.model_validate(
            write_idempotent(e.db, user, f"hardware/{run_id}/cancel", auth[1], body, request_cancel)
        )
        if value.status not in {"completed", "cancelled"}:
            if e.active_id == run_id and e.active_task:
                e.active_task.cancel()
            else:
                await e.abort_pending(run_id)
        return e.run(run_id, user)

    @app.get(prefix + "/tasks/{task_id}/versions", response_model=HardwareVersions)
    async def versions(task_id: str, user=Depends(identity)):
        e = engine()
        e.task(task_id, user)
        rows = e.store.list(user, task_id, "version")
        return HardwareVersions(
            schema_version="1.0",
            items=[
                HardwareVersion.model_validate(r["data"]["public"])
                for r in sorted(rows, key=lambda r: r["data"]["public"]["number"], reverse=True)
            ],
        )

    def version_row(task_id, version_id, user):
        row = engine().store.get(version_id, user, "version")
        if row["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        return row

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}", response_model=HardwareVersion)
    def version(task_id: str, version_id: str, user=Depends(identity)):
        return version_row(task_id, version_id, user)["data"]["public"]

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/artifacts/{key}")
    async def artifact(task_id: str, version_id: str, key: str, user=Depends(identity)):
        row = version_row(task_id, version_id, user)
        item = next((a for a in row["data"]["public"]["artifacts"] if a["key"] == key), None)
        name = row["data"]["files"].get(key)
        if not name or item is None:
            raise DomainError("NOT_FOUND", status=404)
        relative = str(Path(row["data"]["relative"]) / name)
        path = engine().store.file(task_id, user, relative)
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

    @app.get(prefix + "/templates/{kind}")
    async def input_template(kind: str, user=Depends(identity)):
        from fastapi.responses import Response

        from packages.adapters.hardware_input import template

        if kind not in {"interfaces", "catalog"}:
            raise DomainError("NOT_FOUND", status=404)
        return Response(
            template(kind),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="hardware-{kind}.xlsx"'},
        )
