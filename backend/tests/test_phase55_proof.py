"""ADR-154: a new project proves it works — own GitHub repository, CI green on the owner's machine, smoke."""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from app.config import get_settings
from app.db import session_scope
from app.models import Project
from app.services import github, gitrepo, proof

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


def _git(cwd, *args):
    return subprocess.run(["git", *gitrepo.GIT_IDENTITY, *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def on(client):
    client.patch(f"{API}/settings", json={"proof_ci": True})
    return client


@pytest.fixture
def fake_github(monkeypatch, tmp_path):
    """GitHub with the API calls recorded; 'created' repositories are local bare repos the push really reaches."""
    calls = {"created": [], "statuses": [], "actions": {}}
    monkeypatch.setattr(get_settings(), "github_token", "ghp_test_value")
    monkeypatch.setattr(github, "login", lambda: "octo")
    monkeypatch.setattr(github, "repo_exists", lambda owner, name: name == "taken")

    def create(owner, name, *, description, org):
        bare = tmp_path / f"{name}.git"
        _git(tmp_path, "init", "-q", "--bare", str(bare))
        calls["created"].append((owner, name, org))
        return {"owner": owner, "name": name, "html_url": f"https://github.com/{owner}/{name}", "clone_url": str(bare)}

    monkeypatch.setattr(github, "create_repo", create)
    def set_status(o, r, sha, **kw):
        calls["statuses"].append((o, r, sha, kw["state"]))
        calls.setdefault("descriptions", []).append((sha, kw["state"], kw.get("description", "")))

    monkeypatch.setattr(github, "set_commit_status", set_status)
    monkeypatch.setattr(github, "workflow_runs", lambda o, r, sha: calls["actions"].get(sha, []))
    return calls


def _agent(client):
    with session_scope() as s:
        token = proof.agent_token(s)
    return {"Authorization": f"Bearer {token}"}


def _delivered(pid):
    """Something was built: until then a red run is only the empty project's (ADR-262)."""
    from app.models import Project
    from app.services import gitrepo

    with session_scope() as s:
        project = s.get(Project, pid)
        repo = gitrepo.ensure_repo(project)
    (repo / "built.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Merge task 1: built")


def _proof(client, pid):
    return client.get(f"{API}/projects/{pid}/proof").json()


def test_off_by_default_in_tests_and_old_projects_take_no_part(client, project):
    assert "proof" not in project["settings_json"]
    assert proof.tick() == []
    assert _proof(client, project["id"])["enabled"] is False


def test_new_project_without_token_still_runs_ci_locally(on, monkeypatch):
    client = on
    monkeypatch.setattr(get_settings(), "github_token", "")
    p = client.post(f"{API}/projects", json={"name": "Rehearsal Desk"}).json()
    assert p["settings_json"]["proof"]["enabled"] is True
    proof.tick()
    view = _proof(client, p["id"])
    assert "GITHUB_TOKEN" in view["repo_error"] and view["proved"] is False
    assert "GitHub 仓库" in view["missing"]
    # The CI files were added to the default branch once, and the new head is queued.
    repo = gitrepo.repo_path(p["id"])
    assert _git(repo, "show", "main:scripts/ci.sh").startswith("#!/usr/bin/env bash")
    assert "runs-on: [self-hosted]" in _git(repo, "show", "main:.github/workflows/aiops-ci.yml")
    assert [r["status"] for r in view["runs"]] == ["queued"] and view["runs"][0]["sha"] == view["head"]
    proof.tick()   # idempotent: no second commit, no second run
    assert len(_proof(client, p["id"])["runs"]) == 1
    assert _git(repo, "rev-list", "--count", "main") == "2"


def test_agent_token_is_separate_and_required(on):
    client = on
    assert client.get(f"{API}/ci/ping").status_code == 401                       # admin token is not enough
    assert client.get(f"{API}/ci/ping", headers={"Authorization": "Bearer nope"}).status_code == 401
    r = client.get(f"{API}/ci/ping", headers=_agent(client))
    assert r.status_code == 200 and r.json() == {"ok": True, "queued": 0, "requeued": 0}
    assert client.post(f"{API}/ci/claim", json={}, headers=_agent(client)).status_code == 204


def test_full_proof_repo_push_local_ci_status_and_gate(on, fake_github):
    client = on
    p = client.post(f"{API}/projects", json={"name": "LocalCI 演示"}).json()
    pid = p["id"]
    assert client.post(f"{API}/incubator/projects/{pid}", json={"stage": "building"}).status_code == 201
    proof.tick()
    view = _proof(client, pid)
    assert fake_github["created"] == [("octo", "localci", False)]   # ASCII slug of the name
    assert view["repo"]["name"] == "localci" and view["pushed"] == view["head"]
    bare = Path(view["repo"]["clone_url"])
    assert _git(bare, "rev-parse", "main") == view["head"]

    # The incubator does not move it to trial while CI has not run.
    with session_scope() as s:
        project = s.get(Project, pid)
        assert "CI 在排队" in proof.missing(project)

    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={"runner": "my-pc-wsl", "env": "Ubuntu 24.04"}, headers=hdr).json()
    assert job["sha"] == view["head"] and job["project"] == "LocalCI 演示" and "AIOPS-CI" in job["ci_script"]
    assert client.post(f"{API}/ci/claim", json={}, headers=hdr).status_code == 204   # taken
    bundle = client.get(f"{API}/ci/runs/{job['run_id']}/bundle", headers=hdr)
    assert bundle.status_code == 200 and bundle.content.startswith(b"# v2 git bundle")
    r = client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                    json={"passed": True, "exit_code": 0, "log": "ok\nAIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n",
                          "runner": "my-pc-wsl", "duration_s": 12})
    assert r.status_code == 200 and r.json()["status"] == "passed" and r.json()["smoke"] == "passed"
    assert client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json={"passed": True}).status_code == 409
    view = _proof(client, pid)
    assert view["proved"] is True and view["missing"] == ""
    proof.tick()
    final = [st for st in fake_github["statuses"] if st[3] != "pending"]
    assert final == [("octo", "localci", view["head"], "success")]
    proof.tick()
    assert len([st for st in fake_github["statuses"] if st[3] != "pending"]) == 1   # posted once

    # Proved: the project may go to trial (other gates permitting: it has no finished task, so force it).
    r = client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "trial", "force": True})
    assert r.status_code == 200, r.text


