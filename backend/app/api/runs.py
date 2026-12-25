import json
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from typing import Any

from fastapi import APIRouter, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.config import get_settings
from app.db import session_scope
from app.models import AgentRun, Approval, AuditLog, Review, ReviewFinding, RunArtifact, Task, TaskEvent, UsageRecord
from app.schemas import ArtifactOut, EventOut, FindingOut, ReviewChangesOut, ReviewOut, RunOut, TaskOut
from app.services import gitrepo
from app.services.errors import NotFound
from app.services.events import event_to_dict
from app.services.redact import redact, redact_text, truncate

router = APIRouter(tags=["runs"])


@router.get("/runs", response_model=list[RunOut])
def list_runs(task_id: int | None = None, status: str | None = None, db: Session = DB,
              limit: int = Query(default=200, ge=0, le=1000)) -> list[AgentRun]:
    q = select(AgentRun).order_by(AgentRun.id.desc()).limit(limit)
    if task_id is not None:
        q = q.where(AgentRun.task_id == task_id)
    if status:
        q = q.where(AgentRun.status == status)
    return list(db.scalars(q))


@router.get("/runs/{run_id}", response_model=RunOut)
def get_run(run_id: int, db: Session = DB) -> AgentRun:
    run = db.get(AgentRun, run_id)
    if run is None:
        raise NotFound("run not found")
    return run


@router.get("/runs/{run_id}/events", response_model=list[EventOut])
def run_events(run_id: int, after_seq: int = 0, db: Session = DB,
               limit: int = Query(default=500, ge=0, le=5000)) -> list[dict[str, Any]]:
    q = (select(TaskEvent).where(TaskEvent.run_id == run_id, TaskEvent.seq > after_seq)
         .order_by(TaskEvent.seq).limit(limit))
    return [event_to_dict(e) for e in db.scalars(q)]


@router.get("/runs/{run_id}/artifacts", response_model=list[ArtifactOut])
def run_artifacts(run_id: int, db: Session = DB) -> list[RunArtifact]:
    return list(db.scalars(select(RunArtifact).where(RunArtifact.run_id == run_id).order_by(RunArtifact.id)))


@router.get("/tasks/{task_id}/events", response_model=list[EventOut])
def task_events(task_id: int, after_seq: int = 0, db: Session = DB,
                limit: int = Query(default=1000, ge=0, le=5000)) -> list[dict[str, Any]]:
    q = (select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.seq > after_seq)
         .order_by(TaskEvent.seq).limit(limit))
    return [event_to_dict(e) for e in db.scalars(q)]


@router.get("/events/cursor")
def events_cursor(db: Session = DB) -> dict[str, int]:
    return {"latest_id": db.scalar(select(func.coalesce(func.max(TaskEvent.id), 0))) or 0}


@router.get("/events", response_model=list[EventOut])
def project_events(project_id: int | None = None, after_id: int = 0, db: Session = DB,
                   limit: int = Query(default=200, ge=0, le=2000)) -> list[dict[str, Any]]:
    """Global cursor used by the WebSocket client to backfill after reconnect."""
    q = select(TaskEvent).where(TaskEvent.id > after_id).order_by(TaskEvent.id).limit(limit)
    if project_id is not None:
        q = q.where(TaskEvent.project_id == project_id)
    return [event_to_dict(e) for e in db.scalars(q)]


EXPORT_BATCH = 1000


def _audit_to_dict(a: AuditLog) -> dict[str, Any]:
    return {"audit_id": a.id, "actor_type": a.actor_type, "actor_id": a.actor_id, "action": a.action,
            "target_type": a.target_type, "target_id": a.target_id, "run_id": a.run_id,
            "before": a.before_json, "after": a.after_json, "ip": a.ip,
            "timestamp": a.created_at.isoformat() if a.created_at else None}


