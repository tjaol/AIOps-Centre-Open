"""The project's own folder on the user's computer (ADR-125).

The user makes a folder for each project (anywhere under the browsable folder, by default their whole
user folder) with the kickoff documents, and picks it with "Browse" when creating the project. The
folder is stored as a path relative to the browsable root in settings_json["local_folder"].

docker-compose.yml binds HOST_BROWSE_DIR into the **api container only** at LOCAL_PROJECTS_ROOT (/host):
the worker, where agents run, never sees the user's files. The api:
  - reads the kickoff documents into the workspace volume (app/services/kickoff.py), and
  - keeps `<folder>/code` as a plain git copy of the project's default branch, updated after every merge
    (a background loop notices the new commit), at start-up and from the Projects page. It never
    overwrites: local changes, another branch or own commits there make it skip and say why.
Deleting a project never deletes the folder.
"""

import logging
import os
import re
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from app.config import get_settings
from app.models import Project
from app.services import gitrepo

log = logging.getLogger(__name__)

CODE_DIR = "code"
# Never listed by Browse, and never accepted as a project folder.
HIDDEN = {"appdata", "application data", "local settings", "ntuser.dat", "$recycle.bin", "system volume information",
          "library", "node_modules", "__pycache__"}


def root() -> Path | None:
    value = get_settings().local_projects_root
    return Path(value) if value and Path(value).is_dir() else None


def _hidden(part: str) -> bool:
    return part.startswith(".") or part.lower() in HIDDEN


QUICK = "projects:"   # local_folder prefix of a folder the platform made itself (quick start, ADR-126)


def _quick_root() -> Path | None:
    value = get_settings().quick_projects_root
    return Path(value) if value and Path(value).is_dir() else None


