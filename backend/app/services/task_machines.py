"""任务在算力机器上运行 (ADR-204): a task with target machines runs its code there, in a terminal the owner sees.

A task names machines (metadata_json.machines: ids from the 算力 page, ADR-201; a brainstorm's 建成任务 fills them
in, ADR-203) and optionally what to do there (machine_goal). After the developer's commit (and the optional
tester / fixer), the task does not go straight to review: it enters its machine stage.

  - The code gets there by itself: the platform serves this commit as a git bundle at a one-off address
    (/api/v1/machine-code/<token>, valid while the stage runs) and the first step in each terminal, typed by the
    platform, fetches it into ~/aiops/<project> on the machine (curl over Tailscale, proxy bypassed; no GitHub
    credentials on the machine). Large files the agent downloads (models, data) stay there for later tasks.
  - Then the task's developer agent works in an ordinary ADR-201 terminal: reads the machine's profile (机器档案)
    first, installs, builds, runs the tests / benchmark / inference. Long jobs go into tmux with a log, so a lost
    connection loses nothing: the platform reopens the terminal (up to MAX_RECONNECTS times) and the agent
    looks at the tmux session and the log again. Dangerous commands still wait for the owner's 允许.
  - Bookings (ADR-202): while someone else's booking is on, the job waits (and an agent already working pauses
    and is handed back when the booking ends). One task at a time per machine.
  - When every machine is done, a worker job (`machine`, mode finish) writes the run report into the task's
    branch (aiops-machine-runs/task-<id>.md), records what was found in each machine's profile, and the task
    goes to review: the reviewer judges the code together with what really happened on the machine. A rework
    round runs on the machines again.
  - A machine that never ran anything (offline, deleted, booked for the whole wait) blocks the task with the
    reason in Chinese; 重试 repeats only the machine stage.

The terminals live in the api process, so `terminal_hub` drives this module (`to_open`, `attach`, `check`).
"""

from __future__ import annotations

import re
import secrets
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.models import AgentRun, AppSetting, ConversationMessage, Machine, Project, Task, TerminalSession
from app.services import bookings as booking_svc
from app.services import terminal as terminal_svc
from app.services.errors import DomainError, Invalid
from app.services.events import append_event
from app.services.redact import redact_text

STEPS_PER_JOB = 60
JOB_LIMIT_SECONDS = 6 * 3600          # one machine's work, from its first step; then what was seen is used
BOOKING_WAIT_SECONDS = 24 * 3600      # waiting for someone else's booking to end, at most
MAX_RECONNECTS = 3
SCREEN_CHARS = 4000
MAX_MACHINES = 4
FINISHED = ("done", "stopped", "failed", "skipped")
LIVE = ("queued", "waiting", "running")
REPORT_DIR = "aiops-machine-runs"
SYNC_WAIT_SECONDS = 600


def _now() -> float:
    return time.time()


# --------------------------------------------------------------------------- which machines


def machine_ids(task: Task) -> list[int]:
    meta = task.metadata_json or {}
    if meta.get("machine_off"):
        return []
    return [int(x) for x in meta.get("machines") or [] if str(x).isdigit()][:MAX_MACHINES]


def wanted(task: Task) -> bool:
    """Does this task run on machines (code tasks only; a goal is broken down, never run)."""
    return bool(machine_ids(task)) and (task.metadata_json or {}).get("kind") != "goal"


def check_ids(session: Session, ids: list[Any]) -> list[int]:
    out = list(dict.fromkeys(int(i) for i in ids))[:MAX_MACHINES]
    known = set(session.scalars(select(Machine.id).where(Machine.id.in_(out)))) if out else set()
    missing = [i for i in out if i not in known]
    if missing:
        raise Invalid(f"没有这些机器：{missing}", code="unknown_machine")
    return out


