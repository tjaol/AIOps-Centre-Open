"""ADR-170: migration 0009 repairs tasks recorded as "merged into main" that merged nothing (the owner's #21)."""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from app.db import get_engine, session_scope
from app.models import AuditLog, Task, TaskEvent
from app.services.events import append_event

API = "/api/v1"
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0009_repair_merged_without_change.py"


def _upgrade():
    spec = importlib.util.spec_from_file_location("m0009", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with get_engine().begin() as conn, Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()


def _delivered(client, project, title, merge_same):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title,
                                            "acceptance_criteria": ["x"]}).json()["id"]
    commit = f"{tid:040d}"
    with session_scope() as s:
        task = s.get(Task, tid)
        task.state, task.state_reason = "completed", "merged into main"
        append_event(s, task, "task.delivered", {"branch": "main", "commit_sha": commit, "approval_id": 1,
                                                 "merge_commit_sha": commit if merge_same else "f" * 40})
    return tid


def test_a_task_merged_with_no_change_becomes_cancelled_and_says_why(client, project):
    nothing = _delivered(client, project, "fix CI (nothing merged)", merge_same=True)
    real = _delivered(client, project, "a real delivery", merge_same=False)
    needed = _delivered(client, project, "nothing merged, but another task waits for it", merge_same=True)
    waiting = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "after",
                                                "acceptance_criteria": ["x"], "depends_on": [needed]}).json()["id"]
    with session_scope() as s:
        s.execute(text("INSERT INTO task_retros (task_id, project_id, outcome) VALUES (:t, :p, 'completed')"),
                  {"t": nothing, "p": project["id"]})
        if not s.execute(text("SELECT 1 FROM task_dependencies WHERE task_id = :w"), {"w": waiting}).first():
            s.execute(text("INSERT INTO task_dependencies (task_id, depends_on_task_id) VALUES (:w, :n)"),
                      {"w": waiting, "n": needed})
        version = s.get(Task, nothing).version

    _upgrade()
    _upgrade()   # running it again changes nothing more

    with session_scope() as s:
        t = s.get(Task, nothing)
        assert t.state == "cancelled" and t.state_reason == "已取消：没有可交付的改动" and t.version == version + 1
        types = [e.event_type for e in s.scalars(select(TaskEvent).where(TaskEvent.task_id == nothing)
                                                 .order_by(TaskEvent.seq))]
        assert types[-2:] == ["task.state_changed", "task.nothing_to_deliver"]
        assert types.count("task.state_changed") == 1
        outcome = s.execute(text("SELECT outcome FROM task_retros WHERE task_id = :t"), {"t": nothing}).scalar()
        assert outcome == "cancelled"
        audits = list(s.scalars(select(AuditLog).where(AuditLog.action == "task.repair_nothing_delivered")))
        assert [a.target_id for a in audits] == [str(nothing)] and audits[0].before_json["state"] == "completed"
        assert s.get(Task, real).state == "completed"      # merged something: untouched
        assert s.get(Task, needed).state == "completed"    # another task depends on it: untouched
    # The task page shows the new state and its timeline.
    view = client.get(f"{API}/tasks/{nothing}").json()
    assert view["state"] == "cancelled"
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{nothing}/events").json()]
    assert "task.nothing_to_deliver" in events
