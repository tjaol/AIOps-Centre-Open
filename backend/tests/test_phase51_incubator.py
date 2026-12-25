"""Incubator: lifecycle of the projects the platform hatches itself (ADR-148)."""

from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.models import AgentInstance, AgentRun, Project, Task, UsageRecord
from app.services import incubator
from tests.conftest import drain

API = "/api/v1"


def _project(client, name):
    r = client.post(f"{API}/projects", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def _task(client, project_id, **meta):
    body = {"project_id": project_id, "title": "feature", "acceptance_criteria": ["works"],
            "metadata_json": {"mock_scenario": "pass", **meta},
            "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _enroll(client, pid, **body):
    return client.post(f"{API}/incubator/projects/{pid}", json=body)


def _move(client, pid, stage, **body):
    return client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": stage, **body})


def test_enroll_move_and_overview(client, project):
    other = _project(client, "other")
    r = _enroll(client, project["id"], stage="trial", reason="预演台第一版已做完",
                idea={"problem": "工作疏忽", "platform_fit": "开工前预演"})
    assert r.status_code == 201, r.text
    item = r.json()
    assert item["stage"] == "trial" and item["idea"]["problem"] == "工作疏忽"
    assert item["token_budget"] == 2_000_000 and item["tokens_used"] == 0
    assert set(item["next_stages"]) == {"evaluating", "building", "frozen", "archived"}
    assert _enroll(client, project["id"]).status_code == 409   # already in

    ov = client.get(f"{API}/incubator").json()
    assert [p["project_id"] for p in ov["projects"]] == [project["id"]]
    assert ov["counts"]["trial"] == 1 and ov["active"] == 1 and ov["max_active"] == 3
    assert ov["others"] == [{"id": other["id"], "name": "other"}]

    r = _move(client, project["id"], "graduated")
    assert r.status_code == 409 and r.json()["code"] == "incubation_gate"   # not a legal move from trial
    assert _move(client, project["id"], "evaluating").status_code == 200

    # Editing the project in the Projects page never drops the incubator record.
    r = client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {"delivery": "local"}})
    assert r.status_code == 200, r.text
    assert r.json()["settings_json"]["incubation"]["stage"] == "evaluating"
    hist = client.get(f"{API}/incubator").json()["projects"][0]["history"]
    assert [h["to"] for h in hist] == ["trial", "evaluating"]


def test_graduation_needs_two_good_scores_and_a_person(client, project):
    _enroll(client, project["id"], stage="evaluating")
    r = _move(client, project["id"], "graduating")
    assert r.status_code == 409 and "80" in r.json()["detail"]
    for score in (70, 85):
        assert client.post(f"{API}/incubator/projects/{project['id']}/evaluations",
                           json={"score": score, "notes": "ok"}).status_code == 200
    assert _move(client, project["id"], "graduating").status_code == 409   # 70, 85: not two in a row
    item = client.post(f"{API}/incubator/projects/{project['id']}/evaluations", json={"score": 90}).json()
    assert item["suggestion"] == "graduating" and item["latest_score"] == 90
    assert _move(client, project["id"], "graduating").status_code == 200

    # The platform or an agent can never mark it graduated, even with force; a person can.
    with session_scope() as s:
        for actor in ("platform", "agent:claude-01"):
            try:
                incubator.move(s, project["id"], "graduated", force=True, actor=actor)
                raise AssertionError("should refuse")
            except Exception as exc:  # noqa: BLE001
                assert "只能由你本人" in str(exc)
    # ADR-182: the merge task comes first; a person may still say it was merged another way (force)
    r = _move(client, project["id"], "graduated", reason="PR #99 merged")
    assert r.status_code == 409 and "批准并入主平台" in r.json()["detail"]
    assert _move(client, project["id"], "graduated", reason="PR #99 merged", force=True).status_code == 200
    assert client.get(f"{API}/incubator").json()["projects"][0]["next_stages"] == []


def test_suggestion_freezes_after_two_rounds_without_improvement(client, project):
    _enroll(client, project["id"], stage="evaluating")
    for score in (60, 55, 55):
        item = client.post(f"{API}/incubator/projects/{project['id']}/evaluations", json={"score": score}).json()
    assert item["suggestion"] == "frozen"
    assert client.post(f"{API}/incubator/projects/{project['id']}/evaluations",
                       json={"score": 101}).status_code == 422


def test_active_cap_and_force(client):
    ids = [_project(client, f"p{i}")["id"] for i in range(5)]
    assert client.patch(f"{API}/settings", json={"incubator_max_active": 2}).status_code == 200
    assert _enroll(client, ids[0]).status_code == 201
    assert _enroll(client, ids[1], stage="building").status_code == 201
    r = _enroll(client, ids[2])
    assert r.status_code == 409 and r.json()["code"] == "incubator_full"
    assert _enroll(client, ids[2], stage="frozen").status_code == 201   # parked ones do not count
    r = _move(client, ids[2], "building")
    assert r.status_code == 409 and "上限" in r.json()["detail"]
    assert _move(client, ids[2], "building", force=True).status_code == 200  # a person may override
    assert client.get(f"{API}/incubator").json()["active"] == 3


def test_frozen_project_starts_no_tasks_and_budget_blocks_real_runs(client, project):
    _enroll(client, project["id"], stage="frozen")
    task = _task(client, project["id"])
    r = client.post(f"{API}/tasks/{task['id']}/start")
    assert r.status_code == 409 and r.json()["code"] == "incubation_stopped"
    assert _move(client, project["id"], "building").status_code == 200

    assert client.patch(f"{API}/incubator/projects/{project['id']}", json={"token_budget": 1000}).status_code == 200
    with session_scope() as s:
        run = AgentRun(task_id=task["id"], agent_instance_id="claude-01", provider_id="claude_code",
                       role="developer", status="failed")
        s.add(run)
        s.flush()
        s.add(UsageRecord(run_id=run.id, project_id=project["id"], provider="claude_code", input_tokens=1500,
                          output_tokens=0, source_accuracy="reported",
                          created_at=datetime.now(UTC) + timedelta(minutes=1)))   # counts from the enrolment on
        s.get(AgentInstance, "claude-01").adapter = "claude_code"
    item = client.get(f"{API}/incubator").json()["projects"][0]
    assert item["tokens_used"] == 1500 and item["over_budget"] is True
    assert client.post(f"{API}/tasks/{task['id']}/start").status_code == 200
    drain()
    t = client.get(f"{API}/tasks/{task['id']}").json()
    assert t["state"] == "blocked" and "incubation budget" in t["state_reason"]


def test_tick_moves_finished_building_to_trial_and_archives_long_frozen(client, project):
    second = _project(client, "second")
    _enroll(client, project["id"], stage="building")
    _enroll(client, second["id"], stage="frozen")
    task = _task(client, project["id"])
    with session_scope() as s:
        assert incubator.tick(s) == []   # an open task: not yet
        s.get(Task, task["id"]).state = "completed"
    with session_scope() as s:
        assert incubator.tick(s) == [(project["id"], "trial")]
    with session_scope() as s:
        later = datetime.now(UTC) + timedelta(days=31)
        assert incubator.tick(s, now=later) == [(second["id"], "archived")]
        p = s.get(Project, second["id"])
        assert p.settings_json["incubation"]["history"][-1]["by"] == "platform"


def test_observer_cannot_change_the_incubator(client, project):
    client.headers["Authorization"] = "Bearer observer-token-1234567"
    assert client.get(f"{API}/incubator").status_code == 200
    assert _enroll(client, project["id"]).status_code == 403
