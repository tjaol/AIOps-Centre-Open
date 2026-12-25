"""Version 84: an agent hits its limit, another agent (another provider and model too) takes over (ADR-210)."""

from sqlalchemy import select

from app.db import session_scope
from app.models import AgentInstance, AgentRun, Task
from app.services import agent_models, preferred
from tests.conftest import drain
from tests.test_phase24_task_budget import _usage

API = "/api/v1"


def _dev_task(client, project, dev="claude-01", rev="codex-01", scenario="provider_limit_once", **meta):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "limited",
                                           "developer_agent_id": dev, "reviewer_agent_id": rev,
                                           "metadata_json": {"mock_scenario": scenario, **meta}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _failovers(client, tid):
    return [e["payload"] for e in client.get(f"{API}/tasks/{tid}/events").json() if e["event_type"] == "task.failover"]


def _review_only(agent_id):
    with session_scope() as s:
        a = s.get(AgentInstance, agent_id)
        a.enabled, a.health, a.capabilities = True, "healthy", ["review"]


def test_setting_is_editable_and_shown_with_the_models(client):
    assert client.get(f"{API}/agents/models").json()["limit_failover"] == "any"
    assert client.patch(f"{API}/settings", json={"limit_failover": "sometimes"}).status_code == 422
    assert client.patch(f"{API}/settings", json={"limit_failover": "off"}).status_code == 200
    assert client.get(f"{API}/agents/models").json()["limit_failover"] == "off"


def test_limited_claude_hands_over_to_codex_and_review_moves_to_another_provider(client, project):
    """Claude A reports its plan limit mid-run, Claude B is off: Codex takes over development with its own model,
    and the review (Codex until now) moves to the third provider so nobody reviews their own provider's work."""
    _review_only("local-01")
    client.put(f"{API}/agents/codex-01/model", json={"model": "gpt-6.2-sol", "effort": "high"})
    tid = _dev_task(client, project, developer_model="opus")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task["state_reason"]
    assert task["developer_agent_id"] == "codex-01" and task["reviewer_agent_id"] == "local-01"
    ev = _failovers(client, tid)
    assert ev == [{"role": "developer", "from": "claude-01", "to": "codex-01", "to_provider": "codex",
                   "model": "gpt-6.2-sol", "effort": "high", "reviewer": "local-01"}]
    with session_scope() as s:
        runs = s.scalars(select(AgentRun).where(AgentRun.task_id == tid).order_by(AgentRun.id)).all()
        pairs = [(r.role, r.agent_instance_id) for r in runs]
        assert pairs[-2:] == [("developer", "codex-01"), ("reviewer", "local-01")]


def test_owner_picks_who_takes_over_in_order(client, project):
    """The owner: "或者其他agent，可以自选". Only the picked agents, in his order, even across providers."""
    assert client.patch(f"{API}/settings", json={"limit_failover_agents": ["bad id!"]}).status_code == 422
    for a in ("local-01", "claude-02"):
        client.patch(f"{API}/agents/{a}", json={"enabled": True})
    with session_scope() as s:
        s.get(AgentInstance, "local-01").health = "healthy"
    client.patch(f"{API}/settings", json={"limit_failover": "same_provider",
                                          "limit_failover_agents": ["local-01", "claude-02"]})
    assert client.get(f"{API}/agents/models").json()["limit_failover_agents"] == ["local-01", "claude-02"]
    tid = _dev_task(client, project)
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task["state_reason"]
    assert task["developer_agent_id"] == "local-01" and task["reviewer_agent_id"] == "codex-01"

    client.patch(f"{API}/settings", json={"limit_failover_agents": ["acp-01"]})   # off: nobody else is used
    tid2 = _dev_task(client, project)
    drain()
    assert client.get(f"{API}/tasks/{tid2}").json()["state"] == "blocked" and _failovers(client, tid2) == []


def test_same_provider_and_off_keep_the_old_behaviour(client, project):
    _review_only("local-01")
    client.patch(f"{API}/settings", json={"limit_failover": "same_provider"})
    tid = _dev_task(client, project)
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["developer_agent_id"] == "claude-01" and _failovers(client, tid) == []

    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/settings", json={"limit_failover": "off"})
    tid2 = _dev_task(client, project)
    drain()
    assert client.get(f"{API}/tasks/{tid2}").json()["state"] == "blocked" and _failovers(client, tid2) == []
    card = client.get(f"{API}/tasks/{tid2}/explain").json()
    assert "停下等额度" in card["fix"]


def test_no_one_to_review_means_no_cross_provider_handover(client, project):
    """Codex could develop, but then only Claude A (limited) could review it: keep waiting instead."""
    tid = _dev_task(client, project)
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["state_reason"].startswith("provider_limit")
    assert _failovers(client, tid) == []


def test_over_the_24h_cap_at_start_hands_over_instead_of_blocking(client, project):
    _review_only("local-01")
    assert client.patch(f"{API}/agents/claude-01", json={"config_json": {"daily_token_limit": 1000}}).status_code == 200
    other = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "earlier"}).json()
    _usage(other["id"], project["id"], 1500)
    with session_scope() as s:
        s.get(AgentInstance, "claude-01").adapter = "claude_code"
    tid = _dev_task(client, project, scenario="pass")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task["state_reason"]
    assert task["developer_agent_id"] == "codex-01" and task["reviewer_agent_id"] == "local-01"
    ev = _failovers(client, tid)
    assert len(ev) == 1 and ev[0]["stage"] == "start" and "its own limit 1,000" in ev[0]["why"]
    with session_scope() as s:
        assert not s.scalars(select(AgentRun).where(AgentRun.task_id == tid,
                                                     AgentRun.agent_instance_id == "claude-01")).all()


def test_a_claude_model_is_not_given_to_codex():
    assert agent_models.fits("claude_code", "opus") and agent_models.fits("claude_code", "claude-opus-5-5")
    assert not agent_models.fits("codex", "sonnet[1m]") and not agent_models.fits("claude_code", "gpt-6.2-sol")
    assert agent_models.fits("codex", "gpt-6.2-sol") and agent_models.fits("codex", "my-custom-model")
    assert not agent_models.fits("local", "opus")
    with session_scope() as s:
        task = Task(project_id=None, title="x", metadata_json={"developer_model": "opus"})
        assert preferred.model_with_source(s, task, "claude-01", "developer") == ("opus", "task")
        assert preferred.model_with_source(s, task, "codex-01", "developer") == ("", "")
