"""Platform-run deterministic tests (ADR-008). Reviewers never run commands."""

import functools
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from app.config import get_settings
from app.services.redact import redact_text, truncate

DEFAULT_TEST_COMMAND = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]


# ADR-135: the project's declared Python dependencies, installed by the platform (not the agent) into a
# shared cache before the tests run, so a missing package never fails every round of a task.
_REQ_SKIP = re.compile(r"^\s*(#|-|$)")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def project_requirements(worktree: Path | str) -> list[str]:
    """Requirement lines from requirements.txt and pyproject.toml [project].dependencies (no options,
    no -r / -e lines, no URLs or local paths: only plain names with optional versions / extras)."""
    root = Path(worktree)
    found: list[str] = []
    req = root / "requirements.txt"
    if req.is_file():
        for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.split(" #", 1)[0].strip()
            if not _REQ_SKIP.match(line):
                found.append(line)
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
            found += [str(d) for d in (data.get("project") or {}).get("dependencies") or []]
        except (tomllib.TOMLDecodeError, AttributeError):
            pass
    clean = []
    for r in found:
        r = r.strip()
        if r and _NAME.match(r) and "://" not in r and "@" not in r and r not in clean:
            clean.append(r)
    return clean


def ensure_dependencies(worktree: Path | str) -> tuple[str | None, str]:
    """(directory to put on PYTHONPATH or None, one line for the test report). Wheels only
    (--only-binary), so installing never runs code from the project or the packages."""
    settings = get_settings()
    if not settings.test_install_dependencies:
        return None, ""
    reqs = project_requirements(worktree)
    if not reqs:
        return None, ""
    key = hashlib.sha256("\n".join(sorted(reqs)).encode()).hexdigest()[:16]
    cache = Path(settings.workspace_root) / "_pydeps"
    target = cache / key
    if (target / ".ok").exists():
        return str(target), f"[dependencies: {len(reqs)} from the project, cached]\n"
    cache.mkdir(parents=True, exist_ok=True)
    tmp = cache / f"{key}.tmp{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-input",
             "--only-binary=:all:", "--target", str(tmp), *reqs],
            capture_output=True, text=True, timeout=settings.test_timeout_seconds,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(cache),
                 **{k: v for k, v in os.environ.items() if k.lower() in ("http_proxy", "https_proxy", "no_proxy",
                                                                          "pip_index_url", "pip_extra_index_url")}},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, f"[dependencies: could not install ({type(exc).__name__}); running without them]\n"
    if proc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return None, f"[dependencies: install failed ({' / '.join(tail)[:300]}); running without them]\n"
    (tmp / ".ok").write_text(" ".join(reqs), encoding="utf-8")
    try:
        os.replace(tmp, target)
    except OSError:   # another worker finished first
        shutil.rmtree(tmp, ignore_errors=True)
    return str(target), f"[dependencies: installed {len(reqs)} from the project: {', '.join(reqs)[:300]}]\n"


@dataclass
class TestResult:
    command: list[str]
    passed: bool
    exit_code: int | None
    output: str
    duration_s: float
    truncated: bool


def _under(path: str, folder: str) -> bool:
    """path is folder or inside it (by name, not by prefix: /tmpx is not under /tmp)."""
    folder = folder.rstrip("/")
    return path == folder or path.startswith(folder + "/")


def _bwrap_args(worktree: str, extra_ro: list[str] | None = None, network: bool = False) -> list[str]:
    """bubblewrap jail for agent-written code: no network (unless asked: the delivery smoke run, ADR-153),
    own PID namespace and /proc, read-only system, writable worktree only, and no view of other workspaces
    or the agents' login files."""
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--unshare-all", *(["--share-net"] if network else []), "--die-with-parent", "--new-session"]
    settings = get_settings()
    home = os.environ.get("HOME", "").rstrip("/")
    candidates = [
        home if home and not _under(worktree, home) else "",
        settings.workspace_root,
        settings.local_projects_root,   # the user's own folders (ADR-125)
    ]
    hidden = ["/tmp"]
    # Only folders that exist (ADR-195): a tmpfs over a missing one makes bwrap mkdir it in the read-only root
    # ("Can't mkdir ...: Read-only file system", e.g. WORKSPACE_ROOT under a TMPDIR outside /tmp), and a
    # missing folder has nothing to hide anyway.
    for path in candidates:
        if path and not _under(path, "/tmp") and os.path.isdir(path):
            args += ["--tmpfs", path]
            hidden.append(path)
    # Keep the interpreter visible where one of those hides it, read-only: a venv under /tmp (local dev) or
    # under $HOME (bash scripts/ci.sh keeps its venv in ~/.cache; run by a person, not a runner: ADR-195).
    # Only from inside a hidden folder, never the folder itself (an interpreter at $HOME would show all of it).
    for prefix in sorted({sys.prefix, sys.base_prefix}):
        if any(prefix != path and _under(prefix, path) for path in hidden):
            args += ["--ro-bind", prefix, prefix]
    for path in extra_ro or []:   # e.g. the dependency cache (ADR-135), read-only
        args += ["--ro-bind", path, path]
    return args + ["--bind", worktree, worktree, "--chdir", worktree, "--"]