def test_missing_smoke_and_failure_make_a_draft_fix_task(on, fake_github):
    client = on
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 0})   # automatic fixing off: drafts only
    pid = client.post(f"{API}/projects", json={"name": "demo"}).json()["id"]
    _delivered(pid)
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                json={"passed": False, "exit_code": 4, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=missing\n"})
    view = _proof(client, pid)
    run = view["runs"][0]
    assert run["status"] == "failed" and run["smoke"] == "missing" and "smoke=missing" in run["log_tail"]
    assert "CI 没通过" in view["missing"]
    task = client.get(f"{API}/tasks/{run['fix_task_id']}").json()
    assert task["state"] == "draft" and task["metadata_json"]["kind"] == "ci_fix"
    assert "smoke=missing" in task["description"]
    # A failed commit is not re-run on its own; "重跑" queues it once more, and no second fix task is made.
    proof.tick()
    assert [r["status"] for r in _proof(client, pid)["runs"]] == ["failed"]
    view = client.post(f"{API}/projects/{pid}/proof/rerun").json()
    assert [r["status"] for r in view["runs"]] == ["queued", "failed"]
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json={"passed": False, "log": "boom"})
    fixes = [t for t in client.get(f"{API}/tasks", params={"project_id": pid}).json()
             if t["metadata_json"].get("kind") == "ci_fix"]
    assert len(fixes) == 1


def test_github_actions_result_counts_but_not_started_jobs_do_not(on, fake_github, monkeypatch):
    client = on
    monkeypatch.setattr(get_settings(), "proof_accept_github_actions", True)
    pid = client.post(f"{API}/projects", json={"name": "gha"}).json()["id"]
    proof.tick()
    head = _proof(client, pid)["head"]
    fake_github["actions"][head] = [{"name": "aiops-ci", "status": "completed", "conclusion": "failure",
                                     "html_url": "u1", "started": False}]   # billing lock: never started
    proof.tick()
    assert _proof(client, pid)["runs"][0]["status"] == "queued"
    fake_github["actions"][head].append({"name": "aiops-ci", "status": "completed", "conclusion": "success",
                                         "html_url": "https://github.com/octo/gha/actions/runs/1", "started": True})
    proof.tick()
    run = _proof(client, pid)["runs"][0]
    assert run["status"] == "passed" and run["source"] == "github" and run["url"].endswith("/runs/1")
    assert _proof(client, pid)["proved"] is True


def test_name_clash_picks_next_name_and_patch_keeps_record(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "Taken"}).json()["id"]
    proof.tick()
    assert fake_github["created"][0][1] == "taken-2"
    r = client.patch(f"{API}/projects/{pid}",
                     json={"settings_json": {"proof": {"enabled": False}, "delivery": "local"}})
    assert r.status_code == 200 and r.json()["settings_json"]["proof"]["repo"]["name"] == "taken-2"
    assert r.json()["settings_json"]["proof"]["enabled"] is True   # only /proof switches it
    assert client.post(f"{API}/projects/{pid}/proof", json={"enabled": False}).json()["enabled"] is False


def test_switching_on_an_existing_project(client, project, fake_github):
    assert client.post(f"{API}/projects/{project['id']}/proof", json={"enabled": "yes"}).status_code == 422
    view = client.post(f"{API}/projects/{project['id']}/proof", json={"enabled": True}).json()
    assert view["enabled"] is True and view["proved"] is False


def test_agent_file_written_for_the_install_folder(on, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "quick_projects_root", str(tmp_path))
    with session_scope() as s:
        path = proof.write_agent_file(s)
        token = proof.agent_token(s)
    assert path == tmp_path / ".aiops-ci-agent.json"
    assert json.loads(path.read_text()) == {"token": token, "api": "/api/v1/ci"}


