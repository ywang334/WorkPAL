"""Add member policies, invitations and usage records without changing existing accounts."""

from alembic import op

from packages.adapters.administration import groups, holds, invites, policies, usage

revision = "0016"
down_revision = "0015"
branch_labels = depends_on = None
tables = (groups, policies, invites, usage, holds)


def upgrade():
    for table in tables:
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    for table in reversed(tables):
        table.drop(op.get_bind(), checkfirst=True)
