"""Fifth-stage records share ownership and backup conventions with prior stages."""

from sqlalchemy import JSON, Column, Index, String, Table

from packages.adapters.storage import metadata
from packages.adapters.strategy_store import StrategyStore

software_records = Table(
    "software_record", metadata,
    Column("id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("status", String, nullable=False, default=""),
    Column("data", JSON, nullable=False),
    Index("ix_software_owner_kind", "owner_id", "kind"),
    Index("ix_software_task_kind", "task_id", "kind"),
)


class SoftwareStore(StrategyStore):
    records = software_records
    folder = "software"
