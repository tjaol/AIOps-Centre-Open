"""Platform-managed git repositories and per-run worktrees (spec §9, ADR-009).

Layout under WORKSPACE_ROOT:
    projects/<project_id>/repo                  main checkout (default branch, only the platform merges here)
    projects/<project_id>/worktrees/run-<id>    one isolated worktree + branch per development run
The platform pushes only in "pull_request" delivery (ADR-033): one task branch `aiops/task-<id>`, never the
default branch.
"""

import base64
import contextlib
import fcntl
import hashlib
import io
import logging
import os
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from app.config import get_settings
from app.models import Project

log = logging.getLogger(__name__)

# Platform git commands never run repository hooks (a hook would run with the platform's rights).
GIT_IDENTITY = ["-c", "user.name=AI Ops Centre", "-c", "user.email=aiops-centre@localhost",
                "-c", "core.hooksPath=/dev/null"]

DEMO_FILES = {
    "README.md": "# Demo service\n\nSample repository created by AI Ops Centre for the Mock demo.\n",
    "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["."]\ntestpaths = ["tests"]\n',
    "calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
    "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
}


class GitError(RuntimeError):
    pass


def _env() -> dict[str, str]:
    # Minimal environment: never leak the platform's secrets into git hooks/commands.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "GIT_TERMINAL_PROMPT": "0",
        "LANG": "C.UTF-8",
    }


def git(cwd: Path | str, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *GIT_IDENTITY, *args], cwd=str(cwd), capture_output=True, env={**_env(), **(env or {})}, timeout=120,
        # Repositories hold files in any encoding; a Latin-1 file in a diff must not crash the pipeline.
        encoding="utf-8", errors="replace",
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def git_bytes(cwd: Path | str, *args: str) -> bytes:
    """Like git() but returns raw bytes: file contents that may not be text (ADR-048)."""
    proc = subprocess.run(["git", *GIT_IDENTITY, *args], cwd=str(cwd), capture_output=True, env=_env(), timeout=120)
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def git_paths(cwd: Path | str, *args: str) -> list[str]:
    """File names from a git command run with -z: exact names, never quoted or split on spaces."""
    return [p for p in git_bytes(cwd, *args).decode("utf-8", errors="surrogateescape").split("\0") if p]


