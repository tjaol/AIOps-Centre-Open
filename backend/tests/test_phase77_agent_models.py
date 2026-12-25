"""Version 77: each agent's own model and thinking effort, set on the Settings page (ADR-200)."""

from app.db import session_scope
from tests.test_adapters import FakeClaudeClient, _result, collect, fake_claude, fake_codex, run  # noqa: F401

API = "/api/v1"


def test_settings_page_lists_claude_and_codex_agents_with_choices(client):
    data = client.get(f"{API}/agents/models").json()
    ids = [a["id"] for a in data["agents"]]
    assert "claude-01" in ids and "codex-01" in ids and "claude-02" in ids
    assert "local-01" not in ids and "acp-01" not in ids   # those set their model in the Agent centre
    assert all(a["model"] == "" and a["effort"] == "" for a in data["agents"])   # default = as before
    cat = data["catalog"]
    assert {"opus", "sonnet", "haiku"} <= {m["value"] for m in cat["claude_code"]["models"]}
    assert cat["claude_code"]["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert cat["codex"]["models"] and "high" in cat["codex"]["efforts"]
    assert data["main_developer"] == {"agent": "", "model": ""}


def test_set_and_clear_keeps_other_config(client):
    with session_scope() as s:
        from app.models import AgentInstance

        s.get(AgentInstance, "claude-02").config_json = {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"}
    r = client.put(f"{API}/agents/claude-02/model", json={"model": "sonnet", "effort": "xhigh"})
    assert r.status_code == 200, r.text
    agent = client.get(f"{API}/agents").json()
    cfg = next(a for a in agent if a["id"] == "claude-02")["config_json"]
    assert cfg == {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B", "model": "sonnet", "effort": "xhigh"}
    # a model id that is not in the list can still be typed
    r = client.put(f"{API}/agents/codex-01/model", json={"model": "gpt-7-preview", "effort": "low"})
    assert r.status_code == 200
    # back to the default: the keys go away, the account setting stays
    assert client.put(f"{API}/agents/claude-02/model", json={"model": "", "effort": ""}).status_code == 200
    cfg = next(a for a in client.get(f"{API}/agents").json() if a["id"] == "claude-02")["config_json"]
    assert cfg == {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"}
    with session_scope() as s:
        from sqlalchemy import select

        from app.models import AuditLog

        assert s.scalars(select(AuditLog).where(AuditLog.action == "agent.model")).first() is not None


def test_bad_values_are_refused(client):
    assert client.put(f"{API}/agents/claude-01/model", json={"model": "opus; rm -rf /"}).status_code == 400
    assert client.put(f"{API}/agents/claude-01/model", json={"effort": "turbo"}).status_code == 400
    assert client.put(f"{API}/agents/local-01/model", json={"model": "x"}).status_code == 400
    # the general agent edit checks the same
    assert client.patch(f"{API}/agents/codex-01", json={"config_json": {"effort": "ultra"}}).status_code == 400
    assert client.patch(f"{API}/agents/codex-01", json={"config_json": {"model": "$(x)"}}).status_code == 400


def test_precedence_task_then_main_developer_then_agent():
    from app.services.agent_models import run_choice

    cfg = {"model": "sonnet", "effort": "high"}
    assert run_choice(cfg, "opus", "task") == {"model": "opus", "model_source": "task", "effort": "high"}
    assert run_choice(cfg, "opus", "main") == {"model": "opus", "model_source": "main", "effort": "high"}
    assert run_choice(cfg, "", "") == {"model": "sonnet", "model_source": "agent", "effort": "high"}
    assert run_choice({}, "", "") == {"model": "", "model_source": "default", "effort": ""}


def test_model_with_source(client, project):
    from app.models import Task
    from app.services import preferred

    client.patch(f"{API}/settings", json={"preferred_developer": "claude-01", "preferred_developer_model": "opus"})
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    with session_scope() as db:
        task = db.get(Task, tid)
        assert preferred.model_with_source(db, task, "claude-01", "developer") == ("opus", "main")
        assert preferred.model_with_source(db, task, "claude-01", "reviewer") == ("", "")
        task.metadata_json = {"developer_model": "haiku"}
        assert preferred.model_with_source(db, task, "claude-01", "developer") == ("haiku", "task")


def test_agent_setting_reaches_the_adapter_for_every_role():
    """Every run (developer, reviewer, answerer, brainstorm) builds its adapter from the agent's config; a task
    or main-developer model replaces only the model, never the effort."""
    from app.adapters.registry import get_adapter
    from app.models import AgentInstance

    agent = AgentInstance(id="c", provider_id="claude_code", adapter="claude_code",
                          config_json={"model": "sonnet", "effort": "max"})
    assert get_adapter(agent).config == {"model": "sonnet", "effort": "max"}
    assert get_adapter(agent, "opus").config == {"model": "opus", "effort": "max"}


def test_claude_gets_effort_flag_and_env(fake_claude):  # noqa: F811
    sdk, Client, created, ws = fake_claude
    Client.script = [_result(sdk)]
    from app.adapters.claude import ClaudeCodeAdapter

    adapter = ClaudeCodeAdapter({"model": "sonnet", "effort": "xhigh"})

    async def go():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return await collect(adapter, sid)

    run(go())
    opts = created[0].options
    assert opts.model == "sonnet" and opts.effort == "xhigh"
    assert opts.env["CLAUDE_CODE_EFFORT_LEVEL"] == "xhigh"
    # no effort chosen: nothing is passed, the CLI keeps its own default
    created.clear()
    Client.script = [_result(sdk)]
    adapter = ClaudeCodeAdapter({})

    async def go2():
        sid = await adapter.start_run(run_id="2", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return await collect(adapter, sid)

    run(go2())
    assert created[0].options.effort is None and "CLAUDE_CODE_EFFORT_LEVEL" not in created[0].options.env


def test_codex_gets_model_and_effort(fake_codex):  # noqa: F811
    from app.adapters.codex import CodexAdapter

    make, transcript, ws = fake_codex
    base = make("developer")
    adapter = CodexAdapter({**base.config, "model": "gpt-6.2-sol", "effort": "high"})

    async def go():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return await collect(adapter, sid, lambda ev: {"approved": True})

    run(go())
    sent = [t["data"] for t in transcript() if t["kind"] == "in" and "method" in t["data"]]
    assert next(m for m in sent if m["method"] == "thread/start")["params"]["model"] == "gpt-6.2-sol"
    assert next(m for m in sent if m["method"] == "turn/start")["params"]["effort"] == "high"
