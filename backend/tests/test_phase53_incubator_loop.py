"""Incubator loop: trial → evaluate → iterate, night window, round cap (ADR-150)."""

import json
from datetime import UTC, datetime

import app.api.tasks as tasks_api
from app.db import session_scope
from app.models import Project, Task
from app.services import incubator, incubator_loop, runtime_settings

API = "/api/v1"


def _trial_files(score, issues=("按钮太小",)):
    body = json.dumps({"passed": 7, "total": 10, "score": score, "issues": list(issues), "summary": "能用"})

    def fake(db, task_id):
        return None, "", "sha", [(f"deliverables/task-{task_id}/trial.json", body.encode(), True)]
    return fake


def _loop_task(s, project_id, key):
    return s.query(Task).filter(Task.project_id == project_id, Task.metadata_json.has_key(key)) \
        .order_by(Task.id.desc()).first()


def _complete(task_id):
    with session_scope() as s:
        s.get(Task, task_id).state = "completed"


def test_full_round_trial_evaluate_iterate_and_graduate(client, project, monkeypatch):
    pid = project["id"]
    client.post(f"{API}/tasks", json={"project_id": pid, "title": "v1", "acceptance_criteria": ["三问可填不知道"]})
    assert client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"}).status_code == 201

    with session_scope() as s:
        out = incubator_loop.step(s)
        trial = _loop_task(s, pid, "incubator_trial")
        assert out == [(pid, f"trial_task:{trial.id}")]
        assert trial.metadata_json["kind"] == "document" and "三问可填不知道" in trial.description
        assert trial.state != "ready"   # night rule off in tests: started at once
        assert incubator_loop.step(s) == []   # waiting for the trial
    _complete(trial.id)
    monkeypatch.setattr(tasks_api, "_deliverable_files", _trial_files(72))
    with session_scope() as s:
        assert incubator_loop.step(s) == [(pid, "evaluating")]
        item = incubator.view(s, s.get(Project, pid))
        assert item["latest_score"] == 72 and item["evaluations"][-1]["by"].startswith("agent:")
        assert incubator_loop.step(s) == []   # one score below 80: iterate, but that waits for the owner
        assert incubator.view(s, s.get(Project, pid))["suggestion"] == "iterating"
    assert client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "iterating"}).status_code == 200
    with session_scope() as s:
        out = incubator_loop.step(s)
        it = _loop_task(s, pid, "incubator_iteration")
        assert out == [(pid, f"iteration_task:{it.id}")]
        assert "按钮太小" in it.description
    _complete(it.id)
    with session_scope() as s:
        assert incubator_loop.step(s) == [(pid, "trial")]
        incubator_loop.step(s)
        trial2 = _loop_task(s, pid, "incubator_trial")
        assert trial2.id != trial.id and trial2.metadata_json["incubator_trial"] == 2
    _complete(trial2.id)
    monkeypatch.setattr(tasks_api, "_deliverable_files", _trial_files(85))
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_auto_iterate": True}, "admin")   # the owner allowed it
        assert incubator_loop.step(s) == [(pid, "evaluating")]
        assert incubator_loop.step(s) == [(pid, "iterating")]   # 72 then 85: not two good ones yet
        assert incubator.record(s.get(Project, pid))["stage"] == "iterating"
    # Two good rounds in a row → graduation candidate, never graduated by the platform.
    with session_scope() as s:
        incubator.evaluate(s, pid, score=90, notes="", actor="admin")
        p = s.get(Project, pid)
        data = incubator.record(p)
        incubator._save(p, {**data, "stage": "evaluating"})
    with session_scope() as s:
        assert incubator_loop.step(s) == [(pid, "graduating")]
        assert incubator_loop.step(s) == []


def test_unreadable_trial_and_round_cap(client, project, monkeypatch):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_max_rounds": 1}, "admin")
        incubator_loop.step(s)
        trial = _loop_task(s, pid, "incubator_trial")
    _complete(trial.id)
    monkeypatch.setattr(tasks_api, "_deliverable_files", lambda db, tid: (None, "", "sha", []))
    with session_scope() as s:
        assert incubator_loop.step(s) == [(pid, "trial_unreadable")]
        assert "没有交出" in incubator.record(s.get(Project, pid))["loop"]["last_issue"]
        assert incubator_loop.step(s) == [(pid, "frozen:rounds")]   # the one round is used up


