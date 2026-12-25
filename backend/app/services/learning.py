"""Result evaluation and self-improvement (ADR-140).

When a task ends the platform writes a retrospective from its own record: did it reach the goal, in how many
review rounds, what the reviewers found, whether an arbiter had to settle it, retries, time and cost. Blocking
review findings become lessons in an experience library; later tasks of the same project get the most relevant
lessons in their developer, reviewer and planner prompts, so the same mistake is checked for up front instead
of being found (again) by a reviewer. Each lesson keeps score: given to how many tasks, how often the problem
came back anyway. The same record ranks the agents per kind of task, and new work goes to the one with the
best results while it has room (time for accuracy, not raw model cleverness).
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    AgentAssignment,
    AgentRun,
    Approval,
    Lesson,
    Review,
    ReviewFinding,
    Task,
    TaskEvent,
    TaskRetro,
    UsageRecord,
)

BLOCKING = {"critical", "major"}
MAX_INJECTED = 8
MAX_LESSONS_PER_TASK = 5
SIMILAR = 0.5
UNVERIFIED_CAP = 60      # ADR-153: the best score for a delivery that says it was never run for real
MIN_SAMPLES = 3          # results-based dispatch needs this many finished tasks of an agent first
PRIOR_WEIGHT = 2         # ... and pulls small samples towards the middle

CATEGORIES: list[tuple[str, tuple[str, ...]]] = [
    ("docs", ("文档", "报告", "说明", "方案", "ppt", "doc", "report", "readme", "spec", "slides", "markdown")),
    ("tests", ("测试", "test", "e2e", "pytest", "playwright", "coverage", "单测")),
    ("frontend", ("前端", "页面", "界面", "按钮", "样式", "布局", "ui", "css", "react", "tsx", "frontend", "手机",
                  "大屏")),
    ("backend", ("后端", "接口", "数据库", "api", "sql", "backend", "worker", "迁移", "migration", "服务", "server")),
    ("ops", ("部署", "docker", "脚本", "ci", "备份", "deploy", "script", "运维", "监控")),
]


def categorize(task: Task) -> str:
    """A coarse kind of task, so results can say which agent suits which kind of work."""
    if (task.metadata_json or {}).get("kind") == "document":
        return "docs"
    text = f"{task.title} {task.description}".lower()
    ascii_words = set(re.findall(r"[a-z0-9]+", text))
    best, hits = "general", 0
    for name, words in CATEGORIES:
        # Latin keywords match whole words only ("ui" is not in "build"); Chinese ones anywhere.
        n = sum(1 for w in words if (w in ascii_words if w.isascii() else w in text))
        if n > hits:
            best, hits = name, n
    return best


_WORD = re.compile(r"[a-z0-9_]{3,}")
_CJK = re.compile(r"[一-鿿]+")
_STOP = {"the", "and", "for", "with", "that", "this", "not", "are", "should", "must", "when", "from", "into",
         "file", "line", "code", "missing", "does", "has", "have", "add"}


def _tokens(text: str) -> set[str]:
    low = text.lower()
    out = {w for w in _WORD.findall(low) if w not in _STOP}
    for run in _CJK.findall(low):
        out.update(run[i:i + 2] for i in range(len(run) - 1))
    return out


def similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _enabled(s: Session, key: str) -> bool:
    from app.services import runtime_settings

    return bool(runtime_settings.get(s, key))


# --------------------------------------------------------------------------- experience library
def add_lesson(s: Session, *, project_id: int | None, text: str, origin: str, category: str = "",
               task_id: int | None = None) -> Lesson:
    """Add a lesson, or count it again when a similar one exists in the same project."""
    text = " ".join(text.split())[:600]
    q = select(Lesson).where(Lesson.project_id.is_(None) if project_id is None else Lesson.project_id == project_id)
    for lesson in s.scalars(q):
        if similarity(lesson.text, text) >= SIMILAR:
            if task_id is not None and task_id not in (lesson.source_task_ids or []):
                lesson.hits += 1
                lesson.source_task_ids = [*(lesson.source_task_ids or []), task_id][-20:]
            lesson.updated_at = func.now()
            if origin == "manual":
                lesson.status = "active"
            return lesson
    lesson = Lesson(project_id=project_id, text=text, origin=origin, category=category,
                    source_task_ids=[task_id] if task_id is not None else [], hits=1)
    s.add(lesson)
    s.flush()
    return lesson


def lessons_for(s: Session, task: Task, limit: int = MAX_INJECTED) -> list[Lesson]:
    """The active lessons most worth telling this task: same project (or platform-wide), relevant words, often seen,
    written by a person, and not a lesson that keeps failing to help."""
    rows = list(s.scalars(select(Lesson).where(
        Lesson.status == "active", or_(Lesson.project_id == task.project_id, Lesson.project_id.is_(None)))))
    if not rows:
        return []
    text = f"{task.title} {task.description} {' '.join(task.acceptance_criteria or [])}"
    cat = categorize(task)

    def rank(lesson: Lesson) -> float:
        score = 3 * similarity(lesson.text, text) + math.log1p(lesson.hits)
        score += 2 if lesson.origin == "manual" else 0
        score += 1 if lesson.category and lesson.category == cat else 0
        if lesson.applied >= 3 and lesson.repeats > lesson.helped:
            score -= 1   # keeps coming back anyway: the wording does not help much
        return score

    return sorted(rows, key=lambda x: (-rank(x), -x.id))[:limit]


def inject(task: Task) -> list[str]:
    """Lessons for a task's prompt. Chosen once per task, so the developer and the reviewer see the same list."""
    from sqlalchemy.orm import object_session

    s = object_session(task)
    if s is None or not _enabled(s, "learning_enabled"):
        return []
    meta = task.metadata_json or {}
    ids = meta.get("lessons_applied")
    if isinstance(ids, list):
        chosen = [x for x in (s.get(Lesson, i) for i in ids) if x is not None and x.status == "active"]
    else:
        chosen = lessons_for(s, task)
        for lesson in chosen:
            lesson.applied += 1
        task.metadata_json = {**meta, "lessons_applied": [x.id for x in chosen]}
    return [x.text for x in chosen]


