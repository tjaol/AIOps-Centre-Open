"""Phase 3: real adapters, tool approvals, degraded runs

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

OLD_STATES = ("draft", "ready", "queued", "running", "reviewing", "rework", "awaiting_approval",
              "completed", "paused", "blocked", "failed", "cancelled")
NEW_STATES = ("draft", "ready", "queued", "running", "awaiting_tool_approval", "reviewing", "rework",
              "awaiting_approval", "completed", "paused", "blocked", "failed", "cancelled")


def _check(states: tuple[str, ...]) -> str:
    return "state IN (" + ",".join(f"'{s}'" for s in states) + ")"


def upgrade() -> None:
    op.drop_constraint("ck_tasks_state", "tasks", type_="check")
    op.create_check_constraint("ck_tasks_state", "tasks", _check(NEW_STATES))
    op.add_column("agent_runs", sa.Column("adapter", sa.String(64), nullable=False, server_default=""))
    op.add_column("agent_runs", sa.Column("degraded_reason", sa.Text(), nullable=False, server_default=""))
    op.add_column("agent_runs", sa.Column("model", sa.String(200), nullable=False, server_default=""))
    # Runs before Phase 3 were all Mock.
    op.execute("UPDATE agent_runs SET adapter = 'mock' WHERE adapter = ''")
    # Display names no longer carry "(MOCK)": the UI shows the adapter in use next to each agent.
    op.execute("UPDATE agent_instances SET display_name = replace(display_name, ' (MOCK)', '')")


def downgrade() -> None:
    op.execute("UPDATE tasks SET state = 'running' WHERE state = 'awaiting_tool_approval'")
    op.drop_constraint("ck_tasks_state", "tasks", type_="check")
    op.create_check_constraint("ck_tasks_state", "tasks", _check(OLD_STATES))
    op.drop_column("agent_runs", "model")
    op.drop_column("agent_runs", "degraded_reason")
    op.drop_column("agent_runs", "adapter")
