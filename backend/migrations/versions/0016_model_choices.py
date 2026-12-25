"""Models read from each agent's account, and the record of which model each run used (ADR-215)

agent_instances.models_json: the account's own model list, as last read.
model_choices: one row per real run: the model it was started with, who chose it (the owner's setting or the
platform), why, and the owner's feedback on the choice.

Revision ID: 0016
Revises: 0015
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_instances",
                  sa.Column("models_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.create_table(
        "model_choices",
        sa.Column("run_id", sa.BigInteger(), sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("task_id", sa.BigInteger(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_instance_id", sa.String(64), nullable=False),
        sa.Column("provider_id", sa.String(64), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200), nullable=False, server_default=""),
        sa.Column("source", sa.String(16), nullable=False, server_default="default"),
        sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("tier", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reason_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("feedback", sa.String(16), nullable=False, server_default=""),
        sa.Column("feedback_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("feedback_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("feedback_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_model_choices_created", "model_choices", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_model_choices_created", table_name="model_choices")
    op.drop_table("model_choices")
    op.drop_column("agent_instances", "models_json")
