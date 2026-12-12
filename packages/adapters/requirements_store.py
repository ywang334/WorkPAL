"""Fixed requirement-workflow records in the existing SQLite database."""

from pathlib import Path

from sqlalchemy import JSON, Column, Index, String, Table, select

from packages.adapters.model_selection import capture_model
from packages.adapters.pipeline_records import keep_pipeline_name, visible_project_record
from packages.adapters.storage import metadata
from packages.domain.core import DomainError

requirements_records = Table(
    "requirements_record",
    metadata,
    Column("id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("status", String, nullable=False, default=""),
    Column("data", JSON, nullable=False),
    Index("ix_requirements_owner_kind", "owner_id", "kind"),
    Index("ix_requirements_task_kind", "task_id", "kind"),
)


class RequirementsStore:
    records = requirements_records

    def __init__(self, db, platform):
        self.db, self.platform = db, platform
        repository = Path(__file__).resolve().parents[2]
        self.root = (
            repository / "var/requirements"
            if db.root == repository / "var/backend"
            else db.root / "requirements"
        )
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get(self, key, owner=None, kind=None, conn=None):
        if conn is None:
            with self.db.engine.connect() as conn:
                return self.get(key, owner, kind, conn)
        query = select(requirements_records).where(requirements_records.c.id == key)
        if owner is not None:
            self.platform.require_owner(key, owner, conn)
            query = query.where(requirements_records.c.owner_id == owner, visible_project_record(requirements_records))
        if kind:
            query = query.where(requirements_records.c.kind == kind)
        row = conn.execute(query).mappings().first()
        if row is None:
            raise DomainError("NOT_FOUND", "测控需求记录不存在", 404)
        return dict(row)

    def list(self, owner=None, task_id=None, kind=None, conn=None, *, status=None):
        if conn is None:
            with self.db.engine.connect() as conn:
                return self.list(owner, task_id, kind, conn, status=status)
        query = select(requirements_records)
        for column, value in (("owner_id", owner), ("task_id", task_id), ("kind", kind), ("status", status)):
            if value is not None:
                query = query.where(requirements_records.c[column] == value)
        if owner is not None:
            query = query.where(visible_project_record(requirements_records))
        return [dict(row) for row in conn.execute(query).mappings()]

    def public(self, key, owner=None, kind="run"):
        """Poll status without loading immutable input and every checkpoint."""
        with self.db.engine.connect() as conn:
            if owner is not None:
                self.platform.require_owner(key, owner, conn)
            query = select(requirements_records.c.data["public"]).where(
                requirements_records.c.id == key, requirements_records.c.kind == kind
            )
            if owner is not None:
                query = query.where(requirements_records.c.owner_id == owner, visible_project_record(requirements_records))
            value = conn.execute(query).scalar_one_or_none()
            if value is None:
                raise DomainError("NOT_FOUND", "测控需求记录不存在", 404)
            return value

    def put(self, key, owner, task_id, kind, data, status="", conn=None):
        if conn is None:
            with self.db.engine.begin() as conn:
                return self.put(key, owner, task_id, kind, data, status, conn)
        self.platform.claim(key, owner, conn)
        old = conn.execute(
            select(requirements_records.c.id).where(requirements_records.c.id == key)
        ).first()
        values = dict(owner_id=owner, task_id=task_id, kind=kind, status=status, data=data)
        if old:
            if kind == "task":
                values["data"] = keep_pipeline_name(self.records, data)
            conn.execute(
                requirements_records.update()
                .where(requirements_records.c.id == key)
                .values(**values)
            )
        else:
            if kind == "run":
                capture_model(conn, key)
            conn.execute(requirements_records.insert().values(id=key, **values))

    def directory(self, task_id, owner=None):
        row = self.get(task_id, owner, "task")
        path = self.root / row["owner_id"] / row["data"]["slug"]
        if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
            raise DomainError("FILE_UNAVAILABLE", "工作目录不可用", 404)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def file(self, task_id, owner, relative):
        root = self.directory(task_id, owner)
        path = root / relative
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(root.resolve())
            or not path.is_file()
        ):
            raise DomainError("FILE_UNAVAILABLE", "文件不可用", 404)
        return path
