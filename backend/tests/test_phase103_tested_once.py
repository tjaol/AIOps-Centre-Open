"""ADR-256: a commit is tested once on the owner's PC. GitHub Actions (on that PC) runs everything, the local CI agent
only adds the Windows check, and runs everything itself when Actions cannot answer. CI and the safe rebuild keep out
of each other's way."""

import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from app.db import session_scope
from app.models import Project
from app.services import github, proof
from tests.test_phase55_proof import _agent, _git, _proof, fake_github, on  # noqa: F401 - fixtures
from tests.test_phase59_local_ci_trust import _agent_module, _claim_ref, _github_project

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]
CI = ".github/workflows/ci.yml"
WINDOWS_OK = {"passed": True, "exit_code": 0, "log": "AIOPS-CI: windows=passed\n"}
FULL_OK = {"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"}


def _gha(status="completed", conclusion="success", path=CI, event="pull_request"):
    return {"name": "CI", "path": path, "event": event, "status": status, "conclusion": conclusion,
            "html_url": "https://github.com/x/actions/runs/1", "started": conclusion in ("success", "failure")}


@pytest.fixture
def covered(on, fake_github, tmp_path, monkeypatch):  # noqa: F811
    """The platform's repository: main has a workflow that covers scripts/ci.sh, pull request #7 is open."""
    pid, pr, _, pulls, seed, bare = _github_project(on, tmp_path, monkeypatch)
    _commit(seed, bare, "main", {CI: f"name: CI\n{proof.COVERS_MARK}\n"})
    proof.tick()
    return on, pid, pr, pulls, seed, bare


def _commit(seed, bare, start, files, ref="refs/heads/main"):
    _git(seed, "checkout", "-q", start)
    for name, text in files.items():
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text(text)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "x")
    sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", "-f", str(bare), f"{sha}:{ref}")
    return sha


def _run(client, pid, sha):
    return next(r for r in _proof(client, pid)["runs"] if r["sha"] == sha)


def _windows_done(client, prefix="pr/"):
    hdr = _agent(client)
    job = _claim_ref(client, hdr, prefix)
    assert job["only"] == "windows"
    assert client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=WINDOWS_OK).status_code == 200


def _later(monkeypatch, **delta):
    real = proof._now
    monkeypatch.setattr(proof, "_now", lambda: real() + timedelta(**delta))


def test_green_needs_the_windows_check_and_actions(covered, fake_github):  # noqa: F811
    client, pid, pr, *_ = covered
    fake_github["actions"][pr] = [_gha()]
    proof.tick()
    assert _run(client, pid, pr)["status"] == "queued"          # Actions alone is not enough
    fake_github["actions"][pr] = [_gha("in_progress", None)]
    _windows_done(client)
    proof.tick()
    assert _run(client, pid, pr)["status"] == "running"         # nor is the Windows check alone
    assert not [s for s in fake_github["statuses"] if s[2] == pr and s[3] == "success"]
    assert any(sha == pr and "等 GitHub Actions" in text for sha, _, text in fake_github["descriptions"])
    fake_github["actions"][pr] = [_gha()]
    proof.tick()
    run = _run(client, pid, pr)
    assert (run["status"], run["source"], run["smoke"], run["windows"]) == ("passed", "github", "passed", "passed")
    assert [s for s in fake_github["statuses"] if s[2] == pr and s[3] == "success"]


def test_a_red_windows_check_is_red(covered, fake_github):  # noqa: F811
    client, pid, pr, *_ = covered
    fake_github["actions"][pr] = [_gha()]
    hdr = _agent(client)
    job = _claim_ref(client, hdr, "pr/")
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr,
                json={"passed": False, "exit_code": 5, "log": "AIOPS-CI: windows=failed\n"})
    proof.tick()
    assert _run(client, pid, pr)["status"] == "failed"


def test_an_agent_from_before_this_change_still_gives_the_whole_verdict(covered):
    client, pid, pr, *_ = covered
    hdr = _agent(client)
    job = _claim_ref(client, hdr, "pr/")
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=FULL_OK)
    assert _run(client, pid, pr)["status"] == "passed"


