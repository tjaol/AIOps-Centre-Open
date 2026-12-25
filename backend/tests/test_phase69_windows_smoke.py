"""ADR-187: after scripts/ci.sh passes, the local CI agent runs the project's scripts/smoke-windows.ps1 on Windows
itself (a clean copy in %TEMP%, Windows PowerShell, no console input). A failure keeps the commit red with the
Windows output, and the task card says in Chinese that the real Windows check failed. Here Windows is played by
PowerShell 7 (pwsh) behind fake powershell.exe / wslpath commands."""

import importlib.util
import json
import os
import shutil

import pytest

from app.adapters.prompts import DEVELOPER_DELIVERY, REVIEWER_DELIVERY
from app.db import session_scope
from app.models import Task
from app.services import gitrepo, proof
from tests.test_phase55_proof import ROOT, _agent, _git, _proof, fake_github, on  # noqa: F401

API = "/api/v1"
pytestmark = pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell (pwsh) is not installed")


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """powershell.exe and wslpath on PATH, standing in for Windows."""
    bin_ = tmp_path / "winbin"
    bin_.mkdir()
    temp = tmp_path / "wintemp"
    temp.mkdir()
    (bin_ / "powershell.exe").write_text(
        "#!/bin/bash\n"
        f'if [[ "$*" == *GetTempPath* ]]; then echo "{temp}"; exit 0; fi\n'
        'args=(); for a in "$@"; do args+=("${a//\\\\//}"); done\n'
        'exec pwsh "${args[@]}"\n')
    (bin_ / "wslpath").write_text('#!/bin/bash\necho "$2"\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    return temp


def _run_agent(client, pid, smoke_windows):
    proof.tick()
    repo = gitrepo.repo_path(pid)
    _git(repo, "checkout", "-q", "main")
    (repo / "scripts" / "test.sh").write_text("echo tests ok\n")
    (repo / "scripts" / "smoke.sh").write_text("echo smoke ok\n")
    if smoke_windows is not None:
        (repo / "scripts" / "smoke-windows.ps1").write_text(smoke_windows)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "smoke")
    proof.tick()
    spec = importlib.util.spec_from_file_location("ci_agent_win", ROOT / "scripts" / "ci-agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    hdr = _agent(client)

    class TestApi:
        via_windows = False

        def call(self, method, path, body=None):
            r = client.request(method, f"{API}/ci{path}", json=body, headers=hdr)
            return r.status_code, r.content

    api = TestApi()
    job = json.loads(api.call("POST", "/claim", {"runner": "t"})[1])
    os.environ.pop("AIOPS_CI", None)
    mod.run_job(api, job, "test-wsl")
    return _proof(client, pid)["runs"][0]


def test_a_passing_windows_check_keeps_the_commit_green(on, fake_github, windows):  # noqa: F811
    pid = on.post(f"{API}/projects", json={"name": "winok"}).json()["id"]
    run = _run_agent(on, pid, "Set-Location (Join-Path $PSScriptRoot '..')\n"
                              "if (-not (Test-Path scripts/smoke.sh)) { exit 3 }\nWrite-Host 'windows ok'\nexit 0\n")
    assert run["status"] == "passed", run["log_tail"]
    assert run["windows"] == "passed" and "windows ok" in run["log_tail"]
    assert list(windows.iterdir()) == []          # the clean copy on the Windows disk is removed


def test_a_failing_windows_check_turns_it_red_and_says_so_in_chinese(on, fake_github, windows):  # noqa: F811
    pid = on.post(f"{API}/projects", json={"name": "winbad"}).json()["id"]
    run = _run_agent(on, pid, "Write-Host 'start.ps1 failed to parse'\nexit 1\n")
    assert run["status"] == "failed" and run["exit_code"] == 5 and run["windows"] == "failed"
    assert "start.ps1 failed to parse" in run["log_tail"]
    # the task card of a task held back by this run
    tid = on.post(f"{API}/tasks", json={"project_id": pid, "title": "t"}).json()["id"]
    with session_scope() as s:
        task = s.get(Task, tid)
        task.state, task.state_reason = "blocked", "local CI failed"
        task.metadata_json = {**task.metadata_json, "last_failure_kind": "local_ci_failed",
                              "local_ci_log": run["log_tail"][-4000:]}
    ex = on.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["headline"] == "在你电脑的 Windows 上实机验收没通过" and "PowerShell 5.1" in ex["cause"]


def test_no_windows_script_means_no_windows_check(on, fake_github, windows):  # noqa: F811
    pid = on.post(f"{API}/projects", json={"name": "nowin"}).json()["id"]
    run = _run_agent(on, pid, None)
    assert run["status"] == "passed" and run["windows"] == "none"


def test_agents_are_told_who_checks_windows():
    assert "scripts/smoke-windows.ps1" in DEVELOPER_DELIVERY and "5.1" in DEVELOPER_DELIVERY
    assert "moving the goalposts" in REVIEWER_DELIVERY and "smoke-windows.ps1" in REVIEWER_DELIVERY
