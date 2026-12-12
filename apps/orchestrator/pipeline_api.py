"""Owner-scoped operations on the projects shared by the five stages."""

from fastapi import Depends
from sqlalchemy import and_, func, or_, select

from packages.adapters.pipeline_records import DELETED_PROJECT
from packages.contracts.pipeline import PipelineProjectRename, PipelineStage, PipelineTasks
from packages.domain.core import DomainError

PROJECT_NAMES = {
    "requirements": "module_name",
    "strategy": "project",
    "hardware": "project",
    "detail": "project",
    "software": "project",
}


def project_name(records, field):
    return func.coalesce(
        records.c.data["pipeline_name"].as_string(),
        records.c.data["public"][field].as_string(),
    )


def matching_project_tasks(records, field, user, name):
    return (
        records.c.owner_id == user,
        records.c.kind == "task",
        records.c.status != DELETED_PROJECT,
        project_name(records, field) == name,
    )


def install_pipeline_routes(app, identity, writer, write_idempotent):
    def find_project(conn, stage, task_id, user):
        records = getattr(app.state, stage).store.records
        row = conn.execute(
            select(project_name(records, PROJECT_NAMES[stage]), records.c.status).where(
                records.c.id == task_id,
                records.c.owner_id == user,
                records.c.kind == "task",
            )
        ).first()
        if row is None:
            raise DomainError("NOT_FOUND", "项目不存在。", 404)
        return row

    @app.get("/api/v1/pipeline/tasks", response_model=PipelineTasks)
    def list_pipeline_tasks(user=Depends(identity)):
        items = []
        with app.state.db.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            for stage, name_field in PROJECT_NAMES.items():
                records = getattr(app.state, stage).store.records
                latest = records.alias("latest_run")
                public = records.c.data["public"]
                run_id = public["current_run_id"].as_string()
                updated = public["updated_at"].as_string()
                rows = conn.execute(
                    select(
                        records.c.id.label("task_id"),
                        project_name(records, name_field).label("name"),
                        updated.label("updated_at"),
                        run_id.label("current_run_id"),
                        latest.c.status.label("current_run_status"),
                        public["current_version_id"].as_string().label("current_version_id"),
                    )
                    .select_from(
                        records.outerjoin(
                            latest,
                            and_(
                                latest.c.id == run_id,
                                latest.c.kind == "run",
                                latest.c.owner_id == user,
                                latest.c.task_id == records.c.id,
                            ),
                        )
                    )
                    .where(
                        records.c.owner_id == user,
                        records.c.kind == "task",
                        records.c.status != DELETED_PROJECT,
                    )
                    .order_by(updated.desc())
                    .limit(100)
                ).mappings()
                items.extend(dict(row, stage=stage) for row in rows)
        return PipelineTasks(schema_version="1.0", items=items)

    @app.patch("/api/v1/pipeline/projects/{stage}/{task_id}", status_code=204)
    async def rename_project(
        stage: PipelineStage, task_id: str, body: PipelineProjectRename, auth=Depends(writer)
    ):
        user, key = auth

        def rename(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            name, status = find_project(conn, stage, task_id, user)
            if status == DELETED_PROJECT:
                raise DomainError("NOT_FOUND", "项目不存在。", 404)
            if name == body.name:
                return
            for member, field in PROJECT_NAMES.items():
                records = getattr(app.state, member).store.records
                if conn.execute(
                    select(records.c.id).where(
                        *matching_project_tasks(records, field, user, body.name)
                    ).limit(1)
                ).first():
                    raise DomainError("PROJECT_NAME_CONFLICT", "已有同名项目，请换一个名称。", 409)
                conn.execute(
                    records.update()
                    .where(*matching_project_tasks(records, field, user, name))
                    .values(data=func.json_set(records.c.data, "$.pipeline_name", body.name))
                )

        write_idempotent(app.state.db, user, f"pipeline/projects/{stage}/{task_id}", key, body, rename)

    @app.delete("/api/v1/pipeline/projects/{stage}/{task_id}", status_code=204)
    async def delete_project(stage: PipelineStage, task_id: str, auth=Depends(writer)):
        user = auth[0]
        with app.state.db.engine.begin() as conn:
            # Serialize the eligibility check and updates with stage starts and recovery.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            name, status = find_project(conn, stage, task_id, user)
            if status == DELETED_PROJECT:
                # The same task ID stays safe to retry even after a new project reuses the name.
                return

            for member, field in PROJECT_NAMES.items():
                engine = getattr(app.state, member)
                records = engine.store.records
                matching_tasks = matching_project_tasks(records, field, user, name)
                task_ids = select(records.c.id).where(*matching_tasks)
                runs = conn.execute(
                    select(records.c.id, records.c.status, records.c.data["checkpoints"]).where(
                        records.c.owner_id == user,
                        records.c.kind == "run",
                        records.c.task_id.in_(task_ids),
                        or_(
                            records.c.status.not_in(("completed", "cancelled")),
                            records.c.id == engine.active_id,
                        ),
                    )
                )
                if any(
                    run_id == engine.active_id
                    or status in {"queued", "running"}
                    or any(
                        checkpoint["state"] in {"requested", "unknown"}
                        for checkpoint in (checkpoints or {}).values()
                    )
                    for run_id, status, checkpoints in runs
                ):
                    raise DomainError(
                        "PROJECT_BUSY", "项目还有执行尚未结束。请在对应阶段结束执行后再删除。", 409
                    )
                conn.execute(records.update().where(*matching_tasks).values(status=DELETED_PROJECT))
