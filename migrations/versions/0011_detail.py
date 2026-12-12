"""Persist system detailed design tasks and frozen outputs."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    from packages.adapters.detail_store import detail_records
    detail_records.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.drop_table("detail_record")
