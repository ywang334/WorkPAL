"""Keep deleted projects out of owner-facing task and result queries."""

from sqlalchemy import JSON, func, select, type_coerce

DELETED_PROJECT = "deleted"


def keep_pipeline_name(records, data):
    # Stage updates replace the engineering record. Keep its workspace name with it.
    return func.json_patch(
        type_coerce(data, JSON),
        func.json_object("pipeline_name", records.c.data["pipeline_name"].as_string()),
    )


def visible_project_record(records):
    task = records.alias("deleted_task")
    return (
        ~select(task.c.id)
        .where(
            task.c.id == records.c.task_id,
            task.c.owner_id == records.c.owner_id,
            task.c.kind == "task",
            task.c.status == DELETED_PROJECT,
        )
        .correlate(records)
        .exists()
    )