# --------------------------------------------------------------------------- retrospective
def _score(outcome: str, rounds: int, first_pass: bool, arbitrations: int, retries: int, test_failures: int) -> int:
    """0-100: how well the task reached its goal. Done first time = 100; every detour costs points."""
    if outcome != "completed":
        return 10 if outcome == "failed" else 0
    score = 100
    if not first_pass:
        score -= 10
    score -= min(30, 10 * max(0, rounds - 1))
    score -= 15 * min(arbitrations, 2)
    score -= min(15, 5 * retries)
    score -= min(10, 5 * test_failures)
    return max(40, score)


def retrospect(s: Session, task: Task, outcome: str) -> TaskRetro | None:
    """Write (or rewrite) the retrospective of a task that just ended, and learn from it."""
    if not _enabled(s, "learning_enabled") or (task.metadata_json or {}).get("kind") == "goal":
        return None
    runs = list(s.scalars(select(AgentRun).where(AgentRun.task_id == task.id).order_by(AgentRun.id)))
    dev_runs = [r for r in runs if r.role in ("developer", "fixer")]
    if not dev_runs:
        return None   # cancelled before any work: nothing to learn
    reviews = list(s.execute(
        select(Review, AgentRun.role).join(AgentRun, AgentRun.id == Review.run_id)
        .where(Review.task_id == task.id).order_by(Review.id)).all())
    first = [(r, role) for r, role in reviews if r.cycle == 1]
    # Sent back by the owner's local CI after the review had passed: not right the first time either (ADR-262).
    ci_reworks = s.scalar(select(func.count()).select_from(TaskEvent).where(
        TaskEvent.task_id == task.id, TaskEvent.event_type == "task.local_ci_failed",
        TaskEvent.payload["status"].astext == "failed")) or 0
    first_reviewed = bool(first) and all(r.verdict == "pass" for r, _ in first)
    first_pass = first_reviewed and not ci_reworks
    rounds = max((r.cycle for r, _ in reviews), default=0)
    sent_back = [r.id for r, _ in reviews if r.verdict != "pass"]
    findings = list(s.scalars(select(ReviewFinding).where(ReviewFinding.review_id.in_([r.id for r, _ in reviews]))
                              .order_by(ReviewFinding.id))) if reviews else []
    blocking = [f for f in findings if f.severity.lower() in BLOCKING and f.review_id in sent_back]
    minor = [f for f in findings if f.severity.lower() not in BLOCKING]
    arbitrations = s.scalar(select(func.count()).select_from(TaskEvent).where(
        TaskEvent.task_id == task.id, TaskEvent.event_type == "approval.arbitrated")) or 0
    retries = int((task.metadata_json or {}).get("auto_retries") or 0)
    test_failures = sum(1 for r in dev_runs if r.tests_passed is False)
    started = min(r.started_at for r in runs)
    duration = int((datetime.now(UTC) - started).total_seconds())
    tokens, cost = s.execute(
        select(func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                      + func.coalesce(UsageRecord.output_tokens, 0)), 0),
               func.coalesce(func.sum(UsageRecord.estimated_cost), 0))
        .join(AgentRun, AgentRun.id == UsageRecord.run_id)
        .where(AgentRun.task_id == task.id, UsageRecord.source_accuracy != "simulated")).one()

    def who(role: str) -> str:
        a = s.scalar(select(AgentAssignment.agent_instance_id).where(
            AgentAssignment.task_id == task.id, AgentAssignment.role == role, AgentAssignment.active))
        return a or ""

    last_dev = dev_runs[-1]
    category = categorize(task)
    went_well: list[str] = []
    shortfalls: list[str] = []
    if outcome == "completed":
        went_well.append("目标达成，已交付")
    if first_reviewed:
        went_well.append("第一次提交就通过了评审")
    if not test_failures and not ci_reworks and outcome == "completed":
        went_well.append("测试一次通过")
    if not arbitrations and outcome == "completed":
        went_well.append("没有僵持，不需要仲裁")
    if outcome == "failed":
        shortfalls.append(f"任务失败：{task.state_reason[:200]}")
    elif outcome == "cancelled":
        why = (task.state_reason or "").removeprefix("已取消：").strip()
        shortfalls.append(f"任务已取消，没有交付：{why[:200]}" if why else "任务已取消，没有交付")
    if reviews and not first_reviewed:
        shortfalls.append(f"第一次提交没通过评审，共用了 {rounds} 轮")
    for f in blocking[:3]:
        shortfalls.append(f"评审指出：{f.summary[:160]}")
    if ci_reworks:
        shortfalls.append(f"评审通过后，本机 CI 没过 {ci_reworks} 次，退回返工")
    if arbitrations:
        shortfalls.append(f"开发和评审僵持，靠仲裁裁决了 {arbitrations} 次")
    if test_failures:
        shortfalls.append(f"测试失败 {test_failures} 次")
    if retries:
        shortfalls.append(f"中途出错，平台自动重试了 {retries} 次")
    # ADR-153: delivered, but its own documents say it never ran for real: not a full success.
    last_final = s.scalar(select(Approval).where(Approval.task_id == task.id, Approval.category == "final")
                          .order_by(Approval.id.desc()).limit(1))
    unverified = bool(last_final and (last_final.snapshot or {}).get("unverified"))
    if unverified and outcome == "completed":
        shortfalls.append("交付文档写着“未真实执行/未联调”：没在真实环境跑通就交付了")

    # Learn: every blocking problem a reviewer sent the work back for is a lesson for the next tasks.
    lesson_ids: list[int] = []
    seen: list[str] = []
    for f in blocking:
        if len(lesson_ids) >= MAX_LESSONS_PER_TASK or any(similarity(f.summary, x) >= SIMILAR for x in seen):
            continue
        seen.append(f.summary)
        text = f.summary.removeprefix("[arbiter] ").strip()
        if f.suggestion:
            text += f" —— 做法：{f.suggestion[:200]}"
        origin = "arbiter" if f.summary.startswith("[arbiter]") else "review"
        lesson = add_lesson(s, project_id=task.project_id, text=text, origin=origin, category=category,
                            task_id=task.id)
        if lesson.id not in lesson_ids:
            lesson_ids.append(lesson.id)

    # Score the lessons this task was given: did the problem come back anyway?
    meta = task.metadata_json or {}
    for lid in [] if meta.get("lessons_scored") else meta.get("lessons_applied") or []:
        given = s.get(Lesson, lid)
        if given is None:
            continue
        problem = given.text.split(" —— 做法：")[0]
        if any(similarity(problem, f.summary) >= SIMILAR for f in blocking):
            given.repeats += 1
        elif outcome == "completed":
            given.helped += 1

    if meta.get("lessons_applied") and outcome != "cancelled":
        task.metadata_json = {**meta, "lessons_scored": True}

    retro = s.scalar(select(TaskRetro).where(TaskRetro.task_id == task.id))
    if retro is None:
        retro = TaskRetro(task_id=task.id, project_id=task.project_id, outcome=outcome)
        s.add(retro)
    retro.outcome = outcome
    retro.category = category
    retro.rounds = rounds
    retro.first_pass = first_pass
    retro.blocking_findings = len(blocking)
    retro.minor_findings = len(minor)
    retro.arbitrations = arbitrations
    retro.auto_retries = retries
    retro.test_failures = test_failures
    retro.duration_seconds = duration
    retro.tokens = int(tokens or 0)
    retro.cost_usd = float(cost or 0)
    retro.developer_agent_id = who("developer") or last_dev.agent_instance_id
    retro.reviewer_agent_id = who("reviewer")
    retro.model = last_dev.model or ""
    retro.simulated = all(r.adapter == "mock" for r in dev_runs)
    retro.score = _score(outcome, rounds, first_pass, arbitrations, retries, test_failures)
    if unverified:
        retro.score = min(retro.score, UNVERIFIED_CAP)
    retro.went_well = went_well
    retro.shortfalls = shortfalls
    retro.lesson_ids = lesson_ids
    retro.created_at = func.now()
    s.flush()

    from app.services.events import append_event

    append_event(s, task, "task.retrospective", {"score": retro.score, "outcome": outcome, "rounds": rounds,
                                                 "first_pass": first_pass, "lessons": lesson_ids})
    # An agent's own self-review: what general rule would have avoided the detours (only when there were any).
    if outcome == "completed" and shortfalls and retro.reviewer_agent_id and _enabled(s, "ai_reflection"):
        from app.workers import queue

        retro.reflection_status = "pending"
        queue.enqueue(s, kind="reflect", task_id=task.id, dedupe_key=f"reflect:{task.id}:{task.version}",
                      payload={})
    return retro


