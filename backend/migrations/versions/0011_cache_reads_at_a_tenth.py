"""Budgets count cache reads at a tenth (ADR-189)

The Claude Code adapter used to add cache_read_input_tokens to input_tokens at full weight. In the owner's data 97 %
of all tokens were input, mostly cache reads that cost a tenth, so the 2M incubation budget, the per-task budgets
and the 30 % incubation cap stopped work (task #37) when the real spend was a fraction of it.

Adds usage_records.cache_read_tokens (raw count; input_tokens now holds fresh + cache writes + 0.1 x cache reads)
and corrects the old Claude records from what Claude Code reported as their cost:
    weighted input = (cost - output x output price) / input price
which is fresh + 0.1 x reads whatever the split was (writes count a little more, as they cost). The value is kept
between a tenth of the old number and the old number. Records of a model without a known price, records without a
cost and Codex records (no cost and no split were stored) are left as they were.
Downgrade drops the column; it does not put the full-weight numbers back.

Revision ID: 0011
Revises: 0010
"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

# USD per million tokens (input, output): list prices Claude Code computes total_cost_usd from
PRICES = {
    "claude-fable-5-2": (8.0, 40.0), "claude-mythos-5-2": (8.0, 40.0),
    "claude-fable-5-1": (10.0, 50.0), "claude-mythos-5-1": (10.0, 50.0), "claude-fable-5": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0), "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0), "claude-opus-4-7": (5.0, 25.0), "claude-opus-4-6": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0), "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-5-5": (0.1, 0.5), "claude-haiku-4-5": (1.0, 5.0),
}


def price(model: str) -> tuple[float, float] | None:
    best = max((k for k in PRICES if model.startswith(k)), key=len, default=None)
    return PRICES[best] if best else None


def weighted(total_in: int, out: int, cost: float, p: tuple[float, float]) -> tuple[int, int]:
    """(budget input tokens, estimated cache reads) of an old record."""
    w = (cost - out * p[1] / 1e6) / (p[0] / 1e6)
    w = int(round(min(total_in, max(0.1 * total_in, w))))
    reads = int(round((total_in - w) / 0.9))
    return w, min(reads, total_in)


def upgrade() -> None:
    op.add_column("usage_records", sa.Column("cache_read_tokens", sa.BigInteger(), nullable=True))
    conn = op.get_bind()
    rows = conn.execute(sa.text("""
        SELECT id, model, input_tokens, COALESCE(output_tokens, 0), estimated_cost FROM usage_records
        WHERE provider = 'claude_code' AND source_accuracy = 'reported'
          AND input_tokens > 0 AND estimated_cost > 0""")).all()
    for rid, model, total_in, out, cost in rows:
        p = price(str(model or ""))
        if p is None:
            continue
        w, reads = weighted(int(total_in), int(out), float(cost), p)
        conn.execute(sa.text("UPDATE usage_records SET input_tokens = :w, cache_read_tokens = :r WHERE id = :id"),
                     {"w": w, "r": reads, "id": rid})


def downgrade() -> None:
    op.drop_column("usage_records", "cache_read_tokens")