@functools.lru_cache
def sandbox_works() -> bool:
    if not shutil.which("bwrap"):
        return False
    probe = "/tmp"
    try:
        proc = subprocess.run([*_bwrap_args(probe), "true"], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


# Sets the limits on itself, then becomes the command. Exit 127 = no such command, like a shell.
_LIMITED = """
import os, resource, sys
memory, cpu, size = (int(x) for x in sys.argv[1:4])
for kind, value in ((resource.RLIMIT_AS, memory), (resource.RLIMIT_CPU, cpu), (resource.RLIMIT_FSIZE, size)):
    if value > 0:
        resource.setrlimit(kind, (value, value))
try:
    os.execvp(sys.argv[4], sys.argv[4:])
except OSError as exc:
    sys.exit(print(f"command not found: {exc}", file=sys.stderr) or 127)
"""


def limited(command: list[str], *, cpu_seconds: int) -> list[str]:
    """The command with memory, CPU time and file size of its process tree capped (0 = no cap).

    Not subprocess's preexec_fn (ADR-239): that runs Python in a fork of this process, which has other threads
    (heartbeat, API). A lock one of them held at that moment stays locked in the child for good; Popen then waits
    for the child without any timeout, and the task stays "running" for ever."""
    s = get_settings()
    mb = 1024 * 1024
    return [sys.executable, "-I", "-S", "-c", _LIMITED, str(s.test_memory_mb * mb), str(cpu_seconds),
            str(s.test_max_file_mb * mb), *command]


def run_tests(worktree: Path | str, command: list[str] | None) -> TestResult:
    settings = get_settings()
    cmd = list(command or DEFAULT_TEST_COMMAND)
    if cmd and cmd[0] in ("python", "python3"):
        cmd[0] = sys.executable  # the worker's interpreter has pytest installed
    # Scrubbed environment: no DB URL, no admin token, no provider credentials.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(worktree),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    deps, deps_note = ensure_dependencies(worktree)
    if deps:
        env["PYTHONPATH"] = deps
    mode = settings.test_sandbox
    header = ""
    if mode != "off" and sandbox_works():
        run_cmd = [*_bwrap_args(str(Path(worktree).resolve()), [deps] if deps else None), *cmd]
        header = (f"[sandbox: bubblewrap, no network, worktree-only writes; "
                  f"limits: memory {settings.test_memory_mb} MB, cpu {settings.test_timeout_seconds + 30}s, "
                  f"file {settings.test_max_file_mb} MB]\n")
    elif mode == "required":
        return TestResult(cmd, False, None, "test sandbox required (TEST_SANDBOX=required) but bubblewrap "
                          "is not usable in this worker; tests were not run", 0.0, False)
    else:
        run_cmd = cmd
        header = "[WARNING: tests ran WITHOUT a sandbox]\n"
    started = time.monotonic()
    try:
        proc = subprocess.run(
            limited(run_cmd, cpu_seconds=settings.test_timeout_seconds + 30), cwd=str(worktree),
            capture_output=True, text=True, env=env, timeout=settings.test_timeout_seconds,
        )
        output = header + deps_note + (proc.stdout or "") + (proc.stderr or "")
        code: int | None = proc.returncode
        # pytest exit code 5 = no tests collected; treat as failure (no objective evidence).
        passed = proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout.decode(errors="ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        output = f"timeout after {settings.test_timeout_seconds}s\n{partial}"
        code, passed = None, False
    except FileNotFoundError as exc:
        output, code, passed = f"test command not found: {exc}", None, False
    output, cut = truncate(redact_text(output, [settings.admin_token]), settings.max_artifact_bytes)
    return TestResult(cmd, passed, code, output, round(time.monotonic() - started, 2), cut)


def deliverable_dir(task_id: int) -> str:
    return f"deliverables/task-{task_id}"


def check_deliverable(worktree: Path | str, task_id: int, base_sha: str = "") -> TestResult:
    """Document tasks (ADR-036) have no code to test: the platform checks that the deliverable exists,
    is non-empty and is within the size limit. The reviewer judges its content."""
    started = time.monotonic()
    rel = deliverable_dir(task_id)
    root = Path(worktree) / rel
    files = sorted(p for p in root.rglob("*") if p.is_file()) if root.is_dir() else []
    lines = [f"[document task: checking {rel}/]"]
    problems: list[str] = []
    total = 0
    for f in files:
        size = f.stat().st_size
        total += size
        lines.append(f"  {f.relative_to(worktree)}  {size} bytes")
        if size == 0:
            problems.append(f"{f.relative_to(worktree)} is empty")
    if not files:
        problems.append(f"no files under {rel}/")
    if base_sha:
        from app.services.gitrepo import git_paths

        outside = [f for f in git_paths(worktree, "diff", "--name-only", "-z", f"{base_sha}..HEAD")
                   if not f.startswith(rel + "/")]
        if outside:
            problems.append(f"changed files outside {rel}/: {', '.join(outside[:10])}")
    limit = get_settings().max_artifact_bytes
    if total > limit:
        problems.append(f"deliverable is {total} bytes, over the {limit} byte limit")
    lines += [f"PROBLEM: {p}" for p in problems] or ["OK"]
    return TestResult(["check-deliverable", rel], not problems, 0 if not problems else 1, "\n".join(lines),
                      round(time.monotonic() - started, 2), False)
