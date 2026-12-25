"""The chat agent works in the conversation itself, like Claude Code desktop (ADR-224).

Each conversation that is not "只读" gets its own git worktree of the project on branch `chat/conv-<id>`, made
from the default branch the first time and kept for the whole conversation (the agent's Claude session is tied
to that directory). The agent edits files and runs commands there; risky steps wait for the owner's 允许 / 拒绝
on a card in the chat. Nothing is committed while it works: the owner sees the changes file by file (against the
point the worktree started from), can undo one file, and delivers the lot with one click — that commits the
worktree and starts a task from that commit, which then goes through the platform's usual review, approval and
merge (or pull request).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import Conversation, ConversationMessage, Project
from app.services import gitrepo
from app.services.errors import DomainError, NotFound

log = logging.getLogger(__name__)

WORK_MODES = ("manual", "accept_edits", "auto")
MAX_PATCH_CHARS = 60_000   # per file on the 改动 view
MAX_FILES = 200


def branch(conv_id: int) -> str:
    return f"chat/conv-{conv_id}"


def path(project_id: int, conv_id: int) -> Path:
    return gitrepo.project_dir(project_id) / "chat-worktrees" / f"conv-{conv_id}"


def ensure(project_id: int, conv_id: int) -> dict[str, str]:
    """The conversation's worktree, made the first time (from the default branch's head). Returns its path, the
    commit it started from (`base`: what its changes are shown against) and the branch."""
    with session_scope() as s:
        project = s.get(Project, project_id)
        conv = s.get(Conversation, conv_id)
        if project is None or conv is None:
            raise NotFound("project or conversation not found")
        opts = dict(conv.options or {})
        s.expunge(project)
    wt = path(project_id, conv_id)
    base = str(opts.get("chat_base") or "")
    repo = gitrepo.ensure_repo(project)
    if not (wt / ".git").exists() or not base or opts.get("chat_project") != project_id:
        with gitrepo.project_lock(project_id):
            if wt.exists():
                gitrepo._remove_worktree_locked(project_id, wt)
            base = gitrepo.head_sha(repo, project.default_branch)
            wt.parent.mkdir(parents=True, exist_ok=True)
            gitrepo.git(repo, "worktree", "add", "-q", "-B", branch(conv_id), str(wt), base)
        with session_scope() as s:
            row = s.get(Conversation, conv_id)
            if row is not None:
                # a new worktree starts from the default branch: what an earlier one delivered is not in it
                kept = {k: v for k, v in (row.options or {}).items() if k != "chat_delivered_sha"}
                row.options = {**kept, "chat_base": base, "chat_branch": branch(conv_id),
                               "chat_project": project_id}
    from app.services import kickoff

    kickoff.place(project_id, wt)   # excluded from commits (gitrepo.PLATFORM_EXCLUDES)
    return {"path": str(wt), "base": base, "branch": branch(conv_id)}


def _worktree(conv: Conversation) -> tuple[Path, str]:
    opts = conv.options or {}
    if not conv.project_id or not opts.get("chat_base"):
        raise DomainError("这段对话还没有改过代码。", code="no_worktree", status=409)
    wt = path(conv.project_id, conv.id)
    if not (wt / ".git").exists():
        raise DomainError("这段对话的工作区已经不在了（可能清理过）。", code="no_worktree", status=409)
    # what is not delivered yet: since the last 一键交付 (or since the worktree started)
    return wt, str(opts.get("chat_delivered_sha") or opts["chat_base"])


def _mark_all(wt: Path) -> None:
    """New files count as changes too (git diff only sees files it knows: mark them without staging content)."""
    gitrepo.git(wt, "add", "-A", "-N", "--", ".", *[f":(exclude,glob)**/{d}/**" for d in gitrepo.GENERATED_DIRS],
                check=False)


_NUMSTAT = re.compile(r"^(\d+|-)\t(\d+|-)\t(.+)$")


def changes(conv: Conversation, *, patches: bool = True) -> dict[str, Any]:
    """The worktree against where it started (or was last delivered): one entry per file with its status,
    lines added / removed and, with `patches`, its unified diff (cut at MAX_PATCH_CHARS)."""
    wt, base = _worktree(conv)
    _mark_all(wt)
    files: list[dict[str, Any]] = []
    status = {}
    for line in gitrepo.git(wt, "diff", "--name-status", "--no-renames", base, check=False).splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            status[parts[1]] = {"A": "added", "D": "deleted"}.get(parts[0][:1], "modified")
    for line in gitrepo.git(wt, "diff", "--numstat", "--no-renames", base, check=False).splitlines()[:MAX_FILES]:
        m = _NUMSTAT.match(line)
        if not m:
            continue
        name = m.group(3)
        row: dict[str, Any] = {"path": name, "status": status.get(name, "modified"),
                               "added": int(m.group(1)) if m.group(1).isdigit() else None,
                               "removed": int(m.group(2)) if m.group(2).isdigit() else None}
        if patches:
            patch = gitrepo.git(wt, "diff", "--no-color", "--no-renames", base, "--", name, check=False)
            row["patch"] = patch[:MAX_PATCH_CHARS]
            row["cut"] = len(patch) > MAX_PATCH_CHARS
        files.append(row)
    opts = conv.options or {}
    return {"base": base, "branch": str(opts.get("chat_branch") or branch(conv.id)), "files": files,
            "added": sum(f["added"] or 0 for f in files), "removed": sum(f["removed"] or 0 for f in files),
            "delivered": list(opts.get("chat_delivered") or [])}


def undelivered(conv: Conversation) -> bool:
    """Has the conversation changed files that are not delivered yet?"""
    try:
        return bool(changes(conv, patches=False)["files"])
    except DomainError:
        return False


def for_check(conv: Conversation) -> tuple[str, str]:
    """ADR-267: (a commit of everything in the worktree now, its diff against where it started or was last
    delivered) for the agent that checks it."""
    wt, base = _worktree(conv)
    sha = gitrepo.snapshot_commit(wt, f"chat {conv.id}: for review")
    return sha, gitrepo.git(wt, "diff", "--no-color", f"{base}..{sha}")


def summary(project_id: int | None, conv_id: int) -> dict[str, Any] | None:
    """The files changed so far (no patches), for the card under a working answer. None without a worktree."""
    with session_scope() as s:
        conv = s.get(Conversation, conv_id)
        if conv is None or not project_id:
            return None
        try:
            out = changes(conv, patches=False)
        except DomainError:
            return None
    return {k: out[k] for k in ("files", "added", "removed")}


def revert(session: Session, conv_id: int, file: str) -> dict[str, Any]:
    """Undo one file's changes (a file the agent made is removed)."""
    conv = session.get(Conversation, conv_id)
    if conv is None:
        raise NotFound(f"conversation {conv_id} not found")
    wt, base = _worktree(conv)
    target = (wt / file).resolve()
    if not str(target).startswith(str(wt.resolve()) + "/") or "/.git/" in f"/{file}/":
        raise DomainError("文件不在这段对话的工作区里。", code="bad_path")
    known = _exists_in(wt, base, file)
    gitrepo.git(wt, "reset", "-q", "--", file, check=False)
    if known:
        gitrepo.git(wt, "checkout", base, "--", file)
    elif target.exists():
        target.unlink()
    conv.updated_at = func.now()
    return changes(conv)


