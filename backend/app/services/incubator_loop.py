"""The incubator's trial → evaluate → iterate loop (ADR-150, 每日点子孵化 · 阶段 3).

Runs once a minute in the worker, after ``incubator.tick``. For every incubated project:

* 试用: if it has no trial task for this round, create one: a document task (ADR-036) in which an agent
  writes 5–10 usage scripts from the project's acceptance criteria, runs the project and plays the user,
  and hands in ``trial.json`` (passed / total / score / issues) plus a short report. When the trial task is
  completed, its score becomes an evaluation and the project moves to 评估.
* 评估: the evaluations' suggestion is applied: 冻结 or 毕业候选 at once (they cost nothing); 迭代 only when
  ``incubator_auto_iterate`` is on, otherwise the owner decides (another round spends tokens). Graduation
  itself always waits for a person.
* 迭代: a development task is created from the trial's issues; when it is completed, the project goes back
  to 试用 for the next round.

Tasks the loop creates start in the night window (23:00–08:00, the digest's time zone) unless
``incubator_night_only`` is off; a project that used ``incubator_max_rounds`` trial rounds is frozen.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Project, Task
from app.services import incubator, runtime_settings
from app.services.errors import DomainError

TRIAL_FILE = "trial.json"
NIGHT_START, NIGHT_END = 23, 8


def _zone(session: Session) -> Any:
    from app.services.digest import _zone as digest_zone

    return digest_zone(session)


def night_start(session: Session, now: datetime | None = None) -> str | None:
    """When a task the loop creates should start: None = now (it is night, or the night rule is off),
    else tonight's 23:00 as an ISO time."""
    if not runtime_settings.get(session, "incubator_night_only"):
        return None
    local = (now or datetime.now(UTC)).astimezone(_zone(session))
    if local.hour >= NIGHT_START or local.hour < NIGHT_END:
        return None
    return local.replace(hour=NIGHT_START, minute=0, second=0, microsecond=0).astimezone(UTC).isoformat()


def _criteria(session: Session, project: Project) -> list[str]:
    """The acceptance criteria the project was built against (its goal or tasks), for the trial scripts."""
    seen: list[str] = []
    for t in session.scalars(select(Task).where(Task.project_id == project.id).order_by(Task.id).limit(50)):
        for c in t.acceptance_criteria or []:
            if c not in seen and not (t.metadata_json or {}).get("incubator_loop"):
                seen.append(str(c))
    return seen[:30]


def _create(session: Session, project: Project, *, title: str, description: str, criteria: list[str],
            meta: dict[str, Any], now: datetime | None) -> Task:
    from app.services import tasks as task_svc

    at = night_start(session, now)
    task = task_svc.create_task(session, {
        "project_id": project.id, "title": title[:300], "description": description,
        "acceptance_criteria": criteria, "metadata_json": {**meta, "incubator_loop": True,
                                                           **({"start_at": at} if at else {})},
    })
    if at is None:
        try:
            task_svc.start_task(session, task.id)
        except DomainError:
            pass   # stays ready; the board shows why (no agent etc.)
    return task   # otherwise ready with start_at: the scheduler starts it tonight (ADR-087)


def trial_task(session: Session, project: Project, round_no: int, now: datetime | None = None) -> Task:
    criteria = _criteria(session, project)
    listed = "\n".join(f"- {c}" for c in criteria) or "- （项目没有写验收标准：按 README 和交接文档里的主要流程来）"
    description = (
        f"Trial round {round_no} of the incubated project “{project.name}”. Play its real user.\n\n"
        "1. Read the README / handoff and the acceptance criteria below. Write 5–10 short usage scripts that a "
        "real user would go through (one per main flow, include at least one mistake a user would make).\n"
        "2. Start the project the way its README says and run every script against it for real (commands, HTTP "
        "requests or its tests); note where it breaks, is confusing or is slow.\n"
        f"3. Hand in `{TRIAL_FILE}` in the deliverable folder: {{\"passed\": n, \"total\": n, \"score\": 0-100, "
        "\"issues\": [\"…\"], \"summary\": \"…\"}} where score weighs passed scripts (60), ease of use (25) and "
        "robustness (15); and `trial-report.md` with every script, what happened and the issues, most "
        "important first. Do not change the project's code.\n\n"
        f"Acceptance criteria the project was built against:\n{listed}"
    )
    return _create(session, project, title=f"试用第 {round_no} 轮：{project.name}", description=description,
                   criteria=[f"{TRIAL_FILE} has passed, total, score and issues",
                             "Every script was really run against the project"],
                   meta={"kind": "document", "incubator_trial": round_no}, now=now)