def test_red_on_actions_and_green_when_run_again_there(covered, fake_github):  # noqa: F811
    client, pid, pr, *_ = covered
    fake_github["actions"][pr] = [_gha(conclusion="failure")]
    _windows_done(client)
    proof.tick()
    assert _run(client, pid, pr)["status"] == "failed"
    proof.tick()
    assert _run(client, pid, pr)["status"] == "failed"
    fake_github["actions"][pr] = [_gha("in_progress", None)]
    proof.tick()
    assert _run(client, pid, pr)["status"] == "running"
    fake_github["actions"][pr] = [_gha()]
    proof.tick()
    assert _run(client, pid, pr)["status"] == "passed"


@pytest.mark.parametrize(("found", "early", "late"), [
    ([], 9, 11),                                            # Actions never started a run
    ([_gha(conclusion="cancelled")], 9, 11),
    ([_gha("queued", None)], 44, 46),                       # no runner is free or online
    ([_gha("in_progress", None)], 99, 101),
    ([_gha(path=".github/workflows/other.yml")], 9, 11),    # another workflow's green says nothing
])
def test_without_an_answer_the_agent_runs_everything(covered, fake_github, monkeypatch, found, early, late):  # noqa: F811
    client, pid, pr, *_ = covered
    fake_github["actions"][pr] = found
    _windows_done(client)
    with monkeypatch.context() as m:
        _later(m, minutes=early)
        proof.tick()
    assert _run(client, pid, pr)["status"] == "running"
    with monkeypatch.context() as m:
        _later(m, minutes=late)
        proof.tick()
    assert _run(client, pid, pr)["status"] == "queued"
    job = _claim_ref(client, _agent(client), "pr/")
    assert job["only"] == ""
    client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=_agent(client), json=FULL_OK)
    assert _run(client, pid, pr)["status"] == "passed"


def test_a_run_cancelled_by_a_newer_push_is_dropped(covered, fake_github, monkeypatch):  # noqa: F811
    client, pid, pr, pulls, seed, bare = covered
    _windows_done(client)
    pulls[0]["sha"] = _commit(seed, bare, pr, {"more.txt": "x"}, "refs/pull/7/head")
    fake_github["actions"][pr] = [_gha(conclusion="cancelled")]
    proof.tick()
    proof.tick()
    with session_scope() as s:
        old = next(r for r in proof.record(s.get(Project, pid))["runs"] if r["sha"] == pr)
    assert old["status"] == "skipped"


def test_a_red_main_is_confirmed_by_a_full_run_before_a_fix_task(covered, fake_github):  # noqa: F811
    client, pid, _, _, _, bare = covered
    main = _git(bare, "rev-parse", "main")
    fake_github["actions"][main] = [_gha(conclusion="failure", event="push")]
    _windows_done(client, "main")
    proof.tick()
    run = _run(client, pid, main)
    assert run["status"] == "queued" and "fix_task_id" not in run
    job = _claim_ref(client, _agent(client), "main")
    assert job["only"] == ""


@pytest.mark.parametrize("name", ["scripts/ci.sh", ".github/workflows/ci.yml"])
def test_a_change_of_the_tests_own_scripts_runs_everything_locally(covered, name):
    client, _, pr, pulls, seed, bare = covered
    pulls[0]["sha"] = _commit(seed, bare, pr, {name: "changed\n"}, "refs/pull/7/head")
    proof.tick()
    assert _claim_ref(client, _agent(client), "pr/")["only"] == ""


def test_a_pull_request_cannot_declare_itself_covered(on, fake_github, tmp_path, monkeypatch):  # noqa: F811
    _, pr, _, pulls, seed, bare = _github_project(on, tmp_path, monkeypatch)
    pulls[0]["sha"] = _commit(seed, bare, pr, {CI: proof.COVERS_MARK}, "refs/pull/7/head")
    proof.tick()
    assert _claim_ref(on, _agent(on), "pr/")["only"] == ""


