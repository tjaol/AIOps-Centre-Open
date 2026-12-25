"""Usage of conversations, brainstorms and video summaries (ADR-252)

usage_records may now belong to something that is not a task run: run_id and project_id become optional, `source`
says what it was (run / chat / brainstorm / terminal / video / reflect / lessons) and agent_instance_id whose account
paid. Existing rows are task runs and stay as they are.

Revision ID: 0018
Revises: 0017
"""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("usage_records", sa.Column("source", sa.String(16), nullable=False, server_default="run"))
    op.add_column("usage_records", sa.Column("agent_instance_id", sa.String(64), nullable=True))
    op.alter_column("usage_records", "run_id", nullable=True)
    op.alter_column("usage_records", "project_id", nullable=True)


def downgrade() -> None:
    op.execute("DELETE FROM usage_records WHERE run_id IS NULL OR project_id IS NULL")
    op.alter_column("usage_records", "project_id", nullable=False)
    op.alter_column("usage_records", "run_id", nullable=False)
    op.drop_column("usage_records", "agent_instance_id")
    op.drop_column("usage_records", "source")
