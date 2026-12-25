"""ADR-188: the platform works on its own code. Its own project delivers pull requests (only the owner merges),
tests in the sandbox are the quick checks, agents are told how the change is tested, and a commit the owner's
local CI finds red goes back to the developer by itself (at most ci_autofix_rounds times)."""


from app.adapters.prompts import developer_prompt, reviewer_prompt
from app.db import session_scope
from app.models import Project, Task
from app.services import proof, selfrepair
from app.workflows.common import _task_snapshot
from tests.test_phase55_proof import (  # noqa: F401
    _agent,
    _approve,
    _events,
    _task_to_approval,
    _wake_deferred,
    fake_github,
    on,
)

API = "/api/v1"


def _platform(client, monkeypatch, **settings):
    from app.services import github

    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "AIOps_Centre") if "AIOps" in url else None)
    body = {"name": "AI Ops Centre（平台自己）", "repo_url": "https://github.com/octo/AIOps_Centre"}
    pid = client.post(f"{API}/projects", json=body).json()["id"]
    if settings:
        with session_scope() as s:
            p = s.get(Project, pid)
            p.settings_json = {**p.settings_json, **settings}
    return pid


def test_the_platform_project_delivers_pull_requests_and_runs_quick_checks(client, monkeypatch):
    other = client.post(f"{API}/projects", json={"name": "other"}).json()["id"]
    pid = _platform(client, monkeypatch)
    with session_scope() as s:
        assert selfrepair.configure_platform_project(s) == ["delivery", "test_command"]
        assert selfrepair.configure_platform_project(s) == []            # once
        p = s.get(Project, pid)
        assert p.settings_json["delivery"] == "pull_request"
        assert p.settings_json["test_command"] == ["bash", "scripts/quick-check.sh"]
        assert "delivery" not in s.get(Project, other).settings_json   # other projects untouched


def test_the_owners_own_choice_stays(client, monkeypatch):
    pid = _platform(client, monkeypatch, delivery="local")
    with session_scope() as s:
        assert selfrepair.configure_platform_project(s) == ["test_command"]
        assert s.get(Project, pid).settings_json["delivery"] == "local"


def test_agents_on_the_platform_are_told_how_it_is_tested(client, monkeypatch):
    pid = _platform(client, monkeypatch)
    other = client.post(f"{API}/projects", json={"name": "other"}).json()["id"]
    t1 = client.post(f"{API}/tasks", json={"project_id": pid, "title": "改文案"}).json()["id"]
    t2 = client.post(f"{API}/tasks", json={"project_id": other, "title": "x"}).json()["id"]
    with session_scope() as s:
        mine = _task_snapshot(s.get(Task, t1), "develop")
        theirs = _task_snapshot(s.get(Task, t2), "develop")
    assert "scripts/quick-check.sh" in developer_prompt("x", {"task": mine})
    assert "only the owner merges" in reviewer_prompt("x", {"task": mine})
    assert "self_note" not in theirs


def test_red_local_ci_goes_back_to_the_developer_by_itself(on, fake_github):  # noqa: F811
    from app.db import session_scope
    from app.models import Task
    from app.services import learning

    client = on
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 1})
    pid = client.post(f"{API}/projects", json={"name": "red-auto"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    tid = _task_to_approval(client, pid)
    _approve(client, tid)

    def answer_red():
        while (job := client.post(f"{API}/ci/claim", json={}, headers=hdr)).status_code == 200:
            mine = job.json()["ref"] == f"task/{tid}"
            client.post(f"{API}/ci/runs/{job.json()['run_id']}/result", headers=hdr,
                        json={"passed": not mine, "exit_code": 1 if mine else 0,
                              "log": "E   assert 1 == 2\nAIOPS-CI: tests=failed\n" if mine
                              else "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
        _wake_deferred()

    answer_red()
    events = _events(tid)
    assert "task.local_ci_failed" in events and "task.local_ci_auto_rework" in events
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] != "blocked" and task["metadata_json"]["local_ci_auto_reworks"] == 1
    # the next round is red again: the limit (1) is used up, now it waits for the owner
    for _ in range(3):
        if client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval":
            _approve(client, tid)
        answer_red()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "local_ci_failed"
    assert _events(tid).count("task.local_ci_auto_rework") == 1
    with session_scope() as s:   # the retrospective does not call that "right the first time" (ADR-262)
        retro = learning.retrospect(s, s.get(Task, tid), "completed")
        assert not retro.first_pass and any("本机 CI 没过 2 次" in x for x in retro.shortfalls)
        assert not any("测试一次通过" in x for x in retro.went_well)
