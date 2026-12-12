"""Strategy records are isolated from first-stage cards in the existing database."""

from pathlib import Path

from sqlalchemy import JSON, Column, Index, String, Table, select

from packages.adapters.model_selection import capture_model
from packages.adapters.pipeline_records import keep_pipeline_name, visible_project_record
from packages.adapters.storage import metadata
from packages.domain.core import DomainError

strategy_records = Table(
    "strategy_record",
    metadata,
    Column("id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("status", String, nullable=False, default=""),
    Column("data", JSON, nullable=False),
    Index("ix_strategy_owner_kind", "owner_id", "kind"),
    Index("ix_strategy_task_kind", "task_id", "kind"),
)


class StrategyStore:
    records = strategy_records
    folder = "strategy"

    def __init__(self, db, platform):
        self.db, self.platform = db, platform
        self.root = db.root / self.folder
        legacy = db.root.parent / self.folder
        # Preserve isolated verification runs made before storage was placed
        # under the standard backup boundary. New deployments use state/strategy.
        if db.root.name == "backend" and legacy.is_dir() and not self.root.exists():
            self.root = legacy
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get(self, key, owner=None, kind=None, conn=None):
        if conn is None:
            with self.db.engine.connect() as conn:
                return self.get(key, owner, kind, conn)
        if owner is not None:
            self.platform.require_owner(key, owner, conn)
        query = select(self.records).where(self.records.c.id == key)
        if owner is not None:
            query = query.where(self.records.c.owner_id == owner, visible_project_record(self.records))
        if kind:
            query = query.where(self.records.c.kind == kind)
        row = conn.execute(query).mappings().first()
        if row is None:
            raise DomainError("NOT_FOUND", "控制策略记录不存在", 404)
        return dict(row)

    def list(self, owner=None, task_id=None, kind=None, conn=None, *, status=None):
        if conn is None:
            with self.db.engine.connect() as conn:
                return self.list(owner, task_id, kind, conn, status=status)
        query = select(self.records)
        for column, value in (("owner_id", owner), ("task_id", task_id), ("kind", kind), ("status", status)):
            if value is not None:
                query = query.where(self.records.c[column] == value)
        if owner is not None:
            query = query.where(visible_project_record(self.records))
        return [dict(row) for row in conn.execute(query).mappings()]

    def put(self, key, owner, task_id, kind, data, status="", conn=None):
        if conn is None:
            with self.db.engine.begin() as conn:
                return self.put(key, owner, task_id, kind, data, status, conn)
        self.platform.claim(key, owner, conn)
        old = conn.execute(
            select(self.records.c.id).where(self.records.c.id == key)
        ).first()
        values = dict(owner_id=owner, task_id=task_id, kind=kind, status=status, data=data)
        if old:
            if kind == "task":
                values["data"] = keep_pipeline_name(self.records, data)
            conn.execute(
                self.records.update().where(self.records.c.id == key).values(**values)
            )
        else:
            if kind == "run":
                capture_model(conn, key)
            conn.execute(self.records.insert().values(id=key, **values))

    def public(self, key, owner=None, kind="run"):
        with self.db.engine.connect() as conn:
            if owner is not None:
                self.platform.require_owner(key, owner, conn)
            query = select(self.records.c.data["public"]).where(
                self.records.c.id == key, self.records.c.kind == kind
            )
            if owner is not None:
                query = query.where(self.records.c.owner_id == owner, visible_project_record(self.records))
            value = conn.execute(query).scalar_one_or_none()
            if value is None:
                raise DomainError("NOT_FOUND", "控制策略记录不存在", 404)
            return value

    def directory(self, task_id, owner=None):
        row = self.get(task_id, owner, "task")
        path = self.root / row["owner_id"] / task_id
        if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
            raise DomainError("FILE_UNAVAILABLE", status=404)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def file(self, task_id, owner, relative):
        root = self.directory(task_id, owner)
        path = root / Path(relative)
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(root.resolve())
            or not path.is_file()
        ):
            raise DomainError("FILE_UNAVAILABLE", status=404)
        return path