def set_target(session: Session, task: Task, ids: list[int], goal: str, enabled: bool) -> None:
    meta = dict(task.metadata_json or {})
    ids = check_ids(session, ids)
    if ids:
        meta["machines"] = ids
    else:
        meta.pop("machines", None)
    goal = goal.strip()[:2000]
    if goal:
        meta["machine_goal"] = goal
    else:
        meta.pop("machine_goal", None)
    if enabled or not ids:
        meta.pop("machine_off", None)
    else:
        meta["machine_off"] = True
    task.metadata_json = meta
    append_event(session, task, "task.machines_set", {"machines": ids, "goal": goal[:300], "enabled": bool(enabled)})


def project_dir_name(project: Project) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", project.name).strip("-.").lower()[:40]
    return f"p{project.id}-{slug}" if slug else f"project-{project.id}"


def code_dir(project: Project, os_name: str) -> str:
    return (f"~\\aiops\\{project_dir_name(project)}" if os_name == "windows"
            else f"~/aiops/{project_dir_name(project)}")


# --------------------------------------------------------------------------- the platform address


def platform_url(session: Session, machine: Machine) -> str:
    """Where this machine reaches the platform: the address it joined with, else the phone-access address."""
    url = str((machine.info or {}).get("platform_url") or "").rstrip("/")
    if url:
        return url
    row = session.get(AppSetting, "phone_access")
    url = str((row.value or {}).get("url") or "").rstrip("/") if row is not None and isinstance(row.value, dict) \
        else ""
    return url


def code_url(session: Session, machine: Machine, token: str) -> str:
    base = platform_url(session, machine)
    return f"{base}/api/v1/machine-code/{token}" if base else ""


def sync_command(task: Task, project: Project, machine: Machine, url: str, sha: str) -> str:
    """One line the platform types first: fetch this commit into the project's folder on the machine."""
    tid = task.id
    if machine.os == "windows":
        d = code_dir(project, "windows")
        return (f"New-Item -ItemType Directory -Force {d},~\\aiops\\logs | Out-Null; Set-Location {d}; "
                f"if (-not (Test-Path .git)) {{ git init -q }}; "
                f"curl.exe -fS -# --noproxy '*' -o \"$env:TEMP\\aiops-task-{tid}.bundle\" '{url}'; "
                f"git fetch --progress \"$env:TEMP\\aiops-task-{tid}.bundle\" '+refs/heads/*:refs/remotes/aiops/*'; "
                f"git checkout -q -f -B aiops-task-{tid} {sha}; git log -1 --oneline")
    d = code_dir(project, machine.os)
    # The bundle goes under the user's own ~/aiops, not /tmp: in a shared /tmp another account's file of the same
    # name (task ids start at 1 on every platform) cannot be overwritten, curl stops with "Permission denied" and
    # the task never gets its code (CI run 49163187958: two runner users on one machine). Windows' %TEMP% is per user.
    bundle = f"~/aiops/logs/aiops-task-{tid}.bundle"
    return (f"mkdir -p ~/aiops/logs {d} && cd {d} && {{ [ -d .git ] || git init -q; }} && "
            f"curl -fS -# --noproxy '*' -o {bundle} '{url}' && "
            f"git fetch --progress {bundle} '+refs/heads/*:refs/remotes/aiops/*' && "
            f"git checkout -q -f -B aiops-task-{tid} {sha} && git log -1 --oneline")


# --------------------------------------------------------------------------- the stage begins


def begin(session: Session, task: Task, *, run_id: int, commit_sha: str, cycle: int) -> bool:
    """After the developer's commit: the task runs on its machines before review. False when it has none."""
    ids = machine_ids(task) if wanted(task) else []
    found = list(session.scalars(select(Machine).where(Machine.id.in_(ids)).order_by(Machine.id))) if ids else []
    if not found:
        return False
    now = _now()
    jobs = [{"machine_id": m.id, "machine": m.name, "os": m.os, "state": "queued", "reconnects": 0,
             "queued_at": now} for m in found]
    meta = dict(task.metadata_json or {})
    meta["machine_run"] = {"run_id": run_id, "commit_sha": commit_sha, "cycle": cycle, "since": now,
                           "token": secrets.token_urlsafe(24), "jobs": jobs, "active": True}
    task.metadata_json = meta
    names = "、".join(m.name for m in found)
    _reason(session, task, f"在 {names} 上运行这一版代码（{commit_sha[:8]}），终端在算力页里看得到")
    append_event(session, task, "machine.started", {"machines": [m.id for m in found], "names": names,
                                                     "commit_sha": commit_sha, "run_id": run_id, "cycle": cycle})
    return True


