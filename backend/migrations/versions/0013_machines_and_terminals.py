"""The owner's own machines and shared terminals on them (ADR-201)

machines: computers the platform reaches over SSH (through Tailscale, pinned host key) or that run the small
machine agent (it connects out to the platform with its own token).
terminal_sessions: a shared shell on one machine, who controls it, the agent working in it.
terminal_chunks: the session log (screen output, agent commands, platform notes).

Revision ID: 0013
Revises: 0012
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "machines",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("os", sa.String(16), nullable=False, server_default="linux"),
        sa.Column("connection", sa.String(8), nullable=False, server_default="ssh"),
        sa.Column("token_hash", sa.String(128), nullable=False, server_default=""),
        sa.Column("addresses", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("port", sa.Integer(), nullable=False, server_default="22"),
        sa.Column("username", sa.String(100), nullable=False, server_default=""),
        sa.Column("host_key", sa.Text(), nullable=False, server_default=""),
        sa.Column("info", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
    )
    op.create_table(
        "terminal_sessions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("machine_id", sa.BigInteger(), sa.ForeignKey("machines.id", ondelete="SET NULL"), nullable=True),
        sa.Column("machine_name", sa.String(100), nullable=False, server_default=""),
        sa.Column("conversation_id", sa.BigInteger(), sa.ForeignKey("conversations.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("closed_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("controller", sa.String(16), nullable=False, server_default="owner"),
        sa.Column("agent", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("cols", sa.Integer(), nullable=False, server_default="120"),
        sa.Column("rows", sa.Integer(), nullable=False, server_default="32"),
        sa.Column("output_chars", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "terminal_chunks",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("session_id", sa.BigInteger(), sa.ForeignKey("terminal_sessions.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("source", sa.String(16), nullable=False, server_default="machine"),
        sa.Column("data", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
    )
    op.create_index("ix_terminal_chunks_session", "terminal_chunks", ["session_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_terminal_chunks_session", table_name="terminal_chunks")
    op.drop_table("terminal_chunks")
    op.drop_table("terminal_sessions")
    op.drop_table("machines")