def test_night_window():
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_night_only": True, "digest_timezone": "UTC"}, "admin")
        assert incubator_loop.night_start(s, datetime(2026, 12, 6, 23, 30, tzinfo=UTC)) is None
        assert incubator_loop.night_start(s, datetime(2026, 12, 7, 3, 0, tzinfo=UTC)) is None
        assert incubator_loop.night_start(s, datetime(2026, 12, 6, 14, 0, tzinfo=UTC)) == "2026-12-06T23:00:00+00:00"


def test_daytime_loop_tasks_wait_for_tonight(client, project):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_night_only": True}, "admin")
        incubator_loop.step(s, now=datetime(2026, 12, 6, 14, 0, tzinfo=UTC))
        trial = _loop_task(s, pid, "incubator_trial")
        assert trial.state == "ready" and trial.metadata_json["start_at"] == "2026-12-06T23:00:00+00:00"


# --------------------------------------------------------------------------- ADR-158


def test_cancelled_trial_freezes_and_moving_back_starts_a_new_one(client, project):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    with session_scope() as s:
        incubator_loop.step(s)
        trial = _loop_task(s, pid, "incubator_trial")
        trial.state = "cancelled"
    with session_scope() as s:
        assert incubator_loop.step(s) == [(pid, "frozen:cancelled")]
        data = incubator.record(s.get(Project, pid))
        assert data["stage"] == "frozen" and "被取消" in data["loop"]["last_issue"]
    r = client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "trial", "force": True})
    assert r.status_code == 200
    with session_scope() as s:
        out = incubator_loop.step(s)
        trial2 = _loop_task(s, pid, "incubator_trial")
        assert trial2.id != trial.id and out == [(pid, f"trial_task:{trial2.id}")]


def test_failed_iteration_is_shown_once_and_retry_carries_on(client, project):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    with session_scope() as s:
        p = s.get(Project, pid)
        incubator._save(p, {**incubator.record(p), "stage": "iterating"})
    with session_scope() as s:
        incubator_loop.step(s)
        it = _loop_task(s, pid, "incubator_iteration")
        it.state = "failed"
    with session_scope() as s:
        assert incubator_loop.step(s) == [(pid, "task_failed")]
        assert incubator_loop.step(s) == []   # not written again every minute
        assert "重试" in incubator.record(s.get(Project, pid))["loop"]["last_issue"]


def test_refused_move_waits_on_the_card_and_does_not_undo_other_projects(client, monkeypatch):
    a = client.post(f"{API}/projects", json={"name": "a"}).json()["id"]
    b = client.post(f"{API}/projects", json={"name": "b"}).json()["id"]
    client.post(f"{API}/incubator/projects/{a}", json={"stage": "trial"})
    with session_scope() as s:
        pa = s.get(Project, a)
        incubator._save(pa, {**incubator.record(pa), "stage": "iterating"})
        incubator_loop.step(s)
        it = _loop_task(s, a, "incubator_iteration")
        it.state = "completed"
    client.post(f"{API}/incubator/projects/{b}", json={"stage": "trial"})
    # The gate refuses the move back to 试用 (e.g. the new version's CI is not green yet).
    real_gate = incubator.gate
    monkeypatch.setattr(incubator, "gate", lambda s, p, d, to, actor: "CI 在排队" if to == "trial" else
                        real_gate(s, p, d, to, actor))
    with session_scope() as s:
        out = incubator_loop.step(s)
        assert (a, "waiting") in out and any(pid == b and what.startswith("trial_task") for pid, what in out)
    with session_scope() as s:
        data = incubator.record(s.get(Project, a))
        assert data["stage"] == "iterating" and "CI 在排队" in data["loop"]["last_issue"]
        assert data["loop"]["iteration_task"] == it.id   # kept: it moves on once the gate opens
        assert _loop_task(s, b, "incubator_trial") is not None   # b's progress was kept
    monkeypatch.setattr(incubator, "gate", real_gate)
    with session_scope() as s:
        assert incubator_loop.step(s) == [(a, "trial")]


def test_two_unreadable_trials_in_a_row_freeze_the_project(client, project, monkeypatch):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    monkeypatch.setattr(tasks_api, "_deliverable_files", lambda db, tid: (None, "", "sha", []))
    outs = []
    for _ in range(2):
        with session_scope() as s:
            incubator_loop.step(s)
            trial = _loop_task(s, pid, "incubator_trial")
        _complete(trial.id)
        with session_scope() as s:
            outs += incubator_loop.step(s)
    assert outs == [(pid, "trial_unreadable"), (pid, "frozen:unreadable")]
