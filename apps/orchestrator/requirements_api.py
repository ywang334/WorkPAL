"""Authenticated card UI endpoints installed in the existing application."""

import asyncio
import hashlib
from pathlib import Path

from fastapi import Depends, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError

from packages.adapters.office_limits import file_bytes
from packages.adapters.requirements_extract import FORMATS
from packages.adapters.requirements_validate import CATEGORIES, all_requirements
from packages.contracts.api import EmptyRequest
from packages.contracts.common import now
from packages.contracts.requirements import (
    CardAdvice,
    CardChoice,
    CardChoices,
    CardDiff,
    CardFeedback,
    CardGenerate,
    CardRun,
    CardSourceInfo,
    CardSourcePatch,
    CardTask,
    CardTaskCreate,
    CardTasks,
    CardUpload,
    CardVersion,
    CardVersions,
    RequirementDetail,
)
from packages.domain.core import DomainError
from packages.workpal import configuration


def install_requirements_routes(app, identity, writer, write_idempotent):
    prefix = "/api/v1/requirements"

    def engine():
        return app.state.requirements

    @app.post(prefix + "/tasks", response_model=CardTask, status_code=201)
    async def create(body: CardTaskCreate, auth=Depends(writer)):
        return write_idempotent(
            app.state.db,
            auth[0],
            "requirements/tasks",
            auth[1],
            body,
            lambda conn: engine().create_task(body, auth[0], conn),
        )

    @app.get(prefix + "/tasks", response_model=CardTasks)
    async def tasks(user=Depends(identity)):
        rows = sorted(
            engine().store.list(user, kind="task"),
            key=lambda r: r["data"]["public"]["updated_at"],
            reverse=True,
        )
        return CardTasks(
            schema_version="1.0", items=[engine().task(row["id"], user) for row in rows[:100]]
        )

    @app.get(prefix + "/tasks/{task_id}", response_model=CardTask)
    def task(task_id: str, user=Depends(identity)):
        return engine().task(task_id, user)

    @app.patch(prefix + "/tasks/{task_id}", response_model=CardTask)
    async def edit_task(task_id: str, body: CardTaskCreate, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def edit(conn):
            row = e.store.get(task_id, user, "task", conn)
            if e.store.list(user, task_id, "run", conn):
                raise DomainError(
                    "TASK_IMMUTABLE", "已执行任务的边界已冻结，请新建需求说明调整", 409
                )
            row["data"]["public"].update(
                body.model_dump(exclude={"schema_version"}), updated_at=now()
            )
            e.store.put(task_id, user, task_id, "task", row["data"], conn=conn)
            return e.task(task_id, user, conn)

        return write_idempotent(e.db, user, f"requirements/{task_id}/draft", auth[1], body, edit)

    @app.get(prefix + "/cards", response_model=CardChoices)
    async def cards(user=Depends(identity)):
        rows = sorted(
            engine().store.list(user, kind="version"),
            key=lambda r: r["data"]["public"]["created_at"],
            reverse=True,
        )
        values = [CardVersion.model_validate(r["data"]["public"]) for r in rows[:100]]
        return CardChoices(
            schema_version="1.0",
            items=[
                CardChoice(
                    schema_version="1.0",
                    task_id=v.task_id,
                    version_id=v.version_id,
                    number=v.number,
                    module_name=v.result.module.module_name,
                    created_at=v.created_at,
                    delivery_state=v.result.version.delivery_state,
                    verdict=v.result.audit.verdict,
                    artifact_name=v.artifact.name,
                )
                for v in values
            ],
        )

    @app.post(prefix + "/tasks/{task_id}/sources", response_model=CardUpload)
    async def upload(task_id: str, request: Request, auth=Depends(writer)):
        e, user = engine(), auth[0]
        task = e.task(task_id, user)
        form = await request.form(max_files=configuration()["uploads"]["attachments"], max_fields=8, max_part_size=file_bytes())
        role = form.get("role", "design_source")
        if role not in {"design_source", "baseline_card"}:
            raise DomainError("VALIDATION_ERROR", "未知资料角色", 422)
        # Starlette creates its own UploadFile; capability check is intentional.
        uploads = [file for file in form.getlist("files") if hasattr(file, "read")]
        if not uploads or role == "baseline_card" and len(uploads) != 1:
            raise DomainError("VALIDATION_ERROR", "请选择资料；基础需求一次只能上传一份 DOCX", 422)
        try:
            patch = CardSourcePatch.model_validate_json(
                str(form.get("metadata", '{"schema_version":"1.0"}'))
            )
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "资料元数据不符合契约", 422) from None
        if role == "baseline_card":
            patch.approval = "unknown"

        if patch.supersedes_source_id:
            old = e.store.get(patch.supersedes_source_id, user, "source")
            if old["task_id"] != task_id:
                raise DomainError("NOT_FOUND", status=404)
        prepared, errors, signature = [], [], []
        for file in uploads:
            file: UploadFile
            name = Path(str(file.filename).replace("\\", "/")).name
            name = "".join(c for c in name if 32 <= ord(c) != 127)[:160]
            suffix = Path(name).suffix.lower()
            content = await file.read(task.file_bytes_limit + 1)
            signature.append([name, hashlib.sha256(content).hexdigest()])
            if suffix not in FORMATS or role == "baseline_card" and suffix != ".docx":
                errors.append(
                    RequirementDetail(
                        name=name,
                        text="基础需求须为 DOCX；设计资料支持 PDF/DOCX/XLSX/PPTX/CSV/TXT/MD/JSON",
                    )
                )
                continue
            if not content or len(content) > task.file_bytes_limit:
                errors.append(RequirementDetail(name=name, text="文件为空或超过平台单文件上限"))
                continue
            prepared.append((name, suffix, content))

        parsed = []
        for name, suffix, content in prepared:
            parsed.append(
                await asyncio.to_thread(e.prepare_source, name, suffix, content, role, patch)
            )

        def register(conn):
            return e.register_sources(task_id, user, role, patch, parsed, errors, conn)

        # Parsing is bounded by the request and archive budgets; no model runs here.
        return write_idempotent(
            e.db,
            user,
            f"requirements/{task_id}/sources",
            auth[1],
            {"files": signature, "role": role, "metadata": patch.model_dump()},
            register,
        )

    @app.patch(prefix + "/tasks/{task_id}/sources/{source_id}", response_model=CardSourceInfo)
    async def patch_source(
        task_id: str, source_id: str, body: CardSourcePatch, auth=Depends(writer)
    ):
        e, user = engine(), auth[0]

        def update(conn):
            row = e.store.get(source_id, user, "source", conn)
            if row["task_id"] != task_id:
                raise DomainError("NOT_FOUND", status=404)
            if row["data"]["referenced"]:
                raise DomainError("SOURCE_IMMUTABLE", "已使用资料不可修改，请追加新记录", 409)
            if body.supersedes_source_id:
                old = e.store.get(body.supersedes_source_id, user, "source", conn)
                if old["task_id"] != task_id or body.supersedes_source_id == source_id:
                    raise DomainError("VALIDATION_ERROR", "替代关系无效", 422)
            if row["data"]["info"]["role"] == "baseline_card":
                body.approval = "unknown"
            row["data"]["info"].update(body.model_dump(exclude={"schema_version"}))
            for record in row["data"]["records"]:
                record["approval"] = (
                    body.approval if row["data"]["info"]["role"] != "baseline_card" else "unknown"
                )
                record["source_type"] = (
                    "approved_design" if record["approval"] == "approved_design" else "other"
                )
            e.store.put(source_id, user, task_id, "source", row["data"], conn=conn)
            return e.source_info(row)

        return write_idempotent(
            e.db, user, f"requirements/{task_id}/sources/{source_id}", auth[1], body, update
        )

    @app.get(prefix + "/tasks/{task_id}/sources/{source_id}/download")
    async def source_download(task_id: str, source_id: str, user=Depends(identity)):
        row = engine().store.get(source_id, user, "source")
        if row["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        return FileResponse(
            engine().store.file(task_id, user, row["data"]["relative"]),
            filename=row["data"]["info"]["name"],
        )

    @app.post(prefix + "/tasks/{task_id}/runs", response_model=CardRun, status_code=202)
    async def generate(task_id: str, body: CardGenerate, auth=Depends(writer)):
        e = engine()
        value = write_idempotent(
            e.db,
            auth[0],
            f"requirements/{task_id}/runs",
            auth[1],
            body,
            lambda conn: e.create_run(task_id, body, auth[0], conn),
        )
        e.wake.set()
        return value

    @app.get(prefix + "/runs/{run_id}", response_model=CardRun)
    def run(run_id: str, user=Depends(identity)):
        return engine().run(run_id, user)

    @app.post(prefix + "/runs/{run_id}/recover", response_model=CardRun, status_code=202)
    async def recover(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def resume(conn):
            return e.recover_run(run_id, user, conn)

        value = write_idempotent(
            e.db, user, f"requirements/{run_id}/recover", auth[1], body, resume
        )
        e.wake.set()
        return value

    @app.post(prefix + "/runs/{run_id}/pause", response_model=CardRun)
    async def pause(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        # Pausing keeps model sessions alive; /recover continues from saved checkpoints.
        return await engine().pause(run_id, auth[0])

    @app.post(prefix + "/runs/{run_id}/cancel", response_model=CardRun)
    async def cancel(run_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def stop(conn):
            row = e.store.get(run_id, user, "run", conn)
            run = CardRun.model_validate(row["data"]["public"])
            if run.status in {"queued", "running", "result_unknown", "interrupted"}:
                run.cancel_requested = True
                if run.status == "queued":
                    run.status = "cancelled"
                row["data"]["public"] = run.model_dump(mode="json")
                e.store.put(run_id, user, run.task_id, "run", row["data"], run.status, conn)
            return run

        write_idempotent(e.db, user, f"requirements/{run_id}/cancel", auth[1], body, stop)
        row = e.store.get(run_id, user, "run")
        current = e.run(run_id, user)
        if current.cancel_requested and current.status not in {"completed", "cancelled"}:
            pending = [
                cp
                for cp in row["data"]["checkpoints"].values()
                if cp["state"] in {"requested", "unknown"}
            ]
            if row["data"].get("context", {}).get("workflow_version") in {
                "parallel-v2",
                "document-v3",
            }:
                confirmed = all(
                    await asyncio.gather(*(e.client.abort(cp["session_id"]) for cp in pending))
                )
            else:
                confirmed = not pending or await e.client.abort(pending[-1]["session_id"])
            if confirmed:
                if e.active_id == run_id and e.active_task:
                    e.active_task.cancel()
                latest = e.run(run_id, user)
                if latest.cancel_requested and latest.status != "completed":
                    latest.active_stages = []
                    latest.status, latest.error_code, latest.error = (
                        "cancelled",
                        "CANCELLED",
                        "原执行已停止；历史需求保留。",
                    )
                    e.save_run(e.store.get(run_id, user, "run"), latest)

        return e.run(run_id, user)

    @app.get(prefix + "/tasks/{task_id}/versions", response_model=CardVersions)
    async def versions(task_id: str, user=Depends(identity)):
        e = engine()
        e.store.get(task_id, user, "task")
        rows = e.store.list(user, task_id, "version")
        return CardVersions(
            schema_version="1.0",
            items=sorted(
                [CardVersion.model_validate(r["data"]["public"]) for r in rows],
                key=lambda v: v.number,
                reverse=True,
            ),
        )

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}", response_model=CardVersion)
    def version(task_id: str, version_id: str, user=Depends(identity)):
        return engine().version(task_id, version_id, user)

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/diff", response_model=CardDiff)
    async def diff(task_id: str, version_id: str, user=Depends(identity)):
        e = engine()
        version = e.version(task_id, version_id, user)
        row = e.store.get(version_id, user, "version")
        context = e.store.get(version.result.version.run_id, user, "run")["data"]["context"]
        baseline = row["data"].get("baseline_snapshot")
        before_requirements = (
            [r for field in CATEGORIES.values() for r in baseline[field]]
            if baseline
            else [r for items in context.get("imported_requirements", {}).values() for r in items]
        )
        before_issues = baseline["issues"] if baseline else context.get("imported_issues", [])
        before = {item["id"]: item for item in [*before_requirements, *before_issues]}
        after = {
            item.id: item.model_dump(mode="json")
            for item in [*all_requirements(version.result), *version.result.issues]
        }
        comparisons = []
        for change in version.result.change_log:
            old, new = before.get(change.entity_id), after.get(change.entity_id)
            if old is None and new is None:
                continue
            changed = [
                key
                for key in sorted(set(old or {}) | set(new or {}))
                if (old or {}).get(key) != (new or {}).get(key)
            ]
            comparisons.append(
                dict(
                    entity_id=change.entity_id,
                    entity_kind="requirement" if "statement" in (new or old) else "issue",
                    changed_fields=changed,
                    before=old,
                    after=new,
                )
            )
        return {
            "schema_version": "1.0",
            "version_id": version_id,
            "baseline": version.result.baseline.model_dump() if version.result.baseline else None,
            "changes": [c.model_dump() for c in version.result.change_log],
            "baseline_text": row["data"].get("baseline_text", ""),
            "comparisons": comparisons,
        }

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/advice", response_model=CardAdvice)
    async def advice(task_id: str, version_id: str, user=Depends(identity)):
        from apps.orchestrator.requirements_feedback import get_advice

        return get_advice(engine(), task_id, version_id, user)

    @app.put(
        prefix + "/tasks/{task_id}/versions/{version_id}/feedback", response_model=CardFeedback
    )
    async def feedback(task_id: str, version_id: str, body: CardFeedback, auth=Depends(writer)):
        from apps.orchestrator.requirements_feedback import save_feedback

        e, user = engine(), auth[0]
        return write_idempotent(
            e.db,
            user,
            f"requirements/{version_id}/feedback",
            auth[1],
            body,
            lambda conn: save_feedback(e, task_id, version_id, user, body, conn),
        )

    @app.post(
        prefix + "/tasks/{task_id}/versions/{version_id}/refine",
        response_model=CardRun,
        status_code=202,
    )
    async def refine_card(task_id: str, version_id: str, body: CardFeedback, auth=Depends(writer)):
        from apps.orchestrator.requirements_feedback import refine

        e, user = engine(), auth[0]
        run = write_idempotent(
            e.db,
            user,
            f"requirements/{version_id}/refine",
            auth[1],
            body,
            lambda conn: refine(e, task_id, version_id, user, body, conn),
        )
        e.wake.set()
        return run

    @app.post(prefix + "/tasks/{task_id}/versions/{version_id}/exports", response_model=CardVersion)
    async def export(task_id: str, version_id: str, body: EmptyRequest, auth=Depends(writer)):
        e, user = engine(), auth[0]

        def build(conn):
            return e.export_version(task_id, version_id, user, conn)

        return write_idempotent(
            e.db, user, f"requirements/{version_id}/exports", auth[1], body, build
        )

    @app.get(prefix + "/tasks/{task_id}/versions/{version_id}/artifacts/{artifact_id}")
    async def artifact(task_id: str, version_id: str, artifact_id: str, user=Depends(identity)):
        e = engine()
        version = e.version(task_id, version_id, user)
        e.platform.require_owner(artifact_id, user)
        if version.artifact.artifact_id != artifact_id:
            raise DomainError("NOT_FOUND", status=404)
        row = e.store.get(version_id, user, "version")
        path = e.store.file(task_id, user, row["data"]["relative"])
        return FileResponse(
            path,
            filename=version.artifact.name,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
