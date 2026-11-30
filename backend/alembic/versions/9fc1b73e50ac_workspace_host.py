"""Record the storage node and strategy of managed workspaces."""

import sqlalchemy as sa

from alembic import op

revision = "9fc1b73e50ac"
down_revision = "8df7741b2c90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("workspace_host", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("workspaces", "workspace_host")
