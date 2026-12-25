"""头脑风暴 + 算力 (ADR-203): a brainstorm's agents look at (and, when allowed, work on) the owner's machines.

The owner picks which machines a discussion may use (算力 page machines, ADR-201). Each agent turn may then ask
for machine work instead of guessing: `machine_work` = [{machine, goal}] in its answer. The turn waits (status
"machine") while the platform runs each goal as an ordinary terminal agent (ADR-201) in a terminal the owner can
watch and take over, one terminal per machine per discussion. Then the same agent is asked again, with what was
actually seen (its steps, commands and the end of the screen), and speaks.

  - Look-only by default: any command that is not clearly look-only (`machines.changes`) waits for the owner's
    允许 like a dangerous one (phone push when set up). The owner can allow changes per discussion; dangerous
    commands still need his OK then.
  - Bounded: at most MAX_MACHINE_ROUNDS rounds of machine work per turn, STEPS_PER_JOB steps per machine, and
    WAIT_LIMIT_SECONDS per round (a confirmation nobody answers, a take-over never handed back): then the agent
    is stopped and the turn speaks with what was seen so far.
  - The terminals live in the api process (terminal_hub), so the hub drives this module (`to_open`, `attach`,
    `check`); the worker only asks the agents (workflows/chat.py).
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.models import Conversation, ConversationMessage, Machine, TerminalSession
from app.services import conversations as conv_svc
from app.services import terminal as terminal_svc
from app.services.errors import Invalid, NotFound
from app.services.redact import redact_text

WAITING = "machine"            # ConversationMessage.status while its agent works on machines
MAX_MACHINE_ROUNDS = 2
STEPS_PER_JOB = 15
WAIT_LIMIT_SECONDS = 20 * 60
SCREEN_CHARS = 3000            # the end of the screen kept as an observation
MAX_JOBS = 4
MAX_FINDINGS = 12             # per machine: the newest findings make its 机器档案 (profile)
FINISHED = ("done", "failed", "stopped", "skipped")


def _now() -> float:
    return time.time()


# --------------------------------------------------------------------------- which machines


def machine_ids(conv: Conversation) -> list[int]:
    return [int(x) for x in (conv.options or {}).get("machines") or [] if str(x).isdigit()]


def machines(session: Session, conv: Conversation) -> list[Machine]:
    ids = machine_ids(conv)
    if not ids:
        return []
    return list(session.scalars(select(Machine).where(Machine.id.in_(ids)).order_by(Machine.id)))


def brief(m: Machine) -> dict[str, Any]:
    info = dict(m.info or {})
    known = [f"{f.get('at', '')[:10]} {f.get('summary', '')[:400]}" for f in (info.get("findings") or [])[:4]
             if f.get("summary")]
    return {"id": m.id, "name": m.name, "os": m.os, "connection": m.connection,
            **{k: str(info[k])[:200] for k in ("gpu", "cpu", "memory", "os_version", "shell", "hostname")
               if info.get(k)}, **({"notes": m.notes[:300]} if m.notes else {}),
            **({"known": known} if known else {})}


# --------------------------------------------------------------------------- 机器档案 (what agents found)


def record_finding(session: Session, conv: Conversation | None, msg: ConversationMessage,
                   job: dict[str, Any]) -> None:
    """What an agent found on a machine joins that machine's profile, for later discussions and tasks."""
    m = session.get(Machine, int(job.get("machine_id") or 0))
    ran = [s["command"] for s in job.get("steps") or [] if s.get("command") and not s.get("not_run")]
    if m is None or not (job.get("summary") or ran):
        return
    from datetime import UTC, datetime

    finding = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "agent": conv_svc._name(session, msg.agent_id),
               "goal": str(job.get("goal") or "")[:300], "summary": redact_text(str(job.get("summary") or ""))[:1200],
               "commands": [c[:200] for c in ran[:10]], "complete": job.get("state") == "done",
               **({"brainstorm": {"id": conv.id, "title": conv.title[:120]}} if conv is not None else {})}
    info = dict(m.info or {})
    info["findings"] = [finding, *(info.get("findings") or [])][:MAX_FINDINGS]
    m.info = info
    m.updated_at = func.now()


