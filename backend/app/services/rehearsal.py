"""开工前预演 (ADR-183): the Rehearsal Desk (预演台) method run on the platform's own tasks, in shadow mode.

The 预演台 pilot graduates as this step (incubator plan, 第一个试点). Before a task starts, it is rehearsed the way
预演台 does it for a person's work, with no model and no tokens:

* 按代价决定预演多深: a small task is not rehearsed, a normal one keeps at most 3 risks, a big one all of them.
* 三问 → ◇ 前提偏差 (things to ask before starting): 谁用 / 何时要 / 怎样算完成, when the task leaves one open or
  its acceptance criteria are vague.
* □ 执行失误 → 守卫 (checks along the way): the experience library's lessons that fit this task (ADR-140).

Shadow mode only records the prediction on the task (metadata_json.rehearsal); nothing reaches the agents and no
task changes. When tasks end, ``stats`` compares the predictions with what really went wrong (review findings
that sent it back, failed tests, retries, failure): 命中率 = the share of tasks with real problems whose problem
was predicted. That number and the cost (0 tokens: rules only) are the graduation evidence the plan asks for
(≥30 % hit rate, ≤10 % extra tokens). ``rehearsal_mode`` is off by default.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Review, ReviewFinding, Task, TaskRetro
from app.services import runtime_settings

log = logging.getLogger(__name__)

KEY = "rehearsal"
MIN_SAMPLES = 5          # tasks with real problems before a hit rate means anything
MAX_NORMAL = 3           # risks kept for a normal task (预演台: 一般任务最多选 3 个风险)
MATCH = 0.12             # word overlap between a predicted risk and a real problem that counts as predicted
LESSON_FIT = 0.06        # a lesson fits the task from this word overlap on

_WHO = re.compile(r"谁|用户|使用者|给.{0,12}用|主人|老板|客户|团队|同事|for (the )?(user|owner|team|customer)|"
                  r"\buser|\bowner|\bcustomer|\bclient|\bstakeholder", re.I)
_WHEN = re.compile(r"截止|之前|以前|今天|明天|今晚|本周|下周|周[一二三四五六日天]|月底|\d+\s*[号日]|deadline|\bby\b|"
                   r"\bbefore\b|\bdue\b|\btoday\b|\btomorrow\b|\bASAP\b|紧急|马上|尽快", re.I)
_VAGUE = re.compile(r"^(优化|完善|改进|更好|更好用|好用|正常|没问题|整理好|搞定|弄好|做好)$|"
                    r"^(works?|better|improve|clean ?up|ok|done)$|"
                    r"尽量|适当|合理|友好|等等|之类|etc\.?$|as needed|if possible", re.I)
_PREMISE_WORDS = re.compile(r"需求|验收|理解|误解|不清|含糊|范围|口径|预期|不是要的|没说|要求|scope|requirement|"
                            r"acceptance|spec|ambigu|clarif|expect|misunderst|intended", re.I)


def mode(session: Session) -> str:
    return str(runtime_settings.get(session, "rehearsal_mode"))


def clear_criteria(task: Task) -> bool:
    criteria = [str(c).strip() for c in task.acceptance_criteria or []]
    return bool(criteria) and not any(len(c) < 3 or _VAGUE.search(c) for c in criteria)


def size(task: Task) -> str:
    """预演台's 出错代价: 小 skips the rehearsal, 中 keeps 3 risks, 大 keeps them all."""
    desc = task.description or ""
    criteria = task.acceptance_criteria or []
    if task.priority <= 1 or len(desc) > 1500 or len(criteria) >= 8:
        return "large"
    if len(desc) < 20 and len(criteria) <= 1 and clear_criteria(task):
        return "small"   # a small, clearly defined job; vague or missing criteria are worth a rehearsal
    return "medium"


def _premise(task: Task) -> list[dict[str, str]]:
    text = f"{task.title}\n{task.description}"
    risks: list[dict[str, str]] = []
    criteria = [str(c).strip() for c in task.acceptance_criteria or [] if str(c).strip()]
    if not criteria:
        risks.append({"kind": "premise", "q": "done", "route": "ask",
                      "text": "怎样算完成没写（没有验收标准）：开工前先定下能检查的完成标准"})
    else:
        vague = [c for c in criteria if len(c) < 3 or _VAGUE.search(c)]
        if vague:
            risks.append({"kind": "premise", "q": "done", "route": "ask",
                          "text": f"验收标准含糊（“{vague[0][:40]}”）：开工前问清怎样算可用"})
    if not _WHO.search(text):
        risks.append({"kind": "premise", "q": "who", "route": "ask",
                      "text": "谁用这个结果、拿它做什么没写：开工前确认使用者和用途，避免做成别人不要的样子"})
    if task.due_at is None and not _WHEN.search(text):
        risks.append({"kind": "premise", "q": "when", "route": "ask",
                      "text": "什么时候要可用版本没写：先确认最晚何时要、要先交哪一部分"})
    return risks


