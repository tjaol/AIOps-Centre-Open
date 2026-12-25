"""Version 54: deliveries that work on the owner's machine, not only in the test sandbox (ADR-153)."""

import subprocess

from sqlalchemy import select

from app.adapters.prompts import developer_prompt, planner_prompt, reviewer_prompt
from app.db import session_scope
from app.models import AgentRun, Approval, Lesson, RunArtifact, Task, TaskRetro
from app.services import approval_policy, delivery
from tests.conftest import drain

API = "/api/v1"

PILOT_DIFF = """diff --git a/docs/pilot-report.md b/docs/pilot-report.md
--- /dev/null
+++ b/docs/pilot-report.md
@@ -0,0 +1,3 @@
+# 试点报告
+> **状态:未执行真实联调(NOT EXECUTED)。**
+| doctor 输出 | 未执行 | — |
diff --git a/app/x.py b/app/x.py
--- a/app/x.py
+++ b/app/x.py
@@ -1 +1,2 @@
+STATUS = "未执行"  # code is not documentation: not flagged
"""


def _repo(tmp_path, smoke: str | None):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "app.py").write_text("print('hi')\n")
    if smoke is not None:
        (wt / "scripts").mkdir()
        (wt / "scripts" / "smoke.sh").write_text(smoke)
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=wt, check=True)
    return wt


def test_unverified_lines_only_in_documents():
    found = delivery.unverified_lines(PILOT_DIFF)
    assert [f["file"] for f in found] == ["docs/pilot-report.md", "docs/pilot-report.md"]
    assert "NOT EXECUTED" in found[0]["text"]
    assert delivery.unverified_lines("+++ b/README.md\n+All steps were executed on the target machine.\n") == []


def test_smoke_command_detection(tmp_path):
    assert delivery.smoke_command({}, tmp_path) is None
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "smoke.sh").write_text("true\n")
    assert delivery.smoke_command({}, tmp_path) == ["bash", "scripts/smoke.sh"]
    assert delivery.smoke_command({"smoke_command": ["make", "smoke"]}, tmp_path) == ["make", "smoke"]


def test_smoke_runs_from_a_clean_copy_without_a_terminal(tmp_path):
    script = ("set -e\n"
              "test ! -e leftover.txt   # untracked files from earlier steps are not there\n"
              "test ! -t 0              # no terminal: prompts would fail here too\n"
              "test \"$CI\" = 1\n"
              "python3 app.py\n")
    wt = _repo(tmp_path, script)
    (wt / "leftover.txt").write_text("from an earlier step")
    r = delivery.run_smoke(wt, ["bash", "scripts/smoke.sh"])
    assert r.passed, r.output
    assert "hi" in r.output and "clean copy" in r.output


def test_failed_smoke_fails_the_checks(tmp_path):
    wt = _repo(tmp_path, "echo 'python3 -m venv: ensurepip is not available' >&2\nexit 1\n")
    from app.services.testing import TestResult

    tests = TestResult(["pytest"], True, 0, "3 passed", 1.0, False)
    r = delivery.run_checks(wt, tests, delivery.smoke_command({}, wt))
    assert not r.passed and r.exit_code == 1
    assert "3 passed" in r.output and "does not install or start from scratch" in r.output
    assert "ensurepip" in r.output
    # Failing tests: nothing to start, the smoke run is skipped.
    failing = TestResult(["pytest"], False, 1, "1 failed", 1.0, False)
    assert delivery.run_checks(wt, failing, ["bash", "scripts/smoke.sh"]) is failing


def test_prompts_carry_target_env_and_delivery_rules():
    snap = {"id": 1, "title": "t", "acceptance_criteria": [], "target_env": "Windows 11 + WSL2", "delivery_rules": True}
    dev = developer_prompt("x", {"task": snap})
    assert "Windows 11 + WSL2" in dev and "scripts/smoke.sh" in dev and "wired" in dev
    rev = reviewer_prompt("x", {"task": snap, "diff": ""})
    assert "Over-conservatism" in rev and "new user" in rev
    assert "从零安装并端到端跑通" in planner_prompt("x", {"task": snap})
    plain = {"id": 1, "title": "t", "acceptance_criteria": []}
    assert "Delivery rules" not in developer_prompt("x", {"task": plain})
    assert "Delivery checks" not in reviewer_prompt("x", {"task": plain, "diff": ""})
    # Document tasks have no install path.
    assert "Delivery rules" not in developer_prompt("x", {"task": {**snap, "kind": "document"}})


