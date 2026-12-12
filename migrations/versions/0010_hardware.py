"""Persist physical interfaces, hardware runs and immutable artifacts."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    from packages.adapters.hardware_store import hardware_records
    hardware_records.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.drop_table("hardware_record")