def test_ci_script_runs_tests_then_smoke(tmp_path):
    """scripts/ci.sh itself: test.sh then smoke.sh; a missing smoke fails with exit 4."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ci.sh").write_text(proof.CI_SH)
    (tmp_path / "scripts" / "test.sh").write_text("echo testing\n")
    run = lambda: subprocess.run(["bash", "scripts/ci.sh"], cwd=tmp_path, capture_output=True, text=True)  # noqa: E731
    r = run()
    assert r.returncode == 4 and "AIOPS-CI: tests=passed" in r.stdout and "AIOPS-CI: smoke=missing" in r.stdout
    (tmp_path / "scripts" / "smoke.sh").write_text("echo smoking\n")
    r = run()
    assert r.returncode == 0 and "AIOPS-CI: smoke=passed" in r.stdout
    (tmp_path / "scripts" / "test.sh").write_text("exit 1\n")
    r = run()
    assert r.returncode == 1 and "AIOPS-CI: tests=failed" in r.stdout


def test_agent_script_runs_one_job_end_to_end(on, fake_github, tmp_path):
    """scripts/ci-agent.py's run_job against the real API: bundle, clone, scripts/ci.sh, report."""
    client = on
    pid = client.post(f"{API}/projects", json={"name": "agent"}).json()["id"]
    proof.tick()
    # Give the project a trivial test.sh and smoke.sh on main, like a finished delivery would.
    repo = gitrepo.repo_path(pid)
    _git(repo, "checkout", "-q", "main")
    (repo / "scripts" / "test.sh").write_text("echo tests ok\n")
    (repo / "scripts" / "smoke.sh").write_text("echo smoke ok\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "smoke")
    proof.tick()

    spec = importlib.util.spec_from_file_location("ci_agent", ROOT / "scripts" / "ci-agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    hdr = _agent(client)

    class TestApi:
        via_windows = False

        def call(self, method, path, body=None):
            r = client.request(method, f"{API}/ci{path}", json=body, headers=hdr)
            return r.status_code, r.content

    api = TestApi()
    status, data = api.call("POST", "/claim", {"runner": "t"})
    job = json.loads(data)
    os.environ.pop("AIOPS_CI", None)
    mod.run_job(api, job, "test-wsl")
    view = _proof(client, pid)
    run = view["runs"][0]
    assert run["status"] == "passed", run["log_tail"]
    assert run["smoke"] == "passed" and "smoke ok" in run["log_tail"] and view["proved"] is True


def test_only_one_worker_ticks_a_project_at_a_time(on, fake_github):
    """Four workers run the tick: a project another worker holds is skipped, so the repo is made once."""
    client = on
    pid = client.post(f"{API}/projects", json={"name": "busy"}).json()["id"]
    with proof._tick_lock(pid) as mine:
        assert mine is True
        assert proof.tick() == []           # the other worker skips it
        with proof._tick_lock(pid) as again:
            assert again is False
    assert fake_github["created"] == []
    proof.tick()
    assert len(fake_github["created"]) == 1
    view = _proof(client, pid)
    assert view["repo_error"] == "" and view["push_error"] == "" and view["pushed"] == view["head"]


def test_stale_errors_are_cleared(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "stale"}).json()["id"]
    proof.tick()
    with session_scope() as s:
        p = s.get(Project, pid)
        d = proof.record(p)
        d.update({"repo_error": "创建仓库失败：already exists", "push_error": "推送失败：reference already exists"})
        proof._save(p, d)
    proof.tick()
    view = _proof(client, pid)
    assert view["repo_error"] == "" and view["push_error"] == ""


def test_github_repo_pull_requests_get_local_ci_and_a_status(on, fake_github, tmp_path, monkeypatch):
    """ADR-155: a project on a GitHub repository the platform does not own (e.g. AI Ops Centre itself):
    every open pull request head and main are run by the local agent and get a commit status."""
    client = on
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "platform.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    (seed / "b.txt").write_text("b\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "pr work")
    pr_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", str(bare), f"{pr_sha}:refs/pull/7/head")
    main_sha = _git(bare, "rev-parse", "main")
    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "AIOps_Centre"))
    pulls = [{"number": 7, "sha": pr_sha}]
    monkeypatch.setattr(github, "open_pulls", lambda o, r: list(pulls))

    pid = client.post(f"{API}/projects", json={"name": "AI Ops Centre", "repo_url": str(bare)}).json()["id"]
    proof.tick()
    view = _proof(client, pid)
    assert view["repo"]["name"] == "AIOps_Centre" and fake_github["created"] == []   # nothing created
    assert {(r["sha"], r["ref"]) for r in view["runs"]} == {(main_sha, "main"), (pr_sha, "pr/7")}
    proof.tick()
    assert len(_proof(client, pid)["runs"]) == 2   # nothing new: no new runs

    hdr = _agent(client)
    for _ in range(2):
        job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
        assert client.get(f"{API}/ci/runs/{job['run_id']}/bundle", headers=hdr).status_code == 200
        client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                    json={"passed": True, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=skipped\n"})
    proof.tick()
    final = [st for st in fake_github["statuses"] if st[3] != "pending"]
    assert sorted(final) == sorted([("octo", "AIOps_Centre", main_sha, "success"),
                                    ("octo", "AIOps_Centre", pr_sha, "success")])
    # The platform never wrote the repository's main.
    assert _git(bare, "rev-parse", "main") == main_sha

    # A new push to the pull request replaces its queued run.
    (seed / "c.txt").write_text("c\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "more")
    sha2 = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", "-f", str(bare), f"{sha2}:refs/pull/7/head")
    pulls[0]["sha"] = sha2
    proof.tick()
    (seed / "d.txt").write_text("d\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "even more")
    sha3 = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", "-f", str(bare), f"{sha3}:refs/pull/7/head")
    pulls[0]["sha"] = sha3
    proof.tick()
    runs = {r["sha"]: r["status"] for r in _proof(client, pid)["runs"]}
    assert runs[sha2] == "skipped" and runs[sha3] == "queued"


def test_platform_ci_script_is_valid_bash():
    subprocess.run(["bash", "-n", str(ROOT / "scripts" / "ci.sh")], check=True)


def test_missing_tool_on_the_machine_makes_no_fix_task(on, fake_github):
    """Exit code 2 = scripts/ci.sh found a tool missing (docker, node, venv): no code task for that."""
    client = on
    pid = client.post(f"{API}/projects", json={"name": "envless"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                json={"passed": False, "exit_code": 2, "log": "缺少 node：...\nAIOPS-CI: tests=failed\n"})
    run = _proof(client, pid)["runs"][0]
    assert run["status"] == "error" and "fix_task_id" not in run   # ADR-156: not a code failure
    assert "环境出错" in _proof(client, pid)["missing"]
    assert not [t for t in client.get(f"{API}/tasks", params={"project_id": pid}).json()
                if t["metadata_json"].get("kind") == "ci_fix"]


def test_rerun_requeues_the_newest_failed_run_of_each_ref(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "rerun"}).json()["id"]
    proof.tick()
    with session_scope() as s:
        p = s.get(Project, pid)
        d = proof.record(p)
        proof._queue(d, "a" * 40, "pr/9", "pull request #9")
        for r in d["runs"]:
            r["status"] = "failed"
        proof._save(p, d)
    view = client.post(f"{API}/projects/{pid}/proof/rerun").json()
    queued = {(r["sha"][:4], r["ref"]) for r in view["runs"] if r["status"] == "queued"}
    assert queued == {("aaaa", "pr/9"), (view["head"][:4], "main")}
    view = client.post(f"{API}/projects/{pid}/proof/rerun")
    assert view.status_code == 200   # nothing failed any more: the head again (deduplicated)


# --------------------------------------------------------------------------- ADR-156


def _fail(client, hdr, exit_code=1, log="AIOPS-CI: tests=failed\n"):
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                json={"passed": False, "exit_code": exit_code, "log": log})
    return job


def _fixes(client, pid):
    return [t for t in client.get(f"{API}/tasks", params={"project_id": pid}).json()
            if t["metadata_json"].get("kind") == "ci_fix"]


def test_red_ci_starts_a_fix_by_itself_for_a_few_rounds_then_waits(on, fake_github):
    client = on
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 2, "ci_autofix_token_budget": 500_000})
    pid = client.post(f"{API}/projects", json={"name": "autofix"}).json()["id"]
    _delivered(pid)
    proof.tick()
    hdr = _agent(client)
    for round_no in (1, 2):
        _fail(client, hdr, log=f"round {round_no}\nAIOPS-CI: tests=failed\n")
        run = _proof(client, pid)["runs"][0]
        task = client.get(f"{API}/tasks/{run['fix_task_id']}").json()
        assert task["state"] == "queued" and run["fix_round"] == round_no
        assert task["metadata_json"]["token_budget"] == 500_000 and task["metadata_json"]["ci_fix_round"] == round_no
        assert f"round {round_no}" in task["description"]
        client.post(f"{API}/tasks/{task['id']}/cancel", json={})   # the fix ended without making CI green
        client.post(f"{API}/projects/{pid}/proof/rerun")
    _fail(client, hdr, log="round 3\nAIOPS-CI: tests=failed\n")
    run = _proof(client, pid)["runs"][0]
    draft = client.get(f"{API}/tasks/{run['fix_task_id']}").json()
    assert draft["state"] == "draft" and "fix_round" not in run   # rounds used up: waits for the owner
    # Another red run refreshes the same draft with the newest log instead of making a second task.
    client.post(f"{API}/projects/{pid}/proof/rerun")
    _fail(client, hdr, log="round 4\nAIOPS-CI: tests=failed\n")
    assert [t["id"] for t in _fixes(client, pid) if t["state"] == "draft"] == [draft["id"]]
    assert "round 4" in client.get(f"{API}/tasks/{draft['id']}").json()["description"]
    # Green again: the unstarted draft is cancelled and the rounds start over.
    client.post(f"{API}/projects/{pid}/proof/rerun")
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                json={"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    assert client.get(f"{API}/tasks/{draft['id']}").json()["state"] == "cancelled"
    with session_scope() as s:
        assert proof.record(s.get(Project, pid))["fix_rounds"] == 0


def test_agent_failure_is_an_environment_error_not_a_code_failure(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "agentfail"}).json()["id"]
    proof.tick()
    _fail(client, _agent(client), exit_code=None, log="本机 CI 代理出错：clone failed\n")
    view = _proof(client, pid)
    assert view["runs"][0]["status"] == "error" and not _fixes(client, pid)
    proof.tick()
    assert fake_github["statuses"][-1][3] == "error"   # not a red "failure" on GitHub
    view = client.post(f"{API}/projects/{pid}/proof/rerun").json()
    assert view["runs"][0]["status"] == "queued"


