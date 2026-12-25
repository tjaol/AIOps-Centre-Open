"""ADR-180 (the owner, 2026-12-11, the overview's 需要注意 list): stopped tasks whose problem is gone are cleared by a
periodic sweep; real problems stay and are worded in Chinese; a project budget block is not "waiting for usage" and
is not retried every minute."""

from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.models import Task, TaskEvent
from app.services import attention, explain, incubator, proof, stale, waiting
from app.services.events import append_event
from tests.conftest import drain

API = "/api/v1"
CONFLICT = ("merge_conflict: merge conflict: Auto-merging .gitignore\n"
            "CONFLICT (add/add): Merge conflict in .gitignore\n"
            "Auto-merging README.md\nCONFLICT (content): Merge conflict in README.md")
BUDGET = ("usage_limit: incubated project '文件名冲突合并助手' used 2,321,676 tokens "
          "(its incubation budget 2,000,000); "
          "raise it on the Incubator page, then retry")


def _task(client, project, scenario="happy", **meta):
    body = {"project_id": project["id"], "title": "t", "acceptance_criteria": ["x"],
            "metadata_json": {"mock_scenario": scenario, **meta}}
    tid = client.post(f"{API}/tasks", json=body).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return tid


def _block(tid, reason, **meta):
    with session_scope() as s:
        task = s.get(Task, tid)
        task.state, task.state_reason = "blocked", reason
        task.metadata_json = {**task.metadata_json, **meta}


def _state(tid):
    with session_scope() as s:
        task = s.get(Task, tid)
        return task.state, task.state_reason


def _sweep(now=None):
    with session_scope() as s:
        return stale.sweep(s, now, force=True)


def test_a_ci_fix_blocked_on_a_merge_conflict_is_cleared_once_ci_is_green(client, project, monkeypatch):
    # Tasks #34 / #40: the fix lost a merge race, while other tasks had already made the project's CI green.
    tid = _task(client, project, kind="ci_fix")
    _block(tid, CONFLICT, last_failure_kind="merge_conflict")
    monkeypatch.setattr(proof, "default_green", lambda p: False)
    assert _sweep() == [] and _state(tid)[0] == "blocked"   # CI still red: a real problem, it stays

    monkeypatch.setattr(proof, "default_green", lambda p: True)
    assert _sweep() == [tid]
    state, reason = _state(tid)
    assert state == "cancelled" and reason.startswith("自动清理") and "CI 已经是绿的" in reason
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert "task.stale_cleared" in events
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "stale_cleared" and ex["actions"] == ["clone"]
    with session_scope() as s:
        assert not [i for i in attention.attention_items(s) if i.get("task_id") == tid]


def test_a_follow_up_with_nothing_to_deliver_is_cleared_when_its_task_ended(client, project):
    # Task #41: a question about the cancelled #21; the round changed nothing because main already had it.
    first = _task(client, project)
    client.post(f"{API}/tasks/{first}/cancel")
    tid = _task(client, project, "no_change", follow_up_of=first)
    assert _state(tid)[0] == "blocked"
    assert _sweep() == [tid] and _state(tid)[0] == "cancelled"


def test_nothing_to_deliver_waits_for_the_owner_then_is_cleared_after_the_idle_hours(client, project):
    tid = _task(client, project, "no_change")
    now = datetime.now(UTC)
    assert _sweep(now + timedelta(hours=2)) == [] and _state(tid)[0] == "blocked"
    assert _sweep(now + timedelta(hours=25)) == [tid]
    assert "24 小时没人处理" in _state(tid)[1]


def test_real_problems_stay_and_the_alert_is_in_chinese(client, project):
    tid = _task(client, project)
    _block(tid, CONFLICT, last_failure_kind="merge_conflict")
    assert _sweep(datetime.now(UTC) + timedelta(days=30)) == []
    with session_scope() as s:
        item = next(i for i in attention.attention_items(s) if i.get("task_id") == tid)
    assert item["kind"] == "task_blocked" and item["headline"] == "合并进 main 时有冲突"
    assert "重试" in item["fix"] and explain.is_english(item["reason"])
    # A task that waits for it is a line under it, not an alert of its own.
    nxt = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "next", "depends_on": [tid],
                                            "metadata_json": {"auto_start": True}}).json()["id"]
    with session_scope() as s:
        items = attention.attention_items(s)
    assert not [i for i in items if i["kind"] == "chain_stuck"]
    assert next(i for i in items if i.get("task_id") == tid)["waiting"] == f"#{nxt}"


def test_the_sweep_runs_at_most_every_ten_minutes(client, project, monkeypatch):
    tid = _task(client, project, kind="ci_fix")
    _block(tid, CONFLICT, last_failure_kind="merge_conflict")
    now = datetime.now(UTC)
    with session_scope() as s:
        assert stale.sweep(s, now) == []   # first sweep: nothing stale yet (CI not green)
    monkeypatch.setattr(proof, "default_green", lambda p: True)
    with session_scope() as s:
        assert stale.sweep(s, now + timedelta(minutes=5)) == []   # not due
    with session_scope() as s:
        assert stale.sweep(s, now + timedelta(minutes=11)) == [tid]
        assert stale.last_sweep(s)["cleared"] == [tid]
    assert "stale_sweep" in client.get(f"{API}/dashboard").json()


def test_a_project_budget_block_is_not_waiting_for_usage_or_retried_every_minute(client, project, monkeypatch):
    # Task #37: retried 3,454 times in 21 hours and shown as "1 个任务在等额度恢复，会自己继续".
    tid = _task(client, project)
    _block(tid, BUDGET, last_failure_kind="usage_limit")
    with session_scope() as s:
        append_event(s, s.get(Task, tid), "task.usage_limit", {"agent_id": "codex-01", "reason": BUDGET})
    monkeypatch.setattr(incubator, "over_budget", lambda s, pid: BUDGET)
    with session_scope() as s:
        assert waiting.resume_waiting(s) == []
    assert _state(tid)[0] == "blocked"
    with session_scope() as s:
        items = attention.attention_items(s)
        assert not [i for i in items if i["kind"] == "waiting_for_limit"]
        item = next(i for i in items if i.get("task_id") == tid)
        assert item["kind"] == "task_blocked" and "孵化" in item["fix"]
        assert not s.query(TaskEvent).filter_by(task_id=tid, event_type="task.auto_resumed").count()
    # The owner raised the budget: it carries on by itself.
    monkeypatch.setattr(incubator, "over_budget", lambda s, pid: "")
    with session_scope() as s:
        assert waiting.resume_waiting(s) == [tid]


def test_the_problems_tile_counts_failed_runs_of_the_last_week(client):
    body = client.get(f"{API}/dashboard").json()
    assert body["failed_runs_7d"] == 0 and "failed_runs" in body
