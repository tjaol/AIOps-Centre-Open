"""Shared pieces of the workflow: errors, approval hashes, run lookups, task snapshots, usage checks."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    AgentInstance,
    AgentRun,
    Approval,
    Project,
    RunArtifact,
    Task,
)
from app.services import align, gitrepo, incubator, kickoff, limits, midway, portfolio
from app.services.events import append_event
from app.services.redact import redact_text, truncate
from app.services.task_state import transition
from app.services.testing import deliverable_dir

log = logging.getLogger(__name__)




class Deferred(Exception):
    def __init__(self, seconds: float, reason: str) -> None:
        super().__init__(reason)
        self.seconds = seconds
        self.reason = reason


@dataclass
class StreamOutcome:
    status: str  # succeeded / failed / cancelled
    error: str = ""
    review: dict[str, Any] | None = None


# --------------------------------------------------------------------------- helpers


def _now() -> datetime:
    return datetime.now(UTC)


def approval_target_hash(task_id: int, commit_sha: str, diff_text: str) -> str:
    return gitrepo.diff_hash(f"{task_id}:{commit_sha}:{gitrepo.diff_hash(diff_text)}")


# Runs that produce the commit under review: the developer, and the optional tester / fixer (ADR-034).
CODE_ROLES = ("developer", "tester", "fixer")


def latest_dev_run(session: Session, task_id: int) -> AgentRun | None:
    return session.scalar(
        select(AgentRun)
        .where(AgentRun.task_id == task_id, AgentRun.role.in_(CODE_ROLES), AgentRun.status == "succeeded")
        .order_by(AgentRun.id.desc())
        .limit(1)
    )


# Task states in which a running agent must stop at the next safe point.
STOP_STATES = ("cancelled", "paused")


def supersede_pending(session: Session, task: Task, reason: str) -> None:
    pending = session.scalars(
        select(Approval).where(Approval.task_id == task.id, Approval.status == "pending")
    ).all()
    for appr in pending:
        appr.status = "superseded"
        appr.decided_at = _now()
        appr.decision_reason = reason
        append_event(session, task, "approval.superseded", {"approval_id": appr.id, "reason": reason})


def _store_artifact(session: Session, run_id: int, kind: str, name: str, content: str) -> RunArtifact:
    content, cut = truncate(redact_text(content, [get_settings().admin_token]), get_settings().max_artifact_bytes)
    art = RunArtifact(
        run_id=run_id, kind=kind, name=name, content=content, sha256=gitrepo.diff_hash(content), truncated=cut
    )
    session.add(art)
    session.flush()
    return art


def _is_document(task: Task) -> bool:
    return task.metadata_json.get("kind") == "document"


def _task_snapshot(task: Task, step: str = "") -> dict[str, Any]:
    """What an agent is told about the task. `step` (develop / review / plan) also hands over, once, why the
    previous automatic attempt of that step failed (ADR-136), so the agent repairs it rather than repeat it."""
    snap: dict[str, Any] = {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "acceptance_criteria": task.acceptance_criteria,
    }
    if _is_document(task):
        snap["kind"] = "document"
        snap["deliverable_dir"] = deliverable_dir(task.id)
    block = kickoff.prompt_block(task.project_id)   # ADR-125: the owner's kickoff documents
    if block:
        snap["kickoff"] = block
    _delivery_context(task, snap)
    _self_context(task, snap)
    _video_context(task, snap)
    conds = [str(c.get("text") or "") for c in task.metadata_json.get("owner_conditions") or [] if isinstance(c, dict)]
    if conds:   # ADR-179: what the owner added when the task stopped ("加条件继续做")
        snap["owner_conditions"] = [c for c in conds if c]
    kept = align.prompt_lines(align.agreed(task))
    if kept:   # ADR-265: what the owner confirmed before it started
        snap["agreed"] = kept
    words = midway.texts(task)
    if words:   # ADR-266
        snap["owner_words"] = words
    if step in ("develop", "review", "plan"):
        from app.services.learning import inject  # ADR-140: the experience library

        lessons = inject(task)
        if lessons:
            snap["lessons"] = lessons
        from app.services import distill  # ADR-166: the distilled lesson documents in the working directory

        if distill.has_docs(task.project_id):
            snap["lessons_docs"] = distill.DIR_IN_RUN
    if step in ("develop", "review"):
        _machine_context(task, snap)
    note = task.metadata_json.get("retry_note")
    if step and isinstance(note, dict) and note.get("kind") == step:
        snap["previous_failure"] = str(note.get("error") or "")
        task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "retry_note"}
    return snap


def _video_context(task: Task, snap: dict[str, Any]) -> None:
    """ADR-209: what the platform saw in the videos the task links (title, description, owner's conditions)."""
    from sqlalchemy.orm import object_session

    from app.services import videos

    s = object_session(task)
    if s is None:
        return
    try:
        with s.begin_nested():
            if not videos.enabled(s):
                return
            items, _ = videos.prompt_videos(s, videos.task_text(task))
    except Exception:  # noqa: BLE001 - the run goes on without the videos
        log.warning("task %s: video context failed", task.id, exc_info=True)
        return
    if items:
        snap["videos"] = items


def _machine_context(task: Task, snap: dict[str, Any]) -> None:
    """ADR-204: the machines this task runs on after the developer, and what happened there last time."""
    from sqlalchemy.orm import object_session

    from app.services import task_machines

    s = object_session(task)
    ids = task_machines.machine_ids(task) if task_machines.wanted(task) else []
    if s is not None and ids:
        from app.services.brainstorm_machines import profile_text

        snap["target_machines"] = {
            "note": "After your commit the platform fetches it onto these machines of the owner and your agent "
                    "runs it there in a terminal the owner watches (install, build, tests, benchmarks, inference), "
                    "then the reviewer sees what happened there. Keep the code runnable on them (OS, GPU, paths); "
                    "if the task only asks to run something on a machine, you need not change any code.",
            "machines": profile_text(s, ids)[:4000],
            **({"what_to_run": str(task.metadata_json.get("machine_goal"))[:2000]}
               if task.metadata_json.get("machine_goal") else {}),
        }
    results = task.metadata_json.get("machine_results")
    if isinstance(results, dict) and results.get("machines"):
        snap["machine_results"] = {
            "note": "What happened when the commit " + str(results.get("commit_sha") or "")[:10]
                    + " ran on the machines (the full record is in aiops-machine-runs/ in the diff). Judge the "
                      "task by these real results, not only by the code.",
            "machines": results["machines"]}


def _delivery_context(task: Task, snap: dict[str, Any]) -> None:
    """ADR-153: where the owner runs the delivery, and the rules that make it usable there."""
    from sqlalchemy.orm import object_session

    from app.models import Project
    from app.services import delivery

    s = object_session(task)
    if s is None or not delivery.gate_on(s):
        return
    project = s.get(Project, task.project_id)
    snap["target_env"] = delivery.target_env(s, project.settings_json if project else None)
    snap["delivery_rules"] = True


SELF_NOTE = (
    "This project is the AI Ops Centre platform itself (the code you are running in). Read CLAUDE.md and "
    "docs/lessons/README.md first and follow their checks. The platform's test step here only runs "
    "scripts/quick-check.sh (compile, ruff, mypy): the sandbox has no database or network for the full suite. "
    "The full suite (bash scripts/ci.sh, with Postgres and the frontend) runs on the owner's PC before the pull "
    "request is opened, and a failure comes back to the developer with the log. Developer: add or update tests "
    "under backend/tests for every change, run `make openapi` style regeneration by hand if you change the API "
    "(docs/openapi.json and frontend/src/api/schema.gen.ts), and add an ADR entry at the top of "
    "ARCHITECTURE_DECISIONS.md. Reviewer: do not send the change back only because the full suite did not run "
    "here. The change is delivered as a pull request; only the owner merges it."
)


def _self_context(task: Task, snap: dict[str, Any]) -> None:
    """ADR-188: a task on the platform's own code is told how it is tested and delivered."""
    from sqlalchemy.orm import object_session

    from app.services.selfrepair import platform_project

    s = object_session(task)
    if s is None:
        return
    home = platform_project(s)
    if home is not None and home.id == task.project_id:
        snap["self_note"] = SELF_NOTE


class RepoNeeded(Exception):
    """A step is ready to start and needs the project's repository first (see with_repo)."""

    def __init__(self, project: Project, *, sync: bool) -> None:
        super().__init__(f"repository of project {project.id}")
        self.project, self.sync = project, sync


def with_repo(step: Callable[[bool], None]) -> None:
    """Run `step(False)`; when it raises RepoNeeded, clone or fetch the repository and run `step(True)`.

    ADR-251: a step checks the free slots under a lock every agent start on the platform needs, and holds the
    task's row. A clone or fetch can take minutes when GitHub is slow, so it happens with no transaction open."""
    try:
        step(False)
        return
    except RepoNeeded as need:
        project, sync = need.project, need.sync
    gitrepo.ensure_repo(project)
    if sync:
        try:  # start from what is on the remote now (ADR-033)
            gitrepo.sync_default_branch(project)
        except (gitrepo.GitError, subprocess.TimeoutExpired) as exc:
            log.warning("project %s: could not fetch the remote, using the local copy: %s", project.id, exc)
    step(True)


def _remember_resume(session: Session, task: Task, kind: str, payload: dict[str, Any]) -> None:
    """A paused task records the step to redo; resume re-queues exactly that (never the side effects
    of a finished step: a finished develop run resumes at its review)."""
    meta = dict(task.metadata_json)
    meta["paused_resume"] = {"kind": kind, "payload": dict(payload)}
    task.metadata_json = meta
    append_event(session, task, "task.pause_point", {"resume": kind, "payload": dict(payload)})


def swap_if_capped(s: Session, task: Task, role: str, agent: AgentInstance) -> AgentInstance:
    """ADR-210: the agent is over the platform's 24-hour cap (its provider's or its own account's), so rather than
    block the task, hand this step to another agent that has room (limit_failover). Returns the agent to use;
    the same agent when nobody can take over, and then _usage_blocked blocks the task as before."""
    from app.services import waiting

    if agent.adapter == "mock" or role not in waiting.FAILOVER_ROLES:
        return agent
    why = waiting.capped(s, agent)
    if not why:
        return agent
    plan = waiting.failover_plan(s, task, role, agent.id)
    if plan is None:
        return agent
    other, new_reviewer = plan
    hand_over(s, task, role, agent.id, other, new_reviewer, why=why, stage="start")
    log.info("task %s: %s over its cap, %s taken over by %s", task.id, agent.id, role, other.id)
    return other

def _usage_blocked(s: Session, task: Task, agent: AgentInstance, role: str, payload: dict[str, Any]) -> bool:
    """Spec Phase 4 cost cap: do not start a real run once the provider is over its 24h limit.
    The task is blocked with the reason; "retry" re-queues the same job once usage allows it."""
    if agent.adapter == "mock":
        return False
    reason = (limits.over_limit(s, agent.provider_id) or limits.over_agent_limit(s, agent.id, agent.config_json or {})
              or limits.over_task_budget(s, task) or incubator.over_budget(s, task.project_id)
              or portfolio.over_total(s, task.project_id))   # ADR-190
    if not reason:
        return False
    meta = dict(task.metadata_json)
    if role == "developer":
        meta["last_failure_kind"] = "usage_limit"
        meta["blocked_payload"] = dict(payload)
    elif role == "planner":
        meta["last_failure_kind"] = "plan"
    else:
        meta["last_failure_kind"] = "review"
    task.metadata_json = meta
    transition(s, task, "blocked", reason=reason)
    append_event(s, task, "task.usage_limit", {"agent_id": agent.id, "role": role, "reason": reason,
                                               **limits.usage_last_24h(s, agent.provider_id),
                                               "task_usage": limits.task_usage_view(s, task)},
                 provider=agent.provider_id, actor_role=role)
    log.warning("task %s blocked: %s", task.id, reason)
    return True


def hand_over(s: Any, task: Task, role: str, from_id: str, other: AgentInstance,
              new_reviewer: AgentInstance | None, *, why: str, stage: str = "run") -> None:
    """Move `role` (and, for a new developer from the reviewer's provider, the reviewer) and record it."""
    from app.services import agent_models, preferred
    from app.services.assignment import _set

    _set(s, task, role, other, "failover")
    if new_reviewer is not None:
        _set(s, task, "reviewer", new_reviewer, "failover: the new developer's provider cannot review its own work")
    model, source = preferred.model_with_source(s, task, other.id, role)
    choice = agent_models.run_choice(other.config_json, model, source)
    payload: dict[str, Any] = {"role": role, "from": from_id, "to": other.id}
    from_agent = s.get(AgentInstance, from_id)
    if from_agent is not None and from_agent.provider_id != other.provider_id:
        payload["to_provider"] = other.provider_id
    if choice["model"]:
        payload["model"] = choice["model"]
    if choice["effort"]:
        payload["effort"] = choice["effort"]
    if new_reviewer is not None:
        payload["reviewer"] = new_reviewer.id
    if stage != "run":
        payload["stage"] = stage
        payload["why"] = why[:300]
    append_event(s, task, "task.failover", payload)


def _simulated_runs(session: Session, task_id: int) -> list[dict[str, Any]]:
    rows = session.scalars(select(AgentRun).where(AgentRun.task_id == task_id, AgentRun.adapter == "mock")
                           .order_by(AgentRun.id)).all()
    return [{"run_id": r.id, "agent_id": r.agent_instance_id, "role": r.role,
             "degraded_reason": r.degraded_reason} for r in rows]


# --------------------------------------------------------------------------- develop


# --------------------------------------------------------------------------- nothing to deliver (ADR-165)

def nothing_new(project: Any, task_base: str, commit_sha: str) -> str:
    """Why `commit_sha` brings nothing to the default branch, or "" when it does. A run that changed nothing,
    a commit the default branch already contains, or a tree equal to the default branch's own: there is nothing
    to review, approve or merge (task #21: an empty retry round was approved and recorded as "merged")."""
    repo = gitrepo.repo_path(project.id)
    try:
        head = gitrepo.head_sha(repo, project.default_branch)
    except gitrepo.GitError:
        head = ""
    if head and gitrepo.is_ancestor(project.id, commit_sha, head):
        return f"{project.default_branch} 已经包含这个提交（{commit_sha[:8]}）"
    try:
        if head and gitrepo.git(repo, "rev-parse", f"{commit_sha}^{{tree}}") == \
                gitrepo.git(repo, "rev-parse", f"{head}^{{tree}}"):
            return f"内容和 {project.default_branch} 现在的版本完全一样"
        if not gitrepo.diff(project.id, task_base, commit_sha).strip():
            return "这一轮开发没有任何改动"
    except gitrepo.GitError:
        return ""
    return ""


def end_without_change(s: Session, task: Task, project: Any, commit_sha: str, why: str, *, stage: str) -> None:
    """ADR-165: the task never counts as delivered. A CI fix whose default branch is green again is not needed
    any more (cancelled); otherwise a person decides (blocked, kind "no_change"; retry = a fresh round)."""
    from app.services import proof

    green = (task.metadata_json or {}).get("kind") == "ci_fix" and proof.default_green(project)
    data = {"commit_sha": commit_sha, "why": why, "stage": stage, "default_green": green}
    if green:
        transition(s, task, "cancelled",
                   reason=f"没有可交付的改动（{why}），而 {project.default_branch} 的 CI 已经是绿的：不用修了")
        append_event(s, task, "task.nothing_to_deliver", data)
        return
    meta = dict(task.metadata_json)
    meta["last_failure_kind"] = "no_change"
    task.metadata_json = meta
    transition(s, task, "blocked",
               reason=f"没有可交付的改动（{why}），所以不评审、不合并。重试会从最新的 {project.default_branch} "
                      "重新开发一轮；如果已经不需要这个任务，取消它即可")
    append_event(s, task, "task.nothing_to_deliver", data)