def test_actions_verdict_waits_for_every_started_workflow():
    ok = {"status": "completed", "conclusion": "success", "started": True, "html_url": "ok"}
    bad = {"status": "completed", "conclusion": "failure", "started": True, "html_url": "bad"}
    busy = {"status": "in_progress", "conclusion": None, "started": False, "html_url": "busy"}
    never = {"status": "completed", "conclusion": "failure", "started": False, "html_url": "billing"}
    cancelled = {"status": "completed", "conclusion": "cancelled", "started": True, "html_url": "c"}
    assert proof.actions_verdict([]) is None
    assert proof.actions_verdict([never]) is None
    assert proof.actions_verdict([ok, busy]) is None              # one still running: no early green
    assert proof.actions_verdict([ok, bad]) == (False, "bad")     # any red is red
    assert proof.actions_verdict([cancelled]) is None             # cancelled says nothing
    assert proof.actions_verdict([ok, cancelled, never]) == (True, "ok")


def test_github_result_does_not_take_a_run_from_the_local_agent(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "both"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    fake_github["actions"][job["sha"]] = [{"name": "x", "status": "completed", "conclusion": "failure",
                                          "html_url": "u", "started": True}]
    proof.tick()
    assert _proof(client, pid)["runs"][0]["status"] == "running"
    r = client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                    json={"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    assert r.status_code == 200 and _proof(client, pid)["proved"] is True


def test_pull_request_red_run_makes_no_fix_task_and_platform_smoke_skipped_counts(on, fake_github, tmp_path,
                                                                                   monkeypatch):
    client = on
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "platform.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    (seed / "b.txt").write_text("b\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "pr")
    pr_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", str(bare), f"{pr_sha}:refs/pull/8/head")
    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "AIOps_Centre"))
    monkeypatch.setattr(github, "open_pulls", lambda o, r: [{"number": 8, "sha": pr_sha}])
    pid = client.post(f"{API}/projects", json={"name": "platform", "repo_url": str(bare)}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    for _ in range(2):
        job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
        passed = job["ref"] == "main"
        client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                    json={"passed": passed, "exit_code": 0 if passed else 1,
                          "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=skipped\n" if passed else "boom"})
    view = _proof(client, pid)
    assert not _fixes(client, pid)                 # the pull request's author fixes it, not a task on main
    assert view["proved"] is True, view["missing"]  # its own ci.sh says smoke=skipped: fine for a repository


