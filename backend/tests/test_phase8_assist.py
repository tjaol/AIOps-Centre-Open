"""Version 8: optional tester and fixer stages (ADR-034)."""

from app.services import gitrepo
from tests.conftest import drain

API = "/api/v1"


def _run(client, project, **meta):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "feature",
                                            "acceptance_criteria": ["works"], "metadata_json": meta}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return client.get(f"{API}/tasks/{tid}").json(), client.get(f"{API}/tasks/{tid}/runs").json()


def test_off_by_default(client, project):
    task, runs = _run(client, project)
    assert task["state"] == "awaiting_approval"
    assert {r["role"] for r in runs} == {"developer", "reviewer"}


def test_tester_adds_tests_that_the_reviewer_then_sees(client, project):
    task, runs = _run(client, project, tester=True)
    assert task["state"] == "awaiting_approval", task
    roles = [r["role"] for r in runs]
    assert roles == ["developer", "tester", "reviewer", "developer", "tester", "reviewer"], roles
    tester = runs[1]
    assert tester["status"] == "succeeded" and tester["agent_instance_id"] != runs[2]["agent_instance_id"]
    reviews = sorted(client.get(f"{API}/reviews", params={"task_id": task["id"]}).json(), key=lambda r: r["id"])
    assert reviews[0]["reviewed_commit_sha"] == tester["commit_sha"]  # the reviewer reviews the tested commit
    # Rework builds on the tester's commit, so the extra tests are kept.
    assert runs[3]["base_commit_sha"] == tester["commit_sha"]
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": task["id"]}).json()[0]
    assert appr["snapshot"]["commit_sha"] == runs[4]["commit_sha"]
    files = gitrepo.git(gitrepo.repo_path(project["id"]), "ls-tree", "-r", "--name-only", runs[4]["commit_sha"])
    assert f"tests/test_feature_{task['id']}_edge.py" in files
    # Final approval binds to the latest code run (the tester's), and approving delivers it.
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    drain()
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "completed"


def test_tester_touching_the_implementation_is_discarded(client, project):
    task, runs = _run(client, project, tester=True, mock_scenario="tester_edits_impl")
    tester = runs[1]
    assert tester["role"] == "tester" and tester["status"] == "failed"
    assert "non-test files" in tester["error"] and f"feature_{task['id']}.py" in tester["error"]
    assert tester["commit_sha"] == runs[0]["commit_sha"]  # nothing of it is kept
    reviews = sorted(client.get(f"{API}/reviews", params={"task_id": task["id"]}).json(), key=lambda r: r["id"])
    assert reviews[0]["reviewed_commit_sha"] == runs[0]["commit_sha"]


def test_fixer_repairs_failing_tests_before_review(client, project):
    task, runs = _run(client, project, fixer=True, mock_scenario="break_tests")
    roles = [r["role"] for r in runs]
    assert roles[:3] == ["developer", "fixer", "reviewer"], roles
    assert runs[0]["tests_passed"] is False and runs[1]["tests_passed"] is True
    first = sorted(client.get(f"{API}/reviews", params={"task_id": task["id"]}).json(), key=lambda r: r["id"])[0]
    assert first["reviewed_commit_sha"] == runs[1]["commit_sha"] and first["tests_passed"] is True


def test_project_setting_enables_and_task_can_opt_out(client):
    p = client.post(f"{API}/projects", json={"name": "with-tester", "settings_json": {"tester": True}}).json()
    _, runs = _run(client, p)
    assert "tester" in {r["role"] for r in runs}
    _, runs = _run(client, p, tester=False)
    assert "tester" not in {r["role"] for r in runs}


def test_fixer_prompt_carries_the_failing_output():
    from app.adapters.prompts import prompt_for

    ctx = {"task": {"title": "t"}, "assist_role": "fixer",
           "test_result": {"passed": False, "output": "E assert 1 == 2"}}
    text = prompt_for("developer", "You are the FIXER.", ctx)
    assert "E assert 1 == 2" in text and "You are the FIXER." in text