def _reason(session: Session, task: Task, text: str) -> None:
    """The board's one line for the task while it works on the machines (no state change)."""
    text = text[:500]
    if task.state_reason != text:
        task.state_reason = text
        task.updated_at = func.now()


def stage(task: Task) -> dict[str, Any] | None:
    run = (task.metadata_json or {}).get("machine_run")
    return run if isinstance(run, dict) and run.get("active") else None


def _save(task: Task, run: dict[str, Any]) -> None:
    task.metadata_json = {**(task.metadata_json or {}), "machine_run": run}


def by_token(session: Session, token: str) -> Task | None:
    if not token or len(token) < 20:
        return None
    task = session.scalar(select(Task).where(Task.metadata_json["machine_run"]["token"].astext == token).limit(1))
    if task is None or stage(task) is None:
        return None
    return task


def bundle_ref(session: Session, task: Task) -> tuple[int, str, str] | None:
    """(project, branch, commit) the code address serves."""
    run = stage(task)
    if run is None:
        return None
    dev = session.get(AgentRun, int(run.get("run_id") or 0))
    if dev is None or not dev.branch:
        return None
    return task.project_id, dev.branch, str(run.get("commit_sha") or "")


# --------------------------------------------------------------------------- the hub opens terminals


def is_active() -> ColumnElement[bool]:
    return Task.metadata_json["machine_run"]["active"].as_boolean().is_(True)


def _active(session: Session) -> list[Task]:
    return list(session.scalars(select(Task).where(is_active()).order_by(Task.id)))


def _busy_machines(tasks: list[Task]) -> dict[int, int]:
    """machine -> the task whose job is running there (one task at a time per machine)."""
    out: dict[int, int] = {}
    for t in tasks:
        for job in (stage(t) or {}).get("jobs") or []:
            if job.get("state") == "running":
                out[int(job["machine_id"])] = t.id
    return out


def to_open(session: Session, now: float | None = None) -> list[tuple[int, int, int]]:
    """(task, job index, machine) for every job ready for its terminal: queued, or waiting while nothing holds
    the machine any more (someone else's booking, another task)."""
    now = _now() if now is None else now
    tasks = _active(session)
    busy = _busy_machines(tasks)
    out = []
    for t in tasks:
        if t.state != "running":
            continue
        run = stage(t) or {}
        jobs = [dict(j) for j in run.get("jobs") or []]
        changed = False
        for i, job in enumerate(jobs):
            if job.get("state") not in ("queued", "waiting"):
                continue
            mid = int(job["machine_id"])
            held = booking_svc.held_by_other(session, mid)
            other = busy.get(mid)
            why = (booking_svc.held_message(job["machine"], held) if held is not None
                   else f"{job['machine']} 正在跑任务 #{other}，等它跑完" if other is not None and other != t.id
                   else "")
            if why:
                if job.get("state") != "waiting" or job.get("note") != why:
                    job.update(state="waiting", note=why[:300], waiting_since=job.get("waiting_since") or now)
                    changed = True
                if now - float(job.get("waiting_since") or now) > BOOKING_WAIT_SECONDS:
                    job.update(state="failed", note=f"等了 {BOOKING_WAIT_SECONDS // 3600} 小时还轮不到：{why}"[:300],
                               ended_at=now)
                    changed = True
                continue
            busy[mid] = t.id
            out.append((t.id, i, mid))
        if changed:
            _save(t, {**run, "jobs": jobs})
            _summarize(session, t)
    return out


