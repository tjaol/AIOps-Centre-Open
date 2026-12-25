"""Version 10: non-code (document) tasks (ADR-036)."""

from app.services import gitrepo
from app.services.testing import check_deliverable
from tests.conftest import drain

API = "/api/v1"


def _doc_task(client, project, **meta):
    r = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "Compare queue options", "description": "Short write-up.",
        "acceptance_criteria": ["covers Postgres and Redis", "cites sources"],
        "metadata_json": {"kind": "document", **meta}})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return tid


def test_document_task_is_written_reviewed_reworked_and_delivered(client, project):
    tid = _doc_task(client, project, tester=True)  # tester does not apply to documents
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task
    runs = client.get(f"{API}/tasks/{tid}/runs").json()
    assert [r["role"] for r in runs] == ["developer", "reviewer", "developer", "reviewer"]
    reviews = sorted(client.get(f"{API}/reviews", params={"task_id": tid}).json(), key=lambda r: r["id"])
    assert reviews[0]["verdict"] == "changes_requested" and reviews[0]["findings"][0]["summary"] == "No sources"
    report = next(a for a in client.get(f"{API}/runs/{runs[2]['id']}/artifacts").json() if a["kind"] == "test_report")
    assert "document task" in report["content"] and "OK" in report["content"]
    d = client.get(f"{API}/tasks/{tid}/deliverables").json()
    assert d["path"] == f"deliverables/task-{tid}" and d["files"][0]["path"].endswith("report.md")
    assert "## Sources" in d["files"][0]["content"]
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    files = gitrepo.git(gitrepo.repo_path(project["id"]), "ls-files")
    assert f"deliverables/task-{tid}/report.md" in files


def test_deliverables_empty_before_any_run(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "d", "acceptance_criteria": ["x"],
                                            "metadata_json": {"kind": "document"}}).json()["id"]
    d = client.get(f"{API}/tasks/{tid}/deliverables").json()
    assert d["files"] == [] and d["commit_sha"] is None


def test_check_deliverable(tmp_path):
    gitrepo.git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "README.md").write_text("x\n")
    gitrepo.git(tmp_path, "add", "-A")
    gitrepo.git(tmp_path, "commit", "-q", "-m", "base")
    base = gitrepo.head_sha(tmp_path)
    assert not check_deliverable(tmp_path, 7, base).passed  # nothing written
    out = tmp_path / "deliverables" / "task-7"
    out.mkdir(parents=True)
    (out / "empty.md").write_text("")
    r = check_deliverable(tmp_path, 7)
    assert not r.passed and "empty" in r.output
    (out / "empty.md").write_text("# ok\n")
    (tmp_path / "README.md").write_text("changed\n")
    gitrepo.git(tmp_path, "add", "-A")
    gitrepo.git(tmp_path, "commit", "-q", "-m", "doc")
    r = check_deliverable(tmp_path, 7, base)
    assert not r.passed and "outside deliverables/task-7/" in r.output and "README.md" in r.output
    gitrepo.git(tmp_path, "checkout", "-q", base, "--", "README.md")
    gitrepo.git(tmp_path, "commit", "-q", "-am", "revert readme")
    assert check_deliverable(tmp_path, 7, base).passed
