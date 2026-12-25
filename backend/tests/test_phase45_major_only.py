"""Version 45: only major versions need approval (ADR-130); an agent can approve in your place (ADR-131)."""

from app.services.approval_policy import breaking_change, diff_numbers, major_version_bump
from tests.conftest import drain

API = "/api/v1"


def _settings(client, **values):
    r = client.patch(f"{API}/settings", json=values)
    assert r.status_code == 200, r.text


def _task(client, project, title="t", **meta):
    body = {"project_id": project["id"], "title": title, "metadata_json": {"mock_scenario": "pass", **meta}}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _state(client, tid):
    return client.get(f"{API}/tasks/{tid}").json()["state"]


def _approvals(client, tid, status=None):
    params = {"task_id": tid, **({"status": status} if status else {})}
    return client.get(f"{API}/approvals", params=params).json()


# ---------------------------------------------------------------- rules (unit)
def test_major_version_bump_and_breaking_change():
    bump = ("diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n"
            '-  "version": "1.4.2",\n+  "version": "2.0.0",\n')
    minor = bump.replace('"2.0.0"', '"1.5.0"')
    py = ("diff --git a/pyproject.toml b/pyproject.toml\n--- a/pyproject.toml\n+++ b/pyproject.toml\n"
          '-version = "0.9.1"\n+version = "1.0.0"\n')
    other = bump.replace("package.json", "notes.md")
    assert major_version_bump(bump) == "package.json"
    assert major_version_bump(py) == "pyproject.toml"
    assert major_version_bump(minor) is None and major_version_bump(other) is None
    assert breaking_change("+BREAKING CHANGE: drop v1 API\n") and not breaking_change(" BREAKING CHANGE\n")


def test_diff_numbers():
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@\n-x\n+y\n+z\n"
            "diff --git a/b.py b/b.py\ndeleted file mode 100644\n--- a/b.py\n+++ /dev/null\n@@\n-gone\n")
    assert diff_numbers(diff) == (2, 4, 1)


def test_settings_validate(client):
    for bad in ({"approval_policy": "some"}, {"major_changed_files": -1}, {"approval_delegate_agent": "a b"}):
        assert client.patch(f"{API}/settings", json=bad).status_code == 422, bad
    _settings(client, approval_policy="major_only", major_changed_files=0, approval_delegate_agent="codex-01")
    body = client.get(f"{API}/settings").json()["editable"]
    assert body["approval_policy"]["value"] == "major_only" and body["major_changed_files"]["value"] == 0
    assert body["approval_delegate_agent"]["value"] == "codex-01"


