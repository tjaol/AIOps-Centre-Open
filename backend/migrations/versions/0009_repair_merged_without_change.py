"""Repair tasks recorded as "merged into main" that delivered nothing (ADR-170)

Before ADR-165 a task whose commit main already contained still went through review, approval and the
merge, and the merge recorded main's unchanged head as its result: the task showed "completed / merged into
main" although nothing was merged (the owner's task #21, "修复 CI"). `git merge --no-ff` always makes a new
merge commit when it merges anything, so a delivery whose merge result is the task's own commit merged
nothing. Such tasks become cancelled with the reason "已取消：没有可交付的改动", and the timeline and the
audit log say so. Tasks other tasks depend on are left alone (a cancelled dependency would hold them up).
Data only: no schema change. Downgrade does not undo the repair.

Revision ID: 0009
Revises: 0008
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

REASON = "已取消：没有可交付的改动"
DETAIL = ("当时合并的提交 main 已经包含，什么都没合进去，却记成了“已合并进 main”；"
          "已改正为取消（ADR-165/170 数据修复）")


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text("""
        SELECT t.id, t.project_id, t.version, t.state_reason, d.payload
        FROM tasks t
        JOIN LATERAL (SELECT e.payload FROM task_events e
                      WHERE e.task_id = t.id AND e.event_type = 'task.delivered'
                      ORDER BY e.id DESC LIMIT 1) d ON true
        WHERE t.state = 'completed'
          AND d.payload->>'merge_commit_sha' IS NOT NULL
          AND d.payload->>'merge_commit_sha' = d.payload->>'commit_sha'
          AND NOT EXISTS (SELECT 1 FROM task_dependencies x WHERE x.depends_on_task_id = t.id)
        ORDER BY t.id
    """)).all()
    for task_id, project_id, version, old_reason, delivered in rows:
        sha = (delivered or {}).get("commit_sha")
        conn.execute(sa.text("""
            UPDATE tasks SET state = 'cancelled', state_reason = :reason, version = version + 1, updated_at = now()
            WHERE id = :id AND state = 'completed'
        """), {"id": task_id, "reason": REASON})
        events = [
            ("task.state_changed", {"from": "completed", "to": "cancelled", "actor": "system", "reason": REASON,
                                    "version": version + 1, "repair": "0009"}),
            ("task.nothing_to_deliver", {"commit_sha": sha, "repair": "0009", "detail": DETAIL}),
        ]
        for event_type, payload in events:
            conn.execute(sa.text("""
                INSERT INTO task_events (project_id, task_id, seq, event_type, actor_role, payload, created_at)
                SELECT :project_id, :task_id, COALESCE(MAX(seq), 0) + 1, :event_type, 'system',
                       CAST(:payload AS jsonb), now()
                FROM task_events WHERE task_id = :task_id
            """), {"project_id": project_id, "task_id": task_id, "event_type": event_type,
                   "payload": json.dumps(payload, ensure_ascii=False)})
        # Its retrospective (ADR-140) counted it as a finished task; it was not.
        conn.execute(sa.text("UPDATE task_retros SET outcome = 'cancelled' WHERE task_id = :id"), {"id": task_id})
        conn.execute(sa.text("""
            INSERT INTO audit_logs (actor_type, actor_id, action, target_type, target_id, before_json, after_json,
                                    ip, created_at)
            VALUES ('system', 'migration-0009', 'task.repair_nothing_delivered', 'task', :id,
                    CAST(:before AS jsonb), CAST(:after AS jsonb), '', now())
        """), {"id": str(task_id),
               "before": json.dumps({"state": "completed", "state_reason": old_reason}, ensure_ascii=False),
               "after": json.dumps({"state": "cancelled", "state_reason": REASON, "commit_sha": sha},
                                   ensure_ascii=False)})


def downgrade() -> None:
    # A data repair: going back a schema version does not make these tasks "merged" again.
    pass
