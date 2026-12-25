"""Delivery after the final human approval: merge (merge queue) or push a branch and open a pull request."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import (
    Approval,
    Job,
    Project,
    Review,
    Task,
)
from app.services import github, gitrepo
from app.services.events import append_event
from app.services.task_state import transition
from app.services.tasks import start_ready_dependents
from app.services.testing import run_tests
from app.workflows.common import Deferred, _is_document, _store_artifact, end_without_change, nothing_new

log = logging.getLogger(__name__)

MERGE_QUEUE_SECONDS = 5   # how often a delivery looks whether it is its turn


def _deliver_blocked(s: Session, task: Task, kind: str, reason: str, event: str, data: dict[str, Any]) -> None:
    meta = dict(task.metadata_json)
    meta["last_failure_kind"] = kind
    task.metadata_json = meta
    transition(s, task, "blocked", reason=reason)
    append_event(s, task, event, data)


def _auto_rework(s: Session, task: Task, sha: str) -> None:
    """ADR-188: a commit the owner's local CI found red is a code problem the developer can fix from the log
    (the same as the owner pressing 重试). Do it without asking, at most `ci_autofix_rounds` times per task (the
    red-CI auto-fix limit the owner agreed to, ADR-156; 0 = off); after that the task stays blocked with the Chinese
    explanation (ADR-179). Not while everything is paused."""
    from app.services import runtime_settings
    from app.services import tasks as task_svc
    from app.services.errors import DomainError

    limit = int(runtime_settings.get(s, "ci_autofix_rounds"))
    used = int(task.metadata_json.get("local_ci_auto_reworks") or 0)
    if used >= limit or task_svc.on_hold(s):
        return
    task.metadata_json = {**task.metadata_json, "local_ci_auto_reworks": used + 1}
    try:
        with s.begin_nested():
            task_svc.retry_task(s, task.id)
    except DomainError as exc:
        log.info("task %s: no automatic rework after red local CI: %s", task.id, exc)
        return
    append_event(s, task, "task.local_ci_auto_rework", {"commit_sha": sha, "round": used + 1,
                                                        "limit": limit})


def _rework_on_newest(s: Session, task: Task, commit_sha: str, branch: str, error: str = "") -> None:
    """ADR-261: another task reached the branch first and the two do not go together (a conflict, or red tests on the
    merged result). Nothing in it needs the owner: the developer does the task again on the newest branch, as 重试
    does, and is told why. At most `ci_autofix_rounds` times per task, then it waits for the owner as before."""
    from app.services import runtime_settings
    from app.services import tasks as task_svc
    from app.services.errors import DomainError
    from app.services.explain import _conflict_files

    limit = int(runtime_settings.get(s, "ci_autofix_rounds"))
    used = int(task.metadata_json.get("merge_auto_reworks") or 0)
    if used >= limit or task_svc.on_hold(s):
        return
    kind, files = task.metadata_json.get("last_failure_kind"), _conflict_files(error)
    what = (f"it conflicts with them{' in ' + ', '.join(files) if files else ''}" if kind == "merge_conflict" else
            "the project's tests fail on the two together")
    task.metadata_json = {**task.metadata_json, "merge_auto_reworks": used + 1}
    try:
        with s.begin_nested():
            task_svc.retry_task(s, task.id, feedback=[{
                "severity": "major", "file": files[0] if files else "", "line": None,
                "summary": f"An earlier version of this task (commit {commit_sha}) passed review but could not be "
                           f"merged: {branch} has got other changes since, and {what}. You start again from the "
                           f"newest {branch}, without that commit.",
                "suggestion": f"Do the task on top of what {branch} has now and keep the others' changes. If it "
                              f"helps, `git show {commit_sha[:12]}` shows the last commit of the earlier version.",
            }])
    except DomainError as exc:
        log.info("task %s: no automatic rework after a failed merge: %s", task.id, exc)
        return
    append_event(s, task, "task.merge_auto_rework", {"commit_sha": commit_sha, "round": used + 1, "limit": limit,
                                                     "files": files})


def block_stranded(s: Session, task: Task, error: str) -> bool:
    """ADR-181: the deliver job died of something its own steps do not catch (a push that hangs past its
    timeout, a crash in the merge tests, a worker killed until the job ran out of attempts). The task was left
    in awaiting_approval with its approval already used and no job: no card, no retry button, no exit. It
    becomes a blocked delivery instead, whose retry repeats only the delivery with the same approval.
    Returns True when it handled the task."""
    if task.state != "awaiting_approval":
        return False
    approved = s.scalar(select(Approval.id).where(Approval.task_id == task.id, Approval.category == "final",
                                                  Approval.status == "approved").limit(1))
    if approved is None:
        return False
    _deliver_blocked(s, task, "delivery_failed", f"delivery failed: platform error: {error[:600]}",
                     "task.delivery_failed", {"error": error[:2000], "step": "platform_error"})
    return True


def execute_deliver(job: Job) -> None:
    """Merge an approved commit. Merge queue (ADR-031): deliveries of one project run one at a time; when
    the default branch moved since the commit was developed, the merge is first built in a separate
    worktree and the platform tests run on that merged result. Only a green result reaches the branch."""
    approval_id = int(job.payload["approval_id"])
    with session_scope() as s:
        task = s.get(Task, job.task_id)
        assert task is not None
        project_id = task.project_id
    wait = _local_ci_wait(job.task_id, approval_id)
    if wait:
        raise Deferred(60, wait)
    with gitrepo.merge_lock(project_id) as mine:
        if not mine:
            raise Deferred(MERGE_QUEUE_SECONDS, "another delivery of this project is being merged")
        _deliver_locked(job, approval_id)


def _local_ci_wait(task_id: int, approval_id: int) -> str:
    """ADR-162: a task's commit is merged only after the local CI agent passed it on the owner's machine.
    Returns why the delivery waits ("" = go on). A red or broken run blocks the task; its retry runs CI again."""
    from app.services import proof, waiting_on

    with session_scope() as s:
        task = s.get(Task, task_id, with_for_update=True)
        approval = s.get(Approval, approval_id)
        if task is None or approval is None or approval.status != "approved" or task.state != "awaiting_approval" \
                or _is_document(task):
            return ""
        project = s.get(Project, task.project_id, with_for_update=True)
        if project is None or not proof.gates_merge(s, project):
            return ""
        sha = approval.snapshot["commit_sha"]
        state, run = proof.verdict_for(project, sha)
        meta = dict(task.metadata_json or {})
        if state in ("failed", "error") and run is not None and meta.get("local_ci_blocked_run") == run["id"]:
            state, run = "missing", None   # the owner pressed retry: run CI once more
        if state == "passed":
            if task.state_reason.startswith("已批准，等本机 CI"):
                task.state_reason = f"本机 CI 已通过 {sha[:8]}，正在合并（不用你操作）"
            if meta.get("local_ci_passed") != sha:
                meta["local_ci_passed"] = sha
                task.metadata_json = meta
                append_event(s, task, "task.local_ci_passed", {"commit_sha": sha, "run": run and run["id"],
                                                               "runner": run and run.get("runner")})
            return ""
        if state == "missing":
            proof.request_task_run(project, sha, task.id, again=True)
            state = "pending"
        if state == "pending":
            # ADR-197: say what the task waits for, and whether the agent that has to do it is there.
            reason = waiting_on.local_ci_reason(sha, proof.agent_status(s), pull_request=_pr_delivery(project))
            if task.state_reason != reason:
                task.state_reason = reason
            if meta.get("local_ci_waiting") != sha:
                meta["local_ci_waiting"] = sha
                task.metadata_json = meta
                append_event(s, task, "task.local_ci_waiting", {"commit_sha": sha})
            return f"waiting for the local CI agent to check {sha[:8]} before merging (ADR-162)"
        assert run is not None
        meta["local_ci_blocked_run"] = run["id"]
        meta["local_ci_log"] = str(run.get("log") or "")[-4000:]
        task.metadata_json = meta
        if state == "failed":   # the code: retry sends the task back to its developer with the log
            kind, why = "local_ci_failed", f"本机 CI 没通过（{sha[:8]}），没有合并：点重试，开发者会带着 CI 日志返工"
        else:                   # the machine: retry runs the same commit through CI once more
            kind, why = "local_ci_error", (f"本机 CI 环境出错（{sha[:8]}），没有合并："
                                           "补好环境后点重试，会再跑一次本机 CI")
        _deliver_blocked(s, task, kind, why,
                         "task.local_ci_failed", {"commit_sha": sha, "run": run["id"], "status": state,
                                                  "log_tail": str(run.get("log") or "")[-3000:]})
        if state == "failed":
            _auto_rework(s, task, sha)
        return ""


def _deliver_locked(job: Job, approval_id: int) -> None:
    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        approval = s.get(Approval, approval_id)
        assert task is not None and approval is not None
        if approval.status != "approved" or task.state != "awaiting_approval":
            log.info("skip deliver job %s (approval %s, task %s)", job.id, approval.status, task.state)
            return
        project = s.get(Project, task.project_id)
        assert project is not None
        # ADR-009: one merge at a time per project (also covers the API process, which never merges).
        s.execute(text("SELECT pg_advisory_xact_lock(2, CAST(:pid AS integer))"), {"pid": project.id})
        commit_sha = approval.snapshot["commit_sha"]
        message = f"Merge task {task.id}: {task.title}"
        repo = gitrepo.ensure_repo(project)
        if _pr_delivery(project):
            try:
                gitrepo.sync_default_branch(project)
            except gitrepo.GitError as exc:
                _deliver_blocked(s, task, "delivery_failed", f"delivery failed: {exc}", "task.delivery_failed",
                                 {"error": str(exc)[:2000], "step": "fetch"})
                return
        head = gitrepo.head_sha(repo, project.default_branch)
        base = str((task.metadata_json or {}).get("base_sha") or head)
        empty = nothing_new(project, base, commit_sha)
        if empty:   # ADR-165: an approval of nothing is not a delivery ("merged" with the old head, task #21)
            end_without_change(s, task, project, commit_sha, empty, stage="deliver")
            return
        if gitrepo.is_ancestor(project.id, head, commit_sha) or _is_document(task):
            # The branch did not move since development: the reviewed and tested tree is what lands.
            # Document tasks only add their own files, so there is nothing to retest (ADR-036).
            if _pr_delivery(project):
                _publish_pull_request(s, task, approval, project, commit_sha, commit_sha, retested=False)
                return
            try:
                merge_sha = gitrepo.merge_branch(project, commit_sha, message)
            except gitrepo.GitError as exc:
                _deliver_blocked(s, task, "merge_conflict", f"merge_conflict: {exc}", "task.merge_conflict",
                                 {"error": str(exc)[:2000]})
                _rework_on_newest(s, task, commit_sha, project.default_branch, str(exc))
                return
            _delivered(s, task, approval, project, merge_sha, commit_sha, retested=False)
            return
        test_command = project.settings_json.get("test_command")
        append_event(s, task, "task.merge_retest_started",
                     {"commit_sha": commit_sha, "branch_head": head, "command": test_command or "default"})
        s.expunge(project)

    dest = gitrepo.merge_dir(project.id, approval_id)
    try:
        merge_sha, base = gitrepo.trial_merge(project, commit_sha, message, dest)
    except gitrepo.GitError as exc:
        with session_scope() as s:
            task = s.get(Task, job.task_id, with_for_update=True)
            assert task is not None
            if task.state == "awaiting_approval":
                _deliver_blocked(s, task, "merge_conflict", f"merge_conflict: {exc}", "task.merge_conflict",
                                 {"error": str(exc)[:2000]})
                _rework_on_newest(s, task, commit_sha, project.default_branch, str(exc))
        return
    try:
        result = run_tests(dest, test_command)
    finally:
        gitrepo.remove_worktree(project.id, dest)

    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        approval = s.get(Approval, approval_id)
        assert task is not None and approval is not None
        if approval.run_id is not None:
            _store_artifact(s, approval.run_id, "test_report", f"merge-{merge_sha[:10]}-tests.txt",
                            f"merge of {commit_sha[:10]} into {project.default_branch}@{base[:10]}\n"
                            f"$ {' '.join(result.command)}\nexit={result.exit_code} "
                            f"passed={result.passed} duration={result.duration_s}s\n\n{result.output}")
        append_event(s, task, "task.merge_retest_finished",
                     {"passed": result.passed, "exit_code": result.exit_code, "duration_s": result.duration_s,
                      "merge_sha": merge_sha, "branch_head": base})
        if approval.status != "approved" or task.state != "awaiting_approval":
            log.info("deliver job %s: task %s became %s during merge tests", job.id, task.id, task.state)
            return
        if not result.passed:
            _deliver_blocked(s, task, "merge_tests_failed",
                             f"tests failed after merging with the latest {project.default_branch}",
                             "task.merge_tests_failed", {"merge_sha": merge_sha, "branch_head": base,
                                                         "exit_code": result.exit_code})
            _rework_on_newest(s, task, commit_sha, project.default_branch)
            return
        if _pr_delivery(project):
            # The pull request carries the tested merge, so it is up to date with the default branch.
            _publish_pull_request(s, task, approval, project, merge_sha, commit_sha, retested=True)
            return
        s.execute(text("SELECT pg_advisory_xact_lock(2, CAST(:pid AS integer))"), {"pid": project.id})
        try:
            final_sha = gitrepo.fast_forward(project, merge_sha, base)
        except gitrepo.GitError as exc:
            # Cannot happen while every delivery holds the merge lock; retry from the top if it does.
            raise Deferred(5, f"default branch moved during merge tests: {exc}") from exc
        _delivered(s, task, approval, project, final_sha, commit_sha, retested=True)


def _pr_delivery(project: Project) -> bool:
    return bool(project.repo_url) and project.settings_json.get("delivery") == "pull_request"


def _pr_body(s: Session, task: Task, approval: Approval, retested: bool) -> str:
    review = s.get(Review, approval.snapshot.get("review_id")) if approval.snapshot.get("review_id") else None
    lines = [task.description or "", "", "### Acceptance criteria", *[f"- {c}" for c in task.acceptance_criteria], ""]
    if review is not None:
        lines += ["### Independent review",
                  f"{review.reviewer_agent_id} reviewed {review.developer_agent_id}'s commit "
                  f"`{review.reviewed_commit_sha[:10]}`: **{review.verdict}**. {review.summary}", ""]
    lines += [f"Platform tests passed: {approval.snapshot.get('tests_passed')}"
              + ("; re-run on the merge with the latest default branch: passed" if retested else ""),
              f"Approved by {approval.decided_by or 'admin'} in AI Ops Centre (task #{task.id}, approval "
              f"#{approval.id}).", "", "_Opened by AI Ops Centre. Nothing was merged; merging is up to you._"]
    return "\n".join(lines).strip()


def _publish_pull_request(s: Session, task: Task, approval: Approval, project: Project, sha: str, commit_sha: str,
                          *, retested: bool) -> None:
    """ADR-033: push the approved result as aiops/task-<id> and open a pull request (GitHub remotes).
    The default branch is never written; a failure blocks the task and retry repeats only this step."""
    branch = f"aiops/task-{task.id}"
    pr_url: str | None = None
    pushed = False
    try:
        gitrepo.push_task_branch(project, sha, branch)
        pushed = True
        gh = github.parse_repo(project.repo_url)
        if gh is not None:
            pr_url = github.open_pull_request(*gh, head=branch, base=project.default_branch,
                                              title=f"[AI Ops] {task.title}",
                                              body=_pr_body(s, task, approval, retested))
    except (gitrepo.GitError, github.GitHubError) as exc:
        _deliver_blocked(s, task, "delivery_failed", f"delivery failed: {exc}", "task.delivery_failed",
                         {"error": str(exc)[:2000], "step": "pull_request" if pushed else "push",
                          "branch": branch})
        return
    from app.services import proof

    proof.request_run(project, sha, branch, f"task #{task.id} pull request")   # ADR-154 (no-op when off)
    meta = dict(task.metadata_json)
    meta.update({"pushed_branch": branch, "pull_request_url": pr_url})
    task.metadata_json = meta
    transition(s, task, "completed",
               reason=f"pull request opened: {pr_url}" if pr_url else f"pushed branch {branch}")
    append_event(s, task, "task.delivered",
                 {"commit_sha": commit_sha, "pushed_sha": sha, "pushed_branch": branch, "pull_request_url": pr_url,
                  "branch": project.default_branch, "approval_id": approval.id, "retested_after_merge": retested,
                  "merge_commit_sha": None})
    start_ready_dependents(s, task)


def _delivered(s: Session, task: Task, approval: Approval, project: Project, merge_sha: str, commit_sha: str,
               *, retested: bool) -> None:
    transition(s, task, "completed", reason=f"merged into {project.default_branch}")
    append_event(s, task, "task.delivered",
                 {"merge_commit_sha": merge_sha, "commit_sha": commit_sha, "branch": project.default_branch,
                  "approval_id": approval.id, "retested_after_merge": retested})
    start_ready_dependents(s, task)


# --------------------------------------------------------------------------- plan (ADR-030)
