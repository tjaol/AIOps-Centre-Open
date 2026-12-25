"""Incubator (ADR-148): the lifecycle of the projects the platform hatches itself.

A project joins the incubator by getting ``settings_json.incubation``. From then on it moves through
stages (立项 → 研发 → 试用 → 评估 → 迭代 / 冻结 / 归档 / 毕业候选 → 已毕业). Each move is checked by a
gate; the platform makes the obvious moves by itself once a minute (``tick``), everything else is one
call. Frozen and archived projects start no new tasks, an over-budget project starts no new real
runs, and only a person can mark a project graduated (merging into the main platform cannot be undone).

No table of its own: the record lives in the project's JSON settings and every move is audited, so
the feature can be dropped without a migration.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.models import Project, Task, UsageRecord
from app.services import runtime_settings
from app.services.audit import audit
from app.services.errors import Conflict, Invalid, NotFound

log = logging.getLogger(__name__)

KEY = "incubation"

STAGES = ("founded", "building", "trial", "evaluating", "iterating", "frozen", "archived", "graduating",
          "graduated")
# Stages that use agents and count against incubator_max_active.
ACTIVE = ("founded", "building", "trial", "evaluating", "iterating", "graduating")
# No new tasks start in these.
STOPPED = ("frozen", "archived")

MOVES: dict[str, tuple[str, ...]] = {
    "founded": ("building", "frozen", "archived"),
    "building": ("trial", "frozen", "archived"),
    "trial": ("evaluating", "building", "frozen", "archived"),
    "evaluating": ("iterating", "graduating", "frozen", "archived"),
    "iterating": ("trial", "evaluating", "frozen", "archived"),
    "frozen": ("building", "trial", "iterating", "archived"),
    "archived": ("building", "trial", "frozen"),
    "graduating": ("graduated", "iterating", "frozen"),
    "graduated": (),
}

OPEN_STATES = ("draft", "ready", "queued", "running", "awaiting_tool_approval", "reviewing", "rework",
               "awaiting_approval", "paused", "blocked")
HISTORY_KEEP = 50
EVALUATIONS_KEEP = 20


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def record(project: Project) -> dict[str, Any] | None:
    data = (project.settings_json or {}).get(KEY)
    return data if isinstance(data, dict) and data.get("stage") in STAGES else None


def incubated() -> Select[tuple[Project]]:
    """Projects with an incubation record. The minute checks lock what they read, so not every project."""
    return select(Project).where(Project.settings_json.has_key(KEY))


def _save(project: Project, data: dict[str, Any]) -> None:
    project.settings_json = {**(project.settings_json or {}), KEY: data}


def _get(session: Session, project_id: int) -> Project:
    project = session.get(Project, project_id, with_for_update=True)
    if project is None:
        raise NotFound("project not found")
    return project


def _person(actor: str) -> bool:
    """The platform's own loop and agents act as "platform" / "agent:<id>"; everyone else is a person."""
    return actor != "platform" and not actor.startswith("agent")


def _active_count(session: Session, exclude: int | None = None) -> int:
    n = 0
    for p in session.scalars(select(Project)):
        data = record(p)
        if data and data["stage"] in ACTIVE and p.id != exclude:
            n += 1
    return n


def task_counts(session: Session, project_id: int) -> dict[str, int]:
    rows = session.execute(select(Task.state, func.count()).where(Task.project_id == project_id)
                           .group_by(Task.state)).all()
    by = {state: int(n) for state, n in rows}
    return {"total": sum(by.values()), "done": by.get("completed", 0),
            "open": sum(n for s, n in by.items() if s in OPEN_STATES),
            "failed": by.get("failed", 0)}


def tokens_used(session: Session, project: Project, data: dict[str, Any]) -> int:
    """Real-agent tokens of the project's task runs since it joined the incubator (Mock usage does not count)."""
    from app.services.usage_meter import TASK_RUNS

    q = (select(func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                       + func.coalesce(UsageRecord.output_tokens, 0)), 0))
         .where(TASK_RUNS, UsageRecord.project_id == project.id, UsageRecord.source_accuracy != "simulated"))
    since = _parse(data.get("enrolled_at"))
    if since is not None:
        q = q.where(UsageRecord.created_at >= since)
    return int(session.scalar(q) or 0)


def token_budget(session: Session, data: dict[str, Any]) -> int:
    try:
        return runtime_settings.token_budget(data["token_budget"])
    except (KeyError, ValueError):
        return int(runtime_settings.get(session, "incubator_project_token_budget"))


