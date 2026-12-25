"""ADR-196 「加预算重试」 (task #37's card): a task stopped by its incubated project's token budget gets a button
that raises the budget and retries in one click; only a person may do it, the new budget must be above what is used,
and the card says when the incubator's total cap would still hold the task."""

from datetime import UTC, datetime, timedelta

from app.auth.token import current_actor
from app.db import session_scope
from app.models import AgentRun, Task, UsageRecord
from app.services import budget_retry, explain, portfolio
from app.services.errors import Conflict
from tests.conftest import drain
from tests.test_phase64_stop_explain import _set, _task

API = "/api/v1"
BUDGET = ("usage_limit: incubated project 'p' used 2,004,934 tokens (its incubation budget 2,000,000); "
          "raise it on the Incubator page, then retry")


def _over_budget_task(client, project, used=2_004_934, budget=2_000_000):
    r = client.post(f"{API}/incubator/projects/{project['id']}", json={"stage": "building", "token_budget": budget})
    assert r.status_code == 201, r.text
    tid = _task(client, project, "no_change")
    with session_scope() as s:
        run = AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                       status="succeeded")
        s.add(run)
        s.flush()
        s.add(UsageRecord(run_id=run.id, project_id=project["id"], provider="claude_code", input_tokens=used,
                          output_tokens=0, source_accuracy="reported",
                          created_at=datetime.now(UTC) + timedelta(minutes=1)))   # counts from the enrolment on
    _set(tid, state="blocked", state_reason=BUDGET, meta={"last_failure_kind": "usage_limit", "auto_retries": 2})
    return tid


def test_suggested_budget_is_half_again_on_top_of_what_is_used():
    assert budget_retry.suggest(2_004_934, 2_000_000) == 3_100_000
    assert budget_retry.suggest(100, 2_000_000) == 3_000_000
    assert budget_retry.suggest(0, 0) == 200_000


def test_the_card_offers_the_button_with_used_budget_and_a_suggestion(client, project):
    tid = _over_budget_task(client, project)
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["headline"] == "孵化项目的预算用完了" and "加预算重试" in ex["fix"]
    assert ex["actions"] == ["incubator", "retry", "cancel", "raise_budget"]
    b = ex["budget"]
    assert (b["project_id"], b["used"], b["budget"], b["suggested"]) == (project["id"], 2_004_934, 2_000_000, 3_100_000)
    assert b["total_over"] is False


def test_raise_budget_retries_the_task_and_clears_the_retry_allowance(client, project):
    tid = _over_budget_task(client, project)
    r = client.post(f"{API}/tasks/{tid}/raise-budget", json={"token_budget": 3_100_000})
    assert r.status_code == 200, r.text
    assert r.json() == {"task_id": tid, "project_id": project["id"], "old_budget": 2_000_000, "budget": 3_100_000,
                        "used": 2_004_934, "held_by_total": False}
    inc = client.get(f"{API}/incubator").json()
    item = next(p for p in inc["projects"] if p["project_id"] == project["id"])
    assert item["token_budget"] == 3_100_000 and not item["over_budget"]
    with session_scope() as s:
        task = s.get(Task, tid)
        assert task.state != "blocked" or not task.state_reason.startswith("usage_limit: incubated project")
        assert "auto_retries" not in task.metadata_json
    drain()
    with session_scope() as s:
        task = s.get(Task, tid)
        assert task.state != "blocked" or not task.state_reason.startswith("usage_limit")


def test_a_budget_not_above_what_is_used_is_refused_and_nothing_changes(client, project):
    tid = _over_budget_task(client, project)
    r = client.post(f"{API}/tasks/{tid}/raise-budget", json={"token_budget": 2_000_000})
    assert r.status_code == 422 and "已用" in r.text
    with session_scope() as s:
        assert s.get(Task, tid).state == "blocked"
    assert client.get(f"{API}/tasks/{tid}/explain").json()["budget"]["budget"] == 2_000_000


def test_only_a_stopped_by_budget_task_and_only_a_person(client, project):
    tid = _over_budget_task(client, project)
    tok = current_actor.set("agent:codex-01")
    try:
        with session_scope() as s:
            try:
                budget_retry.raise_and_retry(s, tid, 3_000_000, actor="agent:codex-01")
                raise AssertionError("an agent raised a budget")
            except Conflict as e:
                assert e.code == "person_only"
    finally:
        current_actor.reset(tok)
    _set(tid, state_reason="no developer available")
    r = client.post(f"{API}/tasks/{tid}/raise-budget", json={"token_budget": 3_000_000})
    assert r.status_code == 409 and "not_budget_block" in r.text


def test_the_total_cap_is_shown_and_reported_when_it_still_holds_the_task(client, project, monkeypatch):
    tid = _over_budget_task(client, project)
    full = {"used_24h": 900_000, "cap": 900_000, "share": 30, "platform_quota": 3_000_000, "platform_source": "x",
            "how": "share", "over": True}
    monkeypatch.setattr(portfolio, "quota", lambda s, now=None: full)
    with session_scope() as s:
        offer = explain.explain(s, s.get(Task, tid))["budget"]
    assert offer["total_over"] is True and offer["total_cap"] == 900_000 and offer["total_share"] == 30
    r = client.post(f"{API}/tasks/{tid}/raise-budget", json={"token_budget": 3_100_000})
    assert r.status_code == 200 and r.json()["held_by_total"] is True
