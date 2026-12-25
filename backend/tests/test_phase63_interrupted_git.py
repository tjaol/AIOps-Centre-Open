"""ADR-173: a worker killed half-way through a git command in the main checkout must not block later merges.

Seen in the worker_kill drill (CI, busy machine): the SIGKILL hit a worker during proof's tick, which writes the
CI files into the main checkout, adds them and commits. The files stayed added but not committed, and the task's
merge then failed with "Your local changes ... would be overwritten by merge": blocked as a merge conflict.
"""

from app.db import session_scope
from app.models import Project
from app.services import gitrepo, proof
from tests.conftest import drain

API = "/api/v1"


def _repo(pid: int):
    with session_scope() as s:
        p = s.get(Project, pid)
        s.expunge(p)
    return p, gitrepo.ensure_repo(p)


def _awaiting_final(client, project) -> dict:
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                           "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    assert [a["category"] for a in appr] == ["final"]
    return appr[0]


def _approve(client, appr) -> dict:
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    return client.get(f"{API}/tasks/{appr['task_id']}").json()


def test_ci_files_left_added_by_a_killed_tick_do_not_block_the_merge(client, project):
    appr = _awaiting_final(client, project)
    p, repo = _repo(project["id"])
    (repo / "scripts").mkdir(exist_ok=True)   # what _ensure_ci_files had done when the SIGKILL came
    (repo / "scripts" / "ci.sh").write_text(proof.CI_SH, encoding="utf-8")
    gitrepo.git(repo, "add", "--", "scripts/ci.sh")
    (repo / ".github").mkdir(exist_ok=True)
    (repo / ".github" / "half-written.yml").write_text("on:\n", encoding="utf-8")   # not added yet

    task = _approve(client, appr)

    assert task["state"] == "completed", task.get("state_reason")
    assert gitrepo.git(repo, "status", "--porcelain").strip() == ""
    assert gitrepo.head_sha(repo) == gitrepo.head_sha(repo, p.default_branch)


def test_a_merge_killed_half_way_does_not_block_the_next_one(client, project):
    appr = _awaiting_final(client, project)
    p, repo = _repo(project["id"])
    readme = next(f for f in gitrepo.git(repo, "ls-files").split() if f.endswith(".md") or f.endswith(".py"))
    (repo / readme).write_text("half of another merge\n", encoding="utf-8")   # file written, branch not moved
    head = gitrepo.head_sha(repo)
    (repo / ".git" / "MERGE_HEAD").write_text(head + "\n")
    (repo / ".git" / "index.lock").write_text("")
    (repo / ".git" / "refs" / "heads" / f"{p.default_branch}.lock").write_text(head + "\n")

    task = _approve(client, appr)

    assert task["state"] == "completed", task.get("state_reason")
    assert not (repo / ".git" / "index.lock").exists() and not (repo / ".git" / "MERGE_HEAD").exists()
    assert gitrepo.git(repo, "status", "--porcelain").strip() == ""


def test_proof_tick_adds_its_ci_files_after_a_commit_killed_half_way(client):
    client.patch(f"{API}/settings", json={"proof_ci": True})
    pid = client.post(f"{API}/projects", json={"name": "killed-tick"}).json()["id"]
    p, repo = _repo(pid)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "ci.sh").write_text("half", encoding="utf-8")
    gitrepo.git(repo, "add", "--", "scripts/ci.sh")
    (repo / ".git" / "index.lock").write_text("")   # git commit killed before it renamed the new index

    proof.tick()

    assert gitrepo.git(repo, "show", f"{p.default_branch}:scripts/ci.sh") == proof.CI_SH
    assert gitrepo.git(repo, "status", "--porcelain").strip() == ""


def test_a_clean_checkout_is_left_as_it_is(client, project):
    p, repo = _repo(project["id"])
    (repo / "__pycache__").mkdir(exist_ok=True)   # excluded by the platform (PLATFORM_EXCLUDES): kept
    (repo / "__pycache__" / "x.pyc").write_bytes(b"")
    head = gitrepo.head_sha(repo)
    with gitrepo.project_lock(p.id):
        assert gitrepo.restore_checkout_locked(p, repo) == []
    assert gitrepo.head_sha(repo) == head and (repo / "__pycache__" / "x.pyc").exists()