def test_auto_fix_only_when_the_fix_can_reach_github(on, fake_github, tmp_path, monkeypatch):
    """A GitHub project whose delivery merges into the platform's own copy would never re-run CI: draft only."""
    client = on
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "repo.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "repo"))
    monkeypatch.setattr(github, "open_pulls", lambda o, r: [])
    pid = client.post(f"{API}/projects", json={"name": "gh", "repo_url": str(bare)}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    _fail(client, hdr)
    run = _proof(client, pid)["runs"][0]
    assert client.get(f"{API}/tasks/{run['fix_task_id']}").json()["state"] == "draft"
    with session_scope() as s:
        p = s.get(Project, pid)
        p.settings_json = {**p.settings_json, "delivery": "pull_request"}
    client.post(f"{API}/projects/{pid}/proof/rerun")
    _fail(client, hdr)
    run = _proof(client, pid)["runs"][0]
    assert client.get(f"{API}/tasks/{run['fix_task_id']}").json()["state"] == "queued" and run["fix_round"] == 1


def test_newly_queued_runs_do_not_wipe_the_log_of_a_finished_run():
    data = {"enabled": True, "runs": []}
    first = proof._queue(data, "a" * 40, "pr/1", "x")
    first.update(status="failed", log="the failure")
    for i in range(6):   # other pull requests keep queueing
        proof._queue(data, f"{i}" * 40, f"pr/{10 + i}", "x")
    assert next(r for r in data["runs"] if r["id"] == first["id"])["log"] == "the failure"
    for r in data["runs"]:
        r.update(status="passed", log="ok")
    proof._queue(data, "f" * 40, "pr/99", "x")
    assert sum(1 for r in data["runs"] if r["log"]) == proof.LOGS_KEEP


def test_a_commit_with_an_already_passed_tree_is_not_run_again(on, fake_github, tmp_path, monkeypatch):
    """ADR-160: the merge commit of a pull request that was up to date has exactly the PR's tree."""
    client = on
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "r.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    _git(seed, "checkout", "-q", "-b", "feature")
    (seed / "b.txt").write_text("b\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "feature")
    pr_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", str(bare), f"{pr_sha}:refs/pull/5/head")
    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "AIOps_Centre"))
    pulls = [{"number": 5, "sha": pr_sha}]
    monkeypatch.setattr(github, "open_pulls", lambda o, r: list(pulls))
    pid = client.post(f"{API}/projects", json={"name": "same tree", "repo_url": str(bare)}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    for _ in range(2):
        job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
        client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                    json={"passed": True, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    # Merge it (no fast-forward): a new commit on main with the PR's tree.
    _git(seed, "checkout", "-q", "main")
    _git(seed, "merge", "-q", "--no-ff", "-m", "Merge pull request #5", "feature")
    merge_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", str(bare), "main")
    pulls.clear()
    proof.tick()
    run = next(r for r in _proof(client, pid)["runs"] if r["sha"] == merge_sha)
    assert run["status"] == "passed" and run["source"] == "same-tree" and pr_sha[:8] in run["runner"]
    assert client.post(f"{API}/ci/claim", json={}, headers=hdr).status_code == 204   # nothing to run
    assert ("octo", "AIOps_Centre", merge_sha, "success") in fake_github["statuses"]


# --------------------------------------------------------------------------- ADR-161


def test_agent_online_offline_and_one_push_when_nobody_runs_ci(on, fake_github, monkeypatch):
    from datetime import timedelta

    from app.models import AppSetting

    client = on
    pid = client.post(f"{API}/projects", json={"name": "lonely"}).json()["id"]
    proof.tick()
    view = _proof(client, pid)
    assert view["agent"]["online"] is False and view["agent"]["last_seen"] is None
    hdr = _agent(client)
    assert client.get(f"{API}/ci/ping", params={"runner": "pc-wsl-2", "env": "Ubuntu"}, headers=hdr).status_code == 200
    agent = _proof(client, pid)["agent"]
    assert agent["online"] is True and agent["runner"] == "pc-wsl" and agent["env"] == "Ubuntu"
    # The agent goes away; a run waits 15 minutes: one push, not one a minute.
    sent: list[dict] = []
    monkeypatch.setattr("app.services.notify.enabled", lambda *a, **k: True)
    monkeypatch.setattr("app.services.notify.send", lambda msg: sent.append(msg) or True)
    later = proof._now() + timedelta(minutes=20)
    monkeypatch.setattr(proof, "_now", lambda: later)
    proof.tick()
    proof.tick()
    with session_scope() as s:
        assert s.get(AppSetting, proof.ALERT_KEY) is not None
    assert _proof(client, pid)["agent"]["online"] is False
    titles = [m.get("title") for m in sent]
    assert titles.count("本机 CI 没人跑") == 1
    # It comes back: the alert is cleared, the next outage gets its own message.
    client.get(f"{API}/ci/ping", params={"runner": "pc-wsl"}, headers=hdr)
    proof.tick()
    with session_scope() as s:
        assert s.get(AppSetting, proof.ALERT_KEY) is None


def test_queued_run_gets_a_pending_status_on_github(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "yellow"}).json()["id"]
    proof.tick()
    proof.tick()
    head = _proof(client, pid)["head"]
    pending = [st for st in fake_github["statuses"] if st[2] == head and st[3] == "pending"]
    assert len(pending) == 1


def test_pending_status_follows_the_run_from_queued_to_running(on, fake_github):
    """ADR-172: PR 93 showed "排队等本机 CI 代理" on GitHub for its whole run, because the yellow status was
    posted once, while it was queued. Once the agent starts the run, GitHub must say it is running."""
    client = on
    pid = client.post(f"{API}/projects", json={"name": "yellow-run"}).json()["id"]
    proof.tick()
    proof.tick()
    head = _proof(client, pid)["head"]

    def pending():
        return [d for sha, state, d in fake_github["descriptions"] if sha == head and state == "pending"]

    assert len(pending()) == 1 and "排队" in pending()[0]
    job = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=_agent(client)).json()
    assert job["sha"] == head
    proof.tick()
    assert len(pending()) == 2 and "在跑" in pending()[1]
    proof.tick()   # posted once per state, not on every tick
    assert len(pending()) == 2
    run = _proof(client, pid)["runs"][0]
    assert run["status"] == "running" and run["pending_posted"] == "running"


