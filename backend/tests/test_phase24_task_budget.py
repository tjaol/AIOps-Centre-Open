"""Version 24: cumulative budget per task (spec §7.2, ADR-050)."""

from app.db import session_scope
from app.models import AgentInstance, AgentRun, UsageRecord
from tests.conftest import drain

API = "/api/v1"


def _task(client, project, **meta):
    body = {"project_id": project["id"], "title": "feature", "acceptance_criteria": ["works"],
            "metadata_json": {"mock_scenario": "pass", **meta},
            "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _usage(task_id, project_id, tokens, cost=None, accuracy="reported"):
    with session_scope() as s:
        run = AgentRun(task_id=task_id, agent_instance_id="claude-01", provider_id="claude_code",
                       role="developer", status="failed")  # an earlier, failed attempt
        s.add(run)
        s.flush()
        s.add(UsageRecord(run_id=run.id, project_id=project_id, provider="claude_code", input_tokens=tokens,
                          output_tokens=0, estimated_cost=cost, source_accuracy=accuracy))


def _adapter(agent_id, adapter):
    with session_scope() as s:
        s.get(AgentInstance, agent_id).adapter = adapter


def test_task_over_its_token_budget_is_blocked_and_resumes_after_raising_it(client, project):
    task = _task(client, project, token_budget=1000)
    other = _task(client, project)
    _usage(task["id"], project["id"], 700)
    _usage(task["id"], project["id"], 500)
    _usage(task["id"], project["id"], 9_000_000, accuracy="simulated")  # Mock usage never counts
    _usage(other["id"], project["id"], 50_000)  # another task's usage does not count
    u = client.get(f"{API}/tasks/{task['id']}/usage").json()
    assert u == {"tokens": 1200, "cost_usd": 0.0, "simulated_tokens": 9_000_000, "token_budget": 1000,
                 "token_budget_source": "task", "cost_budget_usd": 0.0, "cost_budget_usd_source": "default"}

    _adapter("claude-01", "claude_code")
    assert client.post(f"{API}/tasks/{task['id']}/start").status_code == 200
    drain()
    blocked = client.get(f"{API}/tasks/{task['id']}").json()
    assert blocked["state"] == "blocked"
    assert f"task #{task['id']} used 1,200 tokens" in blocked["state_reason"]
    events = client.get(f"{API}/tasks/{task['id']}/events").json()
    ev = next(e for e in events if e["event_type"] == "task.usage_limit")
    assert ev["payload"]["task_usage"]["tokens"] == 1200

    # Raise the budget on the blocked task, then retry: the same develop step starts.
    r = client.patch(f"{API}/tasks/{task['id']}", json={
        "expected_version": blocked["version"], "metadata_json": {**blocked["metadata_json"], "token_budget": 5000}})
    assert r.status_code == 200, r.text
    _adapter("claude-01", "mock")
    assert client.post(f"{API}/tasks/{task['id']}/retry").status_code == 200
    drain()
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_approval"


def test_platform_default_cost_budget_from_settings_and_mock_agents_never_blocked(client, project):
    task = _task(client, project)
    _usage(task["id"], project["id"], 10, cost=3.5)
    r = client.patch(f"{API}/settings", json={"task_cost_budget_usd": 3})
    assert r.status_code == 200 and r.json()["editable"]["task_cost_budget_usd"]["value"] == 3.0
    u = client.get(f"{API}/tasks/{task['id']}/usage").json()
    assert u["cost_budget_usd"] == 3.0 and u["cost_budget_usd_source"] == "default"

    client.post(f"{API}/tasks/{task['id']}/start")
    drain()  # both agents are Mock: budgets apply to real agents only
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_approval"

    second = _task(client, project)
    _usage(second["id"], project["id"], 10, cost=3.5)
    _adapter("codex-01", "codex")
    client.post(f"{API}/tasks/{second['id']}/start")
    drain()
    blocked = client.get(f"{API}/tasks/{second['id']}").json()
    assert blocked["state"] == "blocked" and "reported $3.50" in blocked["state_reason"]
    runs = client.get(f"{API}/tasks/{second['id']}/runs").json()
    assert "reviewer" not in [r["role"] for r in runs]  # development ran, the review was not started
    _adapter("codex-01", "mock")
    client.patch(f"{API}/settings", json={"task_cost_budget_usd": None})


def test_invalid_budgets_are_refused(client, project):
    body = {"project_id": project["id"], "title": "t", "acceptance_criteria": ["x"],
            "metadata_json": {"token_budget": -5}}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 422 and "token_budget" in r.text
    task = _task(client, project, submit=False)
    r = client.patch(f"{API}/tasks/{task['id']}", json={"expected_version": task["version"],
                                                        "metadata_json": {"cost_budget_usd": "lots"}})
    assert r.status_code == 422 and "cost_budget_usd" in r.text
    r = client.patch(f"{API}/tasks/{task['id']}", json={"expected_version": task["version"],
                                                        "metadata_json": {"token_budget": None}})
    assert r.status_code == 200  # None = use the platform default
    assert client.patch(f"{API}/settings", json={"task_token_budget": 1.5}).status_code == 422