def _jsonl(model: Any, to_dict: Any, filters: list[Any]) -> Iterator[bytes]:
    """One redacted JSON object per line, oldest first, read in batches with its own session so a large
    log streams without holding it all in memory (spec §6: logs exportable as JSONL)."""
    secrets = [get_settings().admin_token]
    after = 0
    while True:
        with session_scope() as db:
            rows = list(db.scalars(select(model).where(model.id > after, *filters).order_by(model.id)
                                   .limit(EXPORT_BATCH)))
            lines = [json.dumps(redact(to_dict(r), secrets), ensure_ascii=False, default=str) + "\n" for r in rows]
        if not rows:
            return
        after = rows[-1].id
        yield "".join(lines).encode()


def _range(column: Any, since: datetime | None, until: datetime | None) -> list[Any]:
    return [c for c in (column >= since if since else None, column < until if until else None) if c is not None]


def _stream(name: str, body: Iterator[bytes]) -> StreamingResponse:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(body, media_type="application/x-ndjson", headers={
        "Content-Disposition": f'attachment; filename="{name}-{stamp}.jsonl"'})


@router.get("/events/export.jsonl", response_class=StreamingResponse,
            responses={200: {"content": {"application/x-ndjson": {}}}})
def export_events(project_id: int | None = None, task_id: int | None = None, since: datetime | None = None,
                  until: datetime | None = None) -> StreamingResponse:
    """The task event log as JSONL (ADR-051), optionally for one project or task and a time range."""
    filters = _range(TaskEvent.created_at, since, until)
    if project_id is not None:
        filters.append(TaskEvent.project_id == project_id)
    if task_id is not None:
        filters.append(TaskEvent.task_id == task_id)
    return _stream("events", _jsonl(TaskEvent, event_to_dict, filters))


@router.get("/audit/export.jsonl", response_class=StreamingResponse,
            responses={200: {"content": {"application/x-ndjson": {}}}})
def export_audit(since: datetime | None = None, until: datetime | None = None) -> StreamingResponse:
    """The audit log as JSONL (ADR-051). Admin only: it shows who changed what, with before/after values."""
    return _stream("audit", _jsonl(AuditLog, _audit_to_dict, _range(AuditLog.created_at, since, until)))


def _review_out(db: Session, r: Review) -> ReviewOut:
    out = ReviewOut.model_validate(r)
    task = db.get(Task, r.task_id)
    if task is not None:
        out.task_title, out.project_id = task.title, task.project_id
    out.findings = [FindingOut.model_validate(f) for f in
                    db.scalars(select(ReviewFinding).where(ReviewFinding.review_id == r.id).order_by(ReviewFinding.id))]
    run = db.get(AgentRun, r.run_id)
    out.stance = "con" if run is not None and run.role == "challenger" else "pro"   # ADR-062
    return out


@router.get("/reviews", response_model=list[ReviewOut])
def list_reviews(task_id: int | None = None, verdict: str | None = None, project_id: int | None = None,
                 reviewer_agent_id: str | None = None, db: Session = DB) -> list[ReviewOut]:
    q = select(Review).order_by(Review.id.desc()).limit(200)
    if task_id is not None:
        q = q.where(Review.task_id == task_id)
    if verdict:
        q = q.where(Review.verdict == verdict)
    if reviewer_agent_id:
        q = q.where(Review.reviewer_agent_id == reviewer_agent_id)
    if project_id is not None:
        q = q.where(Review.task_id.in_(select(Task.id).where(Task.project_id == project_id)))
    reviews = list(db.scalars(q))
    if not reviews:
        return []
    # Two queries for the whole page instead of two per review (ADR-055).
    tasks = {t.id: t for t in db.scalars(select(Task).where(Task.id.in_({r.task_id for r in reviews})))}
    findings: dict[int, list[FindingOut]] = {}
    for f in db.scalars(select(ReviewFinding).where(ReviewFinding.review_id.in_([r.id for r in reviews]))
                        .order_by(ReviewFinding.id)):
        findings.setdefault(f.review_id, []).append(FindingOut.model_validate(f))
    run_ids = {r.run_id for r in reviews if r.run_id is not None}
    challenger_runs = set(db.scalars(select(AgentRun.id).where(AgentRun.id.in_(run_ids),
                                                               AgentRun.role == "challenger"))) if run_ids else set()
    outs = []
    for r in reviews:
        out = ReviewOut.model_validate(r)
        task = tasks.get(r.task_id)
        if task is not None:
            out.task_title, out.project_id = task.title, task.project_id
        out.findings = findings.get(r.id, [])
        out.stance = "con" if r.run_id in challenger_runs else "pro"   # same rule as _review_out (ADR-062)
        outs.append(out)
    return outs