def test_pending_status_recorded_before_adr172_counts_as_queued():
    assert proof._pending_shown({"pending_posted": True}) == "queued"
    assert proof._pending_shown({"pending_posted": "running"}) == "running"
    assert proof._pending_shown({}) == "" and proof._pending_shown({"pending_posted": False}) == ""


@pytest.mark.parametrize("old", ["OLD_WORKFLOW_PUSH", "OLD_WORKFLOW_NODE20"])
def test_old_unchanged_workflow_becomes_current(on, fake_github, old):
    """ADR-161: the push-triggered workflow becomes manual-only; ADR-192: a Node 20 checkout becomes Node 24."""
    client = on
    pid = client.post(f"{API}/projects", json={"name": f"oldwf-{old[-6:].lower()}"}).json()["id"]
    with session_scope() as s:
        project = s.get(Project, pid)
        repo = gitrepo.ensure_repo(project)
        branch = project.default_branch
        wf = repo / ".github" / "workflows" / "aiops-ci.yml"
        gitrepo.git(repo, "checkout", "-q", branch)
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text(getattr(proof, old), encoding="utf-8")
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "ci.sh").write_text(proof.CI_SH, encoding="utf-8")
        gitrepo.git(repo, "add", "-A")
        gitrepo.git(repo, "commit", "-q", "-m", "old CI files")
    proof.tick()
    with session_scope() as s:
        project = s.get(Project, pid)
        repo = gitrepo.ensure_repo(project)
        text = gitrepo.git(repo, "show", f"{project.default_branch}:.github/workflows/aiops-ci.yml")
    assert text == proof.WORKFLOW
    assert "workflow_dispatch" in text and "push:" not in text and "pull_request:" not in text
    assert "on:\n  push" not in proof.WORKFLOW and "push:" not in proof.WORKFLOW


def test_generated_workflow_uses_node24_actions():
    """ADR-192: GitHub deprecated Node 20; actions/checkout@v4 ran on it, @v7 runs on Node 24."""
    assert "actions/checkout@v7" in proof.WORKFLOW and "@v4" not in proof.WORKFLOW
    # the frozen copy is exactly the workflow the platform wrote before ADR-192, so unchanged repos get upgraded
    assert proof.OLD_WORKFLOW_NODE20 == proof.WORKFLOW.replace("actions/checkout@v7", "actions/checkout@v4")
    assert proof.WORKFLOW not in proof.OLD_WORKFLOWS


def test_github_actions_result_is_ignored_by_default(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "gha-off"}).json()["id"]
    proof.tick()
    head = _proof(client, pid)["head"]
    fake_github["actions"][head] = [{"name": "aiops-ci", "status": "completed", "conclusion": "success",
                                     "html_url": "x", "started": True}]
    proof.tick()
    assert _proof(client, pid)["runs"][0]["status"] == "queued"   # ADR-161: only the local CI agent decides


