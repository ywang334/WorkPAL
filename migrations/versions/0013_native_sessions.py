"""Correlate OpenCode turns and durable tool receipts without changing existing rows."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = depends_on = None


def upgrade():
    from packages.adapters.chat_sessions import metadata

    metadata.create_all(op.get_bind(), checkfirst=True)
    op.execute("""CREATE INDEX IF NOT EXISTS ix_office_admission ON office_execution
        (status, json_extract(data, '$.created_at'), id)""")
    op.execute("""CREATE INDEX IF NOT EXISTS ix_office_conversation_jobs ON office_execution
        (owner_id, json_extract(data, '$.conversation_id'), status)""")


def downgrade():
    from packages.adapters.chat_sessions import metadata

    op.drop_index("ix_office_conversation_jobs", table_name="office_execution")
    op.drop_index("ix_office_admission", table_name="office_execution")
    metadata.drop_all(op.get_bind(), checkfirst=True)