def test_rerun_by_a_person_and_the_switch_run_everything(covered, monkeypatch):
    client, pid, pr, *_ = covered
    run = {"sha": pr, "ref": "pr/7"}
    with session_scope() as s:
        project = s.get(Project, pid)
        assert proof.covered_by_actions(project, run) is True
        assert proof.covered_by_actions(project, {**run, "full": True}) is False
        assert proof.covered_by_actions(project, {**run, "ref": "task/3"}) is False   # not on GitHub before its merge
        monkeypatch.setattr(proof.get_settings(), "proof_use_github_actions", False)
        assert proof.covered_by_actions(project, run) is False


# --------------------------------------------------------------------------- the workflow

def _script():
    spec = importlib.util.spec_from_file_location("already_tested", ROOT / "scripts" / "ci-already-tested.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _github_says(*, head_tree="T", merged="2026", runs=1, red="", pulls=True):
    jobs = [{"name": n, "conclusion": "failure" if n == red else "success"}
            for n in ("backend", "frontend", "scripts", "stack")]

    def get(path):
        if path == "/git/commits/main":
            return {"tree": {"sha": "T"}}
        if path == "/git/commits/head":
            return {"tree": {"sha": head_tree}}
        if path == "/commits/main/pulls":
            return [{"number": 1, "merged_at": merged, "head": {"sha": "head"}}] if pulls else []
        if path.startswith("/actions/workflows/ci.yml/runs?head_sha=head"):
            return {"workflow_runs": [{"id": 5, "html_url": "u"}] * runs}
        assert path.startswith("/actions/runs/5/jobs")
        return {"jobs": jobs}
    return get


def test_main_is_not_tested_again_only_when_the_same_files_passed():
    mod = _script()
    assert mod.already_tested("main", _github_says())[0] is True
    for case in ({"head_tree": "other"}, {"merged": None}, {"runs": 0}, {"red": "stack"}, {"pulls": False}):
        assert mod.already_tested("main", _github_says(**case))[0] is False, case


def test_when_github_does_not_answer_everything_runs(monkeypatch, tmp_path):
    mod = _script()
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_SHA", "main")
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert mod.main() == 0 and out.read_text() == "same=false\n"


def test_the_workflow_covers_ci_sh_and_every_job_can_be_skipped_only_by_the_same_files():
    text = (ROOT / CI).read_text(encoding="utf-8")
    assert proof.COVERS_MARK in text
    jobs = yaml.safe_load(text)["jobs"]
    assert set(jobs) == {"tested"} | _script().NEEDED
    for name in _script().NEEDED:
        needs = jobs[name]["needs"]
        assert "tested" in ([needs] if isinstance(needs, str) else needs)
        assert jobs[name]["if"] == "${{ !cancelled() && needs.tested.outputs.same != 'true' }}"
    ci_sh = (ROOT / "scripts" / "ci.sh").read_text(encoding="utf-8")
    both = ("bash32-lint.py", "work-brief.py --self-test", "pytest", "ruff check", "mypy", "gen:api", "npm test")
    for step in both:
        assert step in ci_sh and step in text, step
    # The page is type-checked and bundled where the stack job builds its image, not a second time (ADR-260).
    assert "npm run build" in ci_sh
    dockerfile = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert "RUN npm run typecheck" in dockerfile and "COPY --from=typecheck" in dockerfile
    scripts = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))["scripts"]
    assert scripts["build"] == f"{scripts['typecheck']} && vite build" and "RUN npx vite build" in dockerfile
    assert "drill.sh" in text and "first-run.sh" in text   # what scripts/ci-stack.sh does


# --------------------------------------------------------------------------- CI and the rebuild

def _upgrader(client):
    from app.services import upgrade
    with session_scope() as s:
        return {"Authorization": f"Bearer {upgrade.token(s)}"}