# --------------------------------------------------------------------------- ADR-162


def _task_to_approval(client, pid):
    from tests.conftest import drain

    body = {"project_id": pid, "title": "feature", "acceptance_criteria": ["works"], "metadata_json": {},
            "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}
    task = client.post(f"{API}/tasks", json=body).json()
    client.post(f"{API}/tasks/{task['id']}/start")
    drain()
    assert client.get(f"{API}/tasks/{task['id']}").json()["state"] in ("awaiting_approval", "completed")
    return task["id"]


def _approve(client, tid):
    from tests.conftest import drain

    for appr in client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json():
        if appr["category"] == "final":
            assert client.post(f"{API}/approvals/{appr['id']}/approve",
                               json={"target_hash": appr["target_hash"]}).status_code == 200
    drain()


def _wake_deferred():
    from sqlalchemy import text as sql

    from tests.conftest import drain

    with session_scope() as s:
        s.execute(sql("UPDATE jobs SET run_after = now() WHERE status = 'queued'"))
    drain()


def _events(tid):
    from sqlalchemy import select as sel

    from app.models import TaskEvent

    with session_scope() as s:
        return [e.event_type for e in s.scalars(sel(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.id))]


def test_task_is_merged_only_after_local_ci_passes_its_commit(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "gated"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    tid = _task_to_approval(client, pid)
    assert "task.local_ci_queued" in _events(tid)
    run = next(r for r in _proof(client, pid)["runs"] if r["ref"] == f"task/{tid}")
    assert run["status"] == "queued"
    _approve(client, tid)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"   # waits for local CI
    assert "task.local_ci_waiting" in _events(tid)
    # The agent passes the task commit (the project's head run may come first: pass every run it hands out).
    while (job := client.post(f"{API}/ci/claim", json={}, headers=hdr)).status_code == 200:
        client.post(f"{API}/ci/runs/{job.json()['run_id']}/result", headers=hdr,
                    json={"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    _wake_deferred()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    assert "task.local_ci_passed" in _events(tid)
    with session_scope() as s:
        assert proof.record(s.get(Project, pid)).get("fix_rounds", 0) == 0


def test_red_local_ci_blocks_the_merge_and_retry_sends_the_log_to_the_developer(on, fake_github):
    client = on
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 0})
    pid = client.post(f"{API}/projects", json={"name": "red"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    tid = _task_to_approval(client, pid)
    _approve(client, tid)
    while (job := client.post(f"{API}/ci/claim", json={}, headers=hdr)).status_code == 200:
        mine = job.json()["ref"] == f"task/{tid}"
        client.post(f"{API}/ci/runs/{job.json()['run_id']}/result", headers=hdr,
                    json={"passed": not mine, "exit_code": 1 if mine else 0,
                          "log": "E   assert 1 == 2\nAIOPS-CI: tests=failed\n" if mine
                          else "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    _wake_deferred()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "local_ci_failed"
    assert not _fixes(client, pid)   # the task's own red run makes no "修复 CI" task on main
    assert client.post(f"{API}/tasks/{tid}/retry").status_code == 200
    with session_scope() as s:
        from sqlalchemy import select as sel

        from app.models import Job
        job = s.scalars(sel(Job).where(Job.task_id == tid, Job.kind == "develop").order_by(Job.id.desc())).first()
        feedback = job.payload["human_feedback"][0]["summary"]
    assert "assert 1 == 2" in feedback


def test_broken_machine_blocks_and_retry_runs_ci_again(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "env"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    tid = _task_to_approval(client, pid)
    _approve(client, tid)
    while (job := client.post(f"{API}/ci/claim", json={}, headers=hdr)).status_code == 200:
        mine = job.json()["ref"] == f"task/{tid}"
        client.post(f"{API}/ci/runs/{job.json()['run_id']}/result", headers=hdr,
                    json={"passed": not mine, "exit_code": 2 if mine else 0,
                          "log": "缺少 docker\n" if mine else "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    _wake_deferred()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "local_ci_error"
    assert client.post(f"{API}/tasks/{tid}/retry").status_code == 200
    _wake_deferred()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    queued = [r for r in _proof(client, pid)["runs"] if r["ref"] == f"task/{tid}" and r["status"] == "queued"]
    assert len(queued) == 1   # the same commit goes through CI once more


def test_a_restarted_agent_gets_its_unfinished_runs_back_at_once(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "restart"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl-2"}, headers=hdr).json()
    assert _proof(client, pid)["runs"][0]["status"] == "running"
    # A check (本机CI.cmd --check) changes nothing; a real start puts the dead run back in the queue.
    assert client.get(f"{API}/ci/ping", params={"runner": "pc-wsl"}, headers=hdr).json()["requeued"] == 0
    r = client.get(f"{API}/ci/ping", params={"runner": "pc-wsl", "started": "true"}, headers=hdr).json()
    assert r["requeued"] == 1 and r["queued"] == 1
    assert client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=hdr).json()["run_id"] == job["run_id"]


def test_a_superseded_claim_cannot_overwrite_the_result(on, fake_github):
    client = on
    client.post(f"{API}/projects", json={"name": "twice"})
    proof.tick()
    hdr = _agent(client)
    first = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=hdr).json()
    client.get(f"{API}/ci/ping", params={"runner": "pc-wsl", "started": "true"}, headers=hdr)   # restarted
    second = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=hdr).json()
    assert second["run_id"] == first["run_id"] and second["attempt"] == first["attempt"] + 1
    ok = {"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"}
    r = client.post(f"{API}/ci/runs/{first['run_id']}/result", headers=hdr, json={**ok, "attempt": first["attempt"]})
    assert r.status_code == 409 and r.json()["code"] == "ci_run_superseded"
    r = client.post(f"{API}/ci/runs/{second['run_id']}/result", headers=hdr, json={**ok, "attempt": second["attempt"]})
    assert r.status_code == 200


def test_a_venv_left_in_the_worktree_is_not_committed_and_cannot_break_a_review_snapshot(tmp_path):
    """Task #18 (Dec 7): the fixer ran scripts/ci.sh in its worktree, committed .ci-venv, and every review
    then failed with AbsoluteLinkError on .ci-venv/bin/python3 -> /usr/bin/python3."""
    import tarfile

    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    (wt / "app.py").write_text("x = 1\n")
    venv = wt / ".ci-venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python3").symlink_to("/usr/bin/python3")
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("")
    sha = gitrepo.commit_all(wt, "work")
    files = _git(wt, "ls-tree", "-r", "--name-only", sha).split()
    assert files == ["app.py"]
    # A tree that already carries such a link (an older commit) still gives a snapshot, without the link.
    _git(wt, "add", "-f", ".ci-venv")
    _git(wt, "commit", "-q", "-m", "old mistake")
    archive = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=str(wt), capture_output=True).stdout
    dest = tmp_path / "snap"
    dest.mkdir()
    import io
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter=gitrepo._safe_member)
    assert (dest / "app.py").is_file() and not (dest / ".ci-venv" / "bin" / "python3").exists()


@pytest.mark.parametrize("old", range(len(proof.OLD_CI_SHS)))
def test_unchanged_first_ci_template_is_replaced_with_the_out_of_tree_venv_one(on, fake_github, old):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "oldci"}).json()["id"]
    with session_scope() as s:
        project = s.get(Project, pid)
        repo = gitrepo.ensure_repo(project)
        gitrepo.git(repo, "checkout", "-q", project.default_branch)
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "ci.sh").write_text(proof.OLD_CI_SHS[old], encoding="utf-8")
        gitrepo.git(repo, "add", "-A")
        gitrepo.git(repo, "commit", "-q", "-m", "first CI template")
    proof.tick()
    with session_scope() as s:
        project = s.get(Project, pid)
        text = gitrepo.git(gitrepo.ensure_repo(project), "show", f"{project.default_branch}:scripts/ci.sh")
    assert text == proof.CI_SH and "mktemp -d" in text and "venv .ci-venv" not in text and "private copy" in text


def test_a_new_project_is_not_repaired_before_anything_was_built(on, fake_github):
    """ADR-262, seen on the owner's install: a second task was opened for the missing smoke.sh while the project's
    first task was writing it."""
    client = on
    pid = client.post(f"{API}/projects", json={"name": "brandnew"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    _fail(client, hdr, exit_code=4, log="AIOPS-CI: tests=passed\nAIOPS-CI: smoke=missing\n")
    view = _proof(client, pid)
    assert view["runs"][0]["status"] == "stale" and "还没有任务交付代码" in view["missing"]
    assert _fixes(client, pid) == []
    proof.tick()
    assert "新项目" in fake_github["descriptions"][-1][2]
    _delivered(pid)          # the first task was merged without one: now it is a real failure
    proof.tick()
    _fail(client, hdr, exit_code=4, log="AIOPS-CI: tests=passed\nAIOPS-CI: smoke=missing\n")
    assert len(_fixes(client, pid)) == 1


def test_a_fix_under_way_stops_when_the_branch_is_green(on, fake_github):
    client = on
    pid = client.post(f"{API}/projects", json={"name": "greenagain"}).json()["id"]
    _delivered(pid)
    proof.tick()
    hdr = _agent(client)
    _fail(client, hdr)
    fix = _fixes(client, pid)[0]
    assert fix["state"] == "queued"
    client.post(f"{API}/projects/{pid}/proof/rerun")
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json={
        "passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})
    task = client.get(f"{API}/tasks/{fix['id']}").json()
    assert task["state"] == "cancelled" and "不用修了" in task["state_reason"]


def test_ci_log_leaves_out_pip_errors_of_a_project_that_is_no_package(tmp_path):
    """They were read as the reason of a red run, by the developer and by the reviewer (ADR-262)."""
    script = proof.CI_SH
    part = script[script.index("    if [ -f pyproject.toml ]"):script.index('    "$PY" -m pytest --version')]
    pip = tmp_path / "python"
    pip.write_text("#!/bin/sh\necho 'ERROR: Multiple top-level modules discovered' >&2\nexit 1\n")
    pip.chmod(0o755)

    def run(toml):
        (tmp_path / "pyproject.toml").write_text(toml)
        text = "set -u\nfail() { echo \"FAIL $2\"; exit 1; }\n" + part + "\necho went on"
        done = subprocess.run(["bash", "-c", text], cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "PY": str(pip)},
                              capture_output=True, text=True)
        return done.stdout + done.stderr

    tools_only = run("[tool.pytest.ini_options]\n")
    assert "went on" in tools_only and "ERROR" not in tools_only
    package = run("[project]\nname = 'x'\n")
    assert "FAIL" in package and "ERROR: Multiple top-level" in package