def _profile_lines(m: Machine) -> list[str]:
    info = dict(m.info or {})
    lines = [f"{m.name}：{m.os}" + "".join(f"，{info[k]}" for k in ("gpu", "cpu", "memory", "os_version")
                                           if info.get(k))]
    if m.notes:
        lines.append(f"备注：{m.notes[:300]}")
    for f in (info.get("findings") or [])[:6]:
        lines.append(f"- {str(f.get('at', ''))[:16].replace('T', ' ')} {f.get('agent', '')} 查到："
                     f"{str(f.get('summary', ''))[:500]}")
    return lines


def goal_text(session: Session, task: Task, machine: Machine, *, reconnect: str = "") -> str:
    project = session.get(Project, task.project_id)
    run = stage(task) or {}
    sha = str(run.get("commit_sha") or "")[:10]
    folder = code_dir(project, machine.os) if project is not None else "~/aiops"
    what = str((task.metadata_json or {}).get("machine_goal") or "").strip() or (
        "按任务目标在这台机器上把这一版代码装好、跑起来验证：安装依赖、运行测试；"
        "任务要的是基准测试 / 推理 / 训练就把它真跑一遍，拿到结果")
    tid = task.id
    if machine.os == "windows":
        long_rule = (f"超过几分钟的命令用 Start-Process 放到后台，输出写到 ~\\aiops\\logs\\task-{tid}.log，"
                     "然后用 Get-Content -Tail 看进度")
    else:
        long_rule = (f"超过几分钟的命令（下载模型、编译、训练、长测试）放进 tmux 会话 aiops-task-{tid}"
                     f"（没有 tmux 就用 nohup … &），输出写到 ~/aiops/logs/task-{tid}.log，然后用 tail 看进度")
    first = (f"终端之前断开了（{reconnect}），平台重新连上了。先看看 tmux 会话 aiops-task-{tid} 和日志 "
             f"~/aiops/logs/task-{tid}.log 还在不在、跑到哪了，再接着做，不要从头重来。代码在 {folder}。"
             if reconnect else
             f"第 1 步是平台自动敲的取代码命令，把这一版（{sha}）放到 {folder}：先看它成功没有，"
             "失败就说明原因（没有 git / curl、连不上平台），能修就修，修不了用 need_owner。")
    return "\n".join([
        f"任务 #{tid}「{task.title[:120]}」：在 {machine.name} 上运行这一版代码（第 {run.get('cycle', 1)} 轮）。",
        f"要在这台机器上做的：{what}",
        f"任务说明（节选）：{(task.description or '')[:1500]}",
        first,
        "机器档案（平台记下的配置和之前查到的，先看这些，不要重复查）：",
        *_profile_lines(machine),
        "规则：",
        "- 先看机器现状（显卡、显存、磁盘、已有的环境和模型），能用已有的就用，别重复装。",
        "- 依赖装在项目自己的环境里（venv / conda env），不改系统；要管理员权限的命令会等主人允许。",
        "- 大文件（模型、数据集）放 ~/aiops/models、~/aiops/data，以后的任务可以复用。",
        f"- {long_rule}（wait_seconds 最多 1800）。连接断了不要紧，平台会重新连上让你接着看。",
        "- 跑了 3 小时还没完就不再等：用 done 说明它在哪里继续跑、怎么看结果。",
        "- 不要停掉或删除不是你启动的进程和文件（别人也在用这台机器）。",
        "- 做完用 done，say 里用中文写清楚结果：跑了什么、成功没有、关键数字（耗时、速度、显存、准确率）、"
        "出错的原文。看不到的直说，不要猜。",
    ])


