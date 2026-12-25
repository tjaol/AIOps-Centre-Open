"""Version 9: local model adapter for any OpenAI-compatible endpoint (ADR-035)."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.adapters.local_llm import LocalModelAdapter, _Workspace, tools_for
from app.db import session_scope
from app.models import UsageRecord
from app.services import gitrepo
from tests.conftest import drain

API = "/api/v1"


def _call(name, args):
    return {"id": f"call-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class FakeModel(BaseHTTPRequestHandler):
    """Scripted OpenAI-compatible server: a developer writes a feature + test, a reviewer passes it."""
    requests: list = []

    def _reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._reply({"data": [{"id": "qwen-test"}]})

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeModel.requests.append(body)
        names = {t["function"]["name"] for t in body["tools"]}
        steps = sum(1 for m in body["messages"] if m["role"] == "assistant")
        if "submit_review" in names:
            msg = {"role": "assistant", "content": None, "tool_calls": [
                _call("submit_review", {"verdict": "pass", "summary": "looks right", "findings": []})]}
        elif steps == 0:
            msg = {"role": "assistant", "content": "Looking around.", "tool_calls": [_call("list_files", {})]}
        elif steps == 1:
            msg = {"role": "assistant", "content": None, "tool_calls": [
                _call("write_file", {"path": "greet.py", "content": "def greet(n):\n    return f'hi {n}'\n"}),
                _call("write_file", {"path": "tests/test_greet.py",
                                     "content": "from greet import greet\n\n\ndef test_greet():\n"
                                                "    assert greet('a') == 'hi a'\n"}),
                _call("write_file", {"path": "../escape.txt", "content": "nope"})]}
        else:
            msg = {"role": "assistant", "content": None, "tool_calls": [_call("finish", {"summary": "added greet"})]}
        self._reply({"model": "qwen-test", "choices": [{"message": msg}],
                     "usage": {"prompt_tokens": 100, "completion_tokens": 10}})

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_model():
    FakeModel.requests = []
    server = HTTPServer(("127.0.0.1", 0), FakeModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def _enable_local(client, base_url):
    r = client.patch(f"{API}/agents/local-01", json={"enabled": True, "adapter": "local_llm",
                                                     "config_json": {"model": "qwen-test", "base_url": base_url}})
    assert r.status_code == 200, r.text


def test_local_agent_is_seeded_disabled(client):
    agents = {a["id"]: a for a in client.get(f"{API}/agents").json()}
    assert agents["local-01"]["enabled"] is False and agents["local-01"]["provider_id"] == "local"
    r = client.patch(f"{API}/agents/claude-01", json={"adapter": "local_llm"})
    assert r.status_code >= 400  # only the local provider runs the local adapter


def test_local_model_develops_and_a_different_provider_reviews(client, project, fake_model):
    _enable_local(client, fake_model)
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "greet", "acceptance_criteria": ["greets"],
        "developer_agent_id": "local-01", "reviewer_agent_id": "claude-01",
        "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task
    dev = client.get(f"{API}/tasks/{tid}/runs").json()[0]
    assert dev["adapter"] == "local_llm" and dev["tests_passed"] is True
    files = gitrepo.git(gitrepo.repo_path(project["id"]), "ls-tree", "-r", "--name-only", dev["commit_sha"])
    assert "greet.py" in files and "tests/test_greet.py" in files and "escape.txt" not in files
    # The escape attempt was refused and the model was told so.
    tool_msgs = [m for m in FakeModel.requests[-1]["messages"] if m["role"] == "tool"]
    assert any("outside the workspace" in m["content"] for m in tool_msgs)
    with session_scope() as s:
        rec = s.query(UsageRecord).filter(UsageRecord.run_id == dev["id"]).one()
        assert rec.source_accuracy == "reported" and rec.input_tokens == 300 and rec.output_tokens == 30
        assert rec.estimated_cost is None


def test_local_model_reviews_with_the_structured_answer(client, project, fake_model):
    _enable_local(client, fake_model)
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "x", "acceptance_criteria": ["works"],
        "developer_agent_id": "codex-01", "reviewer_agent_id": "local-01",
        "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    (review,) = client.get(f"{API}/reviews", params={"task_id": tid}).json()
    assert review["reviewer_agent_id"] == "local-01" and review["verdict"] == "pass"
    sent = FakeModel.requests[-1]
    assert {t["function"]["name"] for t in sent["tools"]} == {"list_files", "read_file", "submit_review"}


def test_workspace_confinement(tmp_path):
    ws = _Workspace(str(tmp_path))
    (tmp_path / ".git").mkdir()
    for bad in ("../x", "/etc/passwd", ".git/config"):
        with pytest.raises(PermissionError):
            ws.resolve(bad)
    (tmp_path / "link").symlink_to("/etc")
    with pytest.raises(PermissionError):
        ws.resolve("link/passwd")
    assert LocalModelAdapter._run_tool("reviewer", ws, "write_file", {"path": "a", "content": "b"}).startswith("error")
    assert not (tmp_path / "a").exists()
    assert {t["function"]["name"] for t in tools_for("developer")} >= {"write_file", "finish"}


def test_health(fake_model):
    ok = asyncio.run(LocalModelAdapter({"model": "qwen-test", "base_url": fake_model}).check_health())
    assert ok["status"] == "healthy"
    missing = asyncio.run(LocalModelAdapter({"model": "other", "base_url": fake_model}).check_health())
    assert missing["status"] == "unhealthy" and "qwen-test" in missing["detail"]
    assert asyncio.run(LocalModelAdapter({"base_url": fake_model}).check_health())["status"] == "unhealthy"
    down = asyncio.run(LocalModelAdapter({"model": "m", "base_url": "http://127.0.0.1:9/v1"}).check_health())
    assert down["status"] == "unhealthy" and "unreachable" in down["detail"]
