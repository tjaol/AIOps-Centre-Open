"""Developer, tester and fixer jobs: the agent writes code in its worktree, the platform runs the tests."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import (
    AgentInstance,
    AgentRun,
    Job,
    Project,
    ReviewFinding,
    RunArtifact,
    Task,
)
from app.services import delivery, gitrepo, kickoff, midway, runtime_settings, task_machines, videos
from app.services.assignment import active_assignment, capacity_block, rebalance
from app.services.events import append_event
from app.services.redact import redact_text
from app.services.task_state import transition
from app.services.testing import check_deliverable, deliverable_dir, run_tests
from app.workers import queue
from app.workflows.agent_run import _fail_run, _run_adapter
from app.workflows.common import (
    Deferred,
    RepoNeeded,
    _is_document,
    _now,
    _remember_resume,
    _store_artifact,
    _task_snapshot,
    _usage_blocked,
    end_without_change,
    latest_dev_run,
    nothing_new,
    supersede_pending,
    swap_if_capped,
    with_repo,
)
from app.workflows.deliver import _pr_delivery

log = logging.getLogger(__name__)


def execute_develop(job: Job) -> None:
    with_repo(lambda ready: _develop(job, repo_ready=ready))


def _develop(job: Job, *, repo_ready: bool) -> None:
    payload = job.payload
    cycle = int(payload["cycle"])
    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        assert task is not None
        if task.state in ("cancelled", "completed", "paused"):
            log.info("skip develop job %s: task %s is %s", job.id, task.id, task.state)
            if task.state == "paused" and "paused_resume" not in task.metadata_json:
                _remember_resume(s, task, "develop", payload)
            return
        if task.state not in ("queued", "rework", "running", "awaiting_tool_approval"):
            log.warning("develop job %s: unexpected task state %s", job.id, task.state)
            return
        dev_a = active_assignment(s, task.id, "developer")
        if dev_a is None:
            raise RuntimeError("no developer assigned")
        agent = s.get(AgentInstance, dev_a.agent_instance_id)
        assert agent is not None
        if task.state != "awaiting_tool_approval":
            agent = rebalance(s, task, "developer", agent, first_step=latest_dev_run(s, task.id) is None)
            agent = swap_if_capped(s, task, "developer", agent)   # ADR-210
            dev_a = active_assignment(s, task.id, "developer") or dev_a
        busy = capacity_block(s, agent, task.project_id)
        if busy:
            raise Deferred(3, busy)
        video_wait = videos.task_wait(task)   # ADR-209: read the linked video first
        if video_wait:
            raise Deferred(videos.WAIT_POLL_SECONDS, video_wait)
        if task.state != "awaiting_tool_approval" and _usage_blocked(s, task, agent, "developer", payload):
            return
        project = s.get(Project, task.project_id)
        assert project is not None
        prev = None if payload.get("fresh") else latest_dev_run(s, task.id)
        if not repo_ready:
            s.expunge(project)
            raise RepoNeeded(project, sync=prev is None and _pr_delivery(project))
        meta = dict(task.metadata_json)
        if prev is not None:
            base_sha = prev.commit_sha
        else:
            base_sha = gitrepo.head_sha(gitrepo.repo_path(project.id), project.default_branch)
            meta["base_sha"] = base_sha  # task-level base: reviewers see the full cumulative diff
        # ADR-224: a task delivered from a chat starts from the commit the chat agent already wrote; its first
        # run only tests it (and the review / approval follow as usual). Later runs fix review findings.
        chat_commit = str(meta.get("chat_commit") or "") if latest_dev_run(s, task.id) is None else ""
        if chat_commit:
            base_sha = str(meta.get("chat_base") or base_sha)
            meta["base_sha"] = base_sha
        meta.pop("last_failure_kind", None)
        task.metadata_json = meta
        task.review_cycle = cycle
        supersede_pending(s, task, "new development run started")

        run = AgentRun(
            task_id=task.id, job_id=job.id, attempt=job.attempts, assignment_id=dev_a.id,
            agent_instance_id=agent.id, provider_id=agent.provider_id, role="developer", cycle=cycle,
            status="running", base_commit_sha=base_sha, last_heartbeat_at=_now(),
        )
        s.add(run)
        s.flush()
        run.branch = f"agents/task-{task.id}/run-{run.id}"
        if task.state != "running":
            transition(s, task, "running", reason=f"developer {agent.id} cycle {cycle}")
        append_event(
            s, task, "run.started",
            {"role": "developer", "agent_id": agent.id, "cycle": cycle, "attempt": job.attempts,
             "branch": run.branch, "base_commit_sha": base_sha},
            run_id=run.id, provider=agent.provider_id, actor_role="developer",
        )
        run_id, task_id = run.id, task.id
        findings = []
        if payload.get("review_id"):
            findings = [
                {"severity": f.severity, "file": f.file, "line": f.line, "summary": f.summary,
                 "suggestion": f.suggestion}
                for f in s.scalars(select(ReviewFinding).where(ReviewFinding.review_id == payload["review_id"]))
            ]
        findings += payload.get("human_feedback") or []
        # ADR-184: the reviewer of this round checks exactly these items first (it used to be told to check
        # "the findings of earlier rounds" without being given them, so every round found new things).
        task.metadata_json = {**task.metadata_json,
                              "round_findings": {"run_id": run.id, "cycle": cycle, "items": findings[:40]}}
        said = list(task.metadata_json.get(midway.WORDS) or [])
        midway.run_starts(s, task, run.id)   # ADR-266: every word of the owner's so far is in this prompt
        context = {
            "task": _task_snapshot(task, "develop"), "cycle": cycle, "findings": findings,
            "preview": midway.previews_on(s),
            "scenario": task.metadata_json.get("mock_scenario", "reject_once"),
            # ADR-027. Claude Code's sandbox applies it; Codex has no per-domain filter and stays offline.
            "network_allowlist": runtime_settings.get(s, "agent_network_allowlist"),
        }
        test_command = project.settings_json.get("test_command")
        smoke_settings = dict(project.settings_json) if delivery.gate_on(s) else None   # ADR-153
        s.expunge(agent)
        s.expunge(project)

    wt = gitrepo.create_worktree(project, run_id, f"agents/task-{task_id}/run-{run_id}", chat_commit or base_sha)
    kickoff.place(project.id, wt)   # ADR-125, excluded from commits
    midway.place(said, str(wt))
    with session_scope() as s:
        wt_run = s.get(AgentRun, run_id)
        assert wt_run is not None
        wt_run.worktree_path = str(wt)

    if context["task"].get("kind") == "document":
        instructions = (
            "You are the AUTHOR for this non-code task. Write the deliverable as Markdown (or other text) files "
            f"under {deliverable_dir(task_id)}/ in the given workspace; do not change any other file. You may "
            "read the repository for context. Address every review finding listed in context.findings."
        )
    else:
        instructions = (
            "You are the DEVELOPER for this task. Implement it in the given workspace and keep tests green. "
            "Address every review finding listed in context.findings."
        )
    if not chat_commit:
        outcome = _run_adapter(agent, run_id, task_id, "developer", str(wt), instructions, context)
        if outcome.status != "succeeded":
            _fail_run(task_id, run_id, outcome, "develop", resume=("develop", payload))
            gitrepo.remove_worktree(project.id, wt)
            return

    view = midway.final(str(wt))
    commit = gitrepo.commit_all(wt, f"task {task_id} cycle {cycle} by {agent.id} (run {run_id})")
    commit_sha = commit or gitrepo.head_sha(wt)
    with session_scope() as s:
        task = s.get(Task, task_id)
        assert task is not None
        append_event(s, task, "run.commit", {"commit_sha": commit_sha, "changed": commit is not None},
                     run_id=run_id, provider=agent.provider_id, actor_role="developer")
        append_event(s, task, "run.tests_started", {"command": test_command or "default"},
                     run_id=run_id, provider=agent.provider_id, actor_role="developer")

    if context["task"].get("kind") == "document":
        result = check_deliverable(wt, task_id, base_sha)
    else:
        result = run_tests(wt, test_command)
        if smoke_settings is not None:   # ADR-153: does it install and start from scratch?
            result = delivery.run_checks(wt, result, delivery.smoke_command(smoke_settings, wt))

    with session_scope() as s:
        task = s.get(Task, task_id, with_for_update=True)
        done_run = s.get(AgentRun, run_id)
        assert task is not None and done_run is not None
        run = done_run
        task_base = task.metadata_json.get("base_sha", base_sha)
        diff_text = gitrepo.diff(project.id, task_base, commit_sha)
        _store_artifact(s, run_id, "diff", f"{task_base[:10]}..{commit_sha[:10]}.diff", diff_text)
        _store_artifact(s, run_id, "test_report", "tests.txt",
                        f"$ {' '.join(result.command)}\nexit={result.exit_code} "
                        f"passed={result.passed} duration={result.duration_s}s\n\n{result.output}")
        run.commit_sha = commit_sha
        run.tests_passed = result.passed
        run.status = "succeeded"
        run.finished_at = _now()
        append_event(s, task, "run.tests_finished",
                     {"passed": result.passed, "exit_code": result.exit_code, "duration_s": result.duration_s},
                     run_id=run_id, provider=agent.provider_id, actor_role="developer")
        append_event(s, task, "run.finished", {"status": "succeeded", "commit_sha": commit_sha},
                     run_id=run_id, provider=agent.provider_id, actor_role="developer")
        midway.run_done(s, task, run_id)
        if view:   # ADR-266: how the result looks, for the card at the end
            task.metadata_json = {**task.metadata_json, "result_view": view}
        if task.state == "cancelled":
            return
        if task.state == "paused":
            # The development step finished; resume continues with its review.
            _remember_resume(s, task, "review", {"developer_run_id": run_id, "cycle": cycle})
            gitrepo.remove_worktree(project.id, wt)
            return
        if midway.another_round(s, task, after=f"run{run_id}", cycle=cycle):
            gitrepo.remove_worktree(project.id, wt)
            return
        # ADR-204: a task that runs on machines always gets there (a run-only task changes no code; its run
        # report becomes the change)
        empty = "" if context["task"].get("kind") == "document" or task_machines.wanted(task) \
            else nothing_new(project, task_base, commit_sha)
        if empty:   # ADR-165: nothing to review, approve or merge; never recorded as delivered
            end_without_change(s, task, project, commit_sha, empty, stage="develop")
            gitrepo.remove_worktree(project.id, wt)
            return
        _advance_after_code(s, task, project, run_id, commit_sha, cycle, result.passed, done=[])
    # The branch keeps the commit; the worktree checkout is no longer needed.
    gitrepo.remove_worktree(project.id, wt)


# --------------------------------------------------------------------------- tester / fixer (ADR-034)


def assist_enabled(task: Task, project: Project, role: str) -> bool:
    """Optional extra stages, off by default: per task (metadata) or per project (settings)."""
    if _is_document(task):
        return False  # tester / fixer are about code (ADR-036)
    value = task.metadata_json.get(role)
    if value is None:
        value = project.settings_json.get(role, False)
    return bool(value)


def _advance_after_code(s: Session, task: Task, project: Project, run_id: int, commit_sha: str, cycle: int,
                        tests_passed: bool, *, done: list[str]) -> None:
    """After a run that produced a commit: a fixer when tests fail, a tester when they pass, then review."""
    for role, wanted in (("fixer", not tests_passed), ("tester", tests_passed)):
        if wanted and role not in done and assist_enabled(task, project, role):
            append_event(s, task, "task.assist_requested", {"role": role, "base_run_id": run_id, "cycle": cycle})
            queue.enqueue(s, kind="assist", task_id=task.id, dedupe_key=f"assist:{role}:{run_id}",
                          payload={"role": role, "base_run_id": run_id, "cycle": cycle, "done": [*done, role]})
            return
    if midway.another_round(s, task, after=f"run{run_id}", cycle=cycle):
        return   # ADR-266: the owner said something the last run did not see
    if task_machines.begin(s, task, run_id=run_id, commit_sha=commit_sha, cycle=cycle):
        return   # ADR-204: it runs on its machines first; the hub queues the review when they are done
    transition(s, task, "reviewing", reason=f"independent review of {commit_sha[:10]}")
    queue.enqueue(s, kind="review", task_id=task.id, dedupe_key=f"review:{run_id}",
                  payload={"developer_run_id": run_id, "cycle": cycle})


def choose_assistant(s: Session, task: Task, role: str) -> AgentInstance | None:
    """Anyone with the capability except the reviewer's provider, so the reviewer still reviews work
    that is not its own (spec §4.2(1)). Prefer someone other than the developer; least loaded first."""
    rev_a = active_assignment(s, task.id, "reviewer")
    dev_a = active_assignment(s, task.id, "developer")
    reviewer = s.get(AgentInstance, rev_a.agent_instance_id) if rev_a else None
    capability = {"tester": "test", "fixer": "fix"}[role]
    candidates = [a for a in s.scalars(select(AgentInstance).where(AgentInstance.enabled).order_by(AgentInstance.id))
                  if capability in (a.capabilities or []) and a.health != "unhealthy"
                  and (reviewer is None or a.provider_id != reviewer.provider_id)]
    if not candidates:
        return None
    candidates.sort(key=lambda a: (dev_a is not None and a.id == dev_a.agent_instance_id, a.id))
    return candidates[0]


TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$|\.(test|spec)\.[jt]sx?$")


def _non_test_changes(wt: Path | str, base_sha: str) -> list[str]:
    changed = gitrepo.git_paths(wt, "diff", "--name-only", "-z", f"{base_sha}..HEAD")
    return [f for f in changed if not TEST_PATH.search(f)]


ASSIST_INSTRUCTIONS = {
    "tester": ("You are the TESTER for this task, working on top of the developer's commit. Write additional "
               "tests for the acceptance criteria and edge cases the existing tests miss. Change ONLY test files "
               "(tests/, test_*.py, *_test.py, *.test.ts, *.spec.ts); do not change the implementation. If you "
               "find a bug, leave a failing test that shows it."),
    "fixer": ("You are the FIXER for this task. The platform's tests fail on the developer's commit; their "
              "output is in context.test_result. Make the smallest change that makes them pass without "
              "weakening or deleting tests, and keep the acceptance criteria."),
}


def execute_assist(job: Job) -> None:
    payload = dict(job.payload)
    role = str(payload["role"])
    base_run_id = int(payload["base_run_id"])
    cycle = int(payload["cycle"])
    done = list(payload.get("done") or [role])
    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        assert task is not None
        if task.state == "paused":
            if "paused_resume" not in task.metadata_json:
                _remember_resume(s, task, "assist", payload)
            return
        if task.state not in ("queued", "running"):
            log.info("skip assist job %s: task %s is %s", job.id, task.id, task.state)
            return
        if task.state == "queued":
            transition(s, task, "running", reason=f"resume {role}")
        base = s.get(AgentRun, base_run_id)
        project = s.get(Project, task.project_id)
        assert base is not None and project is not None and base.commit_sha
        agent = choose_assistant(s, task, role)
        if agent is None:
            append_event(s, task, "task.assist_skipped", {"role": role, "reason": "no eligible agent"})
            _advance_after_code(s, task, project, base_run_id, base.commit_sha, cycle, bool(base.tests_passed),
                                done=done)
            return
        busy = capacity_block(s, agent, task.project_id)
        if busy:
            raise Deferred(3, busy)
        if _usage_blocked(s, task, agent, role, payload):
            return
        report = s.scalar(select(RunArtifact).where(RunArtifact.run_id == base_run_id,
                                                    RunArtifact.kind == "test_report"))
        run = AgentRun(task_id=task.id, job_id=job.id, attempt=job.attempts, agent_instance_id=agent.id,
                       provider_id=agent.provider_id, role=role, cycle=cycle, status="running",
                       base_commit_sha=base.commit_sha, last_heartbeat_at=_now())
        s.add(run)
        s.flush()
        run.branch = f"agents/task-{task.id}/run-{run.id}"
        append_event(s, task, "run.started", {"role": role, "agent_id": agent.id, "cycle": cycle,
                                              "branch": run.branch, "base_commit_sha": base.commit_sha},
                     run_id=run.id, provider=agent.provider_id, actor_role=role)
        context = {
            "task": _task_snapshot(task), "cycle": cycle, "assist_role": role, "adapter_role": "developer",
            "findings": [],
            "test_result": {"passed": bool(base.tests_passed), "output": report.content if report else ""},
            "scenario": task.metadata_json.get("mock_scenario", "reject_once"),
            "network_allowlist": runtime_settings.get(s, "agent_network_allowlist"),
        }
        run_id, task_id, base_sha, base_tests = run.id, task.id, base.commit_sha, bool(base.tests_passed)
        test_command = project.settings_json.get("test_command")
        smoke_settings = dict(project.settings_json) if delivery.gate_on(s) else None   # ADR-153
        s.expunge(agent)
        s.expunge(project)

    wt = gitrepo.create_worktree(project, run_id, f"agents/task-{task_id}/run-{run_id}", base_sha)
    kickoff.place(project.id, wt)   # ADR-125, excluded from commits
    outcome = _run_adapter(agent, run_id, task_id, role, str(wt), ASSIST_INSTRUCTIONS[role], context)
    try:
        if outcome.status != "succeeded":
            # An optional helper failing never fails the task: carry on with the developer's commit.
            with session_scope() as s:
                task = s.get(Task, task_id, with_for_update=True)
                arun = s.get(AgentRun, run_id)
                assert task is not None and arun is not None
                arun.status, arun.error, arun.finished_at = outcome.status, redact_text(outcome.error), _now()
                append_event(s, task, "run.failed", {"status": outcome.status, "error": arun.error},
                             run_id=run_id, provider=agent.provider_id, actor_role=role)
                if task.state == "paused":
                    _remember_resume(s, task, "assist", payload)
                elif task.state == "running":
                    _advance_after_code(s, task, project, base_run_id, base_sha, cycle, base_tests, done=done)
            return
        commit = gitrepo.commit_all(wt, f"task {task_id} cycle {cycle} {role} by {agent.id} (run {run_id})")
        rejected: list[str] = []
        if commit is not None and role == "tester":
            rejected = _non_test_changes(wt, base_sha)
        if commit is None or rejected:
            with session_scope() as s:
                task = s.get(Task, task_id, with_for_update=True)
                arun = s.get(AgentRun, run_id)
                assert task is not None and arun is not None
                arun.status, arun.finished_at = ("failed" if rejected else "succeeded"), _now()
                arun.commit_sha = base_sha
                arun.tests_passed = base_tests
                arun.error = (f"tester changed non-test files: {', '.join(rejected[:10])}; commit discarded"
                             if rejected else "")
                append_event(s, task, "run.finished",
                             {"status": arun.status, "changed": False, "rejected_files": rejected[:50]},
                             run_id=run_id, provider=agent.provider_id, actor_role=role)
                if task.state == "running":
                    # Nothing usable: review the commit it started from.
                    _advance_after_code(s, task, project, base_run_id, base_sha, cycle, base_tests, done=done)
            return
        result = run_tests(wt, test_command)
        if smoke_settings is not None:
            result = delivery.run_checks(wt, result, delivery.smoke_command(smoke_settings, wt))
        with session_scope() as s:
            task = s.get(Task, task_id, with_for_update=True)
            arun = s.get(AgentRun, run_id)
            assert task is not None and arun is not None
            task_base = task.metadata_json.get("base_sha", base_sha)
            _store_artifact(s, run_id, "diff", f"{task_base[:10]}..{commit[:10]}.diff",
                            gitrepo.diff(project.id, task_base, commit))
            _store_artifact(s, run_id, "test_report", "tests.txt",
                            f"$ {' '.join(result.command)}\nexit={result.exit_code} "
                            f"passed={result.passed} duration={result.duration_s}s\n\n{result.output}")
            arun.commit_sha, arun.tests_passed = commit, result.passed
            arun.status, arun.finished_at = "succeeded", _now()
            append_event(s, task, "run.commit", {"commit_sha": commit, "changed": True},
                         run_id=run_id, provider=agent.provider_id, actor_role=role)
            append_event(s, task, "run.tests_finished",
                         {"passed": result.passed, "exit_code": result.exit_code, "duration_s": result.duration_s},
                         run_id=run_id, provider=agent.provider_id, actor_role=role)
            append_event(s, task, "run.finished", {"status": "succeeded", "commit_sha": commit},
                         run_id=run_id, provider=agent.provider_id, actor_role=role)
            if task.state == "paused":
                _remember_resume(s, task, "review", {"developer_run_id": run_id, "cycle": cycle})
            elif task.state == "running":
                _advance_after_code(s, task, project, run_id, commit, cycle, result.passed, done=done)
    finally:
        gitrepo.remove_worktree(project.id, wt)


# --------------------------------------------------------------------------- review