def attach(session: Session, task_id: int, index: int, sid: int | None, error: str = "") -> int | None:
    """The job's terminal is open (or could not be): hand the goal to the task's developer agent in it."""
    task = session.get(Task, task_id, with_for_update=True)
    run = stage(task) if task is not None else None
    if task is None or run is None or task.state != "running":
        return None
    jobs = [dict(j) for j in run.get("jobs") or []]
    if index >= len(jobs) or jobs[index].get("state") not in ("queued", "waiting"):
        return None
    job = jobs[index]
    machine = session.get(Machine, int(job["machine_id"]))
    row = session.get(TerminalSession, sid) if sid else None
    project = session.get(Project, task.project_id)
    now = _now()
    started = False
    if machine is None:
        job.update(state="failed", note="这台机器已经从算力页删掉了", ended_at=now)
    elif row is None or row.status != "open":
        job.update(state="failed", note=(error or "终端没有打开")[:300], ended_at=now)
    else:
        reconnect = str(job.get("reconnect_note") or "")
        first = ""
        if not reconnect:
            url = code_url(session, machine, str(run["token"]))
            if not url:
                job.update(state="failed", ended_at=now,
                           note="不知道这台机器该从哪个地址取代码：在「手机访问」里打开 Tailscale 地址，"
                                "或者在算力页重新接入这台机器")
            elif project is not None:
                first = sync_command(task, project, machine, url, str(run["commit_sha"]))
        if job.get("state") != "failed":
            before = session.scalar(select(func.max(ConversationMessage.id)).where(
                ConversationMessage.conversation_id == row.conversation_id)) or 0
            key = f"task{task.id}-{run.get('cycle', 1)}-{index}-{int(job.get('reconnects') or 0)}"
            try:
                terminal_svc.start_agent(
                    session, row, goal=goal_text(session, task, machine, reconnect=reconnect),
                    agent_id=_developer(session, task), max_steps=STEPS_PER_JOB,
                    extra={"task": {"id": task.id, "title": task.title[:120]}, "job": key},
                    first_command=first, first_say="平台先把这一版代码取到机器上。")
            except DomainError as exc:
                if exc.code == "booked":
                    job.update(state="waiting", note=exc.message[:300], waiting_since=job.get("waiting_since") or now)
                else:
                    job.update(state="failed", note=exc.message[:300], ended_at=now)
            else:
                job.update(state="running", sid=row.id, key=key, from_msg=int(before),
                           started_at=job.get("started_at") or now, note="", dir=code_dir(project, machine.os)
                           if project is not None else "")
                job.pop("reconnect_note", None)
                started = True
    jobs[index] = job
    _save(task, {**run, "jobs": jobs})
    _summarize(session, task)
    return row.id if started and row is not None else None


def _developer(session: Session, task: Task) -> str | None:
    from app.services.assignment import active_assignment

    a = active_assignment(session, task.id, "developer")
    return a.agent_instance_id if a is not None else None


# --------------------------------------------------------------------------- following the jobs


def _observe(session: Session, row: TerminalSession | None, job: dict[str, Any]) -> dict[str, Any]:
    if row is None or not row.conversation_id:
        return job
    steps = list(job.get("steps") or [])   # kept across reconnects
    for m in session.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == row.conversation_id, ConversationMessage.role == "operator",
            ConversationMessage.id > int(job.get("from_msg") or 0), ConversationMessage.status == "done")
            .order_by(ConversationMessage.id)):
        d = m.data or {}
        step: dict[str, Any] = {"say": redact_text(m.text or "")[:600],
                                "command": redact_text(str(d.get("command") or ""))[:500]}
        if d.get("preset"):   # the one-off code address is not kept in the record
            step["platform"] = True
            step["command"] = re.sub(r"machine-code/[\w-]+", "machine-code/<一次性地址>", step["command"])
        if d.get("dropped"):
            step["not_run"] = str(d["dropped"])[:100]
        elif d.get("command") and not d.get("sent_at"):
            step["not_run"] = "没有敲进终端"
        steps.append(step)
    job["steps"] = steps[-STEPS_PER_JOB * 2:]
    job["screen"] = redact_text(terminal_svc.transcript(session, row.id, SCREEN_CHARS))
    job["summary"] = next((s["say"] for s in reversed(steps) if s["say"] and not s.get("platform")), "")
    job["from_msg"] = session.scalar(select(func.max(ConversationMessage.id)).where(
        ConversationMessage.conversation_id == row.conversation_id)) or job.get("from_msg") or 0
    return job


