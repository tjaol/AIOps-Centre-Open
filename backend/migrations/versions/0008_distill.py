"""Mistakes distilled into lesson documents (ADR-166)

Revision ID: 0008
Revises: 0007
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.func.now()
    op.create_table(
        "incidents",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.BigInteger(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("signature", sa.String(64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("task_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("lesson_id", sa.BigInteger(), sa.ForeignKey("lessons.id", ondelete="SET NULL"), nullable=True),
        sa.Column("first_seen", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), server_default=now, nullable=False),
    )
    op.create_index("ix_incidents_sig", "incidents", ["project_id", "signature"])
    op.add_column("lessons", sa.Column("title", sa.String(200), nullable=False, server_default=""))
    op.add_column("lessons", sa.Column("symptom", sa.Text(), nullable=False, server_default=""))
    op.add_column("lessons", sa.Column("root_cause", sa.Text(), nullable=False, server_default=""))
    op.add_column("lessons", sa.Column("check_hint", sa.Text(), nullable=False, server_default=""))
    op.add_column("lessons", sa.Column("incidents", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("lessons", sa.Column("merged_into", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    for col in ("merged_into", "incidents", "check_hint", "root_cause", "symptom", "title"):
        op.drop_column("lessons", col)
    op.drop_table("incidents")