def _basic(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def _auth_env(url: str) -> dict[str, str]:
    """Send GITHUB_TOKEN to github.com over HTTPS for this one command (never written to git config).

    Passed as environment config (GIT_CONFIG_COUNT, git >= 2.31), not as a `-c` argument: command lines
    are readable by every process in the container, including agents."""
    token = get_settings().github_token
    parsed = urlparse(url)
    if not token or parsed.scheme != "https" or parsed.hostname != "github.com":
        return {}
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {_basic(token)}"}


def _scrub(text: str) -> str:
    token = get_settings().github_token
    if not token:
        return text
    return text.replace(token, "***").replace(_basic(token), "***")


def remote_git(cwd: Path | str, url: str, *args: str, timeout: int = 600) -> str:
    """A git command that talks to the project's remote, with credentials only for its duration."""
    proc = subprocess.run(["git", *GIT_IDENTITY, *args], cwd=str(cwd), capture_output=True,
                          text=True, env={**_env(), **_auth_env(url)}, timeout=timeout)
    if proc.returncode != 0:
        raise GitError(_scrub(f"git {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}"))
    return proc.stdout


def project_dir(project_id: int) -> Path:
    return Path(get_settings().workspace_root) / "projects" / str(project_id)


def repo_path(project_id: int) -> Path:
    return project_dir(project_id) / "repo"


# Build/test leftovers agents create while working (e.g. running pytest) are never committed.
# Written to .git/info/exclude, which applies to every worktree and is not part of the repo.
PLATFORM_EXCLUDES = ["__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/",
                     "node_modules/", ".venv/", ".DS_Store",
                     "aiops-kickoff/",   # the project's kickoff documents, placed in every run (ADR-125)
                     "aiops-lessons/",   # the distilled lesson documents, placed in every run (ADR-166)
                     "_attachments/",    # ADR-223/224: files the owner gave a chat, copied into its worktree
                     "aiops-preview/"]   # ADR-266: pictures of the work for the owner, left by the agent


def _ensure_excludes(repo: Path) -> None:
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text() if exclude.exists() else ""
    missing = [p for p in PLATFORM_EXCLUDES if p not in current.splitlines()]
    if missing:
        sep = "" if not current or current.endswith("\n") else "\n"
        exclude.write_text(current + sep + "# added by AI Ops Centre\n" + "\n".join(missing) + "\n")


@contextlib.contextmanager
def project_lock(project_id: int):  # type: ignore[no-untyped-def]
    """Serialise git operations on one project's repository across workers (they share the volume).
    Several workers creating worktrees or the first checkout at the same time otherwise collide."""
    lock_dir = project_dir(project_id)
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextlib.contextmanager
def merge_lock(project_id: int):  # type: ignore[no-untyped-def]
    """One delivery at a time per project, across workers (ADR-031 merge queue). Held while the merged
    result is tested, so it is separate from project_lock, which only covers short git commands.

    Yields False at once when another delivery holds it (ADR-251): the caller comes back later instead of
    sitting on a worker for as long as the other one's tests take."""
    lock_dir = project_dir(project_id)
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / ".merge.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


FIRST_COMMIT = "Initial demo repository"


def ensure_repo(project: Project) -> Path:
    """Create (demo) or clone the project repository on first use. Idempotent and safe to call from
    several workers at once."""
    with project_lock(project.id):
        return _ensure_repo_locked(project)


def _ensure_repo_locked(project: Project) -> Path:
    path = repo_path(project.id)
    if (path / ".git").exists():
        _ensure_excludes(path)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("repo.tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    if project.repo_url:
        remote_git(path.parent, project.repo_url, "clone", "--branch", project.default_branch,
                   project.repo_url, str(tmp))
    else:
        tmp.mkdir(parents=True)
        git(tmp, "init", "-q", "-b", project.default_branch)
        for rel, content in DEMO_FILES.items():
            file = tmp / rel
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
        git(tmp, "add", "-A")
        git(tmp, "commit", "-q", "-m", FIRST_COMMIT)
    tmp.rename(path)
    _ensure_excludes(path)
    return path


def head_sha(path: Path | str, ref: str = "HEAD") -> str:
    return git(path, "rev-parse", ref).strip()


# Lock files a git command leaves behind when it is killed (SIGKILL, OOM, a container stop) before it finishes.
_STALE_LOCKS = ("index.lock", "HEAD.lock", "ORIG_HEAD.lock", "MERGE_HEAD.lock")


def restore_checkout_locked(project: Project, repo: Path) -> list[str]:
    """Put the main checkout back to its default branch's last commit before the platform writes to it (ADR-173).

    Only the platform writes in the main checkout, always under project_lock. So whatever is not committed
    there is the leftover of a platform git command that was killed half-way: a merge (files written, branch
    not moved), the CI files of proof's tick (written and added, not committed) or a commit (index.lock
    left). Left alone, every later merge fails ("Your local changes would be overwritten by merge") and the
    task is blocked as a merge conflict. Caller holds project_lock, so no other platform git runs here and
    the lock files are stale. Returns what was cleared (empty when the checkout was clean)."""
    found: list[str] = []
    gitdir = repo / ".git"
    ref_lock = gitdir / "refs" / "heads" / f"{project.default_branch}.lock"
    for lock in [*(gitdir / name for name in _STALE_LOCKS), ref_lock]:
        if lock.exists():
            lock.unlink(missing_ok=True)
            found.append(str(lock.relative_to(repo)))
    if (gitdir / "MERGE_HEAD").exists():
        found.append("unfinished merge")
    status = git(repo, "status", "--porcelain").strip()
    if status:
        found += status.splitlines()[:20]
    if found:
        git(repo, "reset", "-q", "--hard")
        git(repo, "clean", "-q", "-fd")   # not -x: the platform's excludes (PLATFORM_EXCLUDES) stay
        log.warning("project %s: main checkout had leftovers of an interrupted git command, cleared: %s",
                    project.id, "; ".join(found))
    git(repo, "checkout", "-q", project.default_branch)
    return found


def create_worktree(project: Project, run_id: int, branch: str, base_sha: str) -> Path:
    repo = ensure_repo(project)
    with project_lock(project.id):
        return _create_worktree_locked(project, repo, run_id, branch, base_sha)


def _create_worktree_locked(project: Project, repo: Path, run_id: int, branch: str, base_sha: str) -> Path:
    wt = project_dir(project.id) / "worktrees" / f"run-{run_id}"
    if wt.exists():
        # Stale worktree from a crashed attempt with the same id cannot happen (ids are unique),
        # but be safe: remove it.
        _remove_worktree_locked(project.id, wt)
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-B", branch, str(wt), base_sha)
    return wt


def remove_worktree(project_id: int, wt: Path | str) -> None:
    with project_lock(project_id):
        _remove_worktree_locked(project_id, wt)


def _remove_worktree_locked(project_id: int, wt: Path | str) -> None:
    repo = repo_path(project_id)
    git(repo, "worktree", "remove", "--force", str(wt), check=False)
    if Path(wt).exists():
        shutil.rmtree(wt, ignore_errors=True)
    git(repo, "worktree", "prune", check=False)


# Made by running the code (CI, tests, installs), never part of a change: an agent that ran scripts/ci.sh in
# its worktree must not commit the venv it left behind (its absolute symlinks also broke review snapshots).
GENERATED_DIRS = (".ci-venv", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
                  ".ruff_cache")


def commit_all(wt: Path | str, message: str) -> str | None:
    excludes = [f":(exclude,glob)**/{d}/**" for d in GENERATED_DIRS]
    git(wt, "add", "-A", "--", ".", *excludes)
    for d in GENERATED_DIRS:   # also one an earlier commit of this branch already carried
        git(wt, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", f":(glob)**/{d}/**", check=False)
    status = git(wt, "status", "--porcelain")
    if not status.strip():
        return None
    git(wt, "commit", "-q", "-m", message)
    return head_sha(wt)


def snapshot_commit(wt: Path | str, message: str) -> str:
    """A commit of the worktree as it is now, new files included, on no branch: neither the worktree, its index nor
    its branch changes (ADR-267: what a relay's checker looks at)."""
    import tempfile

    excludes = [f":(exclude,glob)**/{d}/**" for d in GENERATED_DIRS]
    with tempfile.TemporaryDirectory(prefix="aiops-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(wt, "read-tree", "HEAD", env=env)
        git(wt, "add", "-A", "--", ".", *excludes, env=env)
        tree = git(wt, "write-tree", env=env).strip()
    return git(wt, "commit-tree", tree, "-p", "HEAD", "-m", message).strip()


def diff(project_id: int, base_sha: str, commit_sha: str) -> str:
    return git(repo_path(project_id), "diff", "--no-color", f"{base_sha}..{commit_sha}")


def diff_stat(project_id: int, base_sha: str, commit_sha: str) -> str:
    return git(repo_path(project_id), "diff", "--stat", f"{base_sha}..{commit_sha}")


def diff_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def merge_branch(project: Project, commit_sha: str, message: str) -> str:
    """Merge a reviewed+approved commit into the default branch. Caller holds the project lock."""
    repo = ensure_repo(project)
    with project_lock(project.id):
        return _merge_locked(project, repo, commit_sha, message)


def _merge_locked(project: Project, repo: Path, commit_sha: str, message: str) -> str:
    restore_checkout_locked(project, repo)
    proc = subprocess.run(
        ["git", *GIT_IDENTITY, "merge", "--no-ff", "-m", message, commit_sha],
        cwd=str(repo), capture_output=True, text=True, env=_env(), timeout=120,
    )
    if proc.returncode != 0:
        git(repo, "merge", "--abort", check=False)
        raise GitError(f"merge conflict: {proc.stdout.strip()} {proc.stderr.strip()}")
    return head_sha(repo)


def is_ancestor(project_id: int, ancestor: str, descendant: str) -> bool:
    proc = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                          cwd=str(repo_path(project_id)), capture_output=True, text=True, env=_env(), timeout=60)
    return proc.returncode == 0


def merge_dir(project_id: int, approval_id: int) -> Path:
    return project_dir(project_id) / "merge-queue" / f"approval-{approval_id}"


def trial_merge(project: Project, commit_sha: str, message: str, dest: Path) -> tuple[str, str]:
    """Merge `commit_sha` into the current default branch in a separate, detached worktree (ADR-031).

    The default branch itself is not touched. Returns (merge_sha, default_branch_head_it_was_built_on).
    Raises GitError on a conflict (the worktree is removed)."""
    repo = ensure_repo(project)
    with project_lock(project.id):
        restore_checkout_locked(project, repo)
        base = head_sha(repo, project.default_branch)
        if dest.exists():
            _remove_worktree_locked(project.id, dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        git(repo, "worktree", "add", "-q", "--detach", str(dest), base)
    proc = subprocess.run(
        ["git", *GIT_IDENTITY, "merge", "--no-ff", "-m", message, commit_sha],
        cwd=str(dest), capture_output=True, text=True, env=_env(), timeout=120,
    )
    if proc.returncode != 0:
        git(dest, "merge", "--abort", check=False)
        remove_worktree(project.id, dest)
        raise GitError(f"merge conflict: {proc.stdout.strip()} {proc.stderr.strip()}")
    return head_sha(dest), base


def fast_forward(project: Project, merge_sha: str, expected_head: str) -> str:
    """Move the default branch to a tested trial merge. Refuses if the branch moved meanwhile."""
    repo = ensure_repo(project)
    with project_lock(project.id):
        restore_checkout_locked(project, repo)
        current = head_sha(repo, project.default_branch)
        if current != expected_head:
            raise GitError(f"{project.default_branch} moved from {expected_head[:10]} to {current[:10]}")
        git(repo, "merge", "-q", "--ff-only", merge_sha)
        return head_sha(repo)


def sync_default_branch(project: Project) -> str | None:
    """Fetch the remote default branch and fast-forward the platform's copy to it (ADR-033).

    Only for projects with a remote. Returns the new head, or None when there is no remote. If the local
    branch has commits the remote lacks (local-merge delivery), it is left alone."""
    if not project.repo_url:
        return None
    repo = ensure_repo(project)
    with project_lock(project.id):
        remote_git(repo, project.repo_url, "fetch", "-q", "origin",
                   f"+refs/heads/{project.default_branch}:refs/remotes/origin/{project.default_branch}")
        local = head_sha(repo, project.default_branch)
        remote = head_sha(repo, f"refs/remotes/origin/{project.default_branch}")
        if local != remote and is_ancestor(project.id, local, remote):
            restore_checkout_locked(project, repo)
            git(repo, "merge", "-q", "--ff-only", remote)
        return head_sha(repo, project.default_branch)


def push_task_branch(project: Project, commit_sha: str, branch: str) -> None:
    """Publish an approved (and, if needed, merge-tested) commit as `branch` on the remote. Never the
    default branch."""
    if branch == project.default_branch or not branch.startswith("aiops/"):
        raise GitError(f"refusing to push to {branch!r}")
    repo = ensure_repo(project)
    with project_lock(project.id):
        remote_git(repo, project.repo_url, "push", "-q", "origin", f"+{commit_sha}:refs/heads/{branch}")


def _safe_member(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """tarfile's "data" filter, but a link that points outside the tree (e.g. a committed venv's
    bin/python3 -> /usr/bin/python3) is left out instead of failing the whole snapshot."""
    try:
        return tarfile.data_filter(member, path)
    except (tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError):
        return None


def snapshot_dir(project_id: int, run_id: int) -> Path:
    return project_dir(project_id) / "review-snapshots" / f"run-{run_id}"


def export_snapshot(project_id: int, commit_sha: str, dest: Path,
                    prepare: Callable[[Path], None] | None = None) -> Path:
    """Write the tree of `commit_sha` (no .git) to `dest` and make it read-only. `prepare` adds files
    before that (the kickoff documents, ADR-125).

    Real reviewers get this as their cwd: they can read the code around the diff, but they have
    no git metadata, no developer worktree and no write access (spec §9)."""
    if dest.exists():
        remove_snapshot(dest)
    dest.mkdir(parents=True)
    proc = subprocess.run(["git", "archive", "--format=tar", commit_sha], cwd=str(repo_path(project_id)),
                          capture_output=True, env=_env(), timeout=300)
    if proc.returncode != 0:
        raise GitError(f"git archive failed: {proc.stderr.decode(errors='ignore').strip()}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(dest, filter=_safe_member)
    if prepare is not None:
        prepare(dest)
    for root, dirs, files in os.walk(dest, topdown=False):
        for name in files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                os.chmod(p, 0o444)
        for name in dirs:
            os.chmod(os.path.join(root, name), 0o555)
    os.chmod(dest, 0o555)
    return dest


def remove_snapshot(dest: Path | str) -> None:
    dest = Path(dest)
    if not dest.exists():
        return
    for root, dirs, _files in os.walk(dest):
        os.chmod(root, 0o755)
        for name in dirs:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                os.chmod(p, 0o755)
    shutil.rmtree(dest, ignore_errors=True)