def _progress(session: Session, row: TerminalSession, job: dict[str, Any]) -> dict[str, Any]:
    agent = row.agent or {}
    last = session.scalar(select(ConversationMessage).where(
        ConversationMessage.conversation_id == row.conversation_id, ConversationMessage.role == "operator",
        ConversationMessage.id > int(job.get("from_msg") or 0), ConversationMessage.status == "done")
        .order_by(ConversationMessage.id.desc()).limit(1))
    d = (last.data or {}) if last is not None else {}
    pending = last is not None and d.get("confirm") == "pending" and not d.get("handled")
    newest = session.scalar(select(ConversationMessage).where(   # ADR-221: when it last moved (thinking counts)
        ConversationMessage.conversation_id == row.conversation_id, ConversationMessage.role == "operator")
        .order_by(ConversationMessage.id.desc()).limit(1))
    return {**job, "last_step_at": newest.created_at.timestamp() if newest is not None and newest.created_at else None,
            "thinking": newest is not None and newest.status in ("pending", "running"),
            "steps_done": int(agent.get("steps") or 0), "agent_state": str(agent.get("state") or ""),
            "controller": row.controller,
            "last_command": redact_text(str(d.get("command") or ""))[:300],
            "last_say": redact_text(last.text or "")[:300] if last is not None else "",
            "confirm": last.id if pending and last is not None else None,
            "danger": str(d.get("danger") or "") if pending else ""}


def _stop(session: Session, job: dict[str, Any]) -> None:
    row = session.get(TerminalSession, int(job.get("sid") or 0)) if job.get("state") == "running" else None
    if row is not None and (row.agent or {}).get("job") == job.get("key") \
            and (row.agent or {}).get("state") in ("running", "paused"):
        terminal_svc.stop_agent(session, row)


def _summarize(session: Session, task: Task) -> None:
    """The board's line: where each machine is."""
    run = stage(task)
    if run is None:
        return
    parts = []
    for job in run.get("jobs") or []:
        state = job.get("state")
        if state == "running":
            if job.get("confirm"):
                what = f"等你确认命令（{job.get('danger') or '需要确认'}）"
            elif job.get("booking_pause"):
                what = "别人的预约时间，暂停"
            elif job.get("agent_state") == "paused":
                what = "等你处理：" + (str(job.get("last_say") or "")[:120] or "在终端里处理完点「交还给 Agent」")
            else:
                what = f"第 {job.get('steps_done') or 1} 步" + (f"：{str(job.get('last_command'))[:80]}"
                                                               if job.get("last_command") else "")
        elif state == "waiting":
            what = "等待：" + str(job.get("note") or "")[:120]
        elif state == "queued":
            what = "正在连接"
        else:
            what = {"done": "完成", "stopped": "没做完", "failed": "没能运行", "skipped": "跳过"}.get(str(state), "")
        parts.append(f"{job.get('machine')} {what}")
    _reason(session, task, "在机器上运行：" + "；".join(parts))


