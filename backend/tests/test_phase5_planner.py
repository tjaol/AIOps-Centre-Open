"""Version 6: goals broken down by a planner agent, approved by a human (ADR-030)."""

import pytest

from app.adapters.base import AdapterError
from app.adapters.policy import decide
from app.adapters.prompts import parse_plan
from tests.conftest import drain

API = "/api/v1"


def _goal(client, project, **meta):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "Add a calculator",
                                         "description": "add, sub, mul with input checks",
                                         "acceptance_criteria": ["all three work"],
                                         "metadata_json": {"kind": "goal", **meta}})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _pending(client, tid):
    items = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    assert len(items) == 1, items
    return items[0]


def test_goal_is_planned_approved_and_becomes_a_dag_of_tasks(client, project):
    gid = _goal(client, project, mock_scenario="pass")
    assert client.post(f"{API}/tasks/{gid}/start").json()["state"] == "queued"
    drain()
    goal = client.get(f"{API}/tasks/{gid}").json()
    assert goal["state"] == "awaiting_approval" and goal["planner_agent_id"]
    assert goal["developer_agent_id"] is None and goal["reviewer_agent_id"] is None
    appr = _pending(client, gid)
    assert appr["category"] == "breakdown"
    snap = appr["snapshot"]
    assert [st["depends_on"] for st in snap["subtasks"]] == [[], [0], [1]]
    assert snap["planner"]["adapter"] == "mock"
    runs = client.get(f"{API}/tasks/{gid}/runs").json()
    assert [r["role"] for r in runs] == ["planner"] and runs[0]["status"] == "succeeded"

    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    goal = client.get(f"{API}/tasks/{gid}").json()
    assert goal["state"] == "completed"
    ids = goal["metadata_json"]["subtask_ids"]
    subs = [client.get(f"{API}/tasks/{i}").json() for i in ids]
    assert [s["state"] for s in subs] == ["ready"] * 3
    assert subs[0]["depends_on"] == [] and subs[1]["depends_on"] == [ids[0]] and subs[2]["depends_on"] == [ids[1]]
    assert all(s["metadata_json"]["parent_goal_id"] == gid for s in subs)
    # Dependencies are enforced: the second step cannot start before the first is done.
    r = client.post(f"{API}/tasks/{ids[1]}/start")
    assert r.status_code == 409 and r.json()["code"] == "dependencies_unmet"
    # The first one runs through the normal cross-review pipeline.
    client.post(f"{API}/tasks/{ids[0]}/start")
    drain()
    assert client.get(f"{API}/tasks/{ids[0]}").json()["state"] == "awaiting_approval"


def test_rejecting_with_feedback_replans_and_plain_reject_cancels(client, project):
    gid = _goal(client, project)
    client.post(f"{API}/tasks/{gid}/start")
    drain()
    first = _pending(client, gid)
    r = client.post(f"{API}/approvals/{first['id']}/reject", json={"reason": "add docs", "rework": True})
    assert r.status_code == 200, r.text
    drain()
    second = _pending(client, gid)
    assert second["id"] != first["id"]
    assert len(second["snapshot"]["subtasks"]) == 4 and "add docs" in second["snapshot"]["subtasks"][3]["title"]
    # The stale card cannot be approved any more.
    r = client.post(f"{API}/approvals/{first['id']}/approve", json={"target_hash": first["target_hash"]})
    assert r.status_code == 409
    client.post(f"{API}/approvals/{second['id']}/reject", json={"reason": "not now", "rework": False})
    assert client.get(f"{API}/tasks/{gid}").json()["state"] == "cancelled"


def test_invalid_breakdown_fails_visibly_and_retry_plans_again(client, project):
    gid = _goal(client, project, mock_scenario="plan_invalid")
    client.post(f"{API}/tasks/{gid}/start")
    drain()
    goal = client.get(f"{API}/tasks/{gid}").json()
    assert goal["state"] == "failed" and "planner" in goal["state_reason"]
    client.patch(f"{API}/tasks/{gid}", json={"expected_version": goal["version"],
                                             "metadata_json": {"kind": "goal", "mock_scenario": "pass"}})
    assert client.post(f"{API}/tasks/{gid}/retry").json()["state"] == "queued"
    drain()
    assert _pending(client, gid)["category"] == "breakdown"


def test_parse_plan_rejects_bad_answers():
    ok = parse_plan({"summary": "s", "subtasks": [{"number": 1, "title": "a", "description": "",
                                                   "acceptance_criteria": ["x"], "depends_on": []},
                                                  {"number": 2, "title": "b", "description": "",
                                                   "acceptance_criteria": [], "depends_on": [1, 1, 2]}]})
    # Numbers are 1-based in the answer, positions are 0-based inside the platform; self-references dropped.
    assert ok["type"] == "plan.result" and ok["subtasks"][1]["depends_on"] == [0]
    # Numbers the model chose need not start at 1.
    odd = parse_plan({"subtasks": [{"number": 10, "title": "a"}, {"number": 20, "title": "b", "depends_on": [10]}]})
    assert odd["subtasks"][1]["depends_on"] == [0]
    assert parse_plan('```json\n{"summary": "", "subtasks": [{"title": "a"}]}\n```')["subtasks"][0]["title"] == "a"
    for bad in ({"subtasks": []}, {"subtasks": [{"title": ""}]}, {"subtasks": [{"title": "a", "depends_on": [0]}]},
                {"subtasks": [{"title": "a", "depends_on": [2]}, {"title": "b"}]}, "not json",
                {"subtasks": [{"number": 1, "title": "a"}, {"number": 1, "title": "b"}]},
                {"subtasks": [{"title": str(i)} for i in range(13)]}):
        with pytest.raises(AdapterError):
            parse_plan(bad)


def test_planner_is_read_only():
    for tool, inp in (("Write", {"file_path": "/tmp/x"}), ("Bash", {"command": "ls"}),
                      ("SandboxNetworkAccess", {"host": "github.com"})):
        assert decide(tool, inp, role="planner", workspace="/tmp", network_allowlist=["github.com"]).action == "deny"
    assert decide("Read", {"file_path": "/tmp/x"}, role="planner", workspace="/tmp").action == "allow"
