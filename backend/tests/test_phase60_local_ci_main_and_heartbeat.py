"""ADR-168: pull requests and task commits are tested merged with the newest main, and a slot whose agent
stopped sending heartbeats is freed in minutes, not after the run timeout."""

from datetime import timedelta
from pathlib import Path

from app.db import session_scope
from app.models import AppSetting, Project
from app.services import proof
from tests.test_phase55_proof import _agent, _git, _proof, fake_github, on  # noqa: F401 - fixtures
from tests.test_phase59_local_ci_trust import GREEN, _claim_ref, _github_project

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- tested merged with main

def test_a_pull_request_behind_main_is_tested_merged_with_main(on, fake_github, tmp_path, monkeypatch):  # noqa: F811
    client = on
    pid, pr_sha, main_sha, _, _, _ = _github_project(client, tmp_path, monkeypatch)
    hdr = _agent(client)
    job = _claim_ref(client, hdr, "pr/")
    assert job["head_sha"] == pr_sha and job["sha"] != pr_sha and main_sha[:8] in job["note"]
    # The bundle has the merged commit: main's fix and the pull request's work together.
    out = tmp_path / "clone"
    bundle = tmp_path / "run.bundle"
    bundle.write_bytes(client.get(f"{API}/ci/runs/{job['run_id']}/bundle", headers=hdr).content)
    _git(tmp_path, "clone", "-q", str(bundle), str(out))
    _git(out, "checkout", "-q", "--detach", job["sha"])
    assert (out / "main-fix.txt").is_file() and (out / "pr.txt").is_file()
    assert _git(out, "rev-parse", f"{job['sha']}^2") == pr_sha
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=GREEN)
    proof.tick()
    run = next(r for r in _proof(client, pid)["runs"] if r["ref"] == "pr/7")
    assert run["sha"] == pr_sha and run["tested_sha"] == job["sha"] and run["main_sha"] == main_sha
    # The green check goes on the pull request's own head, which is what GitHub shows.
    assert ("octo", "AIOps_Centre", pr_sha, "success") in fake_github["statuses"]


def test_a_conflicting_pull_request_is_tested_as_it_is_and_says_so(on, fake_github, tmp_path, monkeypatch):  # noqa: F811
    client = on
    _, pr_sha, _, _, _, _ = _github_project(client, tmp_path, monkeypatch, conflict=True)
    job = _claim_ref(client, _agent(client), "pr/")
    assert job["sha"] == pr_sha and "冲突" in job["note"]


def test_the_default_branch_and_an_up_to_date_branch_are_tested_as_they_are(on, fake_github, tmp_path,  # noqa: F811
                                                                         monkeypatch):
    client = on
    pid, pr_sha, main_sha, _, _, _ = _github_project(client, tmp_path, monkeypatch)
    hdr = _agent(client)
    main_job = _claim_ref(client, hdr, "main")
    assert main_job["sha"] == main_sha and main_job["note"] == ""
    with session_scope() as s:
        project = s.get(Project, pid)
        run = {"sha": main_sha, "ref": "pr/8"}
        assert proof._with_main(project, run) == (main_sha, main_sha, "")


# --------------------------------------------------------------------------- heartbeat timeout

def test_a_slot_whose_agent_stopped_sending_heartbeats_is_freed_in_minutes(on, fake_github, monkeypatch):  # noqa: F811
    client = on
    pid = client.post(f"{API}/projects", json={"name": "gone"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    real = proof._now
    t0 = real()
    client.post(f"{API}/ci/claim", json={"runner": "pc-wsl-2"}, headers=hdr)
    monkeypatch.setattr(proof, "_now", lambda: t0 + timedelta(minutes=2))
    proof.tick()
    assert _proof(client, pid)["runs"][0]["status"] == "running"   # 2 minutes: still within the heartbeat window
    monkeypatch.setattr(proof, "_now", lambda: t0 + timedelta(minutes=4))
    proof.tick()
    run = _proof(client, pid)["runs"][0]
    assert run["status"] == "queued" and "心跳" in run["requeued_because"]
    # Heartbeats keep a long run alive.
    monkeypatch.setattr(proof, "_now", real)
    job = client.post(f"{API}/ci/claim", json={"runner": "pc-wsl"}, headers=hdr).json()
    assert job["attempt"] == 2
    real_now = proof._now()
    for minute in (2, 4, 6):
        monkeypatch.setattr(proof, "_now", lambda m=minute: real_now + timedelta(minutes=m))
        client.get(f"{API}/ci/ping", params={"runner": "pc-wsl"}, headers=hdr)
        proof.tick()
    assert _proof(client, pid)["runs"][0]["status"] == "running"
    # Silent again: the second lost claim is an environment error, not a third try.
    monkeypatch.setattr(proof, "_now", lambda: real_now + timedelta(minutes=12))
    proof.tick()
    run = _proof(client, pid)["runs"][0]
    assert run["status"] == "error" and "心跳" in run["log_tail"]
    with session_scope() as s:
        assert s.get(AppSetting, proof.AGENTS_KEY) is not None


def test_the_agent_sends_heartbeats_in_once_mode_too():
    text = (ROOT / "scripts" / "ci-agent.py").read_text(encoding="utf-8")
    main = text[text.index("def main()"):text.index("_LOCK = None")]
    assert main.index("target=_heartbeat") < main.index("if args.once:")
