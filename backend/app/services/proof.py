"""A new project proves it works (ADR-154): its own GitHub repository, CI green on the owner's machine, smoke.

The owner's rule (Dec 2026): "新开项目要自证能用，自证能用的前提是有 repo 和 CI 测完". ADR-153 already runs the
delivery's smoke script from a clean copy inside the platform; this adds the parts only the owner's side can
show:

  - repo: a project the platform built from nothing (no repo_url) gets a private GitHub repository, made with
    GITHUB_TOKEN, and the platform pushes the default branch there after every merge. A project that already
    has a GitHub repo_url uses it as is (nothing is created, its default branch is never written).
  - CI files: platform-made repositories get scripts/ci.sh (tests, then scripts/smoke.sh) and an Actions
    workflow that runs it on a self-hosted runner. Added once, never overwritten.
  - CI run: every new head of the default branch is queued. Two ways can answer, whichever is first:
      * the local CI agent (scripts/ci-agent.py, started by 本机CI.cmd in WSL) claims the run from the
        platform, gets the commit as a git bundle (no GitHub access or Actions billing needed), runs
        scripts/ci.sh as a normal user and reports back; the platform then writes a commit status to GitHub;
      * the GitHub Actions runs of that commit (self-hosted runner, LocalCI Hub or anything else), once every
        one that started has finished: green only if all passed (ADR-156). Runs that never started (billing
        lock, no runner) and cancelled ones are ignored; a run the local agent is busy with stays the agent's.
  - gate: with the proof on, the incubator does not move a project to 试用 or 毕业候选 until the head of its
    default branch has a repo, a green CI run and a passed smoke. A red run of the default branch pushes a
    message and gets a "修复 CI" task with the log, started by itself for up to `ci_autofix_rounds` rounds in a
    row, each with its own token budget (ADR-156). A missing tool or a failing agent is an "error", not a
    code failure: no task. A pull request's red run is its author's to fix: no task.

  - once, not twice (ADR-256): a GitHub repository whose workflow on the default branch carries COVERS_MARK runs
    everything scripts/ci.sh does, on the same PC. Then the agent only adds the Windows check and the run waits
    for Actions; it runs everything itself when Actions does not answer or the change touches the agent's scripts.

Only projects created after this feature, or switched on by a person ("开启自证"), take part: an existing
project's code and remote are never touched on their own.

State lives in projects.settings_json["proof"] (no migration):
  {"enabled": true, "repo": {"owner","name","html_url","clone_url"} | null, "repo_error": "",
   "pushed": sha, "push_error": "", "runs": [newest first, see request_run()]}
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hmac
import logging
import re
import secrets
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AppSetting, Project, Task
from app.services import drain, github, gitrepo, runtime_settings
from app.services.audit import audit
from app.services.errors import Conflict, NotFound
from app.services.redact import redact_text

log = logging.getLogger(__name__)

KEY = "proof"
RUNS_KEEP = 20
LOG_KEEP = 8_000   # per run; settings_json goes out with every project, so keep it small
LOGS_KEEP = 4      # finished runs that keep their log
STATUS_CONTEXT = "aiops/local-ci"
TOKEN_KEY = "ci_agent_token"
AGENT_FILE = ".aiops-ci-agent.json"
OPEN_STATES = ("draft", "ready", "queued", "running", "awaiting_tool_approval", "reviewing", "rework",
               "awaiting_approval", "paused", "blocked")

# scripts/ci.sh in every repository the platform makes (and the agent's fallback for others).
CI_SH = (Path(__file__).with_name("proof_ci.sh")).read_text(encoding="utf-8")
# Earlier templates, replaced by CI_SH in a repository that still has one of them unchanged: v1 kept its venv
# inside the checkout (ADR-162), v2 ran in the folder it was started in (ADR-169: now a private copy), v4 showed
# pip's errors for a project that is no package (ADR-262).
OLD_CI_SHS = tuple((Path(__file__).with_name(f"proof_ci_v{n}.sh")).read_text(encoding="utf-8") for n in (1, 2, 3, 4))


# ADR-161: the local CI agent runs scripts/ci.sh; GitHub Actions only by hand (workflow_dispatch), so a push
# never starts a hosted job, never waits for a runner and never sends a failure e-mail.
# ADR-192: actions/checkout@v7 runs on Node 24 (v4 ran on Node 20, which GitHub deprecated).
WORKFLOW = """# AI Ops Centre CI (ADR-154/161). The platform's local CI agent runs scripts/ci.sh on the owner's machine
# for every push and pull request and posts the commit status aiops/local-ci. This workflow only runs
# when started by hand (Actions tab > aiops-ci > Run workflow) on a self-hosted runner.
name: aiops-ci
on:
  workflow_dispatch:
jobs:
  ci:
    runs-on: [self-hosted]
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v7
      - run: bash scripts/ci.sh
"""

# The ADR-154 workflow, which started on every push: replaced by WORKFLOW where a repository still has it.
OLD_WORKFLOW_PUSH = """# AI Ops Centre CI (ADR-154): runs scripts/ci.sh on a self-hosted runner on the owner's machine.
# The platform's local CI agent runs the same script without GitHub Actions; either green result counts.
name: aiops-ci
on:
  push:
  pull_request:
  workflow_dispatch:
jobs:
  ci:
    runs-on: [self-hosted]
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v4
      - run: bash scripts/ci.sh
"""

# The ADR-161 workflow as it was until ADR-192, with actions/checkout@v4 (Node 20).
OLD_WORKFLOW_NODE20 = """\
# AI Ops Centre CI (ADR-154/161). The platform's local CI agent runs scripts/ci.sh on the owner's machine
# for every push and pull request and posts the commit status aiops/local-ci. This workflow only runs
# when started by hand (Actions tab > aiops-ci > Run workflow) on a self-hosted runner.
name: aiops-ci
on:
  workflow_dispatch:
jobs:
  ci:
    runs-on: [self-hosted]
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v4
      - run: bash scripts/ci.sh
