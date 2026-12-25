"""ADR-167: fewer false reds from the local CI — how busy the machine was, a red run on a busy machine tried
again alone, and results of commits a newer one replaced are stale: no fix task, no reminder, not counted."""

import importlib.util
import os
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db import session_scope
from app.models import Project
from app.services import github, gitrepo, proof
from tests.test_phase55_proof import _agent, _git, _proof, fake_github, on  # noqa: F401 - fixtures

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]
RED = {"passed": False, "exit_code": 1, "log": "AIOPS-CI: tests=failed\n"}
GREEN = {"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=skipped\n"}


def _agent_module(load1=0.5):
    spec = importlib.util.spec_from_file_location("ci_agent_trust", ROOT / "scripts" / "ci-agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._load1 = lambda: load1   # the test machine's own load must not decide these tests
    return mod


class _Api:
    """Records what the agent reports."""
    via_windows = False

    def __init__(self):
        self.results = []

    def call(self, method, path, body=None):
        self.results.append((path, body))
        return 200, b"{}"


JOB = {"run_id": "r1", "sha": "a" * 40, "project": "p", "attempt": 1}


# --------------------------------------------------------------------------- 1. load, and a red run tried alone

def test_red_under_load_is_run_again_alone_and_the_second_result_counts():
    mod = _agent_module()
    calls = []

    def attempt(api, job):
        calls.append(dict(mod._RUNNING))
        if len(calls) == 1:
            mod._leave("other-slot")   # the run next to it finishes; the rerun may start
            return False, 1, "first try: timing test failed"
        return True, 0, "second try: all green"

    mod._attempt = attempt
    mod._enter("other-slot")   # another CI run is going on when this one starts
    api = _Api()
    mod.run_job(api, JOB, "pc-wsl")
    path, body = api.results[-1]
    assert path == "/runs/r1/result" and body["passed"] is True and body["exit_code"] == 0
    load = body["load"]
    assert load["peak_slots"] == 2 and load["solo_rerun"] is True and load["first_exit_code"] == 1
    assert load["rerun_reason"] == "slots" and load["load1_max"] == 0.5
    assert load["cpus"] >= 1 and load["slots"] == 2
    assert list(calls[1]) == ["pc-wsl"]   # the rerun ran alone
    assert "first try" in body["log"] and "second try" in body["log"] and "单独再跑一次" in body["log"]
    assert mod._SOLO is False and mod._RUNNING == {}


@pytest.mark.parametrize("code", [1, 2, None])
def test_no_rerun_when_it_ran_alone_or_the_machine_lacks_a_tool(code):
    mod = _agent_module()
    calls = []

    def attempt(api, job):
        calls.append(1)
        return False, code, "red"

    mod._attempt = attempt
    if code != 1:
        mod._enter("other-slot")   # busy machine, but exit 2 / no exit code is an environment problem
    api = _Api()
    mod.run_job(api, JOB, "pc-wsl")
    body = api.results[-1][1]
    assert calls == [1] and body["passed"] is False and "solo_rerun" not in body["load"]


def test_red_on_a_saturated_machine_is_run_again_even_when_alone():
    """Other runners (another runner tool, a build) can fill the machine too: load >= CPUs counts as busy."""
    mod = _agent_module(load1=float(os.cpu_count() or 1) + 1)
    calls = []

    def attempt(api, job):
        calls.append(1)
        return (len(calls) == 2), (0 if len(calls) == 2 else 1), f"try {len(calls)}"

    mod._attempt = attempt
    api = _Api()
    mod.run_job(api, JOB, "pc-wsl")
    body = api.results[-1][1]
    assert calls == [1, 1] and body["passed"] is True
    assert body["load"]["rerun_reason"] == "load" and body["load"]["peak_slots"] == 1
    assert "满负荷" in body["log"]


def test_a_red_run_that_is_red_again_alone_stays_red():
    mod = _agent_module()

    def attempt(api, job):
        if "other-slot" in mod._RUNNING:
            mod._leave("other-slot")
        return False, 1, "really broken"

    mod._attempt = attempt
    mod._enter("other-slot")
    api = _Api()
    mod.run_job(api, JOB, "pc-wsl")
    body = api.results[-1][1]
    assert body["passed"] is False and body["exit_code"] == 1 and body["load"]["solo_rerun"] is True


def test_two_red_runs_under_load_each_get_their_solo_turn_without_deadlock():
    import threading

    mod = _agent_module()
    gate = threading.Barrier(2)
    seen = []

    def attempt(api, job):
        name = threading.current_thread().name
        seen.append((name, len(mod._RUNNING)))
        if sum(1 for n, _ in seen if n == name) == 1:
            gate.wait(timeout=5)   # both first tries overlap
            return False, 1, "red"
        return True, 0, "green"

    mod._attempt = attempt
    apis = [_Api(), _Api()]
    threads = [threading.Thread(target=mod.run_job, args=(apis[i], {**JOB, "run_id": f"r{i}"}, f"pc-wsl-{i}"),
                                name=f"t{i}") for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in threads)
    assert all(a.results[-1][1]["passed"] for a in apis)
    reruns = [n for n, running in seen[2:]]
    assert sorted(reruns) == ["t0", "t1"] and all(running == 1 for _, running in seen[2:])


def test_the_platform_keeps_only_known_load_fields(on, fake_github):  # noqa: F811
    client = on
    client.post(f"{API}/projects", json={"name": "busy"})
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=hdr).json()
    load = {"cpus": 22, "slots": 2, "peak_slots": 2, "load1_start": 1.5, "load1_max": 9.876, "solo_rerun": True,
            "first_exit_code": 1, "first_duration_s": 61.0, "secret": "x", "cpus_extra": [1]}
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json={**GREEN, "load": load})
    with session_scope() as s:
        run = proof.record(s.scalars(select(Project)).first())["runs"][0]
    assert run["load"] == {"cpus": 22, "slots": 2, "peak_slots": 2, "load1_start": 1.5, "load1_max": 9.88,
                           "solo_rerun": True, "first_exit_code": 1, "first_duration_s": 61.0}