def profile_text(session: Session, ids: list[int]) -> str:
    """The machines and what agents found on them, for a task or an idea made from a discussion."""
    if not ids:
        return ""
    lines = ["目标机器（头脑风暴里接入的算力，ADR-203）："]
    for m in session.scalars(select(Machine).where(Machine.id.in_(ids)).order_by(Machine.id)):
        b = brief(m)
        lines.append(f"- {m.name}（{m.os}，{'SSH' if m.connection == 'ssh' else '小代理'}"
                     + "".join(f"，{b[k]}" for k in ("gpu", "cpu", "memory") if b.get(k)) + "）")
        for f in (dict(m.info or {}).get("findings") or [])[:5]:
            when = str(f.get("at", ""))[:16].replace("T", " ")
            lines.append(f"  - {when} {f.get('agent', '')} 查到：{f.get('summary', '')}"
                         + (f"（命令：{'; '.join(f.get('commands') or [])[:300]}）" if f.get("commands") else ""))
    return "\n".join(lines)


def check_ids(session: Session, ids: list[int]) -> list[int]:
    ids = list(dict.fromkeys(int(i) for i in ids))
    known = set(session.scalars(select(Machine.id).where(Machine.id.in_(ids)))) if ids else set()
    missing = [i for i in ids if i not in known]
    if missing:
        raise Invalid(f"没有这些机器：{missing}", code="unknown_machine")
    return ids


def set_machines(session: Session, conv: Conversation, ids: list[int], allow_changes: bool) -> None:
    ids = check_ids(session, ids)
    before = (machine_ids(conv), bool((conv.options or {}).get("allow_changes")))
    conv.options = {**(conv.options or {}), "machines": ids, "allow_changes": bool(allow_changes) and bool(ids)}
    conv.updated_at = func.now()
    if (ids, bool(allow_changes) and bool(ids)) == before:
        return
    if ids:
        names = "、".join(m.name for m in machines(session, conv))
        conv_svc._say(session, conv, f"这次讨论的 Agent 可以用这些机器：{names}（"
                      + ("可以改动机器，危险命令仍要你允许" if allow_changes else "只看不改：改动机器的命令要你允许")
                      + "）。它们在终端里做的事都看得见、随时能接管。")
    else:
        conv_svc._say(session, conv, "这次讨论不再使用算力机器。")


def setup_list(session: Session, online: Any) -> list[dict[str, Any]]:
    """Machines for the new-discussion form, with whether they look reachable."""
    out = []
    for m in session.scalars(select(Machine).order_by(Machine.id)):
        if m.connection == "agent":
            state = "online" if online(m.id) else "offline"
        else:
            state = "offline" if m.last_error else ("online" if m.last_ok_at else "unknown")
        out.append({**brief(m), "status": state, "last_error": (m.last_error or "")[:300]})
    return out


# --------------------------------------------------------------------------- an agent asks for machine work


def _match(found: list[Machine], name: str) -> Machine | None:
    key = str(name or "").strip().lower()
    for m in found:
        if key in (m.name.lower(), str(m.id)):
            return m
    return next((m for m in found if key and (key in m.name.lower() or m.name.lower() in key)), None)


