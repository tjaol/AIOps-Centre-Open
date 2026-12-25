"""ADR-177: "启动项目" and "使用方法" on each incubated project's card.

The platform cannot start a program on the owner's computer from the browser, so "启动项目" tells him which
file to double-click: the project's start script, found in the code on its default branch, shown as a path
in his own project folder (`<folder>\\code\\...`, kept in sync by localcopy, ADR-125). "使用方法" shows the
project's own usage document (使用说明.md, README.md, ...). Both are read from git; nothing is run.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from app.models import Project
from app.services import gitrepo, localcopy

# A start script: its name says so and it runs on Windows (preferred, the owner's machine) or in WSL.
START_WORDS = ("一键启动", "启动", "运行", "打开", "开始", "start", "launch", "run", "serve", "open")
START_EXTS = (".cmd", ".bat", ".vbs", ".ps1", ".py", ".sh")
START_DIRS = ("", "scripts", "bin", "tools")
SKIP_WORDS = ("test", "smoke", "ci", "install", "setup", "stop", "停止", "安装", "测试")
# A usage document, best first.
USAGE_STEMS = ("使用方法", "使用说明", "用户手册", "操作手册", "快速开始", "usage", "user_guide", "user-guide",
               "quickstart", "getting_started", "getting-started", "readme")
USAGE_EXTS = (".md", ".txt", "")
USAGE_DIRS = ("", "docs", "doc")
MAX_DOC = 200_000


def _files(project: Project) -> tuple[list[str], str]:
    repo = gitrepo.repo_path(project.id)
    if not (repo / ".git").exists() and not (repo / "HEAD").exists():
        return [], ""
    for ref in (project.default_branch or "main", "HEAD"):
        try:
            return gitrepo.git_paths(repo, "ls-tree", "-r", "-z", "--name-only", ref), ref
        except Exception:   # noqa: BLE001 - no such branch yet, empty repository
            continue
    return [], ""


def _start_rank(path: str) -> tuple[int, ...] | None:
    p = PurePosixPath(path)
    folder, name = str(p.parent) if str(p.parent) != "." else "", p.name.lower()
    if folder not in START_DIRS or p.suffix.lower() not in START_EXTS:
        return None
    stem = p.stem.lower()
    word = next((i for i, w in enumerate(START_WORDS) if stem.startswith(w)), None)
    tokens = set(re.split(r"[^0-9a-z\u4e00-\u9fff]+", stem)) | set(re.split(r"[^0-9a-z]+", stem))
    if word is None or any(any(t.startswith(w) for t in tokens) if w.isascii() else w in stem for w in SKIP_WORDS):
        return None
    return (START_DIRS.index(folder), START_EXTS.index(p.suffix.lower()), word, len(name))


def _usage_rank(path: str) -> tuple[int, ...] | None:
    p = PurePosixPath(path)
    folder = str(p.parent) if str(p.parent) != "." else ""
    if folder.lower() not in USAGE_DIRS or p.suffix.lower() not in USAGE_EXTS:
        return None
    stem = p.stem.lower()
    hit = next((i for i, w in enumerate(USAGE_STEMS) if stem.startswith(w)), None)
    if hit is None:
        return None
    return (hit, USAGE_DIRS.index(folder.lower()), USAGE_EXTS.index(p.suffix.lower()), len(path))


def _best(files: list[str], rank: Any) -> str:
    scored = [(r, f) for f in files if (r := rank(f)) is not None]
    return min(scored)[1] if scored else ""


def info(project: Project) -> dict[str, str]:
    """What the card needs: the start script and usage document (paths in the repository), and where the start
    script is on the owner's computer ("" when the project has no folder there)."""
    files, _ = _files(project)
    start, usage = _best(files, _start_rank), _best(files, _usage_rank)
    folder = localcopy.status(project)
    code = localcopy._join(folder["path"], localcopy.CODE_DIR) if folder["path"] else ""
    return {"start_file": start, "usage_file": usage, "code_path": code,
            "start_path": localcopy._join(code, start) if code and start else ""}


def usage(project: Project) -> dict[str, str]:
    files, ref = _files(project)
    name = _best(files, _usage_rank)
    if not name:
        return {"file": "", "content": ""}
    raw = gitrepo.git_bytes(gitrepo.repo_path(project.id), "show", f"{ref}:{name}")[:MAX_DOC]
    return {"file": name, "content": raw.decode("utf-8", errors="replace")}