# --------------------------------------------------------------------------- 2. stale results

def _github_project(client, tmp_path, monkeypatch, *, conflict=False):
    """A GitHub repository with pull request #7 open (main moved on after it branched off)."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "shared.txt").write_text("base\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "checkout", "-q", "-b", "pr")
    (seed / "pr.txt").write_text("pr\n")
    if conflict:
        (seed / "shared.txt").write_text("from the pull request\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "pr work")
    pr_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "checkout", "-q", "main")
    (seed / "main-fix.txt").write_text("fixed on main\n")
    if conflict:
        (seed / "shared.txt").write_text("from main\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "fix on main")
    bare = tmp_path / "platform.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    _git(seed, "push", "-q", str(bare), f"{pr_sha}:refs/pull/7/head")
    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "AIOps_Centre"))
    pulls = [{"number": 7, "sha": pr_sha}]
    monkeypatch.setattr(github, "open_pulls", lambda o, r: list(pulls))
    pid = client.post(f"{API}/projects", json={"name": "behind", "repo_url": str(bare)}).json()["id"]
    proof.tick()
    return pid, pr_sha, _git(bare, "rev-parse", "main"), pulls, seed, bare


def _claim_ref(client, hdr, ref_prefix):
    for _ in range(4):
        job = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=hdr).json()
        if job["ref"].startswith(ref_prefix):
            return job
        client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=GREEN)
    raise AssertionError("no such run")



def test_a_red_result_of_a_replaced_pull_request_commit_is_stale(on, fake_github, tmp_path, monkeypatch):  # noqa: F811
    client = on
    sent = []
    monkeypatch.setattr("app.services.notify.enabled", lambda *a, **k: True)
    monkeypatch.setattr("app.services.notify.send", lambda msg: sent.append(msg) or True)
    pid, pr_sha, _, pulls, seed, bare = _github_project(client, tmp_path, monkeypatch)
    hdr = _agent(client)
    job = _claim_ref(client, hdr, "pr/")
    # The author pushes a new commit while the old one is still running.
    _git(seed, "checkout", "-q", pr_sha)
    (seed / "pr2.txt").write_text("more\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "more")
    sha2 = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", "-f", str(bare), f"{sha2}:refs/pull/7/head")
    pulls[0]["sha"] = sha2
    proof.tick()
    sent.clear()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=RED)
    runs = {r["sha"]: r for r in _proof(client, pid)["runs"]}
    assert runs[pr_sha]["status"] == "stale" and runs[pr_sha]["superseded_by"] == sha2
    assert runs[sha2]["status"] == "queued"
    assert not [m for m in sent if m.get("event") == "proof.ci_failed"]   # no reminder
    with session_scope() as s:   # not rerun, not counted
        assert proof.rerun_failed(s.get(Project, pid)) == 0
    proof.tick()   # GitHub still gets the truth for that old commit
    assert ("octo", "AIOps_Centre", pr_sha, "failure") in fake_github["statuses"]


def test_a_red_result_of_an_old_default_branch_head_is_stale_and_counts_nowhere(on, fake_github):  # noqa: F811
    client = on
    pid = client.post(f"{API}/projects", json={"name": "oldmain"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=GREEN | {"log": GREEN["log"].replace(
        "smoke=skipped", "smoke=passed")})
    with session_scope() as s:   # main moves on, and that run goes red while the new head waits
        repo = gitrepo.ensure_repo(s.get(Project, pid))
        gitrepo.git(repo, "checkout", "-q", "main")
        (repo / "a.txt").write_text("a")
        gitrepo.git(repo, "add", "a.txt")
        gitrepo.git(repo, "commit", "-q", "-m", "a")
    proof.tick()
    job2 = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    with session_scope() as s:
        repo = gitrepo.repo_path(pid)
        (repo / "b.txt").write_text("b")
        gitrepo.git(repo, "add", "b.txt")
        gitrepo.git(repo, "commit", "-q", "-m", "b")
    client.post(f"{API}/ci/runs/{job2['run_id']}/result", headers=hdr, json=RED)
    view = _proof(client, pid)
    stale = next(r for r in view["runs"] if r["id"] == job2["run_id"])
    assert stale["status"] == "stale" and "fix_task_id" not in stale
    assert "CI 没通过" not in view["missing"]   # the gate looks at the new head, not at the stale red run
    with session_scope() as s:
        assert proof._fix_tasks(s, s.get(Project, pid), with_failed=True) == []


def test_a_late_green_of_an_old_head_does_not_cancel_the_fix_for_the_new_red_head(on, fake_github):  # noqa: F811
    client = on
    client.patch(f"{API}/settings", json={"ci_autofix_rounds": 0})   # the fix task stays a draft
    pid = client.post(f"{API}/projects", json={"name": "lategreen"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    old = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()   # head A starts, slowly
    with session_scope() as s:   # main moves to B, whose run goes red first
        repo = gitrepo.ensure_repo(s.get(Project, pid))
        gitrepo.git(repo, "checkout", "-q", "main")
        (repo / "b.txt").write_text("b")
        gitrepo.git(repo, "add", "b.txt")
        gitrepo.git(repo, "commit", "-q", "-m", "b")
    proof.tick()
    new = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    assert new["run_id"] != old["run_id"]
    client.post(f"{API}/ci/runs/{new['run_id']}/result", headers=hdr, json=RED)
    with session_scope() as s:
        fixes = proof._fix_tasks(s, s.get(Project, pid))
        assert len(fixes) == 1
        fix_id = fixes[0].id
    client.post(f"{API}/ci/runs/{old['run_id']}/result", headers=hdr,
                json=GREEN | {"log": GREEN["log"].replace("smoke=skipped", "smoke=passed")})
    with session_scope() as s:
        project = s.get(Project, pid)
        assert [(t.id, t.state) for t in proof._fix_tasks(s, project)] == [(fix_id, "draft")]   # not cancelled
        late = next(r for r in proof.record(project)["runs"] if r["id"] == old["run_id"])
        assert late["status"] == "passed" and late["superseded_by"] == new["sha"]