def test_the_rebuild_sees_running_tests_and_none_start_during_it(covered, monkeypatch):
    client, *_ = covered
    hdr, up = _agent(client), _upgrader(client)
    monkeypatch.setattr(github, "self_hosted_busy", lambda o, r: [])
    assert client.post(f"{API}/upgrader/ci-busy").status_code == 401
    assert client.post(f"{API}/upgrader/ci-busy", headers=up).json() == {"busy": False, "running": []}
    job = client.post(f"{API}/ci/claim", json={}, headers=hdr).json()
    monkeypatch.setattr(github, "self_hosted_busy", lambda o, r: ["PR title"])
    texts = [i["text"] for i in client.post(f"{API}/upgrader/ci-busy", headers=up).json()["running"]]
    assert len(texts) == 2 and "本机 CI" in texts[0] and "PR title" in texts[1]
    client.post(f"{API}/upgrader/drain", json={"on": True}, headers=up)
    assert client.post(f"{API}/ci/claim", json={}, headers=hdr).status_code == 204
    assert client.post(f"{API}/ci/runs/{job['run_id']}/result", headers=hdr, json=FULL_OK).status_code == 200
    client.post(f"{API}/upgrader/drain", json={"on": False}, headers=up)
    assert client.post(f"{API}/ci/claim", json={}, headers=hdr).status_code == 200


def test_which_actions_runs_load_this_pc(monkeypatch):
    here, cloud = ["self-hosted", "linux"], ["ubuntu-latest"]
    runs = {"in_progress": [{"id": 1, "display_title": "working"}, {"id": 2, "display_title": "in the cloud"}],
            "queued": [{"id": 3, "display_title": "between jobs"}, {"id": 4, "display_title": "no runner"}]}
    jobs = {1: [{"labels": here, "status": "in_progress"}], 2: [{"labels": cloud, "status": "in_progress"}],
            3: [{"labels": here, "status": "completed", "steps": [1]}, {"labels": here, "status": "queued"}],
            4: [{"labels": here, "status": "queued"}]}

    def request(method, path, body=None):
        if path.endswith("/jobs"):
            return 200, {"jobs": jobs[int(path.split("/")[-2])]}
        return 200, {"workflow_runs": runs["in_progress" if "status=in_progress" in path else "queued"]}

    monkeypatch.setattr(github, "_request", request)
    assert github.self_hosted_busy("o", "r") == ["working", "between jobs"]


# --------------------------------------------------------------------------- the agent

def test_the_agent_does_only_the_windows_check_when_told(tmp_path):
    seed = tmp_path / "seed"
    (seed / "scripts").mkdir(parents=True)
    _git(seed, "init", "-q", "-b", "main")
    (seed / "scripts" / "ci.sh").write_text("echo ran-everything; exit 1\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "x")
    _git(seed, "bundle", "create", str(tmp_path / "b"), "main")
    mod = _agent_module()

    class Api:
        def call(self, *a):
            return 200, (tmp_path / "b").read_bytes()

    job = {"run_id": "r", "sha": _git(seed, "rev-parse", "HEAD"), "only": "windows"}
    for status, want in (("passed", (True, 0)), ("skipped", (True, 0)), ("failed", (False, 5))):
        mod._windows_smoke = lambda src, job, status=status: (status, 0, "")
        passed, code, out = mod._attempt(Api(), job)
        assert (passed, code) == want and out.endswith(f"AIOPS-CI: windows={status}") and "ran-everything" not in out
    assert "ran-everything" in mod._attempt(Api(), {**job, "only": ""})[2]


def test_a_result_survives_a_platform_restart():
    mod = _agent_module()
    answers = [ConnectionError("down"), (502, b""), (200, b"{}")]

    class Api:
        def call(self, *a):
            got = answers.pop(0)
            if isinstance(got, Exception):
                raise got
            return got

    assert mod._deliver(Api(), "/x", {}, pause=0) == (200, b"{}") and answers == []


def test_the_agent_restarts_itself_only_for_a_whole_new_version(tmp_path):
    mod = _agent_module()
    mod._SOURCE = tmp_path / "agent.py"
    mod._SOURCE.write_text("a = 1\n")
    old = mod._SOURCE.read_bytes()
    assert mod._new_version(old) is False
    mod._SOURCE.write_text("a = (\n")       # half written
    assert mod._new_version(old) is False
    mod._SOURCE.write_text("a = 2\n")
    assert mod._new_version(old) is True
    mod._RELOAD = True
    assert mod._loop(None, "pc", 1) == 0    # takes nothing new
