"""Running one agent: pick the adapter, stream its events into the database, tool approvals, cancel, failures."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from app.adapters.base import AdapterError, AdapterNotAvailable, ModelRefused
from app.adapters.mock import MockAgentAdapter
from app.adapters.registry import get_adapter
from app.config import get_settings
from app.db import session_scope
from app.models import (
    AgentInstance,
    AgentRun,
    Approval,
    Task,
    UsageRecord,
)
from app.services import gitrepo, midway, runtime_settings
from app.services.events import append_event
from app.services.redact import redact, redact_text
from app.services.task_state import transition
from app.workflows.common import STOP_STATES, StreamOutcome, _now, _remember_resume

log = logging.getLogger(__name__)

CANCEL_POLL_SECONDS = 2.0
TOOL_APPROVAL_POLL_SECONDS = 1.0


async def _resolve_adapter(agent: AgentInstance, model: str = "", effort: str = "") -> tuple[Any, str, str]:
    """Return (adapter, adapter name actually used, degraded reason).

    A real adapter that is not usable is never replaced silently: either the run fails, or (with
    REAL_AGENT_FALLBACK=mock) the Mock runs instead and the run is marked degraded everywhere."""
    adapter = get_adapter(agent, model, effort)
    if agent.adapter == "mock":
        return adapter, "mock", ""
    try:
        health = await adapter.check_health()
    except Exception as exc:  # noqa: BLE001
        health = {"status": "unhealthy", "detail": f"health check crashed: {exc}"}
    ok = health.get("status") == "healthy"
    fallback = get_settings().real_agent_fallback == "mock"
    detail = str(health.get("detail", ""))[:1000]
    with session_scope() as s:
        row = s.get(AgentInstance, agent.id)
        if row is not None:
            row.health = "healthy" if ok else ("degraded" if fallback else "unhealthy")
            row.health_detail = detail if ok else f"{detail} — runs fall back to Mock" if fallback else detail
            if health.get("version"):
                row.version = str(health["version"])[:100]
    if ok:
        return adapter, agent.adapter, ""
    reason = f"{agent.adapter} unavailable: {detail}"
    if not fallback:
        raise AdapterNotAvailable(reason)
    return MockAgentAdapter(simulated_provider=agent.provider_id), "mock", reason


async def _watch_cancel(adapter: Any, session_id: str, task_id: int, role: str = "", workspace: str = "") -> None:
    """Cancel promptly even when the agent is silent for a long time (thinking, long command). ADR-266: while a
    developer works, also hand it what the owner says and show its first version."""
    told: set[int] = set()
    say = getattr(adapter, "say", None) if role == "developer" else None
    shown = role != "developer"
    while True:
        await asyncio.sleep(CANCEL_POLL_SECONDS)
        try:
            if say is not None:
                words = [w for w in await asyncio.to_thread(midway.for_run, task_id) if w["id"] not in told]
                if words:
                    told |= {int(w["id"]) for w in words}
                    await asyncio.to_thread(midway.place, words, workspace)
                    await say(session_id, words)
            if not shown:
                shown = await asyncio.to_thread(midway.look, workspace, task_id=task_id)
        except Exception:  # noqa: BLE001 - words not handed over start the next round; the work goes on
            log.warning("task %s: owner's words or preview not handled", task_id, exc_info=True)
        try:
            with session_scope() as s:
                task = s.get(Task, task_id)
                cancelled = task is None or task.state in STOP_STATES
        except Exception:  # noqa: BLE001 - the database blinked: look again, or 取消 / 暂停 would never arrive
            log.warning("task %s: could not check for a cancel; trying again", task_id, exc_info=True)
            continue
        if cancelled:
            await adapter.cancel_run(session_id)
            return


def _plain(value: Any) -> Any:
    """The value as plain JSON types (what json.dumps(default=str) would write), before redaction."""
    return json.loads(json.dumps(value, default=str))


def _tool_target_hash(run_id: int, event: dict[str, Any]) -> str:
    body = {"run_id": run_id, "request_id": event.get("request_id"), "tool": event.get("tool"),
            "input": event.get("input"), "cwd": event.get("cwd")}
    return gitrepo.diff_hash(json.dumps(body, sort_keys=True, default=str))


async def _tool_approval(agent: AgentInstance, run_id: int, task_id: int, role: str,
                         event: dict[str, Any], still_pending: Any = None) -> dict[str, Any] | None:
    """Bridge one permission_request into the approval inbox and wait for the human.

    Returns the decision for the adapter, or None when the task was cancelled meanwhile.
    Expired approvals are denied, never auto-approved (spec §10.1(2))."""
    settings = get_settings()
    secrets = [settings.admin_token]
    snapshot = {
        "tool": str(event.get("tool", "")),
        # Redact value by value: redacting the JSON text could cut an escape and break the JSON (ADR-136).
        "input": redact(_plain(event.get("input")), secrets),
        "cwd": str(event.get("cwd", "")), "reason": str(event.get("reason", "")),
        "risk": str(event.get("risk", "medium")), "request_id": str(event.get("request_id", "")),
        "run_id": run_id, "role": role, "agent_id": agent.id, "provider": agent.provider_id,
    }
    if "person_only" in event:   # ADR-185: the adapter checked the full, uncut input
        snapshot["person_only"] = str(event.get("person_only") or "")
    with session_scope() as s:
        approval_timeout = int(runtime_settings.get(s, "tool_approval_timeout_seconds"))
        task = s.get(Task, task_id, with_for_update=True)
        assert task is not None
        if task.state in STOP_STATES:
            return None
        for stale in s.scalars(select(Approval).where(Approval.task_id == task_id, Approval.category == "tool",
                                                      Approval.status == "pending")):
            stale.status = "superseded"
            stale.decided_at = _now()
        appr = Approval(task_id=task_id, run_id=run_id, category="tool", target_hash=_tool_target_hash(run_id, event),
                        snapshot=snapshot,
                        expires_at=_now() + timedelta(seconds=approval_timeout))
        s.add(appr)
        s.flush()
        approval_id = appr.id
        append_event(s, task, "run.permission_request", {**snapshot, "approval_id": approval_id},
                     run_id=run_id, provider=agent.provider_id, actor_role=role)
        append_event(s, task, "approval.requested",
                     {"approval_id": approval_id, "category": "tool", "target_hash": appr.target_hash})
        if task.state == "running":
            transition(s, task, "awaiting_tool_approval", reason=f"{snapshot['tool']} needs a human decision")
        from app.workflows.delegate import maybe_delegate  # ADR-133: an agent may decide in the owner's place

        maybe_delegate(s, appr, task)
    while True:
        await asyncio.sleep(TOOL_APPROVAL_POLL_SECONDS)
        with session_scope() as s:
            task = s.get(Task, task_id, with_for_update=True)
            current = s.get(Approval, approval_id)
            assert task is not None and current is not None
            appr = current
            if task.state in STOP_STATES:
                return None
            if appr.status == "pending" and still_pending is not None and not still_pending():
                appr.status = "cancelled"
                appr.decided_at = _now()
                appr.decision_reason = "the agent withdrew the request before a decision"
                append_event(s, task, "approval.withdrawn", {"approval_id": approval_id, "category": "tool"})
                if task.state == "awaiting_tool_approval":
                    transition(s, task, "running", reason="tool request withdrawn by the agent")
                return {"withdrawn": True}
            if appr.status == "pending" and appr.expires_at is not None and _now() >= appr.expires_at:
                appr.status = "expired"
                appr.decided_at = _now()
                appr.decision_reason = f"no decision within {approval_timeout}s"
                append_event(s, task, "approval.expired", {"approval_id": approval_id, "category": "tool"})
            if appr.status == "pending":
                continue
            approved = appr.status == "approved"
            if task.state == "awaiting_tool_approval":
                transition(s, task, "running", reason=f"tool approval {appr.status}")
            append_event(s, task, "run.permission_decided",
                         {"approval_id": approval_id, "status": appr.status, "reason": appr.decision_reason},
                         run_id=run_id, provider=agent.provider_id, actor_role=role)
            return {"approved": approved, "reason": appr.decision_reason or appr.status}


async def _auto_model(agent: AgentInstance, run_id: int, task_id: int, role: str) -> tuple[dict[str, Any] | None, str]:
    """ADR-215: (the platform's pick for this run, or None; why there is none). Reads the account's model list
    first when it was never read or is a day old. Any failure means "the account's default model"."""
    from app.services import account_models, model_auto

    try:
        if account_models.due(agent):
            stored = await account_models.read(agent)
            with session_scope() as s:
                row = s.get(AgentInstance, agent.id)
                if row is not None:
                    account_models.store(row, stored)
            agent.models_json = stored
        with session_scope() as s:
            row = s.get(AgentInstance, agent.id)
            picked = model_auto.pick(s, row or agent, role, s.get(Task, task_id), s.get(AgentRun, run_id))
        return picked, "" if picked else "the account lists no model the platform may pick; using its default"
    except Exception as exc:  # noqa: BLE001
        log.exception("run %s: automatic model choice failed; using the account's default", run_id)
        return None, f"automatic choice failed ({type(exc).__name__}); using the account's default"


def _auto_effort(agent: AgentInstance, run_id: int, task_id: int, role: str, model: str) -> dict[str, Any] | None:
    """ADR-216: the effort for this run when the agent's effort is "auto", from the task's estimated
    difficulty, the role and the rework round; limited to what the model supports."""
    from app.services import account_models, model_auto

    try:
        with session_scope() as s:
            run = s.get(AgentRun, run_id)
            est = model_auto.difficulty(s, s.get(Task, task_id), role)
            listed = account_models.view(s.get(AgentInstance, agent.id) or agent)["models"]
            entry = next((m for m in listed if m["value"] == model), None) or next(
                (m for m in listed if m["is_default"]), None)
            got = model_auto.pick_effort(list((entry or {}).get("efforts") or []), role, est["level"],
                                         run.cycle if run is not None else 1)
            return {**got, "difficulty": est} if got["effort"] else None
    except Exception:  # noqa: BLE001
        log.exception("run %s: automatic effort failed; using the model's default", run_id)
        return None


async def _drive(
    agent: AgentInstance,
    run_id: int,
    task_id: int,
    role: str,
    workspace: str,
    instructions: str,
    context: dict[str, Any],
) -> StreamOutcome:
    """Run the adapter, persisting each event in its own short transaction."""
    from app.services import account_models, agent_models, model_auto, preferred

    with session_scope() as s:
        task = s.get(Task, task_id)
        row = s.get(AgentInstance, agent.id)
        # ADR-164: the main developer's model (or the task's own developer_model) for this run only.
        model, source = preferred.model_with_source(s, task, agent.id, role) if task is not None else ("", "")
    # ADR-200: otherwise the agent's own model / effort from the Settings page (config_json), else the CLI's.
        choice = agent_models.run_choice(agent.config_json, model, source)
        # ADR-263: a set model this account was refused gives way to the nearest one it may use
        refused = ""
        if choice["model"] != model_auto.AUTO and row is not None and account_models.is_refused(row, choice["model"]):
            refused = choice["model"] or "default"
            model = account_models.instead(s, row, choice["model"])
            choice = {**choice, "model": model}
    picked: dict[str, Any] | None = None
    pick_note = f"this account may not use {refused}; using another model" if refused else ""
    auto = False
    if choice["model"] == model_auto.AUTO and agent.adapter != "mock":
        # ADR-215: the setting hands the choice to the platform. A pick never stops the run.
        picked, pick_note = await _auto_model(agent, run_id, task_id, role)
        choice = {**choice, "model": picked["model"] if picked else ""}
        model = choice["model"]
        auto = True
    elif choice["model"] == model_auto.AUTO:
        choice = {**choice, "model": ""}
    effort_pick: dict[str, Any] | None = None
    if choice["effort"] == model_auto.AUTO:
        # ADR-216: the thinking effort too. Any failure means "the model's own default".
        if agent.adapter != "mock":
            effort_pick = _auto_effort(agent, run_id, task_id, role, choice["model"])
        choice = {**choice, "effort": effort_pick["effort"] if effort_pick else ""}
    adapter, used, degraded = await _resolve_adapter(agent, model, choice["effort"])
    with session_scope() as s:
        run = s.get(AgentRun, run_id)
        task = s.get(Task, task_id)
        assert run is not None and task is not None
        run.adapter = used
        if used != "mock":
            try:
                with s.begin_nested():
                    model_auto.record(s, run, agent, model=choice["model"], source=choice["model_source"],
                                      picked=picked, note=pick_note, effort=choice["effort"],
                                      effort_pick=effort_pick, auto=auto)
            except Exception:  # noqa: BLE001 - bookkeeping must not stop the run
                log.exception("run %s: could not record its model choice", run_id)
        if (choice["model"] or choice["effort"] or auto) and used != "mock":
            payload: dict[str, Any] = {**choice, "agent_id": agent.id, **({"auto": True} if auto else {})}
            if picked:
                payload.update({"level": picked["level"], "reason": picked["reason"]})
            elif pick_note:
                payload["note"] = pick_note
            if effort_pick:
                payload["effort_auto"] = effort_pick
            append_event(s, task, "run.model", payload,
                         run_id=run_id, provider=agent.provider_id, actor_role=role)
        run.degraded_reason = degraded
        if degraded:
            append_event(s, task, "run.degraded",
                         {"configured_adapter": agent.adapter, "used_adapter": used, "reason": degraded},
                         run_id=run_id, provider=agent.provider_id, actor_role=role)
    # Tester / fixer runs use the adapter's developer mode (write access to their own worktree) but are
    # recorded under their own role (ADR-034).
    try:
        session_id = await adapter.start_run(
            run_id=str(run_id), role=str(context.get("adapter_role", role)), workspace=workspace,
            instructions=instructions, context=context,
        )
    except ModelRefused as exc:
        exc.asked = choice["model"]
        raise
    with session_scope() as s:
        run = s.get(AgentRun, run_id)
        assert run is not None
        run.session_id = session_id
        task = s.get(Task, task_id)
        assert task is not None
        append_event(
            s, task, "run.session_started", {"session_id": session_id, "adapter": used},
            run_id=run_id, provider=agent.provider_id, actor_role=role,
        )

    review: dict[str, Any] | None = None
    watcher = asyncio.create_task(_watch_cancel(adapter, session_id, task_id, role, workspace))
    try:
        async for event in adapter.stream_events(session_id):
            etype = event.get("type", "message")
            if etype == "done":
                break
            if etype == "permission_request":
                request_id = str(event["request_id"])
                probe = getattr(adapter, "permission_pending", None)
                decision = await _tool_approval(
                    agent, run_id, task_id, role, event,
                    still_pending=functools.partial(probe, session_id, request_id) if probe else None)
                if decision is None:
                    await adapter.cancel_run(session_id)
                    break
                if not decision.get("withdrawn"):
                    await adapter.respond_to_approval(session_id, request_id, decision)
                continue
            with session_scope() as s:
                task = s.get(Task, task_id)
                assert task is not None
                if task.state in STOP_STATES:
                    await adapter.cancel_run(session_id)
                    break
                if etype == "usage":
                    s.add(UsageRecord(
                        run_id=run_id, project_id=task.project_id, provider=agent.provider_id,
                        model=str(event.get("model") or "unknown"),
                        input_tokens=event.get("input_tokens"), output_tokens=event.get("output_tokens"),
                        cache_read_tokens=event.get("cache_read_tokens"),
                        estimated_cost=event.get("estimated_cost"),
                        source_accuracy=str(event.get("source_accuracy") or "unknown"),
                    ))
                    run = s.get(AgentRun, run_id)
                    if run is not None and event.get("model"):
                        run.model = str(event["model"])[:200]
                if etype == "owner_words_read":   # ADR-266
                    midway.reached(s, task_id, [int(i) for i in event.get("ids") or []], run_id)
                    continue
                if etype == "rate_limit":   # ADR-220: the account's plan quota as Claude Code reports it
                    from app.services import quota

                    quota.record_event(s, agent.id, event)
                if etype in ("review.result", "plan.result"):
                    review = event  # the structured answer of a read-only role
                payload = {k: v for k, v in event.items() if k != "type"}
                append_event(s, task, etype if etype.startswith(("review.", "plan.")) else f"run.{etype}", payload,
                             run_id=run_id, provider=agent.provider_id, actor_role=role)
    except ModelRefused as exc:
        exc.asked = choice["model"]
        raise
    finally:
        watcher.cancel()
    with session_scope() as s:
        task = s.get(Task, task_id)
        if task is not None and task.state in STOP_STATES:
            append_event(s, task, "run.cancel_requested", {"because": task.state}, run_id=run_id,
                         provider=agent.provider_id, actor_role=role)
            return StreamOutcome("cancelled", f"task {task.state} by user")
    return StreamOutcome("succeeded", review=review)


MAX_MODELS = 3   # ADR-263: models tried in one run while the account refuses them


def _run_adapter(*args: Any) -> StreamOutcome:
    """One run of an agent. ADR-263: when its account may not use the model, that is noted on the agent and the same
    run goes on at once with another model: no failed run, no used-up retry."""
    with session_scope() as s:
        timeout = int(runtime_settings.get(s, "run_timeout_seconds"))
    for left in range(MAX_MODELS - 1, -1, -1):
        try:
            return _run_model(timeout, *args)
        except ModelRefused as exc:
            _note_refused(args[0], args[1], args[2], args[3], exc)
            if not left:
                return StreamOutcome("failed", f"model_refused: {exc}")
    raise AssertionError("unreachable")


def _note_refused(agent: AgentInstance, run_id: int, task_id: int, role: str, exc: ModelRefused) -> None:
    from app.services import account_models

    log.info("run %s: %s may not use model %r: %s", run_id, agent.id, exc.asked, exc)
    with session_scope() as s:
        account_models.note_refused(s, agent.id, exc.asked, str(exc))
        task = s.get(Task, task_id)
        if task is not None:
            append_event(s, task, "run.model_refused", {"agent_id": agent.id, "model": exc.asked or "default",
                                                        "error": redact_text(str(exc))[:500]},
                         run_id=run_id, provider=agent.provider_id, actor_role=role)


def _run_model(timeout: int, *args: Any) -> StreamOutcome:
    try:
        return asyncio.run(asyncio.wait_for(_drive(*args), timeout=timeout))
    except TimeoutError:
        return StreamOutcome("failed", f"timeout: run exceeded {timeout}s")
    except AdapterNotAvailable as exc:
        return StreamOutcome("failed", f"adapter_unavailable: {exc}")
    except ModelRefused:
        raise
    except AdapterError as exc:
        return StreamOutcome("failed", f"agent_error: {exc}")
    except Exception as exc:  # noqa: BLE001 - ADR-136: a platform hiccup inside a run fails the run, which is retried
        log.exception("run %s hit a platform error", args[1])
        return StreamOutcome("failed", f"platform_error: {type(exc).__name__}: {exc}")


def _fail_run(task_id: int, run_id: int, outcome: StreamOutcome, failure_kind: str,
              resume: tuple[str, dict[str, Any]] | None = None) -> None:
    with session_scope() as s:
        run = s.get(AgentRun, run_id)
        task = s.get(Task, task_id)
        assert run is not None and task is not None
        run.status = outcome.status
        run.error = redact_text(outcome.error)
        run.finished_at = _now()
        # A tool request of a run that ended (timeout, crash, cancel) can no longer be answered.
        for appr in s.scalars(select(Approval).where(Approval.run_id == run_id, Approval.category == "tool",
                                                     Approval.status == "pending")):
            appr.status = "cancelled"
            appr.decided_at = _now()
            appr.decision_reason = f"run {run_id} ended ({outcome.status}) before a decision"
            append_event(s, task, "approval.cancelled", {"approval_id": appr.id, "category": "tool",
                                                         "reason": appr.decision_reason})
        append_event(s, task, "run.finished" if outcome.status == "cancelled" else "run.failed",
                     {"status": outcome.status, "error": run.error},
                     run_id=run_id, provider=run.provider_id, actor_role=run.role)
        if task.state == "paused":
            # Stopped (or broke while stopping) because the user paused: redo this step on resume.
            if resume is not None:
                _remember_resume(s, task, *resume)
            return
        if outcome.status == "failed" and task.state not in ("cancelled", "completed", "failed"):
            meta = dict(task.metadata_json)
            meta["last_failure_kind"] = failure_kind
            task.metadata_json = meta
            if _wait_for_provider(s, task, run, failure_kind):
                return
            if (run.error or "").startswith("model_refused: ") and retry_planned(s, task):
                _hand_over_refused(s, task, run)
            fail_and_retry(s, task, run, f"{run.role} run {run.id} failed: {run.error}")


RETRYABLE = ("develop", "review", "plan")


def retry_planned(s: Any, task: Task) -> bool:
    """The task's automatic retry will take over after this failure (same rule as _auto_retry)."""
    from app.services import runtime_settings

    meta = task.metadata_json or {}
    return (str(meta.get("last_failure_kind", "")) in RETRYABLE
            and int(meta.get("auto_retries", 0)) < int(runtime_settings.get(s, "task_auto_retries")))


def fail_and_retry(s: Any, task: Task, run: AgentRun | None, reason: str, *, role: str = "",
                   error: str = "") -> None:
    """ADR-159: fail the task, then let its automatic retry take over. While a retry follows, the failure is
    only a step: no "任务失败" push and no retrospective (which would score the lessons it was given too
    early). If the retry cannot start after all, both happen then."""
    if retry_planned(s, task):
        task.metadata_json = {**(task.metadata_json or {}), "retry_pending": True}
    transition(s, task, "failed", reason=reason)
    _auto_retry(s, task, run, role=role, error=error)


def _auto_retry(s: Any, task: Task, run: AgentRun | None, *, role: str = "", error: str = "") -> None:
    """ADR-072: a failed agent run (crash, timeout, unreadable verdict) is retried by itself, up to the
    `task_auto_retries` setting per task, so one hiccup at night does not stop the work. A human retry
    resets the count. Anything that fails to restart leaves the task failed, as before."""
    from app.services import runtime_settings
    from app.services.errors import DomainError
    from app.services.tasks import retry_task

    pending = bool(task.metadata_json.get("retry_pending"))
    if pending:
        task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "retry_pending"}
    kind = str(task.metadata_json.get("last_failure_kind", ""))
    allowed = int(runtime_settings.get(s, "task_auto_retries"))
    used = int(task.metadata_json.get("auto_retries", 0))
    if kind not in RETRYABLE or used >= allowed or task.metadata_json.get("platform_defect"):
        # ADR-163: a known platform bug fails the same way again; its fix task is the way out, not a retry.
        if pending:
            _really_failed(s, task)
        return
    meta = dict(task.metadata_json)
    meta["auto_retries"] = used + 1
    # ADR-136: the next attempt is told what went wrong, so the agent fixes it instead of repeating it.
    role = run.role if run is not None else role
    error = str(run.error) if run is not None else error
    meta["retry_note"] = {"kind": kind, "role": role, "error": error[:1500], "attempt": used + 1}
    task.metadata_json = meta
    try:
        with s.begin_nested():
            retry_task(s, task.id)
            append_event(s, task, "task.auto_retried", {"run_id": run.id if run else None, "attempt": used + 1,
                                                        "of": allowed, "kind": kind, "error": error})
    except DomainError as e:
        append_event(s, task, "task.auto_retry_failed", {"run_id": run.id if run else None, "error": str(e)})
        if pending:
            _really_failed(s, task)


