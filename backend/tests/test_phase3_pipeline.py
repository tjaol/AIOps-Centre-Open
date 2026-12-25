"""Phase 3 platform behaviour that does not need real credentials: tool approvals bridged into the
approval inbox, explicit Mock fallback, read-only reviewer snapshots, agent adapter switching."""

import os
import stat
import threading
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.models import AgentInstance, AgentRun, Approval, Task, TaskEvent
from app.services import gitrepo
from tests.conftest import drain

API = "/api/v1"


def _start(client, project, **meta):
    body = {"project_id": project["id"], "title": "feature", "acceptance_criteria": ["works"],
            "metadata_json": meta, "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}
    task = client.post(f"{API}/tasks", json=body).json()
    assert client.post(f"{API}/tasks/{task['id']}/start").json()["state"] == "queued"
    return task


def _wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError("condition not reached")


def _pending_tool(client, tid):
    items = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    tools = [a for a in items if a["category"] == "tool"]
    return tools[0] if tools else None


def _dev_diff(client, tid):
    runs = client.get(f"{API}/tasks/{tid}/runs").json()
    dev = [r for r in runs if r["role"] == "developer"][0]
    arts = client.get(f"{API}/runs/{dev['id']}/artifacts").json()
    return next(a["content"] for a in arts if a["kind"] == "diff")


def _drain_in_thread():
    t = threading.Thread(target=drain, daemon=True)
    t.start()
    return t


def test_tool_approval_is_bridged_to_inbox_and_approved(client, project):
    task = _start(client, project, mock_scenario="tool_approval")
    worker = _drain_in_thread()
    appr = _wait_for(lambda: _pending_tool(client, task["id"]))
    assert appr["snapshot"]["tool"] == "Bash"
    assert appr["snapshot"]["input"] == {"command": "pip install requests"}
    assert appr["snapshot"]["risk"] == "high"
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_tool_approval"
    # The approval is bound to the exact call: no hash or a stale hash is refused.
    assert client.post(f"{API}/approvals/{appr['id']}/approve", json={}).status_code == 422
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": "0" * 64})
    assert r.status_code == 409
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    worker.join(60)
    final = client.get(f"{API}/tasks/{task['id']}").json()
    assert final["state"] == "awaiting_approval", final
    with session_scope() as s:
        types = [e.event_type for e in s.scalars(select(TaskEvent).where(TaskEvent.task_id == task["id"]))]
    assert "run.permission_request" in types and "run.permission_decided" in types
    assert "install request approved" in _dev_diff(client, task["id"])


def test_denied_tool_goes_back_to_agent_and_task_continues(client, project):
    task = _start(client, project, mock_scenario="tool_approval")
    worker = _drain_in_thread()
    appr = _wait_for(lambda: _pending_tool(client, task["id"]))
    r = client.post(f"{API}/approvals/{appr['id']}/reject", json={"reason": "no network installs"})
    assert r.status_code == 200, r.text
    worker.join(60)
    final = client.get(f"{API}/tasks/{task['id']}").json()
    assert final["state"] == "awaiting_approval"  # not cancelled: the denial only refused one call
    assert "install request denied" in _dev_diff(client, task["id"])


def test_unanswered_tool_approval_expires_as_denied(client, project):
    task = _start(client, project, mock_scenario="tool_approval")
    drain()  # TOOL_APPROVAL_TIMEOUT_SECONDS=3 in tests
    with session_scope() as s:
        tool = s.scalars(select(Approval).where(Approval.task_id == task["id"], Approval.category == "tool")).one()
        assert tool.status == "expired"
    assert "install request denied" in _dev_diff(client, task["id"])


def test_cancel_while_waiting_for_tool_approval(client, project):
    task = _start(client, project, mock_scenario="tool_approval")
    worker = _drain_in_thread()
    _wait_for(lambda: _pending_tool(client, task["id"]))
    assert client.post(f"{API}/tasks/{task['id']}/cancel").json()["state"] == "cancelled"
    worker.join(60)
    runs = client.get(f"{API}/tasks/{task['id']}/runs").json()
    assert runs[0]["status"] == "cancelled"


def test_unavailable_real_adapter_falls_back_to_mock_visibly(client, project):
    with session_scope() as s:
        s.get(AgentInstance, "claude-01").adapter = "claude_code"  # no credentials in tests
    task = _start(client, project, mock_scenario="pass")
    drain()
    runs = client.get(f"{API}/tasks/{task['id']}/runs").json()
    dev = runs[0]
    assert dev["agent_instance_id"] == "claude-01"
    assert dev["adapter"] == "mock"
    assert "claude_code unavailable" in dev["degraded_reason"]
    assert runs[1]["adapter"] == "mock" and runs[1]["degraded_reason"] == ""  # codex-01 is a plain Mock
    agent = client.get(f"{API}/agents").json()
    assert next(a for a in agent if a["id"] == "claude-01")["health"] == "degraded"
    with session_scope() as s:
        assert s.scalars(select(TaskEvent).where(TaskEvent.event_type == "run.degraded")).first() is not None


def test_unavailable_real_adapter_fails_when_fallback_blocked(client, project, monkeypatch):
    monkeypatch.setattr(get_settings(), "real_agent_fallback", "block")
    with session_scope() as s:
        s.get(AgentInstance, "claude-01").adapter = "claude_code"
    task = _start(client, project, mock_scenario="pass")
    drain()
    final = client.get(f"{API}/tasks/{task['id']}").json()
    assert final["state"] == "failed"
    with session_scope() as s:
        run = s.scalars(select(AgentRun).where(AgentRun.task_id == task["id"])).one()
        assert run.error.startswith("adapter_unavailable")


def test_reviewer_snapshot_is_read_only_and_has_no_git(client, project):
    with session_scope() as s:
        from app.models import Project
        proj = s.get(Project, project["id"])
        gitrepo.ensure_repo(proj)
        sha = gitrepo.head_sha(gitrepo.repo_path(proj.id))
    dest = gitrepo.export_snapshot(project["id"], sha, gitrepo.snapshot_dir(project["id"], 999))
    assert (dest / "calc.py").exists()
    assert not (dest / ".git").exists()
    assert not os.stat(dest / "calc.py").st_mode & stat.S_IWUSR
    assert not os.stat(dest).st_mode & stat.S_IWUSR
    gitrepo.remove_snapshot(dest)
    assert not dest.exists()


def test_switch_agent_adapter_validates_provider_and_config(client):
    r = client.patch(f"{API}/agents/claude-01", json={"adapter": "codex"})
    assert r.status_code == 400
    r = client.patch(f"{API}/agents/claude-01", json={"config_json": {"api_key": "x"}})
    assert r.status_code == 400
    r = client.patch(f"{API}/agents/claude-01", json={"adapter": "claude_code", "config_json": {"model": "m"}})
    assert r.status_code == 200, r.text
    assert r.json()["adapter"] == "claude_code" and r.json()["config_json"] == {"model": "m"}
    assert r.json()["health"] == "unknown"
    h = client.get(f"{API}/agents/claude-01/health").json()
    assert h["status"] == "unhealthy" and h["fallback"] == "mock"
    r = client.patch(f"{API}/agents/claude-01", json={"adapter": "mock"})
    assert r.json()["adapter"] == "mock"


def test_build_leftovers_are_never_committed(client, project):
    with session_scope() as s:
        from app.models import Project
        proj = s.get(Project, project["id"])
        gitrepo.ensure_repo(proj)
        base = gitrepo.head_sha(gitrepo.repo_path(proj.id))
        wt = gitrepo.create_worktree(proj, 1, "agents/t/run-1", base)
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
    (wt / "new.py").write_text("x = 1\n")
    sha = gitrepo.commit_all(wt, "c")
    files = gitrepo.git(wt, "show", "--name-only", "--format=", sha).split()
    assert files == ["new.py"]


def test_platform_tests_run_in_sandbox_without_network_or_secrets(tmp_path, monkeypatch):
    import pytest

    from app.services import testing

    if not testing.sandbox_works():
        pytest.skip("bubblewrap not usable here")
    wt = tmp_path / "wt"
    (wt / "tests").mkdir(parents=True)
    (wt / "tests" / "test_jail.py").write_text(
        "import os, socket, pytest\n"
        "def test_no_network():\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('1.1.1.1', 53), 2)\n"
        "def test_no_secrets():\n"
        "    assert 'DATABASE_URL' not in os.environ and 'ADMIN_TOKEN' not in os.environ\n"
        "    assert not any(b'ADMIN_TOKEN' in open(f'/proc/{p}/environ', 'rb').read()\n"
        "                   for p in os.listdir('/proc') if p.isdigit() and os.access(f'/proc/{p}/environ', os.R_OK))\n"
        "def test_cannot_write_outside(tmp_path):\n"
        "    with pytest.raises(OSError):\n"
        "        open('/etc/aiops-jail-test', 'w')\n"
    )
    result = testing.run_tests(wt, None)
    assert result.passed, result.output
    assert "[sandbox: bubblewrap" in result.output


def test_platform_tests_have_memory_limit(tmp_path, monkeypatch):
    from app.services import testing

    monkeypatch.setattr(get_settings(), "test_memory_mb", 512)
    wt = tmp_path / "wt"
    (wt / "tests").mkdir(parents=True)
    (wt / "tests" / "test_mem.py").write_text(
        "import pytest\n"
        "def test_big_allocation_fails():\n"
        "    with pytest.raises(MemoryError):\n"
        "        bytearray(1024 * 1024 * 1024)\n"
    )
    result = testing.run_tests(wt, None)
    assert result.passed, result.output
    assert "memory 512 MB" in result.output or "WITHOUT a sandbox" in result.output


def test_withdrawn_tool_request_stops_waiting(client, project, monkeypatch):
    """Claude Code withdraws a permission request once the command gave up; the platform must stop
    waiting for a human instead of blocking until the approval expires (found by the smoke test)."""
    from app.adapters.mock import MockAgentAdapter

    def withdrawn(self, session_id, request_id):
        fut = self._sessions[session_id]["pending"].get(request_id)
        if fut is not None and not fut.done():
            fut.set_result({"approved": False, "reason": "withdrawn by agent"})
        return False

    monkeypatch.setattr(MockAgentAdapter, "permission_pending", withdrawn)
    monkeypatch.setattr(get_settings(), "tool_approval_timeout_seconds", 600)
    task = _start(client, project, mock_scenario="tool_approval")
    started = time.monotonic()
    drain()
    assert time.monotonic() - started < 60
    with session_scope() as s:
        tool = s.scalars(select(Approval).where(Approval.task_id == task["id"], Approval.category == "tool")).one()
        assert tool.status == "cancelled" and "withdrew" in tool.decision_reason
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_approval"


def test_parallel_workers_share_a_new_project_safely(client, project):
    """Two workers starting the first runs of a new project at once must not clobber the checkout."""
    from concurrent.futures import ThreadPoolExecutor

    from app.models import Project

    with session_scope() as s:
        proj = s.get(Project, project["id"])
        s.expunge(proj)

    def first_run(i):
        repo = gitrepo.ensure_repo(proj)
        base = gitrepo.head_sha(repo)
        wt = gitrepo.create_worktree(proj, 100 + i, f"agents/t/run-{100 + i}", base)
        (wt / f"f{i}.py").write_text("x = 1\n")
        sha = gitrepo.commit_all(wt, f"c{i}")
        gitrepo.remove_worktree(proj.id, wt)
        return sha

    with ThreadPoolExecutor(max_workers=6) as pool:
        shas = list(pool.map(first_run, range(6)))
    assert all(shas) and len(set(shas)) == 6


def _add_usage(provider, tokens, cost=None, accuracy="reported") -> datetime:
    from app.models import UsageRecord
    at = datetime.now(UTC) - timedelta(minutes=1)
    with session_scope() as s:
        run = s.scalars(select(AgentRun).order_by(AgentRun.id)).first()
        s.add(UsageRecord(run_id=run.id, project_id=s.get(Task, run.task_id).project_id,
                          provider=provider, input_tokens=tokens, output_tokens=0, estimated_cost=cost,
                          source_accuracy=accuracy, created_at=at))
    return at


def test_daily_usage_limit_blocks_new_real_runs_and_retry_resumes(client, project, monkeypatch):
    first = _start(client, project, mock_scenario="pass")
    drain()
    _add_usage("claude_code", 900)
    _add_usage("claude_code", 10_000_000, accuracy="simulated")  # Mock usage never counts
    monkeypatch.setattr(get_settings(), "daily_token_limit_claude_code", 1000)
    dash = client.get(f"{API}/dashboard").json()
    claude = next(lim for lim in dash["limits_24h"] if lim["provider"] == "claude_code")
    assert claude["tokens_24h"] == 900 and claude["token_limit"] == 1000
    _add_usage("claude_code", 200)
    with session_scope() as s:
        s.get(AgentInstance, "claude-01").adapter = "claude_code"
    task = _start(client, project, mock_scenario="pass")
    drain()
    blocked = client.get(f"{API}/tasks/{task['id']}").json()
    assert blocked["state"] == "blocked"
    assert "usage_limit" in blocked["state_reason"] and "1,100" in blocked["state_reason"]
    assert client.get(f"{API}/tasks/{task['id']}/runs").json() == []  # nothing was started
    # Mock agents are never limited.
    with session_scope() as s:
        s.get(AgentInstance, "claude-01").adapter = "mock"
    assert client.get(f"{API}/tasks/{first['id']}").json()["state"] == "awaiting_approval"
    monkeypatch.setattr(get_settings(), "daily_token_limit_claude_code", 0)
    assert client.post(f"{API}/tasks/{task['id']}/retry").status_code == 200
    drain()
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_approval"


def test_daily_cost_limit_blocks_review_and_retry_reruns_review(client, project, monkeypatch):
    _start(client, project, mock_scenario="pass")
    drain()
    _add_usage("codex", 10, cost=5.0)
    monkeypatch.setattr(get_settings(), "daily_cost_limit_usd", 4.0)
    with session_scope() as s:
        s.get(AgentInstance, "codex-01").adapter = "codex"
    task = _start(client, project, mock_scenario="pass")
    drain()
    blocked = client.get(f"{API}/tasks/{task['id']}").json()
    assert blocked["state"] == "blocked" and "DAILY_COST_LIMIT_USD" in blocked["state_reason"]
    runs = client.get(f"{API}/tasks/{task['id']}/runs").json()
    assert [r["role"] for r in runs] == ["developer"]  # development finished, review not started
    monkeypatch.setattr(get_settings(), "daily_cost_limit_usd", 0.0)
    assert client.post(f"{API}/tasks/{task['id']}/retry").status_code == 200
    drain()
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_approval"
    runs = client.get(f"{API}/tasks/{task['id']}/runs").json()
    assert [r["role"] for r in runs] == ["developer", "reviewer"]


def test_run_timeout_while_waiting_for_tool_approval_closes_the_approval(client, project, monkeypatch):
    monkeypatch.setattr(get_settings(), "run_timeout_seconds", 3)
    monkeypatch.setattr(get_settings(), "tool_approval_timeout_seconds", 600)
    task = _start(client, project, mock_scenario="tool_approval")
    drain()
    final = client.get(f"{API}/tasks/{task['id']}").json()
    assert final["state"] == "failed" and "timeout" in final["state_reason"]
    tools = [a for a in client.get(f"{API}/approvals", params={"task_id": task["id"]}).json()
             if a["category"] == "tool"]
    assert tools and all(a["status"] == "cancelled" for a in tools)
    assert client.get(f"{API}/approvals", params={"status": "pending", "task_id": task["id"]}).json() == []


def test_daily_usage_trend_counts_reported_usage_only(client, project):
    _start(client, project, mock_scenario="pass")
    drain()
    used_at = _add_usage("claude_code", 1234, cost=0.5)
    _add_usage("codex", 10_000, accuracy="simulated")  # Mock usage is not part of the trend
    body = client.get(f"{API}/usage/daily", params={"days": 7}).json()
    assert body["days"] == 7 and len(body["rows"]) == 14
    # the day comes from the record, not from a second look at the clock: midnight can pass in between
    [claude] = [r for r in body["rows"] if r["provider"] == "claude_code" and r["tokens"]]
    assert claude["date"] == used_at.date().isoformat()
    assert claude["tokens"] == 1234 and claude["cost"] == 0.5
    assert all(r["tokens"] == 0 and r["cost"] is None for r in body["rows"] if r["provider"] == "codex")


def test_pause_while_waiting_for_tool_approval_then_resume(client, project):
    task = _start(client, project, mock_scenario="tool_approval")
    worker = _drain_in_thread()
    first = _wait_for(lambda: _pending_tool(client, task["id"]))
    assert client.post(f"{API}/tasks/{task['id']}/pause").json()["state"] == "paused"
    worker.join(60)
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "paused"
    statuses = {a["id"]: a["status"] for a in client.get(f"{API}/approvals", params={"task_id": task["id"]}).json()}
    assert statuses[first["id"]] == "cancelled"  # the stopped run's question is closed, not left pending
    assert client.post(f"{API}/tasks/{task['id']}/resume").json()["state"] == "queued"
    worker = _drain_in_thread()
    second = _wait_for(lambda: _pending_tool(client, task["id"]))
    assert second["id"] != first["id"]  # the new run asks again; the old decision is never reused
    client.post(f"{API}/approvals/{second['id']}/approve", json={"target_hash": second["target_hash"]})
    worker.join(60)
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "awaiting_approval"
