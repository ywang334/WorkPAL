"""Fourth-stage storage; previous engineering records remain immutable."""

from sqlalchemy import JSON, Column, Index, String, Table

from packages.adapters.storage import metadata
from packages.adapters.strategy_store import StrategyStore

detail_records = Table(
    "detail_record",
    metadata,
    Column("id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("status", String, nullable=False, default=""),
    Column("data", JSON, nullable=False),
    Index("ix_detail_owner_kind", "owner_id", "kind"),
    Index("ix_detail_task_kind", "task_id", "kind"),
)


class DetailStore(StrategyStore):
    records = detail_records
    folder = "detail"
