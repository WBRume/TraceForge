"""Persist progress across node and provider steps of managed undo."""

import sqlalchemy as sa

from alembic import op

revision = "3469f5b017ae"
down_revision = "9fc1b73e50ac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sdd_task_session_operations", sa.Column("phase", sa.String(32), nullable=True))
    op.add_column("sdd_task_repositories", sa.Column("ref_type", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("sdd_task_repositories", "ref_type")
    op.drop_column("sdd_task_session_operations", "phase")
