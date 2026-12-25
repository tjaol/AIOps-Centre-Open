"""ADR-165 (task #21): an empty change is never "merged"; one CI fix task at a time; an old red run opens none."""

from app.db import session_scope
from app.models import Project
from app.services import gitrepo, proof
from tests.conftest import drain
from tests.test_phase55_proof import _agent, _delivered, _fail, _fixes, _proof, fake_github, on  # noqa: F401

API = "/api/v1"


def _events(client, tid):
    return [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]


def _task(client, project, scenario, **meta):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                           "metadata_json": {"mock_scenario": scenario, **meta}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return tid


def test_a_run_that_changes_nothing_is_not_reviewed_approved_or_merged(client, project):
    tid = _task(client, project, "no_change")
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "no_change"
    assert [r["role"] for r in client.get(f"{API}/tasks/{tid}/runs").json()] == ["developer"]
    assert client.get(f"{API}/approvals", params={"task_id": tid}).json() == []
    assert "task.nothing_to_deliver" in _events(client, tid) and "task.delivered" not in _events(client, tid)
    # Retry starts a fresh round from the branch; it changes nothing again, so it stays blocked.
    assert client.post(f"{API}/tasks/{tid}/retry").status_code == 200
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "blocked"


def test_a_ci_fix_that_changes_nothing_on_a_green_branch_is_cancelled(client, project, monkeypatch):
    monkeypatch.setattr(proof, "default_green", lambda p: True)
    tid = _task(client, project, "no_change", kind="ci_fix")
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "cancelled" and "task.delivered" not in _events(client, tid)


def test_approved_commit_already_on_the_branch_is_not_recorded_as_merged(client, project):
    tid = _task(client, project, "pass")
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    with session_scope() as s:   # the same change reached the branch another way meanwhile
        p = s.get(Project, project["id"])
        gitrepo.merge_branch(p, appr["snapshot"]["commit_sha"], "landed elsewhere")
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "no_change"
    assert "task.delivered" not in _events(client, tid)


def test_a_failed_fix_task_still_counts_so_no_second_one_is_opened(on, fake_github):  # noqa: F811
    client = on
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 0})
    pid = client.post(f"{API}/projects", json={"name": "onefix"}).json()["id"]
    _delivered(pid)
    proof.tick()
    hdr = _agent(client)
    _fail(client, hdr)
    first = _fixes(client, pid)[0]
    with session_scope() as s:   # the fix task ran and failed; a retry would bring it back
        from app.models import Task
        t = s.get(Task, first["id"])
        t.state = "failed"
    client.post(f"{API}/projects/{pid}/proof/rerun")
    _fail(client, hdr, log="again\nAIOPS-CI: tests=failed\n")
    assert [t["id"] for t in _fixes(client, pid)] == [first["id"]]
    assert _proof(client, pid)["runs"][0]["fix_task_id"] == first["id"]


def test_a_red_run_of_an_old_head_opens_no_fix_task(on, fake_github):  # noqa: F811
    client = on
    pid = client.post(f"{API}/projects", json={"name": "oldhead"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    with session_scope() as s:   # main moves on (a fix merged) while the old version is still running
        repo = gitrepo.ensure_repo(s.get(Project, pid))
        (repo / "fix.txt").write_text("x")
        gitrepo.git(repo, "checkout", "-q", "main")
        gitrepo.git(repo, "add", "fix.txt")
        gitrepo.git(repo, *gitrepo.GIT_IDENTITY, "commit", "-q", "-m", "fix")
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                json={"passed": False, "exit_code": 1, "log": "AIOPS-CI: tests=failed\n"})
    run = next(r for r in _proof(client, pid)["runs"] if r["id"] == job["run_id"])
    assert run["status"] == "stale" and "fix_task_id" not in run and run["superseded_by"]   # ADR-167
    assert _fixes(client, pid) == []