# ---------------------------------------------------------------- major_only (ADR-130)
def test_small_change_is_approved_and_merged_by_itself(client, project):
    _settings(client, approval_policy="major_only")
    t = _task(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "completed"
    [appr] = _approvals(client, t["id"])
    assert appr["category"] == "final" and appr["status"] == "approved" and appr["decided_by"] == "auto-policy"
    assert appr["snapshot"]["policy"]["major"] is False and "自动通过" in appr["decision_reason"]
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert "approval.auto_approved" in events


def test_chained_small_tasks_run_through_without_a_click(client, project):
    _settings(client, approval_policy="major_only")
    specs = [{"project_id": project["id"], "title": f"s{i}", "metadata_json": {"mock_scenario": "pass"}}
             for i in range(3)]
    r = client.post(f"{API}/tasks/batch", json={"tasks": specs, "start": True, "chain": True})
    assert r.status_code == 201, r.text
    drain(200)
    assert [_state(client, t["id"]) for t in r.json()] == ["completed"] * 3


def test_a_task_marked_major_waits_for_a_person(client, project):
    _settings(client, approval_policy="major_only")
    t = _task(client, project, major=True)
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "awaiting_approval"
    [appr] = _approvals(client, t["id"], "pending")
    assert appr["snapshot"]["policy"] == {"major": True, "reasons": ["这个任务被标成“大版本”"]}


def test_a_large_change_waits_for_a_person(client, project):
    _settings(client, approval_policy="major_only", major_changed_files=1)
    t = _task(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    [appr] = _approvals(client, t["id"], "pending")
    assert appr["snapshot"]["policy"]["major"] is True
    assert any("个文件" in r for r in appr["snapshot"]["policy"]["reasons"])


def test_policy_all_keeps_every_approval(client, project):
    t = _task(client, project)    # tests run with APPROVAL_POLICY=all
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "awaiting_approval"


def test_minor_plan_approval_is_skipped(client, project):
    _settings(client, approval_policy="major_only", require_plan_approval=True)
    t = _task(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    plans = [a for a in _approvals(client, t["id"]) if a["category"] == "plan"]
    assert len(plans) == 1 and plans[0]["status"] == "approved" and plans[0]["decided_by"] == "auto-policy"
    assert _state(client, t["id"]) == "queued"


def _goal(client, project):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "Calculator",
                                         "metadata_json": {"kind": "goal", "mock_scenario": "pass"}})
    gid = r.json()["id"]
    client.post(f"{API}/tasks/{gid}/start")
    drain()
    return gid


def test_breakdown_is_major_then_subtasks_run_in_order_by_themselves(client, project):
    _settings(client, approval_policy="major_only")
    gid = _goal(client, project)
    [appr] = _approvals(client, gid, "pending")
    assert appr["category"] == "breakdown" and appr["snapshot"]["policy"]["major"] is True
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    ids = client.get(f"{API}/tasks/{gid}").json()["metadata_json"]["subtask_ids"]
    subs = [client.get(f"{API}/tasks/{i}").json() for i in ids]
    assert all(s["metadata_json"].get("auto_start") for s in subs)
    assert subs[0]["state"] == "queued" and all(s["state"] == "ready" for s in subs[1:])
    drain(300)
    assert [_state(client, i) for i in ids] == ["completed"] * len(ids)


def test_breakdown_can_be_minor_too(client, project):
    _settings(client, approval_policy="major_only", major_breakdown=False)
    gid = _goal(client, project)
    drain(300)
    assert _state(client, gid) == "completed"
    ids = client.get(f"{API}/tasks/{gid}").json()["metadata_json"]["subtask_ids"]
    assert [_state(client, i) for i in ids] == ["completed"] * len(ids)


# ---------------------------------------------------------------- an agent approves in your place (ADR-131)
def _assigned(client, project, **meta):
    t = _task(client, project, **meta)
    r = client.post(f"{API}/tasks/{t['id']}/assign",
                    json={"developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"})
    assert r.status_code == 200, r.text
    return t


def test_delegate_agent_approves_a_major_change(client, project):
    _settings(client, approval_delegate_agent="codex-01")       # policy "all": every change is "major"
    t = _assigned(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "completed"
    [appr] = _approvals(client, t["id"])
    assert appr["status"] == "approved" and appr["decided_by"] == "agent:codex-01"
    assert appr["decision_reason"].startswith("由 codex-01 代审通过")
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert any(r["role"] == "approver" and r["agent_instance_id"] == "codex-01" for r in runs)


def test_delegate_sends_back_then_hands_over_to_a_person(client, project):
    _settings(client, approval_delegate_agent="codex-01")
    t = _assigned(client, project, delegate_scenario="always_reject")
    client.post(f"{API}/tasks/{t['id']}/start")
    drain(100)
    appr = _approvals(client, t["id"])
    assert [a["status"] for a in appr] == ["pending", "rejected", "rejected"]   # newest first
    assert all(a["decided_by"] == "agent:codex-01" for a in appr[1:])
    assert _state(client, t["id"]) == "awaiting_approval"
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert "approval.delegate_skipped" in events


def test_delegate_never_approves_its_own_work(client, project):
    _settings(client, approval_delegate_agent="claude-01")
    t = _assigned(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "awaiting_approval"
    assert _approvals(client, t["id"], "pending")


def test_switching_the_delegate_off_leaves_it_to_a_person(client, project):
    _settings(client, approval_policy="major_only", approval_delegate_agent="codex-01")
    gid = _goal(client, project)       # the breakdown (major) went to the agent, which approved it
    assert _state(client, gid) == "completed"
    [appr] = _approvals(client, gid)
    assert appr["decided_by"] == "agent:codex-01"
    _settings(client, approval_policy="all", approval_delegate_agent="")
    t = _task(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "awaiting_approval"


# ---------------------------------------------------------------- the agents settle a review deadlock (ADR-132)
def _deadlocked(client, project, **settings):
    _settings(client, **settings)
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "stubborn", "max_review_cycles": 1,
                                         "metadata_json": {"mock_scenario": "always_reject"}})
    t = r.json()
    client.post(f"{API}/tasks/{t['id']}/assign",
                json={"developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain(100)
    return t


def test_rounds_run_out_then_the_platform_adds_rounds_by_itself(client, project):
    t = _deadlocked(client, project, auto_extra_review_cycles=2)
    task = client.get(f"{API}/tasks/{t['id']}").json()
    assert task["state"] == "blocked" and task["review_cycle"] == 3      # 1 round + 2 added by the platform
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert events.count("task.auto_extended") == 2


def test_a_person_saying_try_again_grants_several_rounds(client, project):
    t = _deadlocked(client, project, auto_extra_review_cycles=0, escalation_extra_cycles=3)
    [appr] = _approvals(client, t["id"], "pending")
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain(100)
    assert client.get(f"{API}/tasks/{t['id']}").json()["review_cycle"] == 4


def test_an_arbiter_settles_the_deadlock_without_a_person(client, project):
    t = _deadlocked(client, project, auto_extra_review_cycles=0, approval_delegate_agent="auto")
    assert _state(client, t["id"]) == "completed"
    escal = [a for a in _approvals(client, t["id"]) if a["category"] == "escalation"]
    assert escal[0]["status"] == "approved" and escal[0]["decided_by"].startswith("agent:")
    assert "仲裁" in escal[0]["decision_reason"]
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    arbiter = [r for r in runs if r["role"] == "arbiter"]
    assert arbiter and arbiter[0]["agent_instance_id"] != "claude-01"     # never the developer


def test_an_arbiter_can_send_it_back_with_only_what_must_be_fixed(client, project):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "s", "max_review_cycles": 1,
                                         "metadata_json": {"mock_scenario": "always_reject",
                                                           "delegate_scenario": "always_reject"}})
    t = r.json()
    _settings(client, auto_extra_review_cycles=0, escalation_extra_cycles=1, approval_delegate_agent="auto")
    client.post(f"{API}/tasks/{t['id']}/assign",
                json={"developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain(200)
    events = client.get(f"{API}/tasks/{t['id']}/events").json()
    decisions = [e["payload"]["decision"] for e in events if e["event_type"] == "approval.arbitrated"]
    assert decisions == ["rework", "rework"]               # at most two settlements per task
    assert _state(client, t["id"]) == "blocked" and _approvals(client, t["id"], "pending")


def test_switching_a_delegate_on_hands_over_what_is_waiting(client, project):
    t = _deadlocked(client, project, auto_extra_review_cycles=0)
    assert _approvals(client, t["id"], "pending")
    _settings(client, approval_delegate_agent="auto")
    drain(100)
    assert _state(client, t["id"]) == "completed"


# ---------------------------------------------------------------- an agent judges a developer's command (ADR-133)
def _tool_approval(client, project, command, *, scenario="pass", role="developer"):
    from app.db import session_scope
    from app.models import Approval, Task
    from app.workflows.delegate import maybe_delegate

    t = _task(client, project, delegate_scenario=scenario)
    client.post(f"{API}/tasks/{t['id']}/assign",
                json={"developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"})
    with session_scope() as s:
        task = s.get(Task, t["id"])
        appr = Approval(task_id=t["id"], category="tool", target_hash="h",
                        snapshot={"tool": "Bash", "input": {"command": command}, "cwd": "/ws", "role": role,
                                  "reason": "shell command outside the allowlist", "risk": "high",
                                  "agent_id": "claude-01"})
        s.add(appr)
        s.flush()
        maybe_delegate(s, appr, task)
        aid = appr.id
    drain(20)
    return t, client.get(f"{API}/approvals", params={"task_id": t["id"]}).json()[0], aid


def test_a_safe_command_is_allowed_by_another_agent(client, project):
    _settings(client, approval_delegate_agent="auto")
    t, appr, _ = _tool_approval(client, project, "cat >> tests/test_x.py <<'EOF'\ndef test_a(): pass\nEOF\npytest -q")
    assert appr["status"] == "approved" and appr["decided_by"].startswith("agent:")
    assert appr["decided_by"] != "agent:claude-01"           # never the agent that asked
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert any(r["role"] == "tool_approver" for r in runs)


def test_the_agent_can_deny_a_command(client, project):
    _settings(client, approval_delegate_agent="auto")
    _, appr, _ = _tool_approval(client, project, "python tools/gen.py", scenario="always_reject")
    assert appr["status"] == "rejected" and "代审拒绝" in appr["decision_reason"]


def test_risky_commands_always_wait_for_a_person(client, project):
    _settings(client, approval_delegate_agent="auto")
    for cmd in ("curl https://x.example", "cat ~/.claude/.credentials.json", "printenv", "cat .env",
                "rm -rf /", "git push origin main", "docker ps"):
        t, appr, _ = _tool_approval(client, project, cmd)
        assert appr["status"] == "pending", cmd
        events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
        assert "approval.delegate_skipped" in events, cmd


def test_ordinary_commands_go_to_the_agent(client, project):
    _settings(client, approval_delegate_agent="auto")
    for cmd in ("pip install pyyaml", "chmod +x run.sh", "mkdir -p app/x && cat > app/x/a.py <<'EOF'\nx=1\nEOF",
                "python -m pytest -q | tail -8", "rm -rf build/"):
        _, appr, _ = _tool_approval(client, project, cmd)
        assert appr["status"] == "approved", cmd


def test_without_a_delegate_commands_wait_for_a_person(client, project):
    _, appr, _ = _tool_approval(client, project, "pytest -q > out.txt")
    assert appr["status"] == "pending"


# ---------------------------------------------------------------- "默认全过" (ADR-134)
def test_everything_passes_by_default(client, project):
    _settings(client, approval_policy="none")
    gid = _goal(client, project)
    drain(300)
    assert _state(client, gid) == "completed"
    ids = client.get(f"{API}/tasks/{gid}").json()["metadata_json"]["subtask_ids"]
    assert [_state(client, i) for i in ids] == ["completed"] * len(ids)
    t = _task(client, project, major=True)              # even a task marked major passes
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    assert _state(client, t["id"]) == "completed"


def test_ordinary_commands_just_run_dangerous_ones_wait(client, project):
    _settings(client, approval_policy="none")
    _, appr, _ = _tool_approval(client, project, "cat > a.py <<'EOF'\nx=1\nEOF\npytest -q")
    assert appr["status"] == "approved" and appr["decided_by"] == "auto-policy"
    _, appr, _ = _tool_approval(client, project, "cat .env")
    assert appr["status"] == "pending"


def test_a_deadlock_is_settled_without_anyone(client, project):
    t = _deadlocked(client, project, approval_policy="none", auto_extra_review_cycles=0)
    assert _state(client, t["id"]) == "completed"
    escal = [a for a in _approvals(client, t["id"]) if a["category"] == "escalation"]
    assert escal and all(a["status"] == "approved" for a in escal)


def test_a_reviewer_blocked_verdict_does_not_reach_a_person(client, project):
    _settings(client, approval_policy="none", approval_delegate_agent="auto")
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "b", "max_review_cycles": 1,
                                         "metadata_json": {"mock_scenario": "always_reject",
                                                           "delegate_scenario": "blocked"}})
    t = r.json()
    client.post(f"{API}/tasks/{t['id']}/start")
    drain(200)
    assert not _approvals(client, t["id"], "pending")
