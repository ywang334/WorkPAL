"""Physical design records, separated from strategy data."""

from sqlalchemy import JSON, Column, Index, String, Table

from packages.adapters.storage import metadata
from packages.adapters.strategy_store import StrategyStore

hardware_records = Table(
    "hardware_record",
    metadata,
    Column("id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("status", String, nullable=False, default=""),
    Column("data", JSON, nullable=False),
    Index("ix_hardware_owner_kind", "owner_id", "kind"),
    Index("ix_hardware_task_kind", "task_id", "kind"),
)


class HardwareStore(StrategyStore):
    records = hardware_records
    folder = "hardware"
