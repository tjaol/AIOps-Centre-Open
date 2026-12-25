"""ADR-179 (the owner, task #21): a task that stops says why and what to do, in Chinese; "加条件继续做" goes on with the
owner's conditions; reviewers write in Chinese; a retrospective never says "目标达成" for an undelivered task."""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.adapters.prompts import developer_prompt, reviewer_prompt
from app.db import get_engine, session_scope
from app.models import Task, TaskRetro
from app.services import explain, learning
from app.workflows.common import _task_snapshot
from tests.conftest import drain

API = "/api/v1"
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0010_retro_matches_outcome.py"
REVIEW_21 = ("The five tests and the clean-copy smoke check passed without a terminal. The supplied diff is empty and "
             "the test output does not include a full run of bash scripts/ci.sh on the target WSL environment, so I "
             "could not verify the earlier fixes or confirm the CI acceptance criterion.")


def _task(client, project, scenario, **extra):
    body = {"project_id": project["id"], "title": "t", "acceptance_criteria": ["x"],
            "metadata_json": {"mock_scenario": scenario}, **extra}
    tid = client.post(f"{API}/tasks", json=body).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return tid


def _set(tid, **fields):
    with session_scope() as s:
        task = s.get(Task, tid)
        meta = fields.pop("meta", None)
        for k, v in fields.items():
            setattr(task, k, v)
        if meta is not None:
            task.metadata_json = {**task.metadata_json, **meta}


def test_the_reviewers_english_reason_becomes_plain_chinese():
    assert explain.is_english(REVIEW_21) and not explain.is_english("评审认为做不下去，原因是 diff 为空")
    said = explain.hints(REVIEW_21)
    assert "这一轮没有任何代码改动，评审没有东西可看" in said
    assert any("WSL" in x for x in said) and any("不能运行" in x for x in said)


def test_a_blocked_task_says_why_and_what_to_do_and_continues_with_the_owners_conditions(client, project):
    tid = _task(client, project, "no_change")
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "no_change" and ex["state"] == "blocked"
    assert "没有带来任何新改动" in ex["cause"] and "加条件继续做" in ex["fix"]
    assert ex["actions"][0] == "continue" and not ex["original_is_english"]

    cond = "不用在 WSL 里跑完整 CI，unittest 和 smoke 通过就算完成"
    r = client.post(f"{API}/tasks/{tid}/continue", json={"text": cond})
    assert r.status_code == 200 and r.json()["id"] == tid
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert [c["text"] for c in task["metadata_json"]["owner_conditions"]] == [cond]
    assert len([r for r in client.get(f"{API}/tasks/{tid}/runs").json() if r["role"] == "developer"]) == 2
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert "task.continued" in events
    # Every later prompt carries the conditions: developer, reviewer and arbiter (same task block).
    with session_scope() as s:
        snap = _task_snapshot(s.get(Task, tid))
    assert snap["owner_conditions"] == [cond]
    assert cond in developer_prompt("x", {"task": snap}) and cond in reviewer_prompt("x", {"task": snap})
    assert client.get(f"{API}/tasks/{tid}/explain").json()["conditions"] == [cond]
    # Empty conditions are refused; a running task cannot be continued.
    assert client.post(f"{API}/tasks/{tid}/continue", json={"text": "  "}).status_code in (400, 422)


def test_review_rounds_used_up_continue_gives_another_round(client, project):
    tid = _task(client, project, "always_reject", max_review_cycles=1)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked"
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "max_cycles" and "轮数上限" in ex["cause"]
    client.post(f"{API}/tasks/{tid}/continue", json={"text": "只改 raise ValueError 那一处"})
    drain()
    runs = [r for r in client.get(f"{API}/tasks/{tid}/runs").json() if r["role"] == "developer"]
    assert len(runs) == 2


def test_reviewer_blocked_merge_conflict_and_task_21(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    _set(tid, state="blocked", state_reason="escalated to human: reviewer reported blocked",
         meta={"last_failure_kind": "max_cycles"})
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "reviewer_blocked" and ex["headline"] == "评审认为按现在的要求做不下去"
    assert ex["actions"][:2] == ["continue", "retry"]

    _set(tid, state_reason="merge_conflict: merge conflict: Auto-merging scripts/smoke.sh\nCONFLICT (add/add): "
                           "Merge conflict in scripts/smoke.sh\n"
                           "CONFLICT (content): Merge conflict in tests/test_calc.py",
         meta={"last_failure_kind": "merge_conflict"})
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "merge_conflict" and "scripts/smoke.sh、tests/test_calc.py" in ex["cause"]
    assert ex["actions"][0] == "retry"

    # A reviewer that could not start for the incubation budget: the budget is the cause, not a crash.
    _set(tid, state_reason="usage_limit: incubated project 'x' used 2,321,676 tokens (its incubation budget "
                           "2,000,000); raise it on the Incubator page, then retry",
         meta={"last_failure_kind": "review"})
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "usage_limit" and "孵化预算" in ex["cause"] and "incubator" in ex["actions"]

    # Task #21: corrected to cancelled, nothing to deliver. The card says so and offers to redo it with conditions.
    _set(tid, state="cancelled", state_reason="已取消：没有可交付的改动", meta={"kind": "ci_fix"})
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "nothing_to_deliver" and "已经被别的任务修好了" in ex["cause"] and ex["actions"] == ["clone"]
    new = client.post(f"{API}/tasks/{tid}/continue", json={"text": "还要加一条 Windows 下的说明"}).json()
    assert new["id"] != tid and new["metadata_json"]["cloned_from"] == tid
    assert "还要加一条 Windows 下的说明" in new["description"]
    assert new["metadata_json"]["owner_conditions"][0]["text"] == "还要加一条 Windows 下的说明"
    assert new["state"] != "ready"   # started at once

    # A running or clean task has nothing to explain.
    other = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "u"}).json()["id"]
    assert client.get(f"{API}/tasks/{other}/explain").json() is None


def test_reviewers_and_developers_are_asked_to_write_chinese():
    rp = reviewer_prompt("x", {"task": {"id": 1, "title": "t"}})
    assert "Simplified Chinese" in rp and "what the owner can do" in rp
    assert "Simplified Chinese" in developer_prompt("x", {"task": {"id": 1, "title": "t"}})


def test_an_undelivered_retrospective_never_claims_success(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    _set(tid, state="cancelled", state_reason="已取消：没有可交付的改动")
    with session_scope() as s:
        s.add(TaskRetro(task_id=tid, project_id=project["id"], outcome="cancelled", score=45,
                        went_well=["目标达成，已交付", "测试一次通过"],
                        shortfalls=["第一次提交没通过评审，共用了 5 轮"],
                        lesson_ids=[]))
    # The view is consistent at once, before any repair.
    with session_scope() as s:
        r = s.query(TaskRetro).filter_by(task_id=tid).one()
        view = learning.retro_view(r)
    assert view["went_well"] == [] and view["shortfalls"][0] == "任务已取消，没有交付"
    # Migration 0010 repairs the stored row (lists and score); running it twice changes nothing more.
    spec = importlib.util.spec_from_file_location("m0010", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for _ in range(2):
        with get_engine().begin() as conn, Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
    with session_scope() as s:
        row = s.execute(text("SELECT score, went_well, shortfalls FROM task_retros WHERE task_id = :t"),
                        {"t": tid}).one()
    assert row.score == 0 and row.went_well == []
    assert row.shortfalls == ["任务已取消，没有交付：没有可交付的改动", "第一次提交没通过评审，共用了 5 轮"]