def check(session: Session, now: float | None = None) -> list[int]:
    """Follow every running job. Returns the tasks whose machine stage just ended (a finish job is queued).
    Terminals whose job ended are listed in session.info["aiops_close_terminals"] for the hub to close."""
    from app.workers import queue

    now = _now() if now is None else now
    finished = []
    closing: list[int] = []
    for listed in _active(session):
        task = session.get(Task, listed.id, with_for_update=True)
        run = stage(task) if task is not None else None
        if task is None or run is None:
            continue
        jobs = [dict(j) for j in run.get("jobs") or []]
        if task.state != "running":   # paused, cancelled, failed by hand: the agents stop
            for job in jobs:
                _stop(session, job)
                if job.get("state") == "running" and job.get("sid"):
                    closing.append(int(job["sid"]))
            _save(task, {**run, "active": False, "ended": "task " + task.state, "jobs": jobs})
            if task.state == "paused" and "paused_resume" not in (task.metadata_json or {}):
                from app.workflows.common import _remember_resume

                _remember_resume(session, task, "machine", {"mode": "start", "run_id": run.get("run_id"),
                                                             "commit_sha": run.get("commit_sha"),
                                                             "cycle": run.get("cycle")})
            continue
        for i, job in enumerate(jobs):
            if job.get("state") != "running":
                continue
            row = session.get(TerminalSession, int(job.get("sid") or 0))
            agent = (row.agent or {}) if row is not None else {}
            state = str(agent.get("state") or "")
            end = ""
            if row is None or row.status != "open":
                why = (row.closed_reason if row is not None and row.closed_reason else "终端已关闭")[:200]
                job = _observe(session, row, job)
                if int(job.get("reconnects") or 0) < MAX_RECONNECTS:   # tmux keeps the work: look again
                    job.update(state="queued", reconnects=int(job.get("reconnects") or 0) + 1, reconnect_note=why,
                               sid=None, confirm=None)
                    jobs[i] = job
                    continue
                end = f"终端断开了 {MAX_RECONNECTS + 1} 次：{why}"
            elif agent.get("job") != job.get("key"):
                end = "终端被拿去做别的事了"
            elif state in ("done", "failed", "stopped"):
                end = {"done": "", "failed": "Agent 这一步没能回答", "stopped": "Agent 被停下了"}[state]
            elif now - float(job.get("started_at") or now) > JOB_LIMIT_SECONDS:
                terminal_svc.stop_agent(session, row)
                end = f"跑了 {JOB_LIMIT_SECONDS // 3600} 小时，先用已经看到的结果"
            if end or state in ("done", "failed", "stopped"):
                job = _observe(session, row, job)
                job.update(state="done" if state == "done" and not end else "stopped", note=end, ended_at=now,
                           confirm=None)
                if row is not None and row.status == "open" and agent.get("job") == job.get("key"):
                    closing.append(row.id)
            elif row is not None:
                held = booking_svc.held_by_other(session, row.machine_id)
                if state == "paused" and held is not None:
                    job["booking_pause"] = True
                elif job.get("booking_pause") and held is None and state == "paused":
                    job["booking_pause"] = False   # the booking ended: the agent goes on where it stopped
                    try:
                        terminal_svc.hand_back(session, row)
                    except DomainError:
                        pass
                job = _progress(session, row, job)
            jobs[i] = job
        run = {**run, "jobs": jobs}
        if all(j.get("state") in FINISHED for j in jobs):
            run["active"] = False
            run["ended_at"] = now
            _save(task, run)
            queue.enqueue(session, kind="machine", task_id=task.id,
                          dedupe_key=f"machine:finish:{task.id}:{run.get('run_id')}:{run.get('token', '')[:8]}",
                          payload={"mode": "finish", "run_id": run.get("run_id"), "cycle": run.get("cycle")})
            _reason(session, task, "机器上跑完了，正在写运行报告，然后评审")
            finished.append(task.id)
        else:
            _save(task, run)
            _summarize(session, task)
    if finished:
        queue.wake_workers(session)
    if closing:   # the hub closes these terminals (the session log stays on the terminal page)
        session.info.setdefault("aiops_close_terminals", []).extend(closing)
    return finished


# --------------------------------------------------------------------------- results


def ran_anything(job: dict[str, Any]) -> bool:
    return any(s.get("command") and not s.get("not_run") for s in job.get("steps") or [])


def results(run: dict[str, Any]) -> list[dict[str, Any]]:
    """What each machine did, for the reviewer and the next developer round (no full screens)."""
    out = []
    for job in run.get("jobs") or []:
        out.append({"machine": job.get("machine"), "os": job.get("os"), "dir": job.get("dir", ""),
                    "outcome": "完成" if job.get("state") == "done" else
                    ("没做完：" if job.get("state") == "stopped" else "没能运行：") + str(job.get("note") or ""),
                    "summary": str(job.get("summary") or "")[:1500],
                    "commands": [s["command"] for s in job.get("steps") or []
                                 if s.get("command") and not s.get("not_run") and not s.get("platform")][:30],
                    "screen_tail": str(job.get("screen") or "")[-2500:]})
    return out


