"""Persist control strategy inputs, checkpoints and reviewable versions."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    from packages.adapters.strategy_store import strategy_records

    strategy_records.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.drop_table("strategy_record")
