"""Version 11: generic ACP adapter (ADR-037), against a scripted agent that validates every message the
platform sends with the official ACP schema models."""

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from app.adapters.acp import AcpAdapter, _last_json, parse_command
from app.db import session_scope
from app.models import UsageRecord
from app.services import gitrepo
from tests.conftest import drain

API = "/api/v1"
FAKE = str(Path(__file__).with_name("fake_acp_agent.py"))


def _command(log, mode="work"):
    return [sys.executable, FAKE, str(log), mode]


def _log(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()] if Path(path).exists() else []


def _enable(client, log, mode="work"):
    r = client.patch(f"{API}/agents/acp-01", json={"enabled": True, "adapter": "acp",
                                                   "config_json": {"command": _command(log, mode)}})
    assert r.status_code == 200, r.text


def _wait_for(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError("condition not reached")


def _pending_tool(client, tid):
    items = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    return next((a for a in items if a["category"] == "tool"), None)


def test_acp_agent_is_seeded_disabled(client):
    agents = {a["id"]: a for a in client.get(f"{API}/agents").json()}
    assert agents["acp-01"]["enabled"] is False and agents["acp-01"]["provider_id"] == "acp"
    assert client.patch(f"{API}/agents/codex-01", json={"adapter": "acp"}).status_code >= 400
    r = client.patch(f"{API}/agents/acp-01", json={"config_json": {"command": "x", "api_key": "y"}})
    assert r.status_code >= 400  # credentials never go into the agent config


def test_acp_agent_develops_with_policy_and_human_approval(client, project, tmp_path):
    log = tmp_path / "acp.log"
    _enable(client, log)
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "greet", "acceptance_criteria": ["greets"],
        "developer_agent_id": "acp-01", "reviewer_agent_id": "claude-01",
        "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    worker = threading.Thread(target=drain, daemon=True)
    worker.start()
    appr = _wait_for(lambda: _pending_tool(client, tid))
    # The shell command is not on the allowlist: a human decides.
    assert appr["snapshot"]["tool"] == "Bash"
    assert appr["snapshot"]["input"] == {"command": "pip install requests"}
    r = client.post(f"{API}/approvals/{appr['id']}/reject",
                    json={"reason": "no installs", "target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    worker.join(90)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task
    dev = client.get(f"{API}/tasks/{tid}/runs").json()[0]
    assert dev["adapter"] == "acp" and dev["tests_passed"] is True
    files = gitrepo.git(gitrepo.repo_path(project["id"]), "ls-tree", "-r", "--name-only", dev["commit_sha"])
    assert "greet.py" in files and "tests/test_greet.py" in files and "escape.txt" not in files
    entries = _log(log)
    by_key = {k: v for e in entries for k, v in e.items() if k != "in"}
    assert "outside the workspace" in by_key["escape"]["error"]["message"]
    assert by_key["readme"]["content"].count("\n") <= 1         # line/limit honoured
    # In-worktree edit allowed by policy, and only ever a one-time option.
    assert by_key["perm_edit"] == {"outcome": {"outcome": "selected", "optionId": "once"}}
    assert by_key["perm_cmd"] == {"outcome": {"outcome": "selected", "optionId": "no"}}
    init = next(e["in"] for e in entries if e.get("in", {}).get("method") == "initialize")
    assert init["params"]["clientCapabilities"] == {"fs": {"readTextFile": True, "writeTextFile": True},
                                                    "terminal": False}
    new = next(e["in"] for e in entries if e.get("in", {}).get("method") == "session/new")
    assert new["params"]["mcpServers"] == [] and Path(new["params"]["cwd"]).is_absolute()
    with session_scope() as s:
        rec = s.query(UsageRecord).filter(UsageRecord.run_id == dev["id"]).one()
        assert rec.source_accuracy == "reported" and rec.input_tokens == 120 and rec.output_tokens == 10
        assert rec.estimated_cost is None


def test_acp_agent_reviews_read_only(client, project, tmp_path):
    log = tmp_path / "acp.log"
    _enable(client, log)
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "x", "acceptance_criteria": ["works"],
        "developer_agent_id": "codex-01", "reviewer_agent_id": "acp-01",
        "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    (review,) = client.get(f"{API}/reviews", params={"task_id": tid}).json()
    assert review["reviewer_agent_id"] == "acp-01" and review["verdict"] == "pass"
    assert review["summary"] == "fine {really}"
    by_key = {k: v for e in _log(log) for k, v in e.items() if k != "in"}
    assert "read-only" in by_key["reviewer_write"]["error"]["message"]
    assert by_key["reviewer_perm"] == {"outcome": {"outcome": "selected", "optionId": "no"}}


def test_health_and_protocol_version(tmp_path):
    ok = asyncio.run(AcpAdapter({"command": _command(tmp_path / "a.log")}).check_health())
    assert ok["status"] == "healthy" and "fake-acp 1.0" in ok["detail"]
    old = asyncio.run(AcpAdapter({"command": _command(tmp_path / "b.log", "old_protocol")}).check_health())
    assert old["status"] == "unhealthy" and "protocol version 0" in old["detail"]
    assert asyncio.run(AcpAdapter({}).check_health())["status"] == "unhealthy"
    # A file request during the check gets nothing outside its empty workspace.
    asyncio.run(AcpAdapter({"command": _command(tmp_path / "p.log", "probe")}).check_health())
    probe = next(e["probe"] for e in _log(tmp_path / "p.log") if "probe" in e)
    assert "error" in probe and "outside the workspace" in probe["error"]["message"]
    missing = asyncio.run(AcpAdapter({"command": "/no/such/agent --acp"}).check_health())
    assert missing["status"] == "unhealthy" and "not found" in missing["detail"]


def test_cancel_sends_session_cancel(tmp_path):
    log = tmp_path / "c.log"

    async def scenario():
        adapter = AcpAdapter({"command": _command(log, "hang")})
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(tmp_path),
                                      instructions="", context={"task": {"title": "t"}})
        events = []

        async def consume():
            async for e in adapter.stream_events(sid):
                events.append(e)

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0.5)
        await adapter.cancel_run(sid)
        await asyncio.wait_for(consumer, 10)
        return events

    events = asyncio.run(scenario())
    assert any(e.get("text") == "cancelled by platform" for e in events)
    assert any(e.get("in", {}).get("method") == "session/cancel" for e in _log(log))


def test_secrets_never_reach_the_agent(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "s3cret")
    monkeypatch.setenv("MY_AGENT_KEY", "k")
    env = AcpAdapter({"command": "x", "pass_env": ["ADMIN_TOKEN", "MY_AGENT_KEY"]})._env()
    assert "ADMIN_TOKEN" not in env and env["MY_AGENT_KEY"] == "k"
    assert parse_command("agent --acp 'a b'") == ["agent", "--acp", "a b"]


@pytest.mark.parametrize(("text", "verdict"), [
    ('prose {"a": 1} then {"verdict": "pass", "summary": "}", "findings": []}', "pass"),
    ('```json\n{"verdict": "blocked", "findings": []}\n```', "blocked"),
])
def test_last_json(text, verdict):
    assert _last_json(text)["verdict"] == verdict
