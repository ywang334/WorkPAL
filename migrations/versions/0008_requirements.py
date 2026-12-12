"""Persist account-owned requirement cards, immutable inputs and stage checkpoints."""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    from packages.adapters.requirements_store import requirements_records
    requirements_records.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.drop_table("requirements_record")