def _guards(session: Session, task: Task) -> list[dict[str, str]]:
    from app.services import learning

    text = f"{task.title} {task.description} {' '.join(task.acceptance_criteria or [])}"
    out: list[dict[str, str]] = []
    for lesson in learning.lessons_for(session, task, limit=8):
        if learning.similarity(lesson.text, text) >= LESSON_FIT or lesson.project_id == task.project_id:
            out.append({"kind": "execution", "route": "guard", "source": f"lesson:{lesson.id}",
                        "text": f"守卫：{lesson.text[:240]}"})
    return out


def rehearse(session: Session, task: Task) -> dict[str, Any]:
    """The rehearsal of one task (pure: does not save it)."""
    cost = size(task)
    risks: list[dict[str, str]] = []
    if cost != "small":
        risks = _premise(task) + _guards(session, task)
        if cost == "medium":
            risks = risks[:MAX_NORMAL]
    return {"mode": "shadow", "at": datetime.now(UTC).isoformat(), "size": cost, "risks": risks, "tokens": 0}


def on_start(session: Session, task: Task) -> None:
    """Hook from tasks.start_task. Shadow mode: record the prediction once per task; never stops a task."""
    try:
        if mode(session) != "shadow" or KEY in (task.metadata_json or {}):
            return
        if (task.metadata_json or {}).get("kind") == "goal":
            return   # a goal is split into tasks; those are rehearsed
        with session.begin_nested():
            task.metadata_json = {**(task.metadata_json or {}), KEY: rehearse(session, task)}
    except Exception:  # noqa: BLE001 - shadow mode must never break starting a task
        log.exception("rehearsal of task %s failed", task.id)


def _problems(session: Session, task: Task, retro: TaskRetro) -> list[str]:
    """What really went wrong in a finished task, as text to compare predictions with ([] = it went cleanly)."""
    rough = (retro.outcome != "completed" or not retro.first_pass or retro.test_failures or retro.auto_retries
             or retro.arbitrations)
    if not rough:
        return []
    out = [s for s in retro.shortfalls or [] if s]
    found = session.scalars(select(ReviewFinding.summary).join(Review, Review.id == ReviewFinding.review_id)
                            .where(Review.task_id == task.id, Review.verdict != "pass").limit(30))
    out += [f for f in found if f]
    return out or ["出过问题"]


def predicted(risks: list[dict[str, Any]], problems: list[str]) -> bool:
    from app.services import learning

    for risk in risks:
        text = str(risk.get("text", ""))
        for problem in problems:
            if learning.similarity(text, problem) >= MATCH:
                return True
            if risk.get("kind") == "premise" and _PREMISE_WORDS.search(problem):
                return True   # a requirement problem, and the rehearsal said to ask first
    return False


def stats(session: Session, days: int = 60, now: datetime | None = None, recent: int = 15) -> dict[str, Any]:
    """Shadow-mode results over the last ``days``: how many real problems were predicted, at what cost."""
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    rehearsed = 0
    rows: list[dict[str, Any]] = []
    problem_tasks = predicted_n = clean = flagged_clean = 0
    tokens_spent = 0
    task_tokens = 0
    for task in session.scalars(select(Task).where(Task.created_at >= since,
                                                   Task.metadata_json.has_key(KEY))   # type: ignore[attr-defined]
                                .order_by(Task.id.desc())):
        r = (task.metadata_json or {}).get(KEY)
        if not isinstance(r, dict):
            continue
        rehearsed += 1
        risks = [x for x in r.get("risks") or [] if isinstance(x, dict)]
        tokens_spent += int(r.get("tokens") or 0)
        retro = session.scalar(select(TaskRetro).where(TaskRetro.task_id == task.id))
        outcome = ""
        hit: bool | None = None
        if retro is not None and not retro.simulated:
            task_tokens += int(retro.tokens or 0)
            problems = _problems(session, task, retro)
            if problems:
                problem_tasks += 1
                hit = predicted(risks, problems)
                predicted_n += int(hit)
                outcome = "problem"
            else:
                clean += 1
                flagged_clean += int(bool(risks))
                outcome = "clean"
        if len(rows) < recent:
            rows.append({"task_id": task.id, "title": task.title, "size": r.get("size", ""), "risks": risks,
                         "outcome": outcome, "hit": hit, "at": r.get("at")})
    return {"mode": mode(session), "days": days, "rehearsed": rehearsed, "problem_tasks": problem_tasks,
            "predicted": predicted_n, "hit_rate": (predicted_n / problem_tasks) if problem_tasks else None,
            "clean_tasks": clean, "flagged_clean": flagged_clean,
            "extra_cost_pct": (100.0 * tokens_spent / task_tokens) if task_tokens else 0.0,
            "min_samples": MIN_SAMPLES, "recent": rows}
