"""Brainstorm discussions keep their settings on the conversation (ADR-198)

Adds conversations.options (JSONB, default {}): for kind "brainstorm" the participants, the mode (free / debate),
the rounds and each participant's side. Existing conversations get {} and behave as before.

Revision ID: 0012
Revises: 0011
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("options", JSONB(), nullable=False,
                                             server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("conversations", "options")