def _exists_in(wt: Path, ref: str, file: str) -> bool:
    import subprocess

    proc = subprocess.run(["git", "cat-file", "-e", f"{ref}:{file}"], cwd=str(wt), capture_output=True, timeout=30)
    return proc.returncode == 0


def _review_base(session: Session, conv: Conversation, wt: Path, since: str) -> str:
    """What the task of a delivery is reviewed against (ADR-251): where the chat's branch left the default branch.
    Merging the delivered commit brings every commit since then, so the reviewer has to see all of them. "Since the
    last delivery" is not enough: that delivery may have been rejected or still be in review."""
    project = session.get(Project, conv.project_id)
    if project is None:
        return since
    return gitrepo.git(wt, "merge-base", "HEAD", project.default_branch, check=False).strip() or since


def deliver(session: Session, conv_id: int, title: str, *, actor: str = "admin") -> Conversation:
    """一键交付: commit the worktree and start a task from that commit. The task skips writing code (it is
    already written) and goes through the tests, the independent review, the approval and the merge / pull
    request like any other; review findings come back to its developer as usual."""
    from app.services import conversations as conv_svc
    from app.services import tasks as task_svc

    conv = session.get(Conversation, conv_id, with_for_update=True)
    if conv is None:
        raise NotFound(f"conversation {conv_id} not found")
    if any(m.status in ("pending", "running") for m in session.query(ConversationMessage)
           .filter_by(conversation_id=conv.id, author="agent")):
        raise DomainError("Agent 还在改，等它这一轮写完再交付。", code="busy", status=409)
    wt, base = _worktree(conv)
    title = (title or "").strip() or conv.title
    sha = gitrepo.commit_all(wt, f"chat {conv.id}: {title[:200]}")
    head = gitrepo.head_sha(wt)
    opts = dict(conv.options or {})
    since = str(opts.get("chat_delivered_sha") or base)
    if sha is None and head == since:
        raise DomainError("没有新的改动可以交付。", code="nothing_to_deliver", status=409)
    task = task_svc.create_from_chat(session, conv, title=title[:300], commit_sha=head,
                                     base_sha=_review_base(session, conv, wt, since), actor=actor)
    opts["chat_delivered_sha"] = head
    opts["chat_delivered"] = [*list(opts.get("chat_delivered") or []), {"task_id": task.id, "commit": head}]
    conv.options = opts
    conv_svc._say(session, conv, f"已交付成任务 #{task.id}：测试、独立审核、批准后合并。", data={"task_ids": [task.id]})
    return conv
