"""Version 16: per-agent performance (ADR-042)."""

from tests.conftest import drain

API = "/api/v1"


def _task(client, project, scenario, dev="claude-01", rev="codex-01"):
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": scenario, "acceptance_criteria": ["x"],
        "developer_agent_id": dev, "reviewer_agent_id": rev, "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def test_agent_stats(client, project):
    _task(client, project, "pass")
    _task(client, project, "reject_once")
    _task(client, project, "dev_crash")
    drain()
    data = client.get(f"{API}/stats/agents", params={"days": 7}).json()
    assert data["days"] == 7
    by_id = {a["agent_id"]: a for a in data["agents"]}
    claude, codex = by_id["claude-01"], by_id["codex-01"]
    assert claude["by_role"]["developer"] >= 3 and claude["failed"] >= 1
    assert 0 < claude["success_rate"] < 1
    # First review: one pass (scenario pass), one changes requested (reject_once).
    assert claude["first_reviews"] == 2 and claude["first_review_pass_rate"] == 0.5
    assert claude["changes_requested_received"] == 1
    assert codex["reviews_given"] == {"pass": 2, "changes_requested": 1}
    assert claude["mock_runs"] == claude["runs"]          # everything here ran on the Mock
    assert claude["input_tokens"] == 0                   # simulated usage is not counted
    assert claude["median_run_seconds"] is not None
    assert client.get(f"{API}/stats/agents", params={"days": 0}).status_code == 422