def suggestion(session: Session, data: dict[str, Any]) -> str:
    """What the evaluations say should happen next (the plan's 评估与循环优化 rules)."""
    if data["stage"] not in ("evaluating", "iterating", "trial"):
        return ""
    scores = [int(e["score"]) for e in data.get("evaluations", []) if isinstance(e, dict) and "score" in e]
    if not scores:
        return ""
    bar = int(runtime_settings.get(session, "incubator_graduate_score"))
    if len(scores) >= 2 and min(scores[-2:]) >= bar:
        return "graduating"
    if len(scores) >= 3 and scores[-1] <= scores[-2] <= scores[-3]:
        return "frozen"   # two rounds in a row without getting better
    return "iterating"


def gate(session: Session, project: Project, data: dict[str, Any], to: str, actor: str) -> str:
    """Empty when the move may happen, otherwise why not (Chinese first: it is shown as is)."""
    frm = data["stage"]
    if to not in STAGES:
        return f"没有这个阶段 (unknown stage {to})"
    if to == frm:
        return f"已经在这个阶段 (already {to})"
    if to not in MOVES[frm]:
        return f"不能从 {frm} 直接到 {to} (allowed: {', '.join(MOVES[frm]) or 'none'})"
    if to == "graduated" and not _person(actor):
        return "合并进主平台只能由你本人确认 (only a person can mark a project graduated)"
    if to == "graduated":
        from app.services import graduation  # ADR-182: the merge task first

        why = graduation.graduated_refusal(session, project, data)
        if why:
            return why
    if to in ACTIVE and frm not in ACTIVE:
        cap = int(runtime_settings.get(session, "incubator_max_active"))
        if cap and _active_count(session, exclude=project.id) >= cap:
            return f"同时在孵的项目已到上限 {cap} 个 (incubator_max_active)"
    if to == "trial" and frm == "building":
        counts = task_counts(session, project.id)
        if not counts["done"]:
            return "还没有完成的任务，没有可试用的版本 (no finished task yet)"
        if counts["open"]:
            return f"还有 {counts['open']} 个任务没做完 (open tasks)"
    if to in ("trial", "graduating") and runtime_settings.get(session, "proof_ci"):
        from app.services import proof  # ADR-154: no trial or graduation without repo + green CI + smoke

        why = proof.missing(project)
        if why:
            return f"还没自证能用：{why}"
    if to == "graduating":
        scores = [int(e["score"]) for e in data.get("evaluations", []) if isinstance(e, dict)]
        bar = int(runtime_settings.get(session, "incubator_graduate_score"))
        if len(scores) < 2 or min(scores[-2:]) < bar:
            return f"毕业要连续 2 次评估不低于 {bar} 分 (last two evaluations must be ≥ {bar})"
    return ""


def _move(session: Session, project: Project, data: dict[str, Any], to: str, reason: str, actor: str) -> None:
    now = _iso(_now())
    history = list(data.get("history", []))
    history.append({"from": data["stage"], "to": to, "at": now, "by": actor, "reason": reason[:500]})
    before = data["stage"]
    data = {**data, "stage": to, "since": now, "history": history[-HISTORY_KEEP:]}
    _save(project, data)
    audit(session, action="incubation.stage", target_type="project", target_id=project.id, actor_id=actor,
          before={"stage": before}, after={"stage": to, "reason": reason})


def _clean_idea(idea: Any) -> dict[str, str]:
    if idea is None:
        return {}
    if not isinstance(idea, dict):
        raise Invalid("idea must be an object", code="invalid_idea")
    out: dict[str, str] = {}
    for key in ("problem", "who", "mvp", "platform_fit", "source"):
        if idea.get(key) is not None:
            out[key] = str(idea[key])[:2000]
    return out