def on_task_end(s: Session, task: Task, dst: str) -> None:
    """Hook from task_state.transition: never lets a retrospective problem break a state change."""
    import logging

    try:
        with s.begin_nested():
            retrospect(s, task, dst)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("retrospective of task %s failed", task.id)


# Lines that only a delivered task may say (ADR-179: task #21's retrospective said "目标达成，已交付" after the
# task had been corrected to cancelled, right under a "做不下去" verdict).
SUCCESS_ONLY = ("目标达成，已交付", "测试一次通过", "没有僵持，不需要仲裁")


def consistent_lines(outcome: str, went_well: list[str], shortfalls: list[str]) -> tuple[list[str], list[str]]:
    """The retrospective's lists as they must read for `outcome`: no success claims for an undelivered task."""
    if outcome == "completed":
        return list(went_well), list(shortfalls)
    good = [x for x in went_well if x not in SUCCESS_ONLY]
    bad = list(shortfalls)
    if not any(x.startswith(("任务失败", "任务已取消", "任务被取消")) for x in bad):
        bad.insert(0, "任务失败，没有交付" if outcome == "failed" else "任务已取消，没有交付")
    return good, bad


def retro_view(r: TaskRetro, lessons: dict[int, Lesson] | None = None) -> dict[str, Any]:
    went_well, shortfalls = consistent_lines(r.outcome, list(r.went_well or []), list(r.shortfalls or []))
    return {
        "task_id": r.task_id, "project_id": r.project_id, "outcome": r.outcome, "category": r.category,
        "score": r.score, "rounds": r.rounds, "first_pass": r.first_pass, "blocking_findings": r.blocking_findings,
        "minor_findings": r.minor_findings, "arbitrations": r.arbitrations, "auto_retries": r.auto_retries,
        "test_failures": r.test_failures, "duration_seconds": r.duration_seconds, "tokens": r.tokens,
        "cost_usd": float(r.cost_usd or 0), "developer_agent_id": r.developer_agent_id,
        "reviewer_agent_id": r.reviewer_agent_id, "model": r.model, "simulated": r.simulated,
        "went_well": went_well, "shortfalls": shortfalls, "lesson_ids": r.lesson_ids,
        "lessons": [lessons[i].text for i in r.lesson_ids if lessons and i in lessons],
        "reflection": r.reflection, "reflection_status": r.reflection_status,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def lesson_view(x: Lesson) -> dict[str, Any]:
    eff = round(x.helped / (x.helped + x.repeats), 3) if x.helped + x.repeats else None
    return {"id": x.id, "project_id": x.project_id, "text": x.text, "category": x.category, "origin": x.origin,
            "status": x.status, "hits": x.hits, "applied": x.applied, "helped": x.helped, "repeats": x.repeats,
            "effectiveness": eff, "source_task_ids": x.source_task_ids,
            "title": x.title, "symptom": x.symptom, "root_cause": x.root_cause, "check_hint": x.check_hint,
            "incidents": x.incidents,
            "created_at": x.created_at.isoformat() if x.created_at else None,
            "updated_at": x.updated_at.isoformat() if x.updated_at else None}


# --------------------------------------------------------------------------- evaluation
def _rate(n: int, d: int) -> float | None:
    return round(n / d, 3) if d else None


def _agg(rows: list[TaskRetro]) -> dict[str, Any]:
    done = [r for r in rows if r.outcome == "completed"]
    reviewed = [r for r in rows if r.rounds]
    return {
        "tasks": len(rows), "completed": len(done), "failed": sum(r.outcome == "failed" for r in rows),
        "completion_rate": _rate(len(done), len(rows)),
        "first_pass_rate": _rate(sum(r.first_pass for r in reviewed), len(reviewed)),
        "avg_rounds": round(sum(r.rounds for r in reviewed) / len(reviewed), 2) if reviewed else None,
        "arbitration_rate": _rate(sum(r.arbitrations > 0 for r in rows), len(rows)),
        "avg_score": round(sum(r.score for r in rows) / len(rows), 1) if rows else None,
        "avg_minutes": round(sum(r.duration_seconds for r in done) / len(done) / 60, 1) if done else None,
        "tokens": sum(int(r.tokens or 0) for r in rows),
        "cost_usd": round(sum(float(r.cost_usd or 0) for r in rows), 2),
    }


def _fit(rows: list[TaskRetro]) -> float:
    """0..1, small samples pulled to 0.5: first-pass rate and goal score together."""
    if not rows:
        return 0.5
    val = sum(0.5 * r.first_pass + 0.5 * r.score / 100 for r in rows)
    return (val + 0.5 * PRIOR_WEIGHT) / (len(rows) + PRIOR_WEIGHT)


def _window(s: Session, days: int, now: datetime | None = None) -> list[TaskRetro]:
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    return list(s.scalars(select(TaskRetro).where(TaskRetro.created_at >= since).order_by(TaskRetro.id)))


def developer_fit(s: Session, agent_ids: list[str], category: str, days: int = 60) -> dict[str, tuple[float, int]]:
    """Per agent: (fit 0..1, sample size) on this kind of task, or on all tasks while it has too few of this kind."""
    # ADR-181: only real work counts. A run the Mock did (a mock agent, or a real one degraded to the Mock while
    # its provider was down) always "passes", and would send real work to whoever had the most simulated runs.
    rows = [r for r in _window(s, days)
            if r.developer_agent_id in agent_ids and r.outcome != "cancelled" and not r.simulated]
    out: dict[str, tuple[float, int]] = {}
    for a in agent_ids:
        mine = [r for r in rows if r.developer_agent_id == a]
        same = [r for r in mine if r.category == category]
        use = same if len(same) >= MIN_SAMPLES else mine
        out[a] = (_fit(use), len(use)) if len(use) >= MIN_SAMPLES else (0.5, len(use))
    return out


def overview(s: Session, days: int = 30, project_id: int | None = None) -> dict[str, Any]:
    rows = _window(s, days)
    if project_id is not None:
        rows = [r for r in rows if r.project_id == project_id]
    real = [r for r in rows if not r.simulated]
    # Trend: is it getting better? One point per week (per day for short windows).
    step = 1 if days <= 14 else 7
    now = datetime.now(UTC)
    trend = []
    for i in range(days // step - 1, -1, -1):
        lo, hi = now - timedelta(days=(i + 1) * step), now - timedelta(days=i * step)
        part = [r for r in rows if lo <= r.created_at < hi]
        a = _agg(part)
        trend.append({"start": lo.date().isoformat(), "tasks": a["tasks"], "first_pass_rate": a["first_pass_rate"],
                      "avg_score": a["avg_score"], "avg_rounds": a["avg_rounds"]})
    by_agent: dict[str, list[TaskRetro]] = defaultdict(list)
    by_model: dict[str, list[TaskRetro]] = defaultdict(list)
    for r in rows:
        by_agent[r.developer_agent_id].append(r)
        by_model[r.model or "unknown"].append(r)
    since = now - timedelta(days=days)
    # Reviewer accuracy: a pass the con side (challenger) then overturned in the same round is a miss.
    reviews = s.execute(select(Review, AgentRun.role).join(AgentRun, AgentRun.id == Review.run_id)
                        .where(Review.created_at >= since)).all()
    rev_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"reviews": 0, "sent_back": 0, "missed": 0})
    con = {(r.task_id, r.cycle): r.verdict for r, role in reviews if role == "challenger"}
    for r, role in reviews:
        st = rev_stats[r.reviewer_agent_id]
        st["reviews"] += 1
        st["sent_back"] += r.verdict != "pass"
        if role == "reviewer" and r.verdict == "pass" and con.get((r.task_id, r.cycle), "pass") != "pass":
            st["missed"] += 1
    follow_ups = s.scalars(select(Task.metadata_json["follow_up_of"].astext).where(
        Task.created_at >= since, Task.metadata_json.has_key("follow_up_of"))).all()
    redo: dict[str, int] = defaultdict(int)
    dev_of = {r.task_id: r.developer_agent_id for r in rows}
    for fid in follow_ups:
        if fid and fid.isdigit() and int(fid) in dev_of:
            redo[dev_of[int(fid)]] += 1
    agents = []
    for agent_id in sorted(set(by_agent) | set(rev_stats)):
        mine = by_agent.get(agent_id, [])
        cats: dict[str, list[TaskRetro]] = defaultdict(list)
        for r in mine:
            cats[r.category].append(r)
        rv = rev_stats.get(agent_id, {"reviews": 0, "sent_back": 0, "missed": 0})
        agents.append({
            "agent_id": agent_id, "as_developer": _agg(mine), "fit": round(_fit(mine), 3),
            "follow_ups": redo.get(agent_id, 0),
            "by_category": {c: {"tasks": len(v), "first_pass_rate": _agg(v)["first_pass_rate"],
                                "avg_score": _agg(v)["avg_score"]} for c, v in cats.items()},
            "as_reviewer": {**rv, "miss_rate": _rate(rv["missed"], rv["reviews"])},
        })
    recs = []
    for cat in sorted({r.category for r in rows}):
        cands = [(a, [r for r in v if r.category == cat]) for a, v in by_agent.items()]
        cands = [(a, v) for a, v in cands if len(v) >= 2]
        if len(cands) < 2:
            continue   # a choice needs at least two agents with a record on this kind of task
        best, v = max(cands, key=lambda x: (_fit(x[1]), len(x[1])))
        agg = _agg(v)
        recs.append({"category": cat, "agent_id": best, "tasks": len(v), "first_pass_rate": agg["first_pass_rate"],
                     "avg_score": agg["avg_score"]})
    lesson_q = select(Lesson)
    if project_id is not None:
        lesson_q = lesson_q.where(or_(Lesson.project_id == project_id, Lesson.project_id.is_(None)))
    lessons = list(s.scalars(lesson_q))
    lmap = {x.id: x for x in lessons}
    recent = sorted(rows, key=lambda r: r.id, reverse=True)[:20]
    titles: dict[int, str] = {}
    if recent:
        titles = {tid: title for tid, title in
                  s.execute(select(Task.id, Task.title).where(Task.id.in_([r.task_id for r in recent]))).all()}
    return {
        "days": days, "summary": _agg(rows), "real_summary": _agg(real), "simulated_tasks": len(rows) - len(real),
        "trend": trend, "agents": agents,
        "models": [{"model": m, **_agg(v)} for m, v in sorted(by_model.items())],
        "recommendations": recs,
        "lessons": {"active": sum(1 for x in lessons if x.status == "active"), "total": len(lessons),
                    "learned_in_window": len([x for x in lessons if x.created_at and x.created_at >= since]),
                    "applied": sum(x.applied for x in lessons), "helped": sum(x.helped for x in lessons),
                    "repeats": sum(x.repeats for x in lessons)},
        "recent": [{**retro_view(r, lmap), "title": titles.get(r.task_id, "")} for r in recent],
    }