def iteration_task(session: Session, project: Project, issues: list[str], round_no: int,
                   now: datetime | None = None) -> Task:
    listed = "\n".join(f"- {i}" for i in issues[:15]) or "- 按上一轮试用报告里的问题改进"
    return _create(session, project, title=f"迭代第 {round_no} 轮：{project.name}",
                   description=("Improve the project from its last trial. Fix the issues below, most important "
                                "first, in small steps; keep everything that works. Add a test for each fix.\n\n"
                                f"Issues from trial round {round_no}:\n{listed}"),
                   criteria=[f"Fixed: {i}"[:300] for i in issues[:6]] or ["The trial's main issues are fixed"],
                   meta={"incubator_iteration": round_no}, now=now)


def read_trial(session: Session, task: Task) -> dict[str, Any] | None:
    """The trial task's result from its deliverable (trial.json, else a JSON block in any Markdown)."""
    from app.api.tasks import _deliverable_files

    try:
        _, _, _, files = _deliverable_files(session, task.id)
    except Exception:  # noqa: BLE001 - no repository / commit: nothing to read
        return None
    texts = sorted(((name, data.decode("utf-8", "replace")) for name, data, is_text in files if is_text),
                   key=lambda f: not f[0].endswith(TRIAL_FILE))
    for _name, content in texts:
        candidates = [content] + re.findall(r"```(?:json)?\s*(.*?)```", content, flags=re.S)
        for raw in candidates:
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("score"), int | float):
                return {"score": max(0, min(100, int(data["score"]))),
                        "passed": data.get("passed"), "total": data.get("total"),
                        "issues": [str(i)[:300] for i in data.get("issues") or [] if i][:20],
                        "summary": str(data.get("summary", ""))[:1000]}
    return None


def _save(project: Project, data: dict[str, Any]) -> None:
    project.settings_json = {**(project.settings_json or {}), incubator.KEY: data}


UNREADABLE_LIMIT = 2   # trial rounds in a row without a readable trial.json before the project is frozen


def _note(session: Session, project: Project, issue: str) -> bool:
    """Show why the loop waits on the project's card (written once, not every minute)."""
    data = incubator.record(project) or {}
    loop = dict(data.get("loop") or {})
    if loop.get("last_issue") == issue:
        return False
    loop["last_issue"] = issue
    _save(project, {**data, "loop": loop})
    return True


def _ended_task(session: Session, project: Project, data: dict[str, Any], loop: dict[str, Any], task: Task,
                what: str, keys: tuple[str, ...]) -> str:
    """ADR-158: a trial / iteration task that was cancelled or failed for good must not hold the project
    forever. Cancelled: the project is frozen (it spends nothing; moving it back to 试用 / 迭代 resumes the loop
    with a new task). Failed: the card says so; "重试" on the task carries on."""
    if task.state == "cancelled":
        for k in keys:
            loop.pop(k, None)
        loop["last_issue"] = f"{what}任务 #{task.id} 被取消，项目先冻结；移回{what}就会建新任务继续"
        _save(project, {**data, "loop": loop})
        incubator.move(session, project.id, "frozen", actor="platform", reason=loop["last_issue"])
        return "frozen:cancelled"
    if task.state == "failed" and _note(session, project, f"{what}任务 #{task.id} 失败了：在任务页点“重试”继续"):
        return "task_failed"
    return ""


def step(session: Session, now: datetime | None = None) -> list[tuple[int, str]]:
    """One pass of the loop over every incubated project. Returns (project id, what happened).

    ADR-158: each project runs in its own savepoint. A move the gates refuse (e.g. CI of the new version not
    green yet) is shown on the project's card and tried again next minute; it no longer aborts the pass and
    undoes the other projects' progress."""
    done: list[tuple[int, str]] = []
    if not runtime_settings.get(session, "incubator_enabled"):
        return done   # ADR-176: switched off, the loop starts no trial or iteration task
    max_rounds = int(runtime_settings.get(session, "incubator_max_rounds"))
    for project in session.scalars(incubator.incubated().order_by(Project.id).with_for_update(skip_locked=True)):
        try:
            with session.begin_nested():
                done += _step_project(session, project, max_rounds, now)
        except DomainError as exc:
            session.refresh(project)
            if _note(session, project, f"等待：{exc}"):
                done.append((project.id, "waiting"))
    return done


def _held_by_total(session: Session, project: Project) -> bool:
    """ADR-190: over the incubator's total cap, no new trial / iteration task (it would only wait)."""
    from app.services import portfolio

    if not portfolio.over_total(session, project.id):
        return False
    q = portfolio.quota(session)
    _note(session, project, f"等待：孵化总额度用完（24 小时内 {q['used_24h']:,} / {q['cap']:,}），用量回落后自动继续")
    return True


