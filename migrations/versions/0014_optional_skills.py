"""Retire the generated default skill unless a user resource depends on it."""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = depends_on = None


def upgrade():
    db = op.get_bind()
    skill = "builtin-skill-general-assistant"
    agent = "builtin-agent-general-assistant"
    if not db.exec_driver_sql(
        "SELECT 1 FROM office_resource WHERE id=? AND kind='skill' AND builtin=1", (skill,)
    ).first():
        return
    for table, column, key in (
        ("office_resource", "draft", "id"),
        ("office_resource_version", "content", "resource_id"),
    ):
        if db.exec_driver_sql(
            f"""SELECT 1 FROM {table} AS r, json_each(r.{column}, '$.skills') AS s
                WHERE r.{key} != ? AND json_extract(s.value, '$.id') = ? LIMIT 1""",
            (agent, skill),
        ).first():
            return
    if db.exec_driver_sql(
        """SELECT 1 FROM office_execution WHERE status IN ('queued','running')
            AND json_extract(data,'$.payload.skill.id')=?""",
        (skill,),
    ).first():
        return
    db.exec_driver_sql("DELETE FROM office_resource_version WHERE resource_id=?", (skill,))
    db.exec_driver_sql("DELETE FROM office_resource WHERE id=? AND builtin=1", (skill,))


def downgrade():
    # Built-ins are populated by the running installation.
    pass
