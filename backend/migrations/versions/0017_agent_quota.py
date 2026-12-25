"""Each Claude account's plan quota as last read (ADR-220)

agent_instances.quota_json: the latest reading of every plan window (5-hour, 7-day), the learnt 5-hour token
ceiling and the state of the usage probe. {} = never read. Additive: nothing existing changes.

Revision ID: 0017
Revises: 0016
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_instances",
                  sa.Column("quota_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("agent_instances", "quota_json")