def _step_project(session: Session, project: Project, max_rounds: int,
                  now: datetime | None) -> list[tuple[int, str]]:
    done: list[tuple[int, str]] = []
    data = incubator.record(project)
    if not data:
        return done
    loop = dict(data.get("loop") or {})
    stage = data["stage"]
    round_no = int(loop.get("round", 0))
    if stage == "trial":
        task = session.get(Task, loop["trial_task"]) if loop.get("trial_task") else None
        if task is not None and loop.get("trial_round") == round_no + 1 and task.state in ("cancelled", "failed"):
            what = _ended_task(session, project, data, loop, task, "试用", ("trial_task", "trial_round"))
            if what:
                done.append((project.id, what))
            return done
        if task is None or loop.get("trial_round") != round_no + 1:
            if max_rounds and round_no >= max_rounds:
                incubator.move(session, project.id, "frozen", actor="platform",
                               reason=f"已试用 {round_no} 轮，到了上限 incubator_max_rounds")
                done.append((project.id, "frozen:rounds"))
                return done
            if _held_by_total(session, project):
                return done
            task = trial_task(session, project, round_no + 1, now)
            loop.update(trial_task=task.id, trial_round=round_no + 1)
            _save(project, {**data, "loop": loop})
            done.append((project.id, f"trial_task:{task.id}"))
        elif task.state == "completed":
            result = read_trial(session, task)
            loop["round"] = round_no + 1
            if result is None:
                loop["last_issue"] = f"试用任务 #{task.id} 没有交出可读的 {TRIAL_FILE}"
                loop.pop("trial_task", None)
                loop.pop("trial_round", None)
                loop["unreadable"] = int(loop.get("unreadable", 0)) + 1
                _save(project, {**data, "loop": loop})
                if loop["unreadable"] >= UNREADABLE_LIMIT:
                    # ADR-158: no endless paid trial rounds that never produce a result.
                    incubator.move(session, project.id, "frozen", actor="platform",
                                   reason=f"连续 {loop['unreadable']} 轮试用都没交出可读的 {TRIAL_FILE}")
                    done.append((project.id, "frozen:unreadable"))
                    return done
                done.append((project.id, "trial_unreadable"))
                return done
            loop["unreadable"] = 0
            loop.pop("last_issue", None)
            loop["issues"] = result["issues"]
            _save(project, {**data, "loop": loop})
            note = (f"试用第 {round_no + 1} 轮（#{task.id}）：通过 {result['passed']}/{result['total']}。"
                    f"{result['summary']}")
            from app.workflows.pipeline import latest_dev_run

            run = latest_dev_run(session, task.id)
            incubator.evaluate(session, project.id, score=result["score"], notes=note[:4000],
                               actor=f"agent:{run.agent_instance_id if run else 'trial'}")
            incubator.move(session, project.id, "evaluating", actor="platform",
                           reason=f"试用第 {round_no + 1} 轮完成，{result['score']} 分")
            done.append((project.id, "evaluating"))
    elif stage == "evaluating":
        suggestion = incubator.suggestion(session, data)
        if suggestion == "iterating":
            # Another round spends tokens: only on its own when the owner allowed it; otherwise the card
            # shows "建议：迭代" and his move to 迭代 starts the round (the owner, 6 Dec).
            if runtime_settings.get(session, "incubator_auto_iterate"):
                incubator.move(session, project.id, "iterating", actor="platform", reason="按评分自动迭代")
                done.append((project.id, "iterating"))
        elif suggestion in ("frozen", "graduating"):
            why = {"frozen": "连续两轮评分没有提升", "graduating": "连续两次评分达到毕业线，等你确认是否合并"}
            incubator.move(session, project.id, suggestion, actor="platform", reason=why[suggestion])
            done.append((project.id, suggestion))
    elif stage == "iterating":
        task = session.get(Task, loop["iteration_task"]) if loop.get("iteration_task") else None
        if task is not None and task.state in ("cancelled", "failed"):
            what = _ended_task(session, project, data, loop, task, "迭代", ("iteration_task",))
            if what:
                done.append((project.id, what))
            return done
        if task is None:
            if _held_by_total(session, project):
                return done
            task = iteration_task(session, project, list(loop.get("issues") or []), round_no, now)
            loop["iteration_task"] = task.id
            _save(project, {**data, "loop": loop})
            done.append((project.id, f"iteration_task:{task.id}"))
        elif task.state == "completed":
            loop.pop("iteration_task", None)
            loop.pop("last_issue", None)
            _save(project, {**data, "loop": loop})
            incubator.move(session, project.id, "trial", actor="platform",
                           reason=f"迭代任务 #{task.id} 完成，进入下一轮试用")
            done.append((project.id, "trial"))
    return done