@router.get("/reviews/{review_id}", response_model=ReviewOut)
def get_review(review_id: int, db: Session = DB) -> ReviewOut:
    r = db.get(Review, review_id)
    if r is None:
        raise NotFound("review not found")
    return _review_out(db, r)


@router.get("/reviews/{review_id}/changes", response_model=ReviewChangesOut)
def review_changes(review_id: int, db: Session = DB) -> ReviewChangesOut:
    """What the developer changed between the previous reviewed commit and this one (spec §11.7 version
    diff). For the first review of a task the diff starts at the task's base commit."""
    r = db.get(Review, review_id)
    if r is None:
        raise NotFound("review not found")
    task = db.get(Task, r.task_id)
    assert task is not None
    prev = db.scalar(select(Review).where(
        Review.task_id == r.task_id, Review.id < r.id, Review.reviewed_commit_sha != r.reviewed_commit_sha,
    ).order_by(Review.id.desc()).limit(1))
    from_sha = prev.reviewed_commit_sha if prev else str(task.metadata_json.get("base_sha", ""))
    text = ""
    if from_sha:
        try:
            text = gitrepo.diff(task.project_id, from_sha, r.reviewed_commit_sha)
        except gitrepo.GitError as exc:
            raise NotFound(f"commits are no longer in the repository: {exc}") from exc
    s = get_settings()
    text, cut = truncate(redact_text(text, [s.admin_token]), s.max_artifact_bytes)
    return ReviewChangesOut(review_id=r.id, previous_review_id=prev.id if prev else None,
                            from_sha=from_sha, to_sha=r.reviewed_commit_sha, diff=text, truncated=cut)


@router.get("/usage")
def usage(project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """Totals per provider. Records without provider-reported numbers are counted as unknown,
    never estimated (spec §14.2)."""
    q = select(
        UsageRecord.provider, UsageRecord.source_accuracy, func.count(),
        func.sum(UsageRecord.input_tokens), func.sum(UsageRecord.output_tokens), func.sum(UsageRecord.estimated_cost),
        func.sum(UsageRecord.cache_read_tokens),
    ).group_by(UsageRecord.provider, UsageRecord.source_accuracy)
    if project_id is not None:
        q = q.where(UsageRecord.project_id == project_id)
    rows = [
        {"provider": p, "source_accuracy": acc, "records": n, "input_tokens": i, "output_tokens": o,
         "estimated_cost": float(c) if c is not None else None,
         # ADR-189: input_tokens counts these at a tenth; this is how many were read from the cache
         "cache_read_tokens": r}
        for p, acc, n, i, o, c, r in db.execute(q)
    ]
    return {"project_id": project_id, "rows": rows}


@router.get("/usage/daily")
def usage_daily(days: int = 14, db: Session = DB) -> dict[str, Any]:
    """Reported tokens and cost per UTC day and provider for the dashboard trend. Mock (simulated)
    usage is left out, like in the usage limits; days without usage are filled with zeros."""
    days = max(1, min(days, 90))
    today = datetime.now(UTC).date()
    start = today - timedelta(days=days - 1)
    day = func.date(func.timezone("UTC", UsageRecord.created_at))
    q = (select(day, UsageRecord.provider,
                func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                       + func.coalesce(UsageRecord.output_tokens, 0)), 0),
                func.sum(UsageRecord.estimated_cost), func.count(),
                # ADR-252: of these, conversations, brainstorms, videos …: recorded, not counted against the caps
                func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                       + func.coalesce(UsageRecord.output_tokens, 0))
                              .filter(UsageRecord.source != "run"), 0))
         .where(UsageRecord.created_at >= datetime.combine(start, time.min, tzinfo=UTC),
                UsageRecord.source_accuracy != "simulated")
         .group_by(day, UsageRecord.provider))
    found = {(d.isoformat(), p): (int(t), float(c) if c is not None else None, n, int(k))
             for d, p, t, c, n, k in db.execute(q)}
    providers = ["claude_code", "codex"]
    out = []
    for i in range(days):
        d = (start + timedelta(days=i)).isoformat()
        for p in providers:
            tokens, cost, n, talk = found.get((d, p), (0, None, 0, 0))
            out.append({"date": d, "provider": p, "tokens": tokens, "cost": cost, "records": n,
                        "talk_tokens": talk})
    return {"days": days, "providers": providers, "rows": out}


