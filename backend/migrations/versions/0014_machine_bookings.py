"""Shared booking timetable for the owner's machines (ADR-202)

machine_bookings: who has a machine from when to when, and for what.
machine_shares: a link that lets one other person see one machine's timetable and book it (nothing else).

Revision ID: 0014
Revises: 0013
"""
import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "machine_shares",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("machine_id", sa.BigInteger(), sa.ForeignKey("machines.id", ondelete="CASCADE"), nullable=False),
        sa.Column("label", sa.String(60), nullable=False, server_default=""),
        sa.Column("machine_user", sa.String(64), nullable=False, server_default=""),
        sa.Column("token", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "machine_bookings",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("machine_id", sa.BigInteger(), sa.ForeignKey("machines.id", ondelete="CASCADE"), nullable=False),
        sa.Column("who", sa.String(60), nullable=False, server_default=""),
        sa.Column("purpose", sa.Text(), nullable=False, server_default=""),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(16), nullable=False, server_default="owner"),
        sa.Column("share_id", sa.BigInteger(), sa.ForeignKey("machine_shares.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_machine_bookings_machine", "machine_bookings", ["machine_id", "start_at"])


def downgrade() -> None:
    op.drop_index("ix_machine_bookings_machine", table_name="machine_bookings")
    op.drop_table("machine_bookings")
    op.drop_table("machine_shares")