def test_settings_and_project_fields(client, project):
    r = client.patch(f"{API}/settings", json={"default_target_env": "  Ubuntu 24.04   desktop, normal user "})
    assert r.status_code == 200
    assert r.json()["editable"]["default_target_env"]["value"] == "Ubuntu 24.04 desktop, normal user"
    assert client.patch(f"{API}/settings", json={"default_target_env": ""}).status_code == 422
    on = client.patch(f"{API}/settings", json={"delivery_gate": True}).json()
    assert on["editable"]["delivery_gate"]["value"] is True
    ok = client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {
        "target_env": "Windows 11 + WSL2, no admin", "smoke_command": ["bash", "scripts/smoke.sh"]}})
    assert ok.status_code == 200, ok.text
    bad = client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {"smoke_command": "bash x"}})
    assert bad.status_code == 422


def test_task_snapshot_tells_the_target_env(client, project):
    from app.workflows.common import _task_snapshot

    client.patch(f"{API}/projects/{project['id']}",
                 json={"settings_json": {"target_env": "Windows 11 + WSL2, no admin"}})
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    with session_scope() as s:
        assert "target_env" not in _task_snapshot(s.get(Task, tid))   # gate off: unchanged prompts
    client.patch(f"{API}/settings", json={"delivery_gate": True})
    with session_scope() as s:
        snap = _task_snapshot(s.get(Task, tid))
        assert snap["target_env"] == "Windows 11 + WSL2, no admin" and snap["delivery_rules"] is True


def test_failed_smoke_sends_the_task_back(client, project):
    client.patch(f"{API}/settings", json={"delivery_gate": True})
    client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {
        "smoke_command": ["sh", "-c", "echo 'first step failed: python3-venv missing' >&2; exit 3"]}})
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "t", "acceptance_criteria": ["x"],
        "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
        "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    with session_scope() as s:
        run = s.scalar(select(AgentRun).where(AgentRun.task_id == tid, AgentRun.role == "developer"))
        assert run.tests_passed is False
        report = s.scalar(select(RunArtifact).where(RunArtifact.run_id == run.id, RunArtifact.kind == "test_report"))
        assert "delivery smoke" in report.content and "python3-venv missing" in report.content


def test_unverified_delivery_is_major_and_caps_the_score(client, project):
    client.patch(f"{API}/settings", json={"delivery_gate": True, "approval_policy": "major_only"})
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    with session_scope() as s:
        task = s.get(Task, tid)
        verdict = approval_policy.judge(s, "final", task, diff_text=PILOT_DIFF)
        assert verdict.major and any("未真实执行" in r for r in verdict.reasons)
        clean = approval_policy.judge(s, "final", task, diff_text="+++ b/README.md\n+ok\n")
        assert not any("未真实执行" in r for r in clean.reasons)

    client.patch(f"{API}/settings", json={"approval_policy": "all"})   # a person approves the next one
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "t2", "acceptance_criteria": ["x"],
        "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
        "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    with session_scope() as s:
        appr = s.scalar(select(Approval).where(Approval.task_id == tid, Approval.category == "final"))
        assert appr is not None and appr.snapshot["unverified"] == []
        # As if the change had said it never ran for real.
        appr.snapshot = {**appr.snapshot, "unverified": [{"file": "docs/pilot-report.md", "text": "NOT EXECUTED"}]}
    appr_json = client.get(f"{API}/approvals", params={"task_id": tid, "status": "pending"}).json()[0]
    client.post(f"{API}/approvals/{appr_json['id']}/approve", json={"target_hash": appr_json["target_hash"]})
    drain()
    with session_scope() as s:
        retro = s.scalar(select(TaskRetro).where(TaskRetro.task_id == tid))
        assert retro.score <= 60 and any("未真实执行" in x for x in retro.shortfalls)


def test_delivery_lessons_are_seeded_once(client):
    with session_scope() as s:
        assert delivery.seed_lessons(s) == 0   # gate off in tests
    client.patch(f"{API}/settings", json={"delivery_gate": True})
    with session_scope() as s:
        assert delivery.seed_lessons(s) == len(delivery.DELIVERY_LESSONS)
    with session_scope() as s:
        rows = list(s.scalars(select(Lesson).where(Lesson.project_id.is_(None))))
        assert len(rows) == len(delivery.DELIVERY_LESSONS) and {r.origin for r in rows} == {"manual"}
        rows[0].status = "off"
    with session_scope() as s:
        assert delivery.seed_lessons(s) == 0
        assert s.scalar(select(Lesson).where(Lesson.status == "off")) is not None   # stays off
