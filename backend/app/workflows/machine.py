"""The worker's part of a task's machine stage (ADR-204). The terminals themselves are driven by the api's hub.

  start   (resume after a pause, 重试 after the machines could not be reached): the task runs again on its
          machines with the latest developer commit.
  finish  (queued by the hub when every machine is done): the run report goes into the task's branch, the
          machines' profiles learn what was found, and the task goes to review. Nothing ran anywhere: the task
          is blocked with the reason instead (reviewing it would only send it back to a developer who cannot fix
          an offline machine).
"""

from __future__ import annotations

import logging

from app.db import session_scope
from app.models import AgentRun, Job, Project, Task
from app.services import gitrepo
from app.services import task_machines as tm
from app.services.events import append_event
from app.services.task_state import transition
from app.workers import queue
from app.workflows.common import _remember_resume, _store_artifact

log = logging.getLogger(__name__)


def execute_machine(job: Job) -> None:
    if job.payload.get("mode") == "finish":
        _finish(job)
    else:
        _start(job)


def _start(job: Job) -> None:
    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        assert task is not None
        if task.state not in ("queued", "running"):
            if task.state == "paused" and "paused_resume" not in task.metadata_json:
                _remember_resume(s, task, "machine", dict(job.payload))
            log.info("skip machine start job %s: task %s is %s", job.id, task.id, task.state)
            return
        run = s.get(AgentRun, int(job.payload.get("run_id") or 0))
        if run is None or not run.commit_sha:
            raise RuntimeError("no developer commit to run on the machines")
        if task.state == "queued":
            transition(s, task, "running", reason="在机器上重新运行")
        meta = dict(task.metadata_json)
        meta.pop("last_failure_kind", None)
        task.metadata_json = meta
        if not tm.begin(s, task, run_id=run.id, commit_sha=run.commit_sha, cycle=int(job.payload.get("cycle") or 1)):
            # the machines were removed from the task (or deleted): go on to review as before
            _to_review(s, task, run.id, run.commit_sha, int(job.payload.get("cycle") or 1))


def _to_review(s, task: Task, run_id: int, commit_sha: str, cycle: int) -> None:  # type: ignore[no-untyped-def]
    transition(s, task, "reviewing", reason=f"independent review of {commit_sha[:10]}")
    queue.enqueue(s, kind="review", task_id=task.id, dedupe_key=f"review:{run_id}:{commit_sha[:12]}",
                  payload={"developer_run_id": run_id, "cycle": cycle})


def _finish(job: Job) -> None:
    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        assert task is not None
        run_meta = dict((task.metadata_json or {}).get("machine_run") or {})
        current = not run_meta.get("active") and int(run_meta.get("run_id") or 0) == int(job.payload.get("run_id") or 0)
        if task.state not in ("queued", "running") or not current:
            if task.state == "paused" and current and "paused_resume" not in task.metadata_json:
                _remember_resume(s, task, "machine", dict(job.payload))   # ADR-251: resume writes the report
            log.info("skip machine finish job %s: task %s is %s", job.id, task.id, task.state)
            return
        if task.state == "queued":   # paused while this job waited, then resumed
            transition(s, task, "running", reason="机器上跑完了，正在写运行报告")
        dev = s.get(AgentRun, int(run_meta["run_id"]))
        project = s.get(Project, task.project_id)
        assert dev is not None and project is not None
        tm.record_findings(s, task, run_meta)
        meta = dict(task.metadata_json)
        meta["machine_results"] = {"cycle": run_meta.get("cycle"), "commit_sha": run_meta.get("commit_sha"),
                                   "machines": tm.results(run_meta)}
        task.metadata_json = meta
        why = tm.unreachable(run_meta)
        append_event(s, task, "machine.finished", {"unreachable": why, "results": [
            {"machine": r["machine"], "outcome": r["outcome"][:200]} for r in meta["machine_results"]["machines"]]},
            run_id=dev.id)
        if why:
            meta = dict(task.metadata_json)
            meta["last_failure_kind"] = "machine_unreachable"
            task.metadata_json = meta
            transition(s, task, "blocked", reason=f"没能在机器上运行（{why}）。机器连上后点“重试”，只重跑机器这一步")
            return
        text = tm.report(task, run_meta)
        branch, base, cycle, run_id = dev.branch, str(dev.commit_sha), int(run_meta.get("cycle") or 1), dev.id
        s.expunge(project)

    # the report joins the task's branch: the reviewer reads it with the code, and merging keeps the record
    wt = gitrepo.create_worktree(project, run_id, branch, base)
    try:
        path = wt / tm.REPORT_DIR / f"task-{job.task_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        sha = gitrepo.commit_all(wt, f"task {job.task_id}: machine run report (cycle {cycle})") or base
    finally:
        gitrepo.remove_worktree(project.id, wt)

    with session_scope() as s:
        task = s.get(Task, job.task_id, with_for_update=True)
        dev = s.get(AgentRun, run_id)
        assert task is not None and dev is not None
        dev.commit_sha = sha
        _store_artifact(s, run_id, "machine_report", f"task-{task.id}-machines.md", text)
        if task.state == "paused" and "paused_resume" not in task.metadata_json:
            _remember_resume(s, task, "review", {"developer_run_id": run_id, "cycle": cycle})
        if task.state != "running":
            return
        _to_review(s, task, run_id, sha, cycle)
