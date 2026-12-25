"""Retrospectives of undelivered tasks no longer claim success (ADR-179)

Migration 0009 corrected tasks that had been recorded as "merged" although nothing was merged to cancelled, and
set their retrospective's outcome to cancelled, but left its score and its "做得好" lines as written for a
delivered task. The owner's task #21 then showed "评审认为做不下去" above "✓ 目标达成，已交付 · 测试一次通过", score 45.
For every retrospective whose outcome is not completed: drop the lines only a delivered task may say, put the
outcome first among the shortfalls, and give the score an undelivered task gets (failed 10, cancelled 0).
Data only: no schema change. Downgrade does not undo it.

Revision ID: 0010
Revises: 0009
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

SUCCESS_ONLY = ("目标达成，已交付", "测试一次通过", "没有僵持，不需要仲裁")


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text("""
        SELECT r.id, r.outcome, r.went_well, r.shortfalls, t.state_reason
        FROM task_retros r JOIN tasks t ON t.id = r.task_id
        WHERE r.outcome <> 'completed'
    """)).all()
    for rid, outcome, went_well, shortfalls, reason in rows:
        good = [x for x in went_well or [] if x not in SUCCESS_ONLY]
        bad = list(shortfalls or [])
        if not any(str(x).startswith(("任务失败", "任务已取消", "任务被取消")) for x in bad):
            head = "任务失败，没有交付" if outcome == "failed" else "任务已取消，没有交付"
            why = (reason or "").removeprefix("已取消：").strip()
            bad.insert(0, f"{head}：{why[:200]}" if why else head)
        score = 10 if outcome == "failed" else 0
        conn.execute(sa.text("""
            UPDATE task_retros SET went_well = CAST(:good AS jsonb), shortfalls = CAST(:bad AS jsonb),
                                   score = LEAST(score, :score)
            WHERE id = :id
        """), {"id": rid, "good": json.dumps(good, ensure_ascii=False), "bad": json.dumps(bad, ensure_ascii=False),
               "score": score})


def downgrade() -> None:
    pass
