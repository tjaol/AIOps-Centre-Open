"""Files the owner gives a chat (ADR-223): pictures and documents dragged, pasted or picked in the input box, and
the project's files offered after "@".

An upload is kept under the workspace root (`chat-uploads/<token>/`) with a small meta file, so the page can show
it and later answers can still read it. The owner's message lists the uploads it carries; before each answer the
chat's working directory gets a copy of every file of the conversation in `_attachments/`, and the history tells
the agent where they are."""

from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.services.errors import DomainError, NotFound

MAX_BYTES = 20 * 1024 * 1024
MAX_PER_MESSAGE = 10
FOLDER = "_attachments"
_SAFE = re.compile(r"[^\w.\-\u4e00-\u9fff]+")


def root() -> Path:
    return Path(get_settings().workspace_root) / "chat-uploads"


def safe_name(name: str) -> str:
    base = _SAFE.sub("_", Path(name or "file").name).strip("._") or "file"
    return base[-120:]


def save(name: str, data: bytes, content_type: str) -> dict[str, Any]:
    if not data:
        raise DomainError("空文件。", code="empty_file")
    if len(data) > MAX_BYTES:
        raise DomainError(f"文件太大（最多 {MAX_BYTES // 1024 // 1024} MB）。", code="file_too_large")
    token = uuid.uuid4().hex
    folder = root() / token
    folder.mkdir(parents=True, exist_ok=True)
    fname = safe_name(name)
    meta: dict[str, Any] = {"token": token, "name": fname, "size": len(data),
                            "type": (content_type or "application/octet-stream")[:100]}
    (folder / fname).write_bytes(data)
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def meta(token: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise NotFound("attachment not found")
    try:
        return dict(json.loads((root() / token / "meta.json").read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise NotFound("attachment not found") from exc


def path(token: str) -> tuple[Path, dict[str, Any]]:
    m = meta(token)
    return root() / token / str(m["name"]), m


def resolve(tokens: list[str]) -> list[dict[str, Any]]:
    """The uploads a message carries, checked (unknown tokens are refused, not dropped silently)."""
    if len(tokens) > MAX_PER_MESSAGE:
        raise DomainError(f"一条消息最多 {MAX_PER_MESSAGE} 个附件。", code="too_many_files")
    return [meta(t) for t in dict.fromkeys(tokens)]


def in_workspace(m: dict[str, Any]) -> str:
    """Where the agent finds this upload in the chat's working directory."""
    return f"{FOLDER}/{str(m['token'])[:6]}-{m['name']}"


def place(items: list[dict[str, Any]], dest: Path) -> None:
    """Copy the conversation's uploads into the working directory (the snapshot is made again for every answer)."""
    if not items:
        return
    for m in items:
        try:
            src, _ = path(str(m.get("token") or ""))
        except NotFound:
            continue
        target = dest / in_workspace(m)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            shutil.copyfile(src, target)


def project_files(project_id: int, query: str, limit: int = 30) -> list[str]:
    """ADR-223 "@": the project's files on its default branch matching what was typed (path parts in order)."""
    from app.db import session_scope
    from app.models import Project
    from app.services import gitrepo

    with session_scope() as s:
        project = s.get(Project, project_id)
        if project is None:
            raise NotFound(f"project {project_id} not found")
        branch = project.default_branch
    repo = gitrepo.repo_path(project_id)
    if not (repo / ".git").exists() and not (repo / "HEAD").exists():
        return []
    out = gitrepo.git(repo, "ls-tree", "-r", "--name-only", branch, check=False)
    files = [f for f in out.splitlines() if f]
    q = query.strip().lower()
    if not q:
        return files[:limit]
    parts = [p for p in re.split(r"[\s/]+", q) if p]
    hits = [f for f in files if _ordered(f.lower(), parts)]
    # file names that start with the query first, then the shortest paths
    hits.sort(key=lambda f: (not Path(f).name.lower().startswith(parts[-1]), len(f)))
    return hits[:limit]


def _ordered(text: str, parts: list[str]) -> bool:
    at = 0
    for p in parts:
        i = text.find(p, at)
        if i < 0:
            return False
        at = i + len(p)
    return True