def request(session: Session, conv: Conversation, msg: ConversationMessage, wanted: list[dict[str, Any]],
            intro: str) -> bool:
    """The agent's answer asked for machine work: the turn waits for it. False when none of it is usable."""
    found = machines(session, conv)
    data = dict(msg.data or {})
    round_no = int(data.get("machine_round") or 0)
    if not found or round_no >= MAX_MACHINE_ROUNDS:
        return False
    jobs: list[dict[str, Any]] = []
    for item in wanted[:MAX_JOBS]:
        m = _match(found, str(item.get("machine") or ""))
        goal = str(item.get("goal") or "").strip()
        if m is None or not goal or any(j["machine_id"] == m.id for j in jobs):
            continue
        jobs.append({"machine_id": m.id, "machine": m.name, "goal": goal[:1500], "state": "queued",
                     "round": round_no + 1})
    if not jobs:
        return False
    earlier = list(data.get("machine_work") or [])
    msg.status = WAITING
    msg.text = ""
    msg.locked_until = None
    msg.data = {**data, "machine_round": round_no + 1, "machine_work": earlier + jobs,
                "machine_intro": redact_text(intro)[:1500], "machine_since": _now()}
    msg.updated_at = func.now()
    conv.updated_at = func.now()
    return True


# --------------------------------------------------------------------------- the hub drives the jobs


def is_waiting() -> ColumnElement[bool]:
    return ConversationMessage.status == WAITING


def _waiting(session: Session) -> list[ConversationMessage]:
    return list(session.scalars(select(ConversationMessage).where(is_waiting())
                                .order_by(ConversationMessage.id)))


def to_open(session: Session) -> list[tuple[int, int, int, int | None]]:
    """(message, job index, machine, terminal to reuse) for every job that still needs its terminal."""
    out = []
    for msg in _waiting(session):
        conv = session.get(Conversation, msg.conversation_id)
        terminals = dict((conv.options or {}).get("terminals") or {}) if conv is not None else {}
        for i, job in enumerate((msg.data or {}).get("machine_work") or []):
            if job.get("state") == "queued":
                reuse = terminals.get(str(job["machine_id"]))
                out.append((msg.id, i, int(job["machine_id"]), int(reuse) if reuse else None))
    return out


def _goal(session: Session, conv: Conversation, msg: ConversationMessage, job: dict[str, Any]) -> str:
    look_only = not (conv.options or {}).get("allow_changes")
    owner = [m.text for m in session.scalars(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.author == "owner")
        .order_by(ConversationMessage.id))]
    asked = owner[-1] if owner else conv.title
    rule = ("只看不改：只用查看的命令（ls、cat、nvidia-smi、df、which、--version 这类）。不要安装、下载、改文件、"
            "启动长任务；真的需要时，任何改动机器的命令都要等主人点允许。"
            if look_only else
            "主人允许这次讨论改动机器，但危险命令仍要他允许。"
            "长时间的任务（下载大模型、编译）放进 tmux 或 nohup 并写日志，"
            "不要等它跑完：说清楚它在哪里跑、怎么看进度。")
    return (f"来自头脑风暴 #{conv.id}「{conv.title[:80]}」（{conv_svc._name(session, msg.agent_id)}）。\n"
            f"要在这台机器上做的：{job['goal']}\n"
            f"讨论里主人最近说的：{asked[:600]}\n"
            f"{rule}\n做完就用 done 结束，在 say 里写清楚看到的事实（型号、版本、路径、数字），看不到的直说。")


