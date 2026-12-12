from typing import Annotated, Literal

from pydantic import StringConstraints

from .common import ID, Envelope, Model, Time

PipelineStage = Literal["requirements", "strategy", "hardware", "detail", "software"]


class PipelineTaskSummary(Model):
    stage: PipelineStage
    task_id: ID
    name: str
    updated_at: Time
    current_run_id: ID | None
    current_run_status: str | None
    current_version_id: ID | None


class PipelineTasks(Envelope):
    items: list[PipelineTaskSummary]


class PipelineProjectRename(Envelope):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