@router.get("/tasks/{task_id}/runs", response_model=list[RunOut])
def task_runs(task_id: int, db: Session = DB) -> list[AgentRun]:
    if db.get(Task, task_id) is None:
        raise NotFound("task not found")
    return list(db.scalars(select(AgentRun).where(AgentRun.task_id == task_id).order_by(AgentRun.id)))


EXPORT_FORMAT = "aiops-task-export/1"


@router.get("/tasks/{task_id}/export", response_class=Response,
            responses={200: {"content": {"application/json": {}}}})
def export_task(task_id: int, db: Session = DB) -> Response:
    """Everything recorded about one task in one JSON file, secrets masked (ADR-046): the task, its full
    event log, runs with their artifacts, reviews with findings, approvals, usage and audit entries."""
    from app.api.approvals import _out as approval_out

    task = db.get(Task, task_id)
    if task is None:
        raise NotFound("task not found")
    runs = list(db.scalars(select(AgentRun).where(AgentRun.task_id == task_id).order_by(AgentRun.id)))
    run_ids = [r.id for r in runs]
    artifacts: list[RunArtifact] = list(db.scalars(
        select(RunArtifact).where(RunArtifact.run_id.in_(run_ids)).order_by(RunArtifact.id))) if run_ids else []
    usage_rows = list(db.scalars(
        select(UsageRecord).where(UsageRecord.run_id.in_(run_ids)).order_by(UsageRecord.id))) if run_ids else []
    doc = {
        "format": EXPORT_FORMAT,
        "exported_at": datetime.now(UTC).isoformat(),
        "task": TaskOut.model_validate(task).model_dump(mode="json"),
        "events": [event_to_dict(e) for e in db.scalars(
            select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq))],
        "runs": [{**RunOut.model_validate(r).model_dump(mode="json"),
                  "artifacts": [ArtifactOut.model_validate(a).model_dump(mode="json")
                                for a in artifacts if a.run_id == r.id]} for r in runs],
        "reviews": [_review_out(db, r).model_dump(mode="json") for r in db.scalars(
            select(Review).where(Review.task_id == task_id).order_by(Review.id))],
        "approvals": [approval_out(db, a).model_dump(mode="json") for a in db.scalars(
            select(Approval).where(Approval.task_id == task_id).order_by(Approval.id))],
        "usage": [{"run_id": u.run_id, "provider": u.provider, "model": u.model, "input_tokens": u.input_tokens,
                   "output_tokens": u.output_tokens, "cache_read_tokens": u.cache_read_tokens,
                   "estimated_cost": float(u.estimated_cost) if u.estimated_cost is not None else None,
                   "unit_currency": u.unit_currency, "source_accuracy": u.source_accuracy,
                   "created_at": u.created_at.isoformat()} for u in usage_rows],
        "audit": [{"actor_id": a.actor_id, "action": a.action, "before": a.before_json, "after": a.after_json,
                   "created_at": a.created_at.isoformat()} for a in db.scalars(
            select(AuditLog).where(AuditLog.target_type == "task", AuditLog.target_id == str(task_id))
            .order_by(AuditLog.id))],
    }
    # Stored data is already redacted when written; this is the second line of defence for an export.
    body = json.dumps(redact(doc, [get_settings().admin_token]), ensure_ascii=False, indent=2, default=str)
    return Response(body, media_type="application/json", headers={
        "Content-Disposition": f'attachment; filename="task-{task_id}-export.json"'})
