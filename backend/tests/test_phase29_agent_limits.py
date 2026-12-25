"""Version 29: a 24h token cap per account, so Claude A (Ultra) and B (Pro) are limited apart (ADR-063)."""

from tests.conftest import drain
from tests.test_phase24_task_budget import _adapter, _task, _usage

API = "/api/v1"


def test_each_claude_account_has_its_own_24h_cap(client, project):
    r = client.patch(f"{API}/agents/claude-01", json={"config_json": {"daily_token_limit": "lots"}})
    assert r.status_code == 400
    assert client.patch(f"{API}/agents/claude-01", json={"config_json": {"daily_token_limit": 1000}}).status_code == 200
    other = _task(client, project)
    _usage(other["id"], project["id"], 1500)                  # claude-01 (A) used 1,500 real tokens today
    _usage(other["id"], project["id"], 9_000, accuracy="simulated")
    agents = {a["id"]: a for a in client.get(f"{API}/dashboard").json()["agents"]}
    assert agents["claude-01"]["tokens_24h"] == 1500 and agents["claude-01"]["token_limit"] == 1000
    assert agents["claude-02"]["tokens_24h"] == 0 and agents["claude-02"]["token_limit"] == 0

    task = _task(client, project)
    _adapter("claude-01", "claude_code")
    assert client.post(f"{API}/tasks/{task['id']}/start").status_code == 200
    drain()
    blocked = client.get(f"{API}/tasks/{task['id']}").json()
    assert blocked["state"] == "blocked" and "claude-01 used 1,500 tokens" in blocked["state_reason"]
    assert "its own limit 1,000" in blocked["state_reason"]


def test_attention_names_set_up_gaps_that_stop_parallel_work(client, monkeypatch):
    """ADR-064: three agents on but a per-project cap of 2; B's token set but B still disabled."""
    kinds = lambda: {i["kind"]: i for i in client.get(f"{API}/attention").json()["items"]}  # noqa: E731
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_B", "token-b")
    item = kinds()["account_ready"]
    assert item["agent_id"] == "claude-02" and item["variable"] == "CLAUDE_CODE_OAUTH_TOKEN_B"
    assert "token-b" not in str(item)
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    assert "account_ready" not in kinds() and "parallel_capped" not in kinds()   # default cap 4 is enough
    client.patch(f"{API}/settings", json={"project_max_active_runs": 2})
    assert kinds()["parallel_capped"] == {"kind": "parallel_capped", "severity": "warning", "agents": 3, "cap": 2}