def attach(session: Session, msg_id: int, index: int, sid: int | None, error: str = "") -> int | None:
    """The job's terminal is open (or could not be): hand the goal to the agent in it. Returns the terminal."""
    msg = session.get(ConversationMessage, msg_id)
    if msg is None or msg.status != WAITING:
        return None
    jobs = [dict(j) for j in (msg.data or {}).get("machine_work") or []]
    if index >= len(jobs) or jobs[index].get("state") != "queued":
        return None
    job = jobs[index]
    conv = session.get(Conversation, msg.conversation_id)
    row = session.get(TerminalSession, sid) if sid else None
    if conv is None or row is None or row.status != "open":
        job.update(state="failed", note=(error or "终端没有打开")[:300])
    else:
        before = session.scalar(select(func.max(ConversationMessage.id)).where(
            ConversationMessage.conversation_id == row.conversation_id)) or 0
        key = f"bs{msg.id}-{index}-{job.get('round', 1)}"
        try:
            terminal_svc.start_agent(
                session, row, goal=_goal(session, conv, msg, job), agent_id=msg.agent_id, max_steps=STEPS_PER_JOB,
                extra={"brainstorm": {"id": conv.id, "title": conv.title[:120], "msg_id": msg.id}, "job": key,
                       "look_only": not (conv.options or {}).get("allow_changes")})
        except Exception as exc:  # noqa: BLE001 - the agent is gone, the terminal closed: the turn goes on
            job.update(state="failed", note=str(getattr(exc, "message", exc))[:300])
        else:
            job.update(state="running", sid=row.id, key=key, from_msg=int(before), started_at=_now())
            terminals = {**dict((conv.options or {}).get("terminals") or {}), str(job["machine_id"]): row.id}
            conv.options = {**(conv.options or {}), "terminals": terminals}
    jobs[index] = job
    msg.data = {**(msg.data or {}), "machine_work": jobs}
    msg.updated_at = func.now()
    return row.id if row is not None and job["state"] == "running" else None


def _observe(session: Session, row: TerminalSession | None, job: dict[str, Any]) -> dict[str, Any]:
    """What the agent did and saw in the terminal for this job: its steps and the end of the screen."""
    if row is None or not row.conversation_id:
        return job
    steps = []
    for m in session.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == row.conversation_id, ConversationMessage.role == "operator",
            ConversationMessage.id > int(job.get("from_msg") or 0), ConversationMessage.status == "done")
            .order_by(ConversationMessage.id)):
        d = m.data or {}
        step = {"say": (m.text or "")[:600], "command": str(d.get("command") or "")[:500]}
        if d.get("dropped"):
            step["not_run"] = str(d["dropped"])[:100]
        elif d.get("command") and not d.get("sent_at"):
            step["not_run"] = "没有敲进终端"
        steps.append(step)
    job["steps"] = steps[-STEPS_PER_JOB * 2:]
    job["screen"] = terminal_svc.transcript(session, row.id, SCREEN_CHARS)
    job["summary"] = next((s["say"] for s in reversed(steps) if s["say"]), "")
    return job


def _progress(session: Session, row: TerminalSession, job: dict[str, Any]) -> dict[str, Any]:
    agent = row.agent or {}
    last = session.scalar(select(ConversationMessage).where(
        ConversationMessage.conversation_id == row.conversation_id, ConversationMessage.role == "operator",
        ConversationMessage.id > int(job.get("from_msg") or 0), ConversationMessage.status == "done")
        .order_by(ConversationMessage.id.desc()).limit(1))
    d = (last.data or {}) if last is not None else {}
    return {**job, "steps_done": int(agent.get("steps") or 0), "agent_state": str(agent.get("state") or ""),
            "last_command": str(d.get("command") or "")[:300], "last_say": (last.text[:300] if last else ""),
            "confirm": (last.id if last is not None and d.get("confirm") == "pending" and not d.get("handled")
                        else None),
            "danger": str(d.get("danger") or "") if d.get("confirm") == "pending" else ""}


