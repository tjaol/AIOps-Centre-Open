"""Version 27: two Claude accounts, the "A window" and the "B window" (ADR-061)."""

from app.adapters import acp, claude
from tests.conftest import drain

API = "/api/v1"


def _agents(client):
    return {a["id"]: a for a in client.get(f"{API}/agents").json()}


def test_b_window_is_seeded_disabled_with_its_own_credential(client):
    agents = _agents(client)
    assert agents["claude-01"]["display_name"] == "Claude A (Ultra)"
    b = agents["claude-02"]
    assert b["provider_id"] == "claude_code" and b["display_name"] == "Claude B (Pro)"
    assert b["enabled"] is False and b["adapter"] == "mock"
    assert b["config_json"] == {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"}


def test_each_window_sees_only_its_own_token(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token-a")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_B", "token-b")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-a")
    a = claude.account_env({})
    assert a == {"CLAUDE_CODE_OAUTH_TOKEN_B": ""}          # A keeps its own login, B's token is hidden
    b = claude.account_env({"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"})
    assert b["CLAUDE_CODE_OAUTH_TOKEN"] == "token-b"
    assert b["ANTHROPIC_API_KEY"] == "" and b["CLAUDE_CODE_OAUTH_TOKEN_B"] == ""
    assert claude.account_env({"config_dir": "/data/claude-b"})["CLAUDE_CONFIG_DIR"] == "/data/claude-b"


def test_b_window_never_falls_back_to_account_a(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token-a")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_B", raising=False)
    cfg = {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"}
    assert claude.credentials_present(cfg) == ""
    assert claude.credentials_present({}) == "env CLAUDE_CODE_OAUTH_TOKEN"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_B", "token-b")
    assert claude.credentials_present(cfg) == "env CLAUDE_CODE_OAUTH_TOKEN_B"
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / ".credentials.json").write_text("{}")
    assert claude.credentials_present({"config_dir": str(tmp_path / "b")}).endswith("b/.credentials.json")


def test_acp_agents_never_receive_a_window_token(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_B", "token-b")
    env = acp.AcpAdapter({"command": "x", "pass_env": ["CLAUDE_CODE_OAUTH_TOKEN_B"]})._env()
    assert "CLAUDE_CODE_OAUTH_TOKEN_B" not in env


def test_credential_env_takes_a_name_never_a_token(client):
    r = client.patch(f"{API}/agents/claude-02", json={"config_json": {"credential_env": "sk-ant-oat01-secret"}})
    assert r.status_code == 400 and "variable name" in r.json()["detail"]
    r = client.patch(f"{API}/agents/claude-02", json={"config_json": {"config_dir": "relative/path"}})
    assert r.status_code == 400
    r = client.patch(f"{API}/agents/claude-02", json={"config_json": {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_C",
                                                                      "config_dir": "/claude-c"}})
    assert r.status_code == 200 and r.json()["config_json"]["credential_env"] == "CLAUDE_CODE_OAUTH_TOKEN_C"


def test_a_b_and_codex_share_the_work(client, project):
    """Three quick tasks with no agents named: the scheduler spreads development over A, B and Codex,
    and every review comes from the other provider."""
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    ids = []
    for i in range(3):
        body = {"project_id": project["id"], "title": f"t{i}", "acceptance_criteria": ["x"],
                "metadata_json": {"mock_scenario": "pass"}}
        tid = client.post(f"{API}/tasks", json=body).json()["id"]
        client.post(f"{API}/tasks/{tid}/start")
        ids.append(tid)
    drain()
    tasks = [client.get(f"{API}/tasks/{t}").json() for t in ids]
    assert {t["developer_agent_id"] for t in tasks} == {"claude-01", "claude-02", "codex-01"}
    provider = {"claude-01": "claude", "claude-02": "claude", "codex-01": "codex"}
    for t in tasks:
        assert provider[t["developer_agent_id"]] != provider[t["reviewer_agent_id"]]
        assert t["state"] == "awaiting_approval"


def test_a_batch_spreads_even_when_one_agent_has_more_history(client, project):
    """Claude A has done lots of work before, B is new: three tasks dispatched at once still go to
    three different agents, because work already queued counts as load."""
    from app.db import session_scope
    from app.models import AgentAssignment, Task

    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    with session_scope() as db:   # history: codex and claude-01 have many past assignments, claude-02 none
        old = Task(project_id=project["id"], title="old", state="completed")
        db.add(old)
        db.flush()
        for agent in ("claude-01", "codex-01"):
            for _ in range(5):
                db.add(AgentAssignment(task_id=old.id, role="developer", agent_instance_id=agent, active=False))
    ids = []
    for i in range(3):
        tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": f"b{i}",
                                                "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
        client.post(f"{API}/tasks/{tid}/start")
        ids.append(tid)
    devs = [client.get(f"{API}/tasks/{t}").json()["developer_agent_id"] for t in ids]
    assert sorted(devs) == ["claude-01", "claude-02", "codex-01"]