def enroll(session: Session, project_id: int, *, stage: str = "founded", reason: str = "",
           token_budget_value: int | None = None, idea: dict[str, Any] | None = None, actor: str) -> Project:
    project = _get(session, project_id)
    if record(project):
        raise Conflict("这个项目已经在孵化里 (already in the incubator)", code="already_incubating")
    if stage not in STAGES or stage == "graduated":
        raise Invalid(f"a project can join at any stage but graduated (got {stage})", code="invalid_stage")
    if stage in ACTIVE:
        cap = int(runtime_settings.get(session, "incubator_max_active"))
        if cap and _active_count(session) >= cap:
            raise Conflict(f"同时在孵的项目已到上限 {cap} 个 (incubator_max_active)", code="incubator_full")
    now = _iso(_now())
    data: dict[str, Any] = {"stage": stage, "since": now, "enrolled_at": now,
                            "history": [{"from": "", "to": stage, "at": now, "by": actor, "reason": reason[:500]}],
                            "evaluations": [], "idea": _clean_idea(idea)}
    if token_budget_value is not None:
        try:
            data["token_budget"] = runtime_settings.token_budget(token_budget_value)
        except ValueError as exc:
            raise Invalid(f"token_budget: {exc}", code="invalid_budget") from exc
    _save(project, data)
    audit(session, action="incubation.enroll", target_type="project", target_id=project.id, actor_id=actor,
          after={"stage": stage, "reason": reason})
    return project


def move(session: Session, project_id: int, to: str, *, reason: str = "", force: bool = False,
         actor: str) -> Project:
    project = _get(session, project_id)
    data = record(project)
    if data is None:
        raise NotFound("这个项目不在孵化里 (not in the incubator)")
    why = gate(session, project, data, to, actor)
    # force skips the evidence gates, never the shape of the lifecycle or the person-only graduation.
    hard = (to not in STAGES or to == data["stage"] or to not in MOVES[data["stage"]]
            or to == "graduated" and not _person(actor))
    if why and (hard or not force):
        raise Conflict(why, code="incubation_gate")
    _move(session, project, data, to, reason or ("forced: " + why if why else ""), actor)
    return project


def update(session: Session, project_id: int, *, token_budget_value: int | None = None,
           idea: dict[str, Any] | None = None, clear_budget: bool = False, actor: str) -> Project:
    project = _get(session, project_id)
    data = record(project)
    if data is None:
        raise NotFound("这个项目不在孵化里 (not in the incubator)")
    data = dict(data)
    if clear_budget:
        data.pop("token_budget", None)
    elif token_budget_value is not None:
        try:
            data["token_budget"] = runtime_settings.token_budget(token_budget_value)
        except ValueError as exc:
            raise Invalid(f"token_budget: {exc}", code="invalid_budget") from exc
    if idea is not None:
        data["idea"] = {**data.get("idea", {}), **_clean_idea(idea)}
    _save(project, data)
    audit(session, action="incubation.update", target_type="project", target_id=project.id, actor_id=actor,
          after={"token_budget": data.get("token_budget"), "idea": data.get("idea")})
    return project


def evaluate(session: Session, project_id: int, *, score: int, notes: str = "", actor: str) -> Project:
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
        raise Invalid("score must be a whole number from 0 to 100", code="invalid_score")
    project = _get(session, project_id)
    data = record(project)
    if data is None:
        raise NotFound("这个项目不在孵化里 (not in the incubator)")
    evaluations = list(data.get("evaluations", []))
    evaluations.append({"at": _iso(_now()), "score": score, "by": actor, "notes": notes[:4000]})
    data = {**data, "evaluations": evaluations[-EVALUATIONS_KEEP:]}
    _save(project, data)
    audit(session, action="incubation.evaluate", target_type="project", target_id=project.id, actor_id=actor,
          after={"score": score})
    return project


def view(session: Session, project: Project) -> dict[str, Any]:
    data = record(project) or {}
    since = _parse(data.get("since")) or _now()
    used = tokens_used(session, project, data)
    budget = token_budget(session, data)
    evaluations = [e for e in data.get("evaluations", []) if isinstance(e, dict)]
    return {
        "project_id": project.id, "name": project.name, "description": project.description,
        "stage": data.get("stage", ""), "since": data.get("since"), "enrolled_at": data.get("enrolled_at"),
        "days_in_stage": max(0, (_now() - since).days),
        "history": list(data.get("history", []))[-20:], "evaluations": evaluations,
        "latest_score": int(evaluations[-1]["score"]) if evaluations else None,
        "suggestion": suggestion(session, data) if data else "",
        "idea": data.get("idea", {}),
        "tokens_used": used, "token_budget": budget, "over_budget": bool(budget and used >= budget),
        "tasks": task_counts(session, project.id),
        "next_stages": list(MOVES.get(data.get("stage", ""), ())),
        "loop": {k: v for k, v in (data.get("loop") or {}).items()
                 if k in ("round", "trial_task", "iteration_task", "last_issue")},   # ADR-150
        "launch": _launch(project),   # ADR-177
        "module": str(data.get("module") or ""),   # ADR-182: the platform module it graduates as
        "graduation": _graduation(session, project, data),
    }


