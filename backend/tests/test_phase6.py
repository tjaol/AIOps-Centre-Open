"""Version 6: merge queue (ADR-031) and the per-round change view of reviews."""

from app.services import gitrepo
from tests.conftest import drain

API = "/api/v1"


def _ready_for_approval(client, project):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "feature",
                                          "acceptance_criteria": ["works"]})
    tid = r.json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    return tid, appr


def _commit_on_main(project, rel, content):
    repo = gitrepo.repo_path(project["id"])
    (repo / rel).write_text(content)
    gitrepo.git(repo, "add", "-A")
    gitrepo.git(repo, "commit", "-q", "-m", f"someone else changed {rel}")
    return gitrepo.head_sha(repo)


def _approve(client, appr):
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    drain()


def _events(client, tid):
    return {e["event_type"]: e["payload"] for e in client.get(f"{API}/tasks/{tid}/events").json()}


def test_branch_unchanged_merges_directly(client, project):
    tid, appr = _ready_for_approval(client, project)
    _approve(client, appr)
    ev = _events(client, tid)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    assert ev["task.delivered"]["retested_after_merge"] is False
    assert "task.merge_retest_started" not in ev


def test_moved_branch_is_retested_then_merged(client, project):
    tid, appr = _ready_for_approval(client, project)
    _commit_on_main(project, "NOTES.md", "unrelated change\n")
    _approve(client, appr)
    ev = _events(client, tid)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    assert ev["task.merge_retest_finished"]["passed"] is True
    assert ev["task.delivered"]["retested_after_merge"] is True
    repo = gitrepo.repo_path(project["id"])
    assert gitrepo.head_sha(repo) == ev["task.delivered"]["merge_commit_sha"]
    files = gitrepo.git(repo, "ls-files")
    assert "NOTES.md" in files and "tests/" in files
    # The trial worktree is cleaned up.
    assert not gitrepo.merge_dir(project["id"], appr["id"]).exists()
    runs = client.get(f"{API}/tasks/{tid}/runs").json()
    names = [a["name"] for r in runs for a in client.get(f"{API}/runs/{r['id']}/artifacts").json()]
    assert any(n.startswith("merge-") for n in names)


def test_tests_failing_after_merge_block_and_main_is_untouched(client, project):
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 0})   # no rework by itself (ADR-261)
    tid, appr = _ready_for_approval(client, project)
    broken = _commit_on_main(project, "calc.py", "def add(a: int, b: int) -> int:\n    return a - b\n")
    _approve(client, appr)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked", task
    assert task["metadata_json"]["last_failure_kind"] == "merge_tests_failed"
    ev = _events(client, tid)
    assert ev["task.merge_retest_finished"]["passed"] is False
    assert "task.delivered" not in ev
    assert gitrepo.head_sha(gitrepo.repo_path(project["id"])) == broken
    # Retry starts a fresh development on top of the new branch head.
    r = client.post(f"{API}/tasks/{tid}/retry")
    assert r.status_code == 200 and r.json()["state"] == "queued", r.text


def test_conflict_with_moved_branch_blocks(client, project):
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 0})   # no rework by itself (ADR-261)
    tid, appr = _ready_for_approval(client, project)
    repo = gitrepo.repo_path(project["id"])
    changed = gitrepo.git(repo, "diff", "--name-only", f"main..{appr['snapshot']['commit_sha']}").split()
    head = _commit_on_main(project, changed[0], "conflicting content\n")
    _approve(client, appr)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "merge_conflict"
    assert gitrepo.head_sha(repo) == head
    assert not gitrepo.merge_dir(project["id"], appr["id"]).exists()


def _conflict(client, project):
    tid, appr = _ready_for_approval(client, project)
    repo = gitrepo.repo_path(project["id"])
    changed = gitrepo.git(repo, "diff", "--name-only", f"main..{appr['snapshot']['commit_sha']}").split()
    theirs = next(f for f in changed if f.endswith(".py"))
    head = _commit_on_main(project, theirs, "# somebody else was first\n")
    _approve(client, appr)
    return tid, appr, head, theirs


def test_a_conflict_is_done_again_on_the_newest_branch(client, project):
    """ADR-261: with nobody there a conflict left the task blocked until the owner pressed 重试."""
    tid, appr, head, theirs = _conflict(client, project)
    ev = _events(client, tid)
    assert "task.merge_conflict" in ev and ev["task.merge_auto_rework"]["files"] == [theirs]
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval" and task["metadata_json"]["base_sha"] == head
    again = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    assert again["snapshot"]["commit_sha"] != appr["snapshot"]["commit_sha"]   # the owner approves the new one
    _approve(client, again)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    assert gitrepo.is_ancestor(project["id"], head, gitrepo.head_sha(gitrepo.repo_path(project["id"])))


def test_the_developer_is_told_why_it_starts_again(client, project, monkeypatch):
    from app.workflows import develop

    seen = []
    real = develop.latest_dev_run

    def look(s, task_id):
        job = s.scalar(develop.select(develop.Job).where(develop.Job.task_id == task_id, develop.Job.kind == "develop")
                       .order_by(develop.Job.id.desc()).limit(1))
        seen.append(job.payload.get("human_feedback") if job else None)
        return real(s, task_id)

    monkeypatch.setattr(develop, "latest_dev_run", look)
    _, appr, _, theirs = _conflict(client, project)
    told = next(f for f in reversed(seen) if f)[0]
    assert theirs in told["summary"] and appr["snapshot"]["commit_sha"] in told["summary"]


def test_review_changes_show_what_changed_since_the_previous_round(client, project):
    tid, _ = _ready_for_approval(client, project)  # reject_once: two review rounds
    first, second = sorted(client.get(f"{API}/reviews", params={"task_id": tid}).json(), key=lambda r: r["id"])
    c1 = client.get(f"{API}/reviews/{first['id']}/changes").json()
    assert c1["previous_review_id"] is None and c1["to_sha"] == first["reviewed_commit_sha"]
    assert "+++ b/tests/" in c1["diff"]  # first round: everything since the task's base
    c2 = client.get(f"{API}/reviews/{second['id']}/changes").json()
    assert c2["previous_review_id"] == first["id"]
    assert c2["from_sha"] == first["reviewed_commit_sha"] and c2["to_sha"] == second["reviewed_commit_sha"]
    assert "+        raise ValueError" in c2["diff"]  # the rework, not the whole feature again
    assert "+def test_returns_payload" not in c2["diff"]  # unchanged since round 1
    assert client.get(f"{API}/reviews/999999/changes").status_code == 404