def check(session: Session, now: float | None = None) -> list[int]:
    """Follow every running job; a turn whose jobs all ended goes back to its agent. Returns those turns."""
    now = _now() if now is None else now
    resumed = []
    for msg in _waiting(session):
        jobs = [dict(j) for j in (msg.data or {}).get("machine_work") or []]
        since = float((msg.data or {}).get("machine_since") or now)
        changed = False
        for i, job in enumerate(jobs):
            if job.get("state") != "running":
                continue
            row = session.get(TerminalSession, int(job.get("sid") or 0))
            agent = (row.agent or {}) if row is not None else {}
            end = ""
            if row is None or row.status != "open":
                end = "终端已关闭" + (f"：{row.closed_reason}" if row is not None and row.closed_reason else "")
            elif agent.get("job") != job.get("key"):
                end = "终端被拿去做别的事了"
            elif agent.get("state") in ("done", "failed", "stopped"):
                end = {"done": "", "failed": "Agent 这一步没能回答", "stopped": "Agent 被停下了"}[agent["state"]]
            elif now - since > WAIT_LIMIT_SECONDS:
                terminal_svc.stop_agent(session, row)
                end = f"等了 {WAIT_LIMIT_SECONDS // 60} 分钟（可能在等你确认或你接管了），先用已经看到的"
            if end or agent.get("state") in ("done", "failed", "stopped"):
                job = _observe(session, row, job)
                job.update(state="done" if agent.get("state") == "done" else "stopped", note=end,
                           ended_at=now, confirm=None)
                record_finding(session, session.get(Conversation, msg.conversation_id), msg, job)
                changed = True
            elif row is not None:
                fresh = _progress(session, row, job)
                if fresh != job:
                    job, changed = fresh, True
            jobs[i] = job
        if changed:
            msg.data = {**(msg.data or {}), "machine_work": jobs}
            msg.updated_at = func.now()
            conv = session.get(Conversation, msg.conversation_id)
            if conv is not None:
                conv.updated_at = func.now()
        if all(j.get("state") in FINISHED for j in jobs):
            msg.status = "pending"   # the same agent speaks now, with what was seen
            msg.attempts = 0
            msg.updated_at = func.now()
            resumed.append(msg.id)
    if resumed:
        from app.workers.queue import wake_workers

        wake_workers(session)
    return resumed


def cut_short(session: Session, conv: Conversation, *, skip: bool) -> int:
    """The owner stopped, summarized or followed up: running machine work stops. With `skip` the turn is
    dropped; otherwise it speaks with what was seen so far."""
    count = 0
    for msg in session.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id, ConversationMessage.status == WAITING)):
        for job in (msg.data or {}).get("machine_work") or []:
            row = session.get(TerminalSession, int(job.get("sid") or 0)) if job.get("state") == "running" else None
            if row is not None and (row.agent or {}).get("job") == job.get("key") \
                    and (row.agent or {}).get("state") in ("running", "paused"):
                terminal_svc.stop_agent(session, row)
        if skip:
            msg.status = "skipped"
            msg.updated_at = func.now()
        else:
            jobs = [{**j, "state": "skipped"} if j.get("state") == "queued" else j
                    for j in (msg.data or {}).get("machine_work") or []]
            msg.data = {**(msg.data or {}), "machine_work": jobs}
        count += 1
    session.flush()
    return count


# --------------------------------------------------------------------------- for the agents


def observations(msg: ConversationMessage) -> list[dict[str, Any]]:
    """What this turn's machine work saw, for its agent's next answer."""
    out = []
    for job in (msg.data or {}).get("machine_work") or []:
        if job.get("state") not in FINISHED:
            continue
        out.append({"machine": job.get("machine"), "goal": job.get("goal"), "round": job.get("round", 1),
                    "outcome": job.get("note") or ("完成" if job.get("state") == "done" else "没做完"),
                    "steps": job.get("steps") or [], "screen": str(job.get("screen") or "")[-SCREEN_CHARS:]})
    return out


def history_note(msg: ConversationMessage) -> str:
    """One line per machine for the other agents: what was run there and what was found (no screen dumps)."""
    lines = []
    for job in (msg.data or {}).get("machine_work") or []:
        cmds = [s["command"] for s in job.get("steps") or [] if s.get("command") and not s.get("not_run")]
        if not cmds and not job.get("summary"):
            continue
        lines.append(f"[on {job.get('machine')}: ran {'; '.join(c[:120] for c in cmds[:12]) or 'nothing'}"
                     + (f" — found: {str(job.get('summary'))[:400]}" if job.get("summary") else "") + "]")
    return "\n".join(lines)


def get_conv(session: Session, conv_id: int) -> Conversation:
    conv = session.get(Conversation, conv_id)
    if conv is None or conv.kind != "brainstorm":
        raise NotFound(f"brainstorm {conv_id} not found")
    return conv
