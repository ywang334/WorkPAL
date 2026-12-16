"""Retire catalog preferences without changing user content or file references."""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = depends_on = None


def upgrade():
    db = op.get_bind()
    for table, column in (
        ("office_resource", "draft"),
        ("office_resource_version", "content"),
        ("office_message", "data"),
    ):
        db.exec_driver_sql(
            f"UPDATE {table} SET {column}=json_remove({column}, '$.tools') "
            f"WHERE json_type({column}, '$.tools') IS NOT NULL"
        )
    db.exec_driver_sql(
        "UPDATE office_execution SET data=json_remove(data,'$.payload.tool_ids') "
        "WHERE json_type(data,'$.payload.tool_ids') IS NOT NULL"
    )
    db.exec_driver_sql("DROP TABLE IF EXISTS office_tool_setting")


def downgrade():
    op.get_bind().exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS office_tool_setting (id VARCHAR PRIMARY KEY, enabled BOOLEAN NOT NULL)"
    )
