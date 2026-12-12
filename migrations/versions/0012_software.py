"""Control software source generation records."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = depends_on = None


def upgrade():
    from packages.adapters.software_store import software_records
    software_records.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.drop_table("software_record")