def _graduation(session: Session, project: Project, data: dict[str, Any]) -> dict[str, Any] | None:
    if data.get("stage") not in ("graduating", "graduated"):
        return None
    from app.services import graduation

    try:
        return graduation.status(session, project, data)
    except Exception:   # noqa: BLE001 - one broken record must not break the incubator page
        log.warning("graduation status of project %s failed", project.id, exc_info=True)
        return None


def _launch(project: Project) -> dict[str, str]:
    from app.services import launch

    try:
        return launch.info(project)
    except Exception:   # noqa: BLE001 - a broken repository must not break the incubator page
        log.warning("launch info for project %s failed", project.id, exc_info=True)
        return {}


def overview(session: Session) -> dict[str, Any]:
    projects = list(session.scalars(select(Project).order_by(Project.id)))
    enrolled = [p for p in projects if record(p)]
    items = [view(session, p) for p in enrolled]
    counts = {s: 0 for s in STAGES}
    for it in items:
        counts[it["stage"]] += 1
    return {
        "projects": items,
        "counts": counts,
        "active": sum(counts[s] for s in ACTIVE),
        "enabled": bool(runtime_settings.get(session, "incubator_enabled")),
        "max_active": int(runtime_settings.get(session, "incubator_max_active")),
        "graduate_score": int(runtime_settings.get(session, "incubator_graduate_score")),
        "freeze_days": int(runtime_settings.get(session, "incubator_freeze_days")),
        "others": [{"id": p.id, "name": p.name} for p in projects if not record(p)],
        "quota": _quota(session),   # ADR-190
    }


def _quota(session: Session) -> dict[str, Any]:
    from app.services import portfolio

    return portfolio.quota(session)


# --------------------------------------------------------------------------- checks used elsewhere


def start_refusal(session: Session, project_id: int) -> str:
    """Why a task of this project may not start now (frozen / archived), else empty."""
    project = session.get(Project, project_id)
    data = record(project) if project is not None else None
    if data and data["stage"] in STOPPED:
        label = {"frozen": "已冻结", "archived": "已归档"}[data["stage"]]
        return (f"项目{label}，不再开新任务；在“孵化”页把它恢复到研发或试用再开始 "
                f"(the project is {data['stage']} in the incubator)")
    return ""


def over_budget(session: Session, project_id: int) -> str:
    """Why no further real run may start for this project (its incubation token budget), else empty."""
    project = session.get(Project, project_id)
    data = record(project) if project is not None else None
    if not data or project is None:
        return ""
    budget = token_budget(session, data)
    if not budget:
        return ""
    used = tokens_used(session, project, data)
    if used < budget:
        return ""
    return (f"usage_limit: incubated project {project.name!r} used {used:,} tokens "
            f"(its incubation budget {budget:,}); raise it on the Incubator page, then retry")


def tick(session: Session, now: datetime | None = None) -> list[tuple[int, str]]:
    """The moves the platform makes by itself, once a minute:
    立项 → 研发 once it has tasks; 研发 → 试用 when every task is finished; 冻结 → 归档 after incubator_freeze_days."""
    now = now or _now()
    moved: list[tuple[int, str]] = []
    freeze_days = int(runtime_settings.get(session, "incubator_freeze_days"))
    for project in session.scalars(incubated().with_for_update(skip_locked=True)):
        data = record(project)
        if not data:
            continue
        if data["stage"] == "founded" and task_counts(session, project.id)["total"]:
            _move(session, project, data, "building", "已开始任务，进入研发 (tasks started)", "platform")
            moved.append((project.id, "building"))
        elif data["stage"] == "building" and not gate(session, project, data, "trial", "platform"):
            _move(session, project, data, "trial", "所有任务已完成，进入试用 (all tasks finished)", "platform")
            moved.append((project.id, "trial"))
        elif data["stage"] == "frozen":
            since = _parse(data.get("since"))
            if since is not None and now - since >= timedelta(days=freeze_days):
                _move(session, project, data, "archived",
                      f"冻结满 {freeze_days} 天，自动归档 (frozen for {freeze_days} days)", "platform")
                moved.append((project.id, "archived"))
    return moved