def _really_failed(s: Any, task: Task) -> None:
    """The retry announced by fail_and_retry did not happen: the push and the retrospective after all."""
    from app.services import notify
    from app.services.learning import on_task_end

    if task.state != "failed":
        return
    on_task_end(s, task, "failed")
    from app.services.conversations import on_task_gave_up

    on_task_gave_up(s, task)   # ADR-181: the order's conversation said it would retry
    notify.collect(s, task.id, task.title, "task.state_changed", {"to": "failed", "reason": task.state_reason})


def _wait_for_provider(s: Any, task: Task, run: AgentRun, kind: str) -> bool:
    """ADR-077: the provider refused (plan or rate limit). Block the task with a time to try again instead
    of failing it; the workers resume it then (services/waiting.py). False = handle as a normal failure."""
    from app.services import waiting
    from app.services.task_state import can_transition

    if kind not in RETRYABLE or not waiting.is_provider_limit(run.error) or not can_transition(task.state, "blocked"):
        return False
    plan = waiting.plan_wait(task, _now())
    if plan is None:
        return False   # tried enough times: fail as usual
    from app.services import quota

    reset = quota.reset_time(s, run.agent_instance_id, _now())
    if reset is not None and reset - _now() <= waiting.MAX_WAIT:
        # ADR-220: Claude said when the window resets: try again just after that, not on the doubling guess
        until = reset + timedelta(minutes=2)
        plan = {**plan, "until": until.isoformat(), "minutes": max(1, int((until - _now()).total_seconds() // 60)),
                "reset_at": reset.isoformat()}
    meta = dict(task.metadata_json)
    meta["limit_wait"] = plan
    task.metadata_json = meta
    transition(s, task, "blocked", reason=f"provider_limit: {run.agent_instance_id} reported a limit; "
                                          f"trying again in {plan['minutes']} min ({plan['until'][:16]} UTC)")
    append_event(s, task, "task.provider_limit", {"run_id": run.id, "agent_id": run.agent_instance_id,
                                                  "error": run.error, **plan})
    _failover(s, task, run)
    return True


def _hand_over_refused(s: Any, task: Task, run: AgentRun) -> None:
    """ADR-263: the account refused every model it was asked for; the automatic retry goes to another agent, by the
    same rules as after a limit. Nobody free: the retry stays with this agent."""
    from app.services import waiting
    from app.services.errors import DomainError
    from app.workflows.common import hand_over

    plan = waiting.failover_plan(s, task, run.role, run.agent_instance_id, _now())
    if plan is None:
        return
    try:
        with s.begin_nested():
            hand_over(s, task, run.role, run.agent_instance_id, plan[0], plan[1], why=run.error or "")
    except DomainError as e:
        append_event(s, task, "task.failover_failed", {"role": run.role, "to": plan[0].id, "error": str(e)})


def _failover(s: Any, task: Task, run: AgentRun) -> None:
    """ADR-078 / ADR-210: rather than wait, hand the step to another agent that is free of limits and carry on at
    once: the other account of the same provider first, else (limit_failover = any) another provider's agent with
    its own model and effort. If that does not work the task simply keeps waiting."""
    from app.services import waiting
    from app.services.errors import DomainError
    from app.workflows.common import hand_over

    plan = waiting.failover_plan(s, task, run.role, run.agent_instance_id, _now())
    if plan is None:
        return
    other, new_reviewer = plan
    try:
        with s.begin_nested():
            hand_over(s, task, run.role, run.agent_instance_id, other, new_reviewer, why=run.error or "")
            from app.services.tasks import retry_task

            retry_task(s, task.id)
    except DomainError as e:
        append_event(s, task, "task.failover_failed", {"role": run.role, "to": other.id, "error": str(e)})