"""

# Earlier workflows nobody changed: replaced by WORKFLOW (ADR-161: manual-only; ADR-192: Node 24 actions).
OLD_WORKFLOWS = (OLD_WORKFLOW_PUSH, OLD_WORKFLOW_NODE20)

CI_COMMITS = ("Add AI Ops Centre CI", "AI Ops Centre CI: updated")   # how the subjects of commits with them start
CI_FILES = {"scripts/ci.sh": CI_SH, ".github/workflows/aiops-ci.yml": WORKFLOW}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- record

def record(project: Project) -> dict[str, Any]:
    data = (project.settings_json or {}).get(KEY)
    # A deep copy: changing the stored JSON in place would make SQLAlchemy see no change, and skip the UPDATE.
    return copy.deepcopy(data) if isinstance(data, dict) else {}


def enabled(project: Project) -> bool:
    return bool(record(project).get("enabled"))


def _save(project: Project, data: dict[str, Any]) -> None:
    project.settings_json = {**(project.settings_json or {}), KEY: data}


def initial(session: Session) -> dict[str, Any]:
    """The proof record a new project starts with: on, when the platform-wide switch is on."""
    return {"enabled": True, "runs": []} if runtime_settings.get(session, "proof_ci") else {}


def enable(session: Session, project_id: int, *, on: bool, actor: str) -> Project:
    project = session.get(Project, project_id, with_for_update=True)
    if project is None:
        raise NotFound("project not found")
    data = record(project)
    if bool(data.get("enabled")) == on:
        return project
    data["enabled"] = on
    data.setdefault("runs", [])
    _save(project, data)
    audit(session, action="project.proof", target_type="project", target_id=project.id, actor_id=actor,
          after={"enabled": on})
    session.flush()
    return project


def _is_local(project: Project) -> bool:
    """Built from nothing by the platform: the platform owns its default branch and creates its repo."""
    return not project.repo_url


def _gh(data: dict[str, Any]) -> tuple[str, str] | None:
    repo = data.get("repo")
    return (repo["owner"], repo["name"]) if isinstance(repo, dict) and repo.get("owner") else None


# A run's status: queued → running → passed / failed / error. Two more never count anywhere (status tag, gate,
# fix tasks, reminders): "skipped", a queued run a newer commit of the same ref replaced before it ran, and
# "stale" (已过时, ADR-167), a red result that came in after a newer commit of the same ref had arrived.
FINISHED = ("passed", "failed", "error", "stale")
NOT_COUNTED = ("skipped", "stale")


def _queue(data: dict[str, Any], sha: str, ref: str, reason: str, *, again: bool = False) -> dict[str, Any] | None:
    """A commit runs once on its own; `again` (a person's "重跑") queues a failed one once more."""
    if not data.get("enabled") or not sha:
        return None
    runs = list(data.get("runs") or [])
    for run in runs:
        if run.get("sha") == sha and (not again or run.get("status") in ("queued", "running", "passed")):
            return run
    run = {"id": uuid.uuid4().hex[:12], "sha": sha, "ref": ref, "reason": reason[:200], "status": "queued",
           "requested_at": _iso(_now()), "attempts": 0, "source": "", "runner": "", "smoke": "",
           "started_at": None, "finished_at": None, "url": "", "log": "", "status_posted": False}
    if again:
        run["full"] = True   # asked for by a person: the agent runs everything, whatever Actions says (ADR-256)
    for old in runs:
        if old.get("ref") == ref and old.get("status") == "queued":
            old["status"] = "skipped"   # a newer commit of the same branch / pull request replaces it
    finished = [r for r in runs if r.get("status") in FINISHED]
    for old in finished[LOGS_KEEP:]:
        old["log"] = ""   # only the newest finished runs keep their log; queued runs never push one out
    data["runs"] = [run, *runs][:RUNS_KEEP]
    return run


def request_run(project: Project, sha: str, ref: str, reason: str, *, again: bool = False) -> dict[str, Any] | None:
    """Queue a CI run of `sha` (deduplicated, see _queue)."""
    data = record(project)
    run = _queue(data, sha, ref, reason, again=again)
    if run is not None:
        _save(project, data)
    return run


def rerun_failed(project: Project) -> int:
    """Queue again the newest run of each ref when it failed or errored. Returns how many."""
    data = record(project)
    newest: dict[str, dict[str, Any]] = {}
    for run in data.get("runs") or []:   # newest first
        if run.get("status") not in NOT_COUNTED:
            newest.setdefault(str(run.get("ref")), run)
    again = [(r["sha"], ref) for ref, r in newest.items() if r.get("status") in ("failed", "error")]
    for sha, ref in again:
        _queue(data, sha, ref, "重跑", again=True)
    if again:
        _save(project, data)
    return len(again)


def _find_run(data: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    return next((r for r in data.get("runs") or [] if r.get("id") == run_id), None)


def _head(project: Project) -> str | None:
    repo = gitrepo.repo_path(project.id)
    if not (repo / ".git").exists():
        return None
    try:
        return gitrepo.head_sha(repo, project.default_branch)
    except gitrepo.GitError:
        return None


# --------------------------------------------------------------------------- gate and view

def missing(project: Project) -> str:
    """Empty when the project has proved it works (or takes no part), else what is missing, in Chinese."""
    data = record(project)
    if not data.get("enabled"):
        return ""
    if not _gh(data):
        why = data.get("repo_error") or "平台会在下一轮自动创建"
        return f"还没有自己的 GitHub 仓库（{why}）"
    runs = [r for r in data.get("runs") or [] if r.get("status") not in NOT_COUNTED]
    head = _head(project) if _is_local(project) else None
    if head:
        run = next((r for r in runs if r.get("sha") == head), None)
    else:   # a GitHub repository: its default branch first, else the newest run (e.g. a pull request)
        run = next((r for r in runs if r.get("ref") == project.default_branch), runs[0] if runs else None)
    if run is None:
        if any(r.get("nothing_built") and r.get("sha") == head for r in data.get("runs") or []):
            return "还没有任务交付代码：第一个任务合并后会跑 CI"
        return "最新版本还没跑过 CI"
    if run["status"] == "queued":
        return "CI 在排队：等本机 CI 代理（双击 本机CI.cmd）或 self-hosted runner 来跑"
    if run["status"] == "running":
        return f"CI 正在 {run.get('runner') or '本机'} 上跑"
    if run["status"] == "error":
        return f"本机 CI 环境出错，不是代码问题（{run['sha'][:8]}）：看日志补好环境后点“重跑 CI”"
    if run["status"] != "passed":
        return f"CI 没通过（{run['sha'][:8]}）：先修好再试用"
    # ADR-156: a repository with its own scripts/ci.sh may say it has no install-from-scratch step
    # (smoke=skipped, e.g. the platform itself); a project the platform built must pass its smoke.
    smoke_ok = ("passed",) if _is_local(project) else ("passed", "skipped")
    if run.get("smoke") not in smoke_ok:
        return "CI 过了但 smoke 没跑通（缺 scripts/smoke.sh 或没跑）"
    if _is_local(project) and data.get("pushed") != run["sha"]:
        return "最新版本还没推到 GitHub 仓库"
    return ""


def view(project: Project) -> dict[str, Any]:
    data = record(project)
    runs = [{k: v for k, v in r.items() if k != "log"} | {"log_tail": str(r.get("log") or "")[-4000:]}
            for r in (data.get("runs") or [])[:10]]
    repo = data.get("repo") if isinstance(data.get("repo"), dict) else None
    reason = missing(project)
    return {"enabled": bool(data.get("enabled")), "proved": bool(data.get("enabled")) and not reason,
            "missing": reason, "repo": repo, "repo_error": data.get("repo_error") or "",
            "pushed": data.get("pushed") or "", "push_error": data.get("push_error") or "",
            "head": _head(project) or "", "runs": runs}


# --------------------------------------------------------------------------- before a merge (ADR-162)

TASK_REF = "task/"


def gates_merge(session: Session, project: Project) -> bool:
    return enabled(project) and bool(runtime_settings.get(session, "proof_gate_merge"))


def request_task_run(project: Project, sha: str, task_id: int, *, again: bool = False) -> dict[str, Any] | None:
    """The task's reviewed commit, checked by the local CI agent while the owner looks at the approval card."""
    return request_run(project, sha, f"{TASK_REF}{task_id}", f"task #{task_id} before merge", again=again)


def verdict_for(project: Project, sha: str) -> tuple[str, dict[str, Any] | None]:
    """("passed" | "failed" | "error" | "pending" | "missing", the newest run of `sha`)."""
    run = next((r for r in record(project).get("runs") or [] if r.get("sha") == sha and r.get("status") != "skipped"),
               None)
    if run is None:
        return "missing", None
    status = str(run.get("status"))
    if status == "stale":   # still a red result for this very commit (ADR-167)
        return "failed", run
    return (status if status in ("passed", "failed", "error") else "pending"), run


def default_green(project: Project) -> bool:
    """The default branch's current head passed CI (ADR-165): a fix that brings nothing is not needed then."""
    if not enabled(project):
        return False
    head = _head(project)
    if head:
        return verdict_for(project, head)[0] == "passed"
    run = next((r for r in record(project).get("runs") or []
                if r.get("ref") == project.default_branch and r.get("status") in ("passed", "failed", "error")), None)
    return bool(run and run.get("status") == "passed")


# --------------------------------------------------------------------------- the local CI agent

def agent_token(session: Session) -> str:
    row = session.get(AppSetting, TOKEN_KEY)
    if row is not None and isinstance(row.value, dict) and row.value.get("token"):
        return str(row.value["token"])
    new = "aiops-ci-" + secrets.token_urlsafe(24)
    row = runtime_settings.locked_row(session, TOKEN_KEY, {"token": new}, "platform")
    if not (isinstance(row.value, dict) and row.value.get("token")):
        row.value = {"token": new}
        session.flush()
    return str(row.value["token"])   # another process may have been first


def token_matches(session: Session, given: str | None) -> bool:
    row = session.get(AppSetting, TOKEN_KEY)
    want = row.value.get("token") if row is not None and isinstance(row.value, dict) else None
    return bool(want and given) and hmac.compare_digest(str(want), str(given))


def write_agent_file(session: Session) -> Path | None:
    """The agent's credentials, beside the projects in the install folder (projects/.aiops-ci-agent.json).
    Only the api container sees that folder; the file holds the CI token, which can do nothing but CI."""
    import json

    root = get_settings().quick_projects_root
    if not root or not Path(root).is_dir():
        return None
    path = Path(root) / AGENT_FILE
    token = agent_token(session)
    content = json.dumps({"token": token, "api": "/api/v1/ci"}, indent=2)
    try:
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
    except OSError:
        log.exception("could not write %s", path)
        return None
    return path


def _enabled_projects(session: Session, lock: bool = False) -> list[Project]:
    stmt = select(Project).order_by(Project.id)
    if lock:
        stmt = stmt.with_for_update()
    return [p for p in session.scalars(stmt) if enabled(p)]


def queued_count(session: Session) -> int:
    return sum(1 for p in _enabled_projects(session)
               for r in record(p).get("runs") or [] if r.get("status") == "queued")


def claim(session: Session, runner: str, env: str = "") -> dict[str, Any] | None:
    """The oldest queued run, now running on `runner`. None when there is nothing to do."""
    agent_seen(session, runner, env)
    if drain.active(session):
        return None   # a safe rebuild is going on: tests start after it (ADR-256)
    best: tuple[str, Project, dict[str, Any]] | None = None
    for project in _enabled_projects(session, lock=True):
        for run in record(project).get("runs") or []:
            if run.get("status") == "queued" and (best is None or run["requested_at"] < best[0]):
                best = (run["requested_at"], project, run)
    if best is None:
        return None
    _, project, run = best
    data = record(project)
    run = _find_run(data, run["id"])
    assert run is not None
    tested, main_sha, note = _with_main(project, run)
    run.update({"status": "running", "runner": runner[:100], "env": env[:300], "started_at": _iso(_now()),
                "attempts": int(run.get("attempts") or 0) + 1, "source": "local", "load": None,
                "tested_sha": tested, "main_sha": main_sha, "merge_note": note})
    if tested != run["sha"]:
        run["tree"] = _tree(gitrepo.repo_path(project.id), tested)   # what passed is the merged code (ADR-160)
    else:
        run.pop("tree", None)
    run["only"] = "windows" if covered_by_actions(project, run) else ""
    _save(project, data)
    session.flush()
    return {"run_id": run["id"], "project_id": project.id, "project": project.name, "sha": tested,
            "head_sha": run["sha"], "note": note, "only": run["only"],
            "ref": run["ref"], "timeout_minutes": int(get_settings().proof_run_timeout_minutes),
            "ci_script": CI_SH, "attempt": int(run["attempts"])}


def _main_sha(project: Project) -> str | None:
    """The default branch as the platform has it now: its own branch for a project it built, else the copy
    of the GitHub repository's default branch the minute tick fetches."""
    repo = gitrepo.repo_path(project.id)
    if not (repo / ".git").exists():
        return None
    ref = project.default_branch if _is_local(project) else f"refs/remotes/origin/{project.default_branch}"
    try:
        return gitrepo.head_sha(repo, ref)
    except gitrepo.GitError:
        return None


def _with_main(project: Project, run: dict[str, Any]) -> tuple[str, str, str]:
    """ADR-168: a pull request or a task's commit is tested merged with the newest default branch, the code a
    merge would really produce, so a branch that is merely behind does not go red for what main already fixed.
    Returns (the commit to test, the default branch head it was merged with, a line for the log)."""
    sha, ref = str(run["sha"]), str(run.get("ref") or "")
    if not (ref.startswith(("pr/", TASK_REF))):
        return sha, "", ""
    main = _main_sha(project)
    if not main or main == sha:
        return sha, main or "", ""
    repo = gitrepo.repo_path(project.id)
    with gitrepo.project_lock(project.id):
        if subprocess.run(["git", "merge-base", "--is-ancestor", main, sha], cwd=str(repo),
                          capture_output=True).returncode == 0:
            return sha, main, ""   # already contains the newest default branch
        merged = subprocess.run(["git", "merge-tree", "--write-tree", "--no-messages", main, sha], cwd=str(repo),
                                capture_output=True, text=True)
        tree = merged.stdout.split("\n", 1)[0].strip()
        if merged.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
            return sha, main, (f"[{ref} 和最新的 {project.default_branch} ({main[:8]}) 合并有冲突：按分支原样测试；"
                               "合并前要先解决冲突]")
        commit = gitrepo.git(repo, "commit-tree", tree, "-p", main, "-p", sha, "-m",
                             f"AI Ops Centre CI: {ref} merged with {project.default_branch} {main[:8]}").strip()
    return commit, main, (f"[测试的是 {ref} ({sha[:8]}) 合并最新 {project.default_branch} ({main[:8]}) 之后的代码："
                          f"{commit[:8]}]")


# --------------------------------------------------------------------------- tested once, by Actions (ADR-256)

COVERS_MARK = "# aiops-ci: covers scripts/ci.sh"   # in a workflow of the default branch
# What only the agent's own run executes: a change here is tested by running it. Workflows too: a pull request must
# not be judged only by the workflow it rewrites itself.
AGENT_SCRIPTS = ("scripts/ci.sh", "scripts/ci-stack.sh", "scripts/ci-cleanup.py", ".github/workflows")
ACTIONS_SILENT = timedelta(minutes=10)    # no Actions run at all, or a cancelled one: the agent runs everything
ACTIONS_QUEUED = timedelta(minutes=45)    # there is one, still waiting for a runner
ACTIONS_LONGEST = timedelta(minutes=100)  # it never ends
ACTIONS_RERUN = timedelta(hours=6)        # a red one that is run again on GitHub is followed this long


def _covering_workflows(project: Project) -> list[str]:
    """Workflow files of the default branch (never of the pull request) that say they do what scripts/ci.sh does."""
    repo = gitrepo.repo_path(project.id)
    ref = f"refs/remotes/origin/{project.default_branch}"
    found = subprocess.run(["git", "grep", "-l", "-F", COVERS_MARK, ref, "--", ".github/workflows"],
                           cwd=str(repo), capture_output=True, text=True)
    return [line.split(":", 1)[1] for line in found.stdout.splitlines() if ":" in line]


def covered_by_actions(project: Project, run: dict[str, Any]) -> bool:
    settings = get_settings()
    ref = str(run.get("ref") or "")
    if not settings.proof_use_github_actions or not settings.github_token or _is_local(project) or run.get("full"):
        return False
    if not (ref.startswith("pr/") or ref == project.default_branch) or not _gh(record(project)):
        return False   # a task's commit is not on GitHub before it is merged
    if run.get("merge_note") and run.get("tested_sha") == run["sha"]:
        return False   # conflicts with the default branch: GitHub starts no pull request run
    if not (gitrepo.repo_path(project.id) / ".git").exists() or not _covering_workflows(project):
        return False
    changed = subprocess.run(["git", "diff", "--quiet", f"refs/remotes/origin/{project.default_branch}...{run['sha']}",
                              "--", *AGENT_SCRIPTS], cwd=str(gitrepo.repo_path(project.id)), capture_output=True)
    return changed.returncode == 0


def _wait_for_actions(run: dict[str, Any]) -> None:
    """The Windows check passed: the run goes on, now on GitHub Actions' side."""
    run.update({"status": "running", "source": "github", "runner": "GitHub Actions", "waiting_since": _iso(_now()),
                "finished_at": None, "status_posted": False, "smoke": "", "url": ""})
    # Actions merged the branch with the default branch by itself, maybe a newer one than ours: only the
    # commit's own tree is known to be what a merge of an up-to-date branch gives (see _same_tree).
    run.pop("tree", None)


def _follow_actions(session: Session, project: Project, data: dict[str, Any], run: dict[str, Any],
                    now: datetime) -> str:
    """One look at the Actions runs of a commit whose Windows check passed. Returns what changed, or ""."""
    gh = _gh(data)
    if gh is None:
        return ""
    waiting = run["status"] == "running"
    if not waiting:   # red: only when somebody runs it again on GitHub
        ended = _parse(run.get("finished_at"))
        if run["status"] != "failed" or ended is None or now - ended > ACTIONS_RERUN or \
                _superseded_by(project, data, run):
            return ""
    try:
        paths = _covering_workflows(project)
        found = [r for r in github.workflow_runs(*gh, run["sha"])
                 if str(r.get("path") or "").split("@")[0] in paths and r.get("event") in ("pull_request", "push")]
    except github.GitHubError:
        found = []
    verdict = actions_verdict(found)
    busy = [r for r in found if r.get("status") != "completed"]
    if not waiting:
        if not busy and not (verdict and verdict[0]):
            return ""
        if not verdict:
            def _again(p: Project, d: dict[str, Any]) -> None:
                r = _find_run(d, run["id"])
                if r is not None and r["status"] == "failed":
                    _wait_for_actions(r)
            _update(session, project.id, _again)
            return "Actions runs again"
    if verdict is not None:
        ok, url = verdict
        default = not str(run.get("ref") or "").startswith("pr/")

        def _done(p: Project, d: dict[str, Any]) -> None:
            r = _find_run(d, run["id"])
            if r is None or r["status"] not in ("running", "failed") or r.get("source") != "github":
                return
            if not ok and default:
                # A red default branch starts a fix task, which needs a log and a red that is not just a busy PC.
                _run_in_full(r, f"GitHub Actions 没通过（{url}）：本机再完整跑一遍确认")
                return
            r.update({"status": "passed" if ok else "failed", "finished_at": _iso(_now()), "url": url,
                      "smoke": "passed" if ok else "", "tests": "passed" if ok else "failed", "status_posted": False,
                      "log": (r.get("log") or "") + f"\nGitHub Actions {'通过' if ok else '没通过'}：{url}"})
            if ok:
                _after_success(session, p, d, r)
            else:
                _after_failure(session, p, d, r)
        _update(session, project.id, _done)
        return f"GitHub Actions {'passed' if ok else 'failed'}"
    since = now - (_parse(run.get("waiting_since")) or now)
    if any(r.get("status") == "in_progress" for r in busy):
        limit = ACTIONS_LONGEST
    else:
        limit = ACTIONS_QUEUED if busy else ACTIONS_SILENT
    if not busy and _superseded_by(project, data, run):   # a newer push cancelled it
        def _skip(p: Project, d: dict[str, Any]) -> None:
            r = _find_run(d, run["id"])
            if r is not None and r["status"] == "running":
                r.update({"status": "skipped", "finished_at": _iso(_now())})
        _update(session, project.id, _skip)
        return "superseded"
    if since <= limit:
        return ""

    def _full(p: Project, d: dict[str, Any]) -> None:
        r = _find_run(d, run["id"])
        if r is not None and r["status"] == "running" and r.get("source") == "github":
            _run_in_full(r, f"GitHub Actions 等了 {int(since.total_seconds() // 60)} 分钟没有结果：改由本机完整测试")
    _update(session, project.id, _full)
    return "Actions gave no answer: the agent runs everything"


def _run_in_full(run: dict[str, Any], why: str) -> None:
    run.update({"status": "queued", "full": True, "only": "", "source": "", "runner": "", "started_at": None,
                "attempts": 0, "requeued_because": why, "status_posted": False, "pending_posted": ""})


def ci_busy(session: Session) -> list[dict[str, Any]]:
    """Tests that load this PC now (ADR-256): what the local agent runs, and Actions on a self-hosted runner. A
    rebuild waits for them: next to two CI runs it took the platform away for 130 s, not 32."""
    out: list[dict[str, Any]] = []
    repos: list[tuple[str, str]] = []
    for project in _enabled_projects(session):
        data = record(project)
        out += [{"kind": "local_ci", "text": f"本机 CI 正在测「{project.name}」{r.get('ref') or ''}"}
                for r in data.get("runs") or [] if r.get("status") == "running" and r.get("source") == "local"]
        gh = _gh(data)
        if gh and not _is_local(project) and gh not in repos:
            repos.append(gh)
    session.rollback()   # read only; no transaction stays open while GitHub answers
    if get_settings().github_token:
        for gh in repos:
            try:
                out += [{"kind": "actions", "text": f"GitHub CI 正在这台电脑上测：{title}"}
                        for title in github.self_hosted_busy(*gh)]
            except github.GitHubError as exc:
                log.warning("asking GitHub for running CI of %s/%s failed: %s", *gh, exc)
    return out


# --------------------------------------------------------------------------- is a local CI agent alive?

AGENTS_KEY = "ci_agents"          # internal app_settings row: {runner: {"last_seen", "env"}}
ALERT_KEY = "ci_agent_alerted"    # internal row: when the "no CI agent" push went out
AGENT_ONLINE = timedelta(minutes=2)    # the agent asks every 20 s
AGENT_ALERT_AFTER = timedelta(minutes=15)
AGENT_GONE = timedelta(minutes=3)      # no heartbeat for this long: its running runs go back in the queue


def agent_seen(session: Session, runner: str, env: str = "") -> None:
    """ping / claim: remember that this agent is alive (written at most every 30 s per runner)."""
    base = _runner_base(runner)
    now = _now()
    row = session.get(AppSetting, AGENTS_KEY, with_for_update=False)
    agents = dict(row.value) if row is not None and isinstance(row.value, dict) else {}
    seen = _parse((agents.get(base) or {}).get("last_seen"))
    if seen is not None and now - seen < timedelta(seconds=30):
        return
    row = runtime_settings.locked_row(session, AGENTS_KEY, {}, "ci-agent")   # several runners tell at once
    agents = dict(row.value) if isinstance(row.value, dict) else {}
    agents[base] = {"last_seen": _iso(now), "env": (env or (agents.get(base) or {}).get("env") or "")[:300]}
    agents = dict(sorted(agents.items(), key=lambda kv: str(kv[1].get("last_seen")), reverse=True)[:5])
    row.value = agents
    row.updated_by = "ci-agent"


def _runner_base(runner: str) -> str:
    """Every slot of one agent ("pc-wsl", "pc-wsl-2", ...) reports under the machine's name ("pc-wsl")."""
    runner = runner or "agent"
    return runner.split("-wsl")[0] + ("-wsl" if "-wsl" in runner else "")


def _agent_silent(session: Session, runner: str, now: datetime) -> bool:
    """The agent that runs `runner` has not been heard from (ping, heartbeat or claim) for AGENT_GONE."""
    row = session.get(AppSetting, AGENTS_KEY)
    agents = row.value if row is not None and isinstance(row.value, dict) else {}
    seen = _parse((agents.get(_runner_base(runner)) or {}).get("last_seen"))
    return seen is None or now - seen > AGENT_GONE


def agent_restarted(session: Session, runner: str) -> int:
    """The agent on `runner` just started: runs it had claimed died with its last process. Put them back in
    the queue now instead of after the run timeout (ADR-161)."""
    base = (runner or "").split("-wsl")[0]
    if not base:
        return 0
    n = 0
    for project in _enabled_projects(session, lock=True):
        data = record(project)
        changed = False
        for run in data.get("runs") or []:
            if run.get("status") == "running" and run.get("source") == "local" and \
                    str(run.get("runner") or "").split("-wsl")[0] == base:
                run.update({"status": "queued", "runner": "", "started_at": None})
                changed = True
                n += 1
        if changed:
            _save(project, data)
    return n


def agent_status(session: Session) -> dict[str, Any]:
    """The newest agent: online when it asked for work in the last 2 minutes."""
    row = session.get(AppSetting, AGENTS_KEY)
    agents = row.value if row is not None and isinstance(row.value, dict) else {}
    best = max(agents.items(), key=lambda kv: str(kv[1].get("last_seen")), default=None)
    if best is None:
        return {"online": False, "runner": "", "last_seen": None, "env": "", "minutes_away": None}
    seen = _parse(best[1].get("last_seen"))
    away = (_now() - seen) if seen is not None else None
    return {"online": away is not None and away < AGENT_ONLINE, "runner": best[0],
            "last_seen": best[1].get("last_seen"), "env": best[1].get("env") or "",
            "minutes_away": int(away.total_seconds() // 60) if away else None}


def oldest_queued(session: Session) -> datetime | None:
    times = [_parse(r.get("requested_at")) for p in _enabled_projects(session)
             for r in record(p).get("runs") or [] if r.get("status") == "queued"]
    return min((t for t in times if t is not None), default=None)


def watch_agent(session: Session) -> str:
    """A run has waited 15 minutes and no agent asked for work: one push, until an agent comes back."""
    from app.services import notify

    status = agent_status(session)
    row = session.get(AppSetting, ALERT_KEY)
    alerted = _parse(row.value) if row is not None else None
    if status["online"]:
        if row is not None:
            session.delete(row)   # back: the next outage gets its own message
        return ""
    oldest = oldest_queued(session)
    if oldest is None or _now() - oldest < AGENT_ALERT_AFTER or alerted is not None:
        return ""
    if status["last_seen"]:
        body = f"本机 CI 代理 {status['runner']} 已经 {status['minutes_away']} 分钟没出现，CI 在排队没人跑。"
    else:
        body = "还没有本机 CI 代理连上平台，CI 在排队没人跑。"
    body += "在安装目录双击「本机CI.cmd」（装好后会开机自启、掉线自动重连）。"
    session.add(AppSetting(key=ALERT_KEY, value=_iso(_now()), updated_by="system"))
    if notify.enabled(session):
        base = get_settings().notify_base_url.rstrip("/")
        session.info.setdefault("aiops_notify", []).append(
            {"title": "本机 CI 没人跑", "body": body, "url": f"{base}/projects", "event": "proof.agent_offline",
             "text": f"本机 CI 没人跑\n{body}", "content": f"本机 CI 没人跑\n{body}",
             "group": "AI Ops Centre"})
    return body


def _project_of_run(session: Session, run_id: str, lock: bool = True) -> tuple[Project, dict[str, Any]]:
    for project in _enabled_projects(session, lock=lock):
        data = record(project)
        if _find_run(data, run_id) is not None:
            return project, data
    raise NotFound("CI run not found")


def bundle(session: Session, run_id: str) -> bytes:
    """The run's commit as a git bundle (branch `aiops-ci`), so the agent needs no access to GitHub."""
    project, data = _project_of_run(session, run_id, lock=False)
    run = _find_run(data, run_id)
    assert run is not None
    repo = gitrepo.repo_path(project.id)
    ref = f"refs/heads/aiops-ci-{run_id}"
    with gitrepo.project_lock(project.id), tempfile.TemporaryDirectory() as tmp:
        gitrepo.git(repo, "update-ref", ref, run.get("tested_sha") or run["sha"])
        try:
            out = Path(tmp) / "run.bundle"
            gitrepo.git(repo, "bundle", "create", str(out), ref)
            return out.read_bytes()
        finally:
            gitrepo.git(repo, "update-ref", "-d", ref, check=False)


def _pending_shown(run: dict[str, Any]) -> str:
    """Which yellow status GitHub shows for this run: "queued", "running" or "" (none yet). ADR-172."""
    shown = run.get("pending_posted")
    if shown is True:      # recorded before ADR-172, when only the first (queued) state was ever posted
        return "queued"
    return shown if shown in ("queued", "running", "github") else ""


def _pending_now(run: dict[str, Any]) -> str:
    return "github" if run["status"] == "running" and run.get("source") == "github" else str(run["status"])


_MARK = re.compile(r"^AIOPS-CI: (tests|smoke|windows)=(\w+)", re.M)


def report(session: Session, run_id: str, *, passed: bool, exit_code: int | None, log_text: str,
           runner: str = "", duration_s: float = 0.0, attempt: int | None = None,
           load: dict[str, Any] | None = None) -> dict[str, Any]:
    project, data = _project_of_run(session, run_id)
    run = _find_run(data, run_id)
    assert run is not None
    if run["status"] != "running":
        raise Conflict(f"this CI run is {run['status']}, not running", code="ci_run_state")
    if attempt is not None and attempt != int(run.get("attempts") or 0):
        # The run was handed out again (timeout, agent restart): only the newest claim may answer.
        raise Conflict(f"this CI run was handed out again (attempt {run.get('attempts')}, yours {attempt})",
                       code="ci_run_superseded")
    marks = dict(_MARK.findall(log_text or ""))
    text = redact_text(log_text or "", [get_settings().admin_token, get_settings().github_token])
    status = "passed" if passed else ("error" if env_problem(exit_code) else "failed")
    run.update({"status": status, "exit_code": exit_code, "finished_at": _iso(_now()),
                "smoke": marks.get("smoke", "passed" if passed else ""), "tests": marks.get("tests", ""),
                # ADR-187: scripts/smoke-windows.ps1 on the owner's Windows (none / skipped / passed / failed)
                "windows": marks.get("windows", ""),
                "log": text[-LOG_KEEP:], "duration_s": round(float(duration_s), 1), "status_posted": False,
                "runner": (runner or run.get("runner") or "")[:100], "load": _load(load)})
    if passed and run.get("only") == "windows" and not marks.get("tests"):
        # An agent from before ADR-256 does not know "only": it ran everything, and that result is final.
        _wait_for_actions(run)
    elif passed:
        _after_success(session, project, data, run)
    else:
        _after_failure(session, project, data, run)   # before the save: it sets run["fix_task_id"]
        # ADR-166: a red run is a mistake worth distilling (a task's own run is counted when the task is blocked)
        if not run.get("superseded_by") and not str(run.get("ref") or "").startswith(TASK_REF):
            from app.services import distill

            what = "环境出错，没跑起来" if status == "error" else "红了"
            tail = [ln for ln in text.splitlines() if re.search(r"FAILED|Error|error:|failed", ln)][-3:]
            distill.record(session, kind="ci_env" if status == "error" else "ci_red", project_id=project.id,
                           summary=f"本机 CI {what}（{run.get('ref') or run['sha'][:10]}）"
                                   + (f"：{' / '.join(x.strip()[:160] for x in tail)}" if tail else ""),
                           task_id=run.get("fix_task_id"), detail=text[-3000:])
    _save(project, data)
    audit(session, action="project.proof.ci", target_type="project", target_id=project.id, actor_id="ci-agent",
          after={"run": run_id, "sha": run["sha"], "status": run["status"], "smoke": run["smoke"]})
    session.flush()
    return {k: v for k, v in run.items() if k != "log"}


_LOAD_KEYS = {"cpus": int, "slots": int, "peak_slots": int, "load1_start": float, "load1_max": float,
              "solo_rerun": bool, "rerun_reason": str, "first_exit_code": int, "first_duration_s": float}


def _load(load: dict[str, Any] | None) -> dict[str, Any] | None:
    """How busy the machine was during the run (ADR-167), as the agent measured it: CPUs, CI runs going on at
    the same time (`peak_slots`), the 1-minute load average, and whether a red first try was run again alone."""
    if not isinstance(load, dict):
        return None
    out: dict[str, Any] = {}
    for key, kind in _LOAD_KEYS.items():
        value = load.get(key)
        if value is None or isinstance(value, bool) != (kind is bool):
            continue
        try:
            out[key] = round(float(value), 2) if kind is float else (str(value)[:40] if kind is str else kind(value))
        except (TypeError, ValueError):
            continue
    return out or None


def env_problem(exit_code: int | None) -> bool:
    """Exit code 2: scripts/ci.sh found a tool missing on the machine (docker, node, python3-venv). No exit code:
    the agent itself failed (could not fetch the code, clone, or the run timed out). Neither is a code bug
    (ADR-155/156): the run is an "error", nobody is asked to change code for it."""
    return exit_code is None or exit_code == 2


def _on_default_branch(project: Project, run: dict[str, Any]) -> bool:
    """A fix task works on the default branch; a pull request's red run is its author's to fix (ADR-156), and a
    task's commit checked before its merge goes back to that task (ADR-162)."""
    if str(run.get("ref") or "").startswith(TASK_REF):
        return False
    return _is_local(project) or run.get("ref") == project.default_branch


def _superseded_by(project: Project, data: dict[str, Any], run: dict[str, Any]) -> str:
    """The newer commit that replaced `run`'s commit on its ref, or "": the default branch's current head
    (the project's own branch, or the fetched copy of the GitHub one), or a newer run of the same pull request
    or task (a new push, a rework round)."""
    sha, ref = run["sha"], str(run.get("ref") or "")
    if not ref.startswith(("pr/", TASK_REF)) and _on_default_branch(project, run):
        head = _main_sha(project)
        if head and head != sha:
            return head
    for other in data.get("runs") or []:   # newest first: anything before `run` was queued after it
        if other.get("id") == run.get("id"):
            break
        if other.get("ref") == ref and other.get("sha") != sha:
            return str(other["sha"])
    return ""


def _fix_tasks(session: Session, project: Project, *, with_failed: bool = False) -> list[Task]:
    """The project's unfinished CI fix tasks. `with_failed`: a failed one counts too, since a retry brings it
    back (ADR-165: task #21 was a second fix task opened while #18 was failed and then retried; both changed
    the same files, and the second one ended with a merge conflict)."""
    states = (*OPEN_STATES, "failed") if with_failed else OPEN_STATES
    return [t for t in session.scalars(select(Task).where(Task.project_id == project.id,
                                                          Task.state.in_(states)).order_by(Task.id))
            if (t.metadata_json or {}).get("kind") == "ci_fix"]


def _fix_description(project: Project, run: dict[str, Any]) -> str:
    tail = str(run.get("log") or "")[-6000:]
    return (f"The project's CI (bash scripts/ci.sh: tests, then scripts/smoke.sh) failed on the "
            f"owner's machine ({run.get('runner') or 'local CI agent'}) for commit {run['sha'][:10]}. "
            "Fix the cause so the script passes from a clean checkout as a normal user with no "
            "terminal (ADR-153/154). Do not weaken or skip tests.\n\nLast part of the log:\n```\n"
            f"{tail}\n```")


def _after_success(session: Session, project: Project, data: dict[str, Any], run: dict[str, Any]) -> None:
    """Green on the default branch: the automatic fix rounds start over, and an open fix task is not needed any more:
    one nobody started yet (it would otherwise be reused later with an old log), and one still being written or
    reviewed (ADR-262: another task had brought the fix; it went on, used quota and changed the same file)."""
    from app.services import tasks as task_svc
    from app.services.events import append_event
    from app.services.task_state import transition

    if not _on_default_branch(project, run):
        return
    newer = _superseded_by(project, data, run)
    if newer:
        # ADR-167: green, but for a commit the branch has already left. It says nothing about the code there
        # now: it must not reset the fix rounds or cancel a fix task opened for the newer, red head.
        run["superseded_by"] = newer
        return
    data["fix_rounds"] = 0
    for task in _fix_tasks(session, project):
        if task.state in ("draft", "ready"):
            transition(session, task, "cancelled", reason=f"CI 已变绿（{run['sha'][:8]}），不用修了")
            append_event(session, task, "proof.fix_not_needed", {"run": run["id"], "sha": run["sha"]})
        elif task.state in ("queued", "running", "reviewing", "rework"):
            # The project's row is locked here, and others lock a task first: never wait for it (it then just goes on).
            if session.scalar(select(Task.id).where(Task.id == task.id).with_for_update(skip_locked=True)) is None:
                continue
            task_svc.cancel_task(session, task.id, f"CI 已变绿（{run['sha'][:8]}），不用修了", actor="system")
            append_event(session, task, "proof.fix_not_needed", {"run": run["id"], "sha": run["sha"]})


def _start_fix(session: Session, project: Project, data: dict[str, Any], task: Task) -> str:
    """ADR-156: start a fix task by itself while the automatic rounds last. Returns "" when started, else why
    it waits for the owner."""
    from app.services import tasks as task_svc
    from app.services.errors import DomainError

    limit = int(runtime_settings.get(session, "ci_autofix_rounds"))
    used = int(data.get("fix_rounds") or 0)
    if limit <= 0:
        return "自动修复已关闭"
    if used >= limit:
        return f"已自动修了 {used} 轮还没好，等你看"
    if task_svc.on_hold(session):
        return "平台处于全部暂停"
    if not _is_local(project) and (project.settings_json or {}).get("delivery") != "pull_request":
        # The fix would only be merged into the platform's own copy: GitHub, where CI runs, never sees it.
        return "这个项目的交付方式不是开 PR，修好也到不了 GitHub，CI 不会重跑"
    budget = int(runtime_settings.get(session, "ci_autofix_token_budget"))
    meta = dict(task.metadata_json or {})
    if budget and not meta.get("token_budget"):
        meta["token_budget"] = budget
    meta["ci_fix_round"] = used + 1
    task.metadata_json = meta
    try:
        with session.begin_nested():
            task_svc.start_task(session, task.id)
    except DomainError as exc:
        return f"没能自动开始：{exc}"
    data["fix_rounds"] = used + 1
    return ""


def nothing_built(project: Project, sha: str) -> bool:
    """Only the platform's own first commits (the starting files, the CI files) are in `sha`: no task has delivered
    anything yet. Read from the commit subjects, which only `gitrepo` and this module use."""
    if not _is_local(project):
        return False
    try:
        subjects = gitrepo.git(gitrepo.repo_path(project.id), "log", "--format=%s", "-n", "10", sha).splitlines()
    except gitrepo.GitError:
        return False
    return all(s == gitrepo.FIRST_COMMIT or s.startswith(CI_COMMITS) for s in subjects)


def _after_failure(session: Session, project: Project, data: dict[str, Any], run: dict[str, Any]) -> None:
    """A red run of the default branch gets a fix task (one open at a time, kept up to date with the newest
    log), started by itself for up to `ci_autofix_rounds` rounds in a row (ADR-156). An environment / agent
    problem (status "error") and a pull request's red run get a push message only."""
    from app.services import notify
    from app.services import tasks as task_svc
    from app.services.events import append_event

    task_id: int | None = None
    waiting = ""
    busy = ""
    newer = _superseded_by(project, data, run) if run["status"] == "failed" else ""
    if newer:
        # ADR-165/167: a newer commit of the same branch / pull request / task arrived while this one was
        # running; it gets its own run. The old red result is "stale" (已过时): no fix task, no push, and it
        # counts nowhere (status tag, gate, automatic fix rounds).
        run.update({"status": "stale", "superseded_by": newer})
        return
    if run["status"] == "failed" and _on_default_branch(project, run) and nothing_built(project, str(run["sha"])):
        # ADR-262: a new project is red before its first task has delivered (no scripts/smoke.sh yet). That task brings
        # what is missing; a fix task beside it did the same work twice and both wrote the same file.
        run.update({"status": "stale", "nothing_built": True, "log": (
            "[新项目，还没有任务交付代码：缺的由第一个任务带来，不开修复任务]\n" + str(run.get("log") or ""))})
        return
    if run["status"] == "failed" and _on_default_branch(project, run):
        open_fix = _fix_tasks(session, project, with_failed=True)
        task = open_fix[0] if open_fix else None
        if task is None:
            task = task_svc.create_task(session, {
                "project_id": project.id, "title": f"修复 CI：{project.name} 没能自证能用"[:300],
                "description": _fix_description(project, run),
                "acceptance_criteria": ["bash scripts/ci.sh passes from a clean checkout on the target environment",
                                        "scripts/smoke.sh installs from scratch and runs the first real step"],
                "metadata_json": {"kind": "ci_fix", "proof_run": run["id"]},
                "submit": False,
            })
        elif task.state in ("draft", "ready"):   # not started yet: it gets the newest log, not the old one
            task.description = _fix_description(project, run)
            task.metadata_json = {**(task.metadata_json or {}), "proof_run": run["id"]}
            append_event(session, task, "proof.fix_refreshed", {"run": run["id"], "sha": run["sha"]})
        else:   # already being worked on (or failed and waiting for a retry): one fix at a time
            busy = task.state
            append_event(session, task, "proof.fix_still_open", {"run": run["id"], "sha": run["sha"]})
        task_id = task.id
        if task.state in ("draft", "ready"):
            waiting = _start_fix(session, project, data, task)
            if not waiting:
                run["fix_round"] = int(data.get("fix_rounds") or 0)
        run["fix_task_id"] = task_id
    if notify.enabled(session) and not notify.in_quiet_hours(session):
        base = get_settings().notify_base_url.rstrip("/")
        if run["status"] == "error":
            lack = next((ln for ln in str(run.get("log") or "").splitlines()
                         if ln.startswith(("缺少", "docker", "本机 CI 代理出错", "超时"))), "")
            head, body = "本机 CI 环境出错（不是代码问题）", f"{project.name} · {lack or '看项目页的 CI 日志'}"
            url = f"{base}/projects"
        elif task_id is None:
            head, body = "CI 没过", f"{project.name} · {run.get('ref')} · {run['sha'][:8]}"
            url = f"{base}/projects"
        elif busy:
            head = "CI 没过：修复任务已经在处理"
            body = f"{project.name} · {run['sha'][:8]}\n不再新开任务，修复任务 #{task_id}（{busy}）"
            url = f"{base}/tasks/{task_id}"
        elif waiting:
            head = "自证没过：CI 失败"
            body = f"{project.name} · {run['sha'][:8]}\n修复任务 #{task_id} 等你开始（{waiting}）"
            url = f"{base}/tasks/{task_id}"
        else:
            head = "自证没过：已自动开始修复"
            body = f"{project.name} · {run['sha'][:8]}\n修复任务 #{task_id}，第 {run.get('fix_round')} 轮"
            url = f"{base}/tasks/{task_id}"
        session.info.setdefault("aiops_notify", []).append(
            {"title": head, "body": body, "url": url, "task_id": task_id, "event": "proof.ci_failed",
             "text": f"{head}\n{body}\n{url}", "content": f"{head}\n{body}\n{url}", "group": "AI Ops Centre"})


# --------------------------------------------------------------------------- the worker's minute tick

def _repo_name(project: Project) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", project.name).strip("-._").lower()[:80]
    return slug if len(slug) >= 2 else f"aiops-project-{project.id}"


def _create_repo(project: Project) -> dict[str, str]:
    org = str(get_settings().proof_github_owner or "").strip()
    owner = org or github.login()
    base = _repo_name(project)
    for i in range(1, 20):
        name = base if i == 1 else f"{base}-{i}"
        if github.repo_exists(owner, name):
            continue
        return github.create_repo(owner, name, description=f"AI Ops Centre project: {project.name}", org=bool(org))
    raise github.GitHubError(f"no free repository name for {base}")


def _ensure_ci_files(project: Project) -> str | None:
    """Add scripts/ci.sh and the workflow to the default branch when missing. Returns the new head or None."""
    repo = gitrepo.ensure_repo(project)
    with gitrepo.merge_lock(project.id) as mine:
        if not mine:
            return None   # a delivery is being merged: the next minute's tick looks again
        return _write_ci_files(project, repo)


def _write_ci_files(project: Project, repo: Path) -> str | None:
    with gitrepo.project_lock(project.id):
        head = gitrepo.head_sha(repo, project.default_branch)
        absent = [p for p in CI_FILES
                  if subprocess.run(["git", "cat-file", "-e", f"{head}:{p}"], cwd=str(repo),
                                    capture_output=True, timeout=60).returncode != 0]
        ci_old = subprocess.run(["git", "show", f"{head}:scripts/ci.sh"], cwd=str(repo), capture_output=True,
                                text=True, timeout=60)
        if ci_old.returncode == 0 and ci_old.stdout in OLD_CI_SHS and "scripts/ci.sh" not in absent:
            absent.append("scripts/ci.sh")   # ADR-162/169: an earlier template nobody changed
        wf = ".github/workflows/aiops-ci.yml"
        old = subprocess.run(["git", "show", f"{head}:{wf}"], cwd=str(repo), capture_output=True, text=True,
                             timeout=60)
        if old.returncode == 0 and old.stdout in OLD_WORKFLOWS:
            absent.append(wf)   # ADR-161/191: an earlier workflow nobody changed (push-triggered, or Node 20)
        if not absent:
            return None
        gitrepo.restore_checkout_locked(project, repo)   # ADR-173: a tick killed half-way left files here
        for rel in absent:
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(CI_FILES[rel], encoding="utf-8")
        gitrepo.git(repo, "add", "--", *absent)
        message = ("AI Ops Centre CI: updated scripts/ci.sh / manual-only workflow (ADR-161/162/169/191)"
                   if set(absent) <= {wf, "scripts/ci.sh"} and absent != list(CI_FILES) else
                   "Add AI Ops Centre CI (scripts/ci.sh, Actions workflow; ADR-154)")   # both start as in CI_COMMITS
        gitrepo.git(repo, "commit", "-q", "-m", message, "--", *absent)
        return gitrepo.head_sha(repo, project.default_branch)


def _tree(repo: Path, sha: str) -> str:
    try:
        return gitrepo.git(repo, "rev-parse", f"{sha}^{{tree}}").strip()
    except gitrepo.GitError:
        return ""


def _same_tree(session: Session, project: Project, data: dict[str, Any], done: list[str]) -> dict[str, Any]:
    queued = [r for r in data.get("runs") or [] if r.get("status") == "queued"]
    passed = [r for r in data.get("runs") or [] if r.get("status") == "passed" and r.get("smoke") != "missing"]
    if not queued or not passed:
        return data
    repo = gitrepo.repo_path(project.id)
    if not (repo / ".git").exists():
        return data
    trees = {r["id"]: r.get("tree") or _tree(repo, r["sha"]) for r in queued + passed}
    matches = {}
    for q in queued:
        twin = next((p for p in passed if trees.get(p["id"]) and trees[p["id"]] == trees.get(q["id"])), None)
        if twin is not None:
            matches[q["id"]] = twin
    if not matches:
        return data

    def _answer(p: Project, d: dict[str, Any]) -> None:
        for rid, twin in matches.items():
            r = _find_run(d, rid)
            if r is None or r["status"] != "queued":
                continue
            r.update({"status": "passed", "source": "same-tree", "smoke": twin.get("smoke") or "passed",
                      "tree": trees.get(rid, ""), "runner": f"同一份代码已通过 ({twin['sha'][:8]})",
                      "finished_at": _iso(_now()), "status_posted": False, "duration_s": 0,
                      "log": f"Same tree as {twin['sha']} (run {twin['id']}, {twin.get('ref')}), which passed."})
            done.append(f"{p.id}: {r['sha'][:8]} has the tree {twin['sha'][:8]} passed with")
    return _update(session, project.id, _answer)


def _update(session: Session, project_id: int, fn: Any) -> dict[str, Any]:
    """Change the proof record under the project's row lock and commit at once, so the lock is not held while
    the tick talks to GitHub. Returns the record as saved."""
    project = session.get(Project, project_id, with_for_update=True, populate_existing=True)
    if project is None or not enabled(project):
        return {}
    data = record(project)
    fn(project, data)
    _save(project, data)
    session.commit()
    return data


@contextlib.contextmanager
def _tick_lock(project_id: int):  # type: ignore[no-untyped-def]
    """Every worker runs the minute tick; only one may work on a project at a time, or two of them create the
    repository and push at once (seen on the owner's PC: the second one's "already exists" errors). Non-blocking
    file lock on the shared workspaces volume: a busy project is skipped until the next minute."""
    lock_dir = gitrepo.project_dir(project_id)
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / ".proof.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


IGNORED_CONCLUSIONS = ("cancelled", "skipped", "neutral", "stale")


def actions_verdict(gh_runs: list[dict[str, Any]]) -> tuple[bool, str] | None:
    """(passed, url) once every started GitHub Actions run of a commit has finished, else None."""
    started = [r for r in gh_runs if r.get("status") != "completed" or r.get("started")]
    if not started or any(r.get("status") != "completed" for r in started):
        return None
    counted = [r for r in started if r.get("conclusion") not in IGNORED_CONCLUSIONS]
    if not counted:
        return None
    bad = next((r for r in counted if r.get("conclusion") != "success"), None)
    return (bad is None, str((bad or counted[0]).get("html_url") or ""))


def tick() -> list[str]:
    """Create repositories, add CI files, push, queue runs, read GitHub Actions, post statuses, time out runs.
    One short transaction per change (ADR-154)."""
    from app.db import session_scope

    with session_scope() as s:
        ids = [p.id for p in _enabled_projects(s)]
    done: list[str] = []
    for pid in ids:
        try:
            with _tick_lock(pid) as mine:
                if not mine:
                    continue   # another worker is on this project right now
                with session_scope() as s:
                    done += _tick_project(s, pid)
        except Exception as exc:  # noqa: BLE001 - one project must not stop the others
            log.exception("proof tick failed for project %s", pid)
            done.append(f"{pid}: error {exc}")
    if ids:
        try:
            with session_scope() as s:
                # one worker at a time (the push goes out once)
                if s.scalar(text("SELECT pg_try_advisory_xact_lock(7, 154)")) and (why := watch_agent(s)):
                    done.append(f"agent: {why}")
        except Exception:  # noqa: BLE001
            log.exception("watching the local CI agent failed")
    return done


def _tick_project(session: Session, pid: int) -> list[str]:
    done: list[str] = []
    settings = get_settings()
    project = session.get(Project, pid)
    if project is None or not enabled(project):
        return done
    session.expunge(project)   # a detached copy for git paths and names; changes go through _update()
    data = record(project)
    gh_ok = bool(settings.github_token)

    # 1. A repository.
    if not _gh(data):
        parsed = github.parse_repo(project.repo_url) if project.repo_url else None
        if parsed is not None:
            repo = {"owner": parsed[0], "name": parsed[1], "html_url": f"https://github.com/{parsed[0]}/{parsed[1]}",
                    "clone_url": project.repo_url}
            data = _update(session, pid, lambda p, d: d.update({"repo": repo, "repo_error": ""}))
            done.append(f"{pid}: uses {parsed[0]}/{parsed[1]}")
        elif project.repo_url:
            data = _update(session, pid, lambda p, d: d.update(
                {"repo_error": "项目的仓库不在 GitHub 上 (repo_url is not a GitHub repository)"}))
        elif not gh_ok:
            data = _update(session, pid, lambda p, d: d.update(
                {"repo_error": "平台没有 GitHub Token（.env 的 GITHUB_TOKEN），建不了仓库"}))
        else:
            try:
                repo = _create_repo(project)
            except github.GitHubError as exc:
                msg = str(exc)[:500]
                data = _update(session, pid, lambda p, d: None if _gh(d) else d.update(
                    {"repo_error": f"创建仓库失败：{msg}"}))
            else:
                def _created(p: Project, d: dict[str, Any]) -> None:
                    d.update({"repo": repo, "repo_error": ""})
                    audit(session, action="project.proof.repo", target_type="project", target_id=pid,
                          actor_id="platform", after=repo)
                data = _update(session, pid, _created)
                done.append(f"{pid}: created {repo['owner']}/{repo['name']}")

    # Errors left by an attempt that a later one overtook (e.g. two workers before the tick lock).
    if (_gh(data) and data.get("repo_error")) or (data.get("push_error") and data.get("pushed") == _head(project)):
        data = _update(session, pid, lambda p, d: d.update(
            {**({"repo_error": ""} if _gh(d) else {}), **({"push_error": ""} if d.get("pushed") == _head(p) else {})}))

    # 2. CI files, a run for the head, and the push (projects the platform built only).
    if _is_local(project):
        gitrepo.ensure_repo(project)
        if _ensure_ci_files(project):
            done.append(f"{pid}: added CI files")
        head = _head(project)
        if head:
            data = _update(session, pid, lambda p, d: _queue(d, head, project.default_branch, "default branch head"))
            gh = _gh(data)
            if gh and gh_ok and data.get("pushed") != head:
                url = data["repo"]["clone_url"]
                try:
                    gitrepo.remote_git(gitrepo.repo_path(pid), url, "push", "-q", url,
                                       f"{head}:refs/heads/{project.default_branch}")
                except (gitrepo.GitError, subprocess.SubprocessError) as exc:
                    msg = str(exc)[:500]
                    data = _update(session, pid, lambda p, d: None if d.get("pushed") == head else d.update(
                        {"push_error": f"推送失败：{msg}"}))
                else:
                    data = _update(session, pid, lambda p, d: d.update({"pushed": head, "push_error": ""}))
                    done.append(f"{pid}: pushed {head[:8]}")

    # 2b. A GitHub repository the platform does not own (ADR-155): every open pull request head and the
    #     default branch get a run, so each has a real green check before it is merged.
    gh = _gh(data)
    if gh and gh_ok and not _is_local(project) and data.get("watch_prs", True):
        try:
            pulls = github.open_pulls(*gh)
            repo_dir = gitrepo.ensure_repo(project)
            specs = [f"+refs/heads/{project.default_branch}:refs/remotes/origin/{project.default_branch}",
                     *[f"+refs/pull/{p['number']}/head:refs/remotes/pr/{p['number']}" for p in pulls]]
            with gitrepo.project_lock(pid):
                gitrepo.remote_git(repo_dir, project.repo_url, "fetch", "-q", project.repo_url, *specs)
            main_sha = gitrepo.head_sha(repo_dir, f"refs/remotes/origin/{project.default_branch}")
        except (github.GitHubError, gitrepo.GitError, subprocess.SubprocessError) as exc:
            log.warning("watching pull requests of project %s failed: %s", pid, exc)
        else:
            wanted = [(main_sha, project.default_branch, "default branch")] + \
                     [(p["sha"], f"pr/{p['number']}", f"pull request #{p['number']}") for p in pulls]
            known = {r.get("sha") for r in data.get("runs") or []}
            if any(sha not in known for sha, _, _ in wanted):
                def _watch(p: Project, d: dict[str, Any]) -> None:
                    for sha, ref, why in wanted:
                        _queue(d, sha, ref, why)
                data = _update(session, pid, _watch)
                done.append(f"{pid}: watching {len(pulls)} pull request(s)")

    # 2c. Same code, same result (ADR-160): a merge commit usually has exactly the tree its pull request
    #     already passed with. Such a run is answered from that one instead of taking ~8 minutes again.
    data = _same_tree(session, project, data, done)

    now = _now()
    for run in list(data.get("runs") or []):
        rid = run["id"]
        if gh and gh_ok and run.get("only") == "windows" and run.get("source") == "github":   # ADR-256
            if what := _follow_actions(session, project, data, run, now):
                done.append(f"{pid}: {what} {run['sha'][:8]}")
                data = record(session.get(Project, pid, populate_existing=True) or project)
                run = _find_run(data, rid) or run
        visible = not _is_local(project) or data.get("pushed") == run["sha"]   # GitHub has the commit
        # 3. GitHub Actions answered (self-hosted runner, LocalCI Hub, ...). Every workflow that started for
        #    this commit must have finished: green only when all of them passed (ADR-156). Runs that never
        #    started (billing lock, no runner) and cancelled / skipped ones say nothing either way. A run the
        #    local agent is busy with is left to the agent.
        if gh and gh_ok and visible and settings.proof_accept_github_actions and not run.get("only") and (
                run["status"] == "queued" or (run["status"] == "running" and run.get("source") != "local")):
            try:
                gh_runs = github.workflow_runs(*gh, run["sha"])
            except github.GitHubError:
                gh_runs = []
            verdict = actions_verdict(gh_runs)
            if verdict is not None:
                ok, url = verdict

                def _gh_done(p: Project, d: dict[str, Any], rid: str = rid, ok: bool = ok, url: str = url) -> None:
                    r = _find_run(d, rid)
                    if r is None or r["status"] not in ("queued", "running") or \
                            (r["status"] == "running" and r.get("source") == "local"):
                        return
                    r.update({"status": "passed" if ok else "failed", "source": "github",
                              "smoke": "passed" if ok else "", "url": url,
                              "status_posted": True, "finished_at": _iso(_now()), "runner": "GitHub Actions",
                              "log": "" if ok else f"GitHub Actions run failed: {url}"})
                    if ok:
                        _after_success(session, p, d, r)
                    else:
                        _after_failure(session, p, d, r)
                _update(session, pid, _gh_done)
                done.append(f"{pid}: GitHub Actions {'passed' if ok else 'failed'} {run['sha'][:8]}")
                continue
        # 4. A local result goes to GitHub as a commit status.
        if gh and gh_ok and visible and run["status"] in FINISHED and not run.get("status_posted"):
            state, word = {"passed": ("success", "通过"), "failed": ("failure", "失败"),
                           "stale": ("failure", "失败（新项目，还没有任务交付代码）" if run.get("nothing_built") else
                                     "失败（已过时：有更新的提交）"),
                           "error": ("error", "环境出错，不是代码问题")}[run["status"]]
            try:
                github.set_commit_status(*gh, run["sha"], state=state,
                                         description=f"本机 CI {word}（{run.get('runner') or 'local'}）"
                                         + (" + Windows 检查" if run.get("source") == "github" and run.get("only")
                                            else ""),
                                         context=STATUS_CONTEXT)
            except github.GitHubError as exc:
                log.warning("commit status for project %s failed: %s", pid, exc)
            else:
                _update(session, pid, lambda p, d, rid=rid: (_find_run(d, rid) or {}).update({"status_posted": True}))
        # 4b. Queued or running: a yellow dot on GitHub right away, so a pull request never looks unchecked.
        #     `pending_posted` remembers which of the two GitHub shows (ADR-172): a run posted as queued is
        #     posted again once the agent starts it, so GitHub never says "queued" for a run that is running.
        #     (Runs recorded before ADR-172 have True there: that was the queued text.)
        elif gh and gh_ok and visible and run["status"] in ("queued", "running") and \
                _pending_shown(run) != _pending_now(run):
            status_now = _pending_now(run)
            word = {"running": "在跑", "github": "的 Windows 检查已通过，等 GitHub Actions 的完整测试",
                    "queued": "排队等本机 CI 代理"}[status_now]
            try:
                github.set_commit_status(*gh, run["sha"], state="pending", description=f"本机 CI {word}",
                                         context=STATUS_CONTEXT)
            except github.GitHubError as exc:
                log.warning("pending status for project %s failed: %s", pid, exc)
            else:
                _update(session, pid,
                        lambda p, d, rid=rid, shown=status_now: (_find_run(d, rid) or {}).update(
                            {"pending_posted": shown}))
        # 5. A claimed run whose agent went away: past the run timeout, or (ADR-168) its agent has sent no
        #    heartbeat for AGENT_GONE (the agent pings every minute while it runs, so a stopped WSL, a closed
        #    window or a switched-off PC frees the slot in minutes, not after the hour-long run timeout).
        started = _parse(run.get("started_at"))
        if run["status"] == "running" and run.get("source") == "local" and started is not None:
            silent = now - started > AGENT_GONE and _agent_silent(session, str(run.get("runner") or ""), now)
            if silent or now - started > timedelta(minutes=int(settings.proof_run_timeout_minutes) + 5):
                why = (f"本机 CI 代理 {int(AGENT_GONE.total_seconds() // 60)} 分钟没有心跳" if silent
                       else "本机 CI 代理没交回结果（超时）")

                def _expire(p: Project, d: dict[str, Any], rid: str = rid, why: str = why) -> None:
                    r = _find_run(d, rid)
                    if r is None or r["status"] != "running":
                        return
                    if int(r.get("attempts") or 0) >= 2:
                        r.update({"status": "error", "finished_at": _iso(_now()),
                                  "log": (r.get("log") or "") + f"\n{why}，两次都没交回结果"})
                    else:
                        r.update({"status": "queued", "runner": "", "started_at": None, "requeued_because": why})
                _update(session, pid, _expire)
                done.append(f"{pid}: run {rid} {'lost its agent' if silent else 'timed out'}")
    return done
