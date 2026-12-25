"""The workbench beside a chat (ADR-222, step 3): everything the conversation set going, in one read.

进度: the platform's notes and what its tasks did (state changes, commands the agents ran, files they changed,
reviews), newest last. 任务: each task with who works on it and, when it stopped, why and what to do. 终端: the
terminals its tasks opened on the owner's machines, with the end of the screen. 改动: the files each task changed.
资料: what the agents' answers were based on (platform data, files they read, videos)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentRun, ConversationMessage, Project, TaskEvent, TerminalSession
from app.services import conversations as conv_svc
from app.services.redact import redact_text

MAX_TIMELINE = 80
MAX_FILES = 60
SCREEN_CHARS = 2500
JOB_KEYS = ("machine", "state", "sid", "last_command", "last_say", "note")
# Task events worth a line on the timeline (the rest — heartbeats, usage, model reads — is noise there).
SHOWN = ("task.state_changed", "task.created", "run.started", "run.finished", "run.tool_call", "run.file_changed",
         "run.tests_finished", "run.commit", "run.failed", "review.result", "review.verdict", "approval.requested",
         "approval.decided", "task.delivered", "task.local_ci_passed", "task.local_ci_waiting", "task.failover",
         "machine.started", "machine.finished", "task.note", "task.continued", "task.auto_retried")


def _brief(value: Any, limit: int = 160) -> str:
    if isinstance(value, dict):
        for key in ("command", "file_path", "path", "pattern", "url", "query", "description"):
            if value.get(key):
                return redact_text(str(value[key]))[:limit]
        return ""
    return redact_text(str(value or ""))[:limit]


def _event(e: TaskEvent) -> dict[str, Any] | None:
    p = e.payload or {}
    t = e.event_type
    if t not in SHOWN and not t.startswith("machine."):
        return None
    detail: dict[str, Any] = {}
    if t == "task.state_changed":
        detail = {"from": p.get("from"), "to": p.get("to"), "reason": redact_text(str(p.get("reason") or ""))[:200]}
    elif t == "run.tool_call":
        detail = {"tool": str(p.get("tool") or ""), "arg": _brief(p.get("args"))}
    elif t == "run.file_changed":
        detail = {"path": str(p.get("path") or "")[:200], "change": str(p.get("change") or "")}
    elif t in ("run.started", "run.finished"):
        detail = {"role": e.actor_role or p.get("role"), "status": p.get("status"), "agent": p.get("agent_id")}
    elif t == "run.tests_finished":
        detail = {"passed": p.get("passed") if "passed" in p else p.get("tests_passed")}
    elif t in ("review.result", "review.verdict"):
        detail = {"verdict": p.get("verdict"), "summary": redact_text(str(p.get("summary") or ""))[:200]}
    elif t == "task.note":
        detail = {"text": redact_text(str(p.get("text") or ""))[:200]}
    else:
        detail = {k: v for k, v in p.items() if isinstance(v, (str, int, float, bool)) and k not in ("prompt",)}
        detail = {k: (redact_text(v)[:160] if isinstance(v, str) else v) for k, v in list(detail.items())[:6]}
    return {"at": e.created_at, "task_id": e.task_id, "type": t, "detail": detail}


def _numstat(project_id: int, base: str, sha: str) -> list[dict[str, Any]]:
    from app.services import gitrepo

    try:
        out = gitrepo.git(gitrepo.repo_path(project_id), "diff", "--numstat", f"{base}..{sha}")
    except Exception:  # noqa: BLE001 - the commit may be gone (a rebuilt repository): show the paths we saw
        return []
    files = []
    for line in out.splitlines()[:MAX_FILES]:
        parts = line.split("\t")
        if len(parts) == 3:
            added, removed, path = parts
            files.append({"path": path, "added": int(added) if added.isdigit() else None,
                          "removed": int(removed) if removed.isdigit() else None})
    return files


def build(s: Session, conv_id: int) -> dict[str, Any]:
    from app.services import explain as explain_svc
    from app.services import task_machines
    from app.services import terminal as terminal_svc
    from app.services.assignment import current_agents

    conv = conv_svc.get(s, conv_id)
    tasks = conv_svc.linked_tasks(s, conv.id)
    ids = [t.id for t in tasks]
    msgs = list(s.scalars(select(ConversationMessage).where(ConversationMessage.conversation_id == conv.id)
                          .order_by(ConversationMessage.id)))

    timeline: list[dict[str, Any]] = [
        {"at": m.created_at, "task_id": m.task_id, "type": "note", "detail": {
            # ADR-265: a card stands in the chat itself, one line of it is enough here
            "text": m.text.split("\n", 1)[0][:300] if m.kind == "card" else m.text[:300], "kind": m.kind}}
        for m in msgs if m.author == "platform"]
    if ids:
        events = list(s.scalars(select(TaskEvent).where(TaskEvent.task_id.in_(ids))
                                .where(TaskEvent.event_type.in_(SHOWN) | TaskEvent.event_type.like("machine.%"))
                                .order_by(TaskEvent.id.desc()).limit(MAX_TIMELINE * 2)))
        timeline += [x for x in (_event(e) for e in events) if x is not None]
    timeline.sort(key=lambda x: x["at"])
    timeline = timeline[-MAX_TIMELINE:]

    task_rows, terminals, changes = [], [], []
    seen_terminals: set[int] = set()
    for t in tasks:
        why = explain_svc.explain(s, t)
        stage = task_machines.stage_out(t) or {}
        task_rows.append({"id": t.id, "title": t.title, "state": t.state, "reason": redact_text(t.state_reason)[:300],
                          "agents": current_agents(s, t.id), "updated_at": t.updated_at,
                          "explain": {"headline": why.get("headline", ""), "cause": why.get("cause", ""),
                                      "fix": why.get("fix", "")} if why else None,
                          "machines": [{k: j.get(k) for k in JOB_KEYS}
                                       for j in stage.get("jobs") or [] if isinstance(j, dict)]})
        for j in stage.get("jobs") or []:
            sid = int((j or {}).get("sid") or 0)
            if sid and sid not in seen_terminals:
                seen_terminals.add(sid)
                row = s.get(TerminalSession, sid)
                if row is not None:
                    terminals.append({"id": row.id, "task_id": t.id, "machine_name": row.machine_name,
                                      "status": row.status, "controller": row.controller,
                                      "updated_at": row.updated_at,
                                      "screen": terminal_svc.transcript(s, sid, SCREEN_CHARS)})
        files: list[dict[str, Any]] = []
        dev = s.scalar(select(AgentRun).where(AgentRun.task_id == t.id, AgentRun.role == "developer",
                                              AgentRun.commit_sha != "").order_by(AgentRun.id.desc()).limit(1))
        base = (dev.base_commit_sha if dev is not None else "") or str((t.metadata_json or {}).get("base_sha") or "")
        if dev is not None and base and s.get(Project, t.project_id) is not None:
            files = _numstat(t.project_id, base, dev.commit_sha)
        if not files:   # still being written: the files its runs touched so far
            paths: dict[str, None] = {}
            for e in s.scalars(select(TaskEvent).where(TaskEvent.task_id == t.id,
                                                       TaskEvent.event_type == "run.file_changed")
                               .order_by(TaskEvent.id.desc()).limit(MAX_FILES)):
                paths.setdefault(str((e.payload or {}).get("path") or ""), None)
            files = [{"path": p, "added": None, "removed": None} for p in paths if p]
        if files:
            changes.append({"task_id": t.id, "title": t.title, "commit": dev.commit_sha[:10] if dev else "",
                            "files": files})

    topics: dict[str, None] = {}
    read: dict[str, None] = {}
    videos: dict[str, None] = {}
    for m in msgs:
        data = m.data or {}
        for x in data.get("platform_topics") or []:
            topics.setdefault(str(x), None)
        live = data.get("live")
        live = live if isinstance(live, dict) else {}
        steps = data.get("steps") or live.get("steps")
        for st in steps or []:
            if isinstance(st, dict) and st.get("detail"):
                read.setdefault(f"{st.get('tool')}: {st.get('detail')}", None)
        for v in data.get("videos") or []:
            videos.setdefault(str(v), None)
    return {
        "conversation_id": conv.id, "timeline": timeline, "tasks": task_rows, "terminals": terminals,
        "changes": changes,
        "sources": {"topics": list(topics), "read": list(read)[-MAX_FILES:], "videos": list(videos)},
        "active": any(t.state not in conv_svc.FINISHED for t in tasks) or any(
            m.status in ("pending", "running") for m in msgs),
    }
