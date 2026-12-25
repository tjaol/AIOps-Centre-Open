"""Result evaluation and self-improvement: task retrospectives and the experience library (ADR-140)

Revision ID: 0007
Revises: 0006
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.func.now()
    empty_list = sa.text("'[]'::jsonb")
    op.create_table(
        "task_retros",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("task_id", sa.BigInteger(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False,
                  unique=True),
        sa.Column("project_id", sa.BigInteger(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("category", sa.String(32), nullable=False, server_default="general"),
        sa.Column("score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rounds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_pass", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("blocking_findings", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("minor_findings", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("arbitrations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("auto_retries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("test_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Numeric(12, 4), nullable=False, server_default="0"),
        sa.Column("developer_agent_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("reviewer_agent_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("model", sa.String(200), nullable=False, server_default=""),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("went_well", JSONB(), nullable=False, server_default=empty_list),
        sa.Column("shortfalls", JSONB(), nullable=False, server_default=empty_list),
        sa.Column("lesson_ids", JSONB(), nullable=False, server_default=empty_list),
        sa.Column("reflection", sa.Text(), nullable=False, server_default=""),
        sa.Column("reflection_status", sa.String(16), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
    )
    op.create_index("ix_retro_created", "task_retros", ["created_at"])
    op.create_table(
        "lessons",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.BigInteger(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("category", sa.String(32), nullable=False, server_default=""),
        sa.Column("origin", sa.String(16), nullable=False, server_default="review"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("applied", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("helped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("repeats", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_task_ids", JSONB(), nullable=False, server_default=empty_list),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
    )
    op.create_index("ix_lessons_project", "lessons", ["project_id", "status"])


def downgrade() -> None:
    op.drop_table("lessons")
    op.drop_table("task_retros")