def report(task: Task, run: dict[str, Any]) -> str:
    """The run report committed to the task's branch (aiops-machine-runs/task-<id>.md)."""
    when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# 任务 #{task.id} 在算力机器上的运行记录", "",
             f"- 任务：{task.title}",
             f"- 代码：{str(run.get('commit_sha') or '')[:10]}（第 {run.get('cycle', 1)} 轮）",
             f"- 时间：{when}", "",
             "这份记录由 AI Ops Centre 自动写入（ADR-204）：Agent 在机器的终端里做了什么、看到了什么。", ""]
    for job in run.get("jobs") or []:
        r = results({"jobs": [job]})[0]
        lines += [f"## {job.get('machine')}（{job.get('os')}）", "",
                  f"- 结果：{r['outcome']}", *([f"- 代码位置：`{r['dir']}`"] if r["dir"] else []), ""]
        if r["summary"]:
            lines += ["### 结论", "", r["summary"], ""]
        steps = job.get("steps") or []
        if steps:
            lines += ["### 步骤", ""]
            for n, s in enumerate(steps, 1):
                cmd = f" `{s['command'][:300]}`" if s.get("command") else ""
                extra = f"（没执行：{s['not_run']}）" if s.get("not_run") else ""
                who = "平台" if s.get("platform") else "Agent"
                lines.append(f"{n}. {who}：{s.get('say', '')[:300]}{cmd}{extra}")
            lines.append("")
        if job.get("screen"):
            lines += ["### 终端最后的输出", "", "```text", str(job["screen"])[-SCREEN_CHARS:].replace("```", "'''"),
                      "```", ""]
    return redact_text("\n".join(lines))


def record_findings(session: Session, task: Task, run: dict[str, Any]) -> None:
    """Each machine's profile (机器档案) learns what this task found there."""
    from app.services.brainstorm_machines import MAX_FINDINGS

    for job in run.get("jobs") or []:
        m = session.get(Machine, int(job.get("machine_id") or 0))
        if m is None or not (job.get("summary") and ran_anything(job)):
            continue
        cmds = [s["command"] for s in job.get("steps") or [] if s.get("command") and not s.get("not_run")
                and not s.get("platform")]
        finding = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "agent": _agent_name(session, task),
                   "goal": f"任务 #{task.id}：{task.title[:200]}", "summary": str(job["summary"])[:1200],
                   "commands": [c[:200] for c in cmds[:10]], "complete": job.get("state") == "done",
                   "task": {"id": task.id, "title": task.title[:120]}, **({"dir": job["dir"]} if job.get("dir")
                                                                         else {})}
        info = dict(m.info or {})
        info["findings"] = [finding, *(info.get("findings") or [])][:MAX_FINDINGS]
        m.info = info
        m.updated_at = func.now()


def _agent_name(session: Session, task: Task) -> str:
    from app.services.conversations import _name

    return _name(session, _developer(session, task))


def unreachable(run: dict[str, Any]) -> str:
    """Why nothing ran on any machine (so review is pointless), or ""."""
    jobs = run.get("jobs") or []
    if not jobs or any(ran_anything(j) for j in jobs):
        return ""
    return "；".join(f"{j.get('machine')}：{j.get('note') or '没有运行任何命令'}" for j in jobs)[:600]


def stage_out(task: Task) -> dict[str, Any] | None:
    """For the task page: the current or last machine stage, without the screens."""
    run = (task.metadata_json or {}).get("machine_run")
    if not isinstance(run, dict):
        return None
    keep = ("machine_id", "machine", "os", "state", "note", "sid", "steps_done", "agent_state", "controller",
            "last_command", "last_say", "confirm", "danger", "summary", "dir", "reconnects", "booking_pause",
            "last_step_at", "thinking")
    return {"active": bool(run.get("active")), "cycle": run.get("cycle"), "commit_sha": run.get("commit_sha"),
            "since": run.get("since"), "ended_at": run.get("ended_at"),
            "jobs": [{k: j.get(k) for k in keep} for j in run.get("jobs") or []]}