def quick_name(name: str) -> str:
    """A folder name that works on Windows, macOS and Linux."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".").strip()[:80].strip()
    return cleaned if cleaned and not _hidden(cleaned) else "project"


def clean_rel(rel: str) -> str:
    """A folder relative to the browsable root, with / separators (or "projects:<name>" for a quick-start
    folder). Raises ValueError when it leaves the root or goes through a hidden folder."""
    rel = rel.strip()
    if rel.startswith(QUICK):
        name = rel[len(QUICK):]
        if not name or name != quick_name(name):
            raise ValueError("not a valid quick-start folder name")
        return QUICK + name
    parts = [p for p in re.split(r"[\\/]+", rel) if p and p != "."]
    if any(p == ".." or _hidden(p) for p in parts):
        raise ValueError("folder must be inside the browsable folder and not a hidden or system folder")
    return "/".join(parts)


def resolve(rel: str) -> Path | None:
    rel = clean_rel(rel)
    if rel.startswith(QUICK):
        quick = _quick_root()
        return quick / rel[len(QUICK):] if quick is not None else None
    base = root()
    if base is None:
        return None
    path = (base / rel).resolve()
    if path != base.resolve() and base.resolve() not in path.parents:
        raise ValueError("folder must be inside the browsable folder")
    return path


def _join(host: str, rel: str) -> str:
    if not host:
        return rel
    if "\\" in host or re.match(r"^[A-Za-z]:", host):
        return str(PureWindowsPath(host).joinpath(*rel.split("/"))) if rel else host
    return str(PurePosixPath(host) / rel) if rel else host


def host_path(rel: str) -> str:
    """The folder as the user sees it on their computer (HOST_BROWSE_DIR + rel, or the install folder's
    projects/ for a quick-start folder)."""
    if rel.startswith(QUICK):
        s = get_settings()
        return _join(s.quick_projects_host_path or "projects", rel[len(QUICK):])
    return _join(get_settings().local_projects_host_path, rel.strip("/"))


def make_quick_folder(name: str) -> str:
    """Create a new folder in the install folder's projects/ (never reusing an existing one) and return
    its local_folder value. Raises ValueError when quick start is not set up."""
    quick = _quick_root()
    if quick is None:
        raise ValueError("quick start is off: the projects folder is not mounted (QUICK_PROJECTS_ROOT)")
    base = quick_name(name)
    for n in range(1, 100):
        candidate = base if n == 1 else f"{base} ({n})"
        try:
            (quick / candidate).mkdir()
        except FileExistsError:
            continue
        return QUICK + candidate
    raise ValueError("too many folders with this name")


def browse(rel: str) -> dict[str, Any]:
    """One level of the folder tree for the Browse dialog."""
    path = resolve(rel)
    if path is None:
        return {"enabled": False, "path": "", "host_path": "", "parent": None, "dirs": []}
    if not path.is_dir():
        raise FileNotFoundError(rel)
    rel = clean_rel(rel)
    dirs = []
    try:
        for entry in sorted(path.iterdir(), key=lambda p: p.name.lower()):
            try:
                if entry.is_dir() and not _hidden(entry.name):
                    dirs.append({"name": entry.name, "path": f"{rel}/{entry.name}".strip("/")})
            except OSError:
                continue
    except OSError:
        pass
    parent = None if not rel else "/".join(rel.split("/")[:-1])
    return {"enabled": True, "path": rel, "host_path": host_path(rel), "parent": parent, "dirs": dirs[:500]}


def project_folder(project: Project) -> Path | None:
    rel = str(project.settings_json.get("local_folder") or "")
    if not rel:
        return None
    try:
        return resolve(rel)
    except ValueError:
        return None


def status(project: Project) -> dict[str, Any]:
    """What the Projects page shows. Reads only; cheap."""
    rel = str(project.settings_json.get("local_folder") or "")
    out: dict[str, Any] = {"path": host_path(rel) if rel else "", "state": "unset", "detail": ""}
    if not rel:
        return out
    folder = project_folder(project)
    if folder is None:
        out["state"] = "unavailable"   # worker, or the browsable folder is not mounted
    elif not folder.is_dir():
        out["state"] = "missing"
    else:
        out["state"] = "ok" if (folder / CODE_DIR / ".git").exists() else "no_code"
    return out


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    # safe.directory: on Windows / macOS bind mounts the files belong to another user id.
    proc = subprocess.run(["git", "-c", "safe.directory=*", *gitrepo.GIT_IDENTITY, *args], cwd=str(cwd),
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
                               "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}, timeout=300)
    if check and proc.returncode != 0:
        raise gitrepo.GitError(f"git {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def sync_code(project: Project, create_repo: bool = False) -> dict[str, Any]:
    """Create or update <folder>/code from the platform repository. Never raises; never overwrites the
    user's own changes. create_repo=True first creates / clones the platform repository."""
    result = status(project)
    folder = project_folder(project)
    if folder is None or not folder.is_dir():
        return result
    dest = folder / CODE_DIR
    try:
        repo = gitrepo.ensure_repo(project) if create_repo else gitrepo.repo_path(project.id)
        if not (repo / ".git").exists():
            result.update(state="no_code", detail="the code appears here with the first task")
            return result
        branch = project.default_branch
        if not (dest / ".git").exists():
            if dest.exists() and any(dest.iterdir()):
                result.update(state="skipped", detail=f"{CODE_DIR}/ exists and is not a git copy; nothing was changed")
                return result
            _git(folder, "clone", "-q", "--no-hardlinks", "--branch", branch, str(repo), str(dest))
            _git(dest, "config", "core.fileMode", "false")   # Windows / macOS bind mounts
            # The clone's origin would point inside the container; use the project's real remote.
            if re.match(r"^(https?|ssh|git)://|^[\w.-]+@[\w.-]+:", project.repo_url or ""):
                _git(dest, "remote", "set-url", "origin", project.repo_url)
            else:
                _git(dest, "remote", "remove", "origin")
            result.update(state="ok", detail="created")
            return result
        current = _git(dest, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if current != branch:
            result.update(state="skipped", detail=f"{CODE_DIR}/ is on branch {current}, not {branch}; not updated")
            return result
        if _git(dest, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            result.update(state="skipped",
                          detail=f"you changed files in {CODE_DIR}/; not updated (your changes are kept)")
            return result
        _git(dest, "fetch", "-q", str(repo), branch)
        if _git(dest, "rev-parse", "HEAD").stdout.strip() == _git(dest, "rev-parse", "FETCH_HEAD").stdout.strip():
            result.update(state="ok", detail="up to date")
            return result
        if _git(dest, "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD", check=False).returncode != 0:
            result.update(state="skipped", detail=f"{CODE_DIR}/ has its own commits; not updated")
            return result
        _git(dest, "merge", "--ff-only", "-q", "FETCH_HEAD")
        result.update(state="ok", detail="updated")
        return result
    except (OSError, subprocess.SubprocessError, gitrepo.GitError) as exc:
        log.warning("code folder of project %s: %s", project.id, exc)
        result.update(state="error", detail=str(exc)[:500])
        return result


# ----------------------------------------------------------------------------- api background loop
_last_head: dict[int, str] = {}


def refresh_all() -> None:
    """One pass of the api's background loop: refresh kickoff copies whose sources changed and bring each
    code/ folder up to the latest merge. Cheap when nothing changed (stat calls and one rev-parse)."""
    from sqlalchemy import select

    from app.db import session_scope
    from app.services import distill, kickoff

    if root() is None and _quick_root() is None:
        return
    with session_scope() as s:
        projects = [p for p in s.scalars(select(Project).order_by(Project.id)) if p.settings_json.get("local_folder")]
        for p in projects:
            s.expunge(p)
    for p in projects:
        folder = project_folder(p)
        if folder is None or not folder.is_dir():
            continue
        kickoff.refresh(p.id, folder)
        try:
            distill.copy_to_local(p.id, folder)   # ADR-166: <folder>/经验文档/
        except OSError as exc:
            log.warning("copying lesson documents of project %s: %s", p.id, exc)
        repo = gitrepo.repo_path(p.id)
        if not (repo / ".git").exists():
            continue
        try:
            head = gitrepo.head_sha(repo, p.default_branch)
        except gitrepo.GitError:
            continue
        if _last_head.get(p.id) != head:
            if sync_code(p)["state"] in ("ok", "skipped"):
                _last_head[p.id] = head
