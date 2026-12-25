import re
import shutil
from pathlib import PurePath
from typing import Any

from fastapi import APIRouter
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.models import Project, Task
from app.schemas import (
    BrowseOut,
    FolderSyncOut,
    KickoffOut,
    ProjectIn,
    ProjectOut,
    ProjectPatch,
    QuickStartIn,
    QuickStartOut,
)
from app.services import gitrepo, kickoff, localcopy, proof
from app.services import tasks as task_svc
from app.services.audit import audit
from app.services.errors import Conflict, Invalid, NotFound

router = APIRouter(prefix="/projects", tags=["projects"])

# A task in one of these states may be using the project's repository right now.
BUSY_STATES = ("queued", "running", "awaiting_tool_approval", "reviewing", "rework", "awaiting_approval")


def _out(project: Project) -> ProjectOut:
    out = ProjectOut.model_validate(project)
    folder = localcopy.status(project)
    out.local_path, out.local_state = folder["path"], folder["state"]
    data = kickoff.manifest(project.id) if folder["state"] != "unset" else None
    if data:
        out.kickoff_docs = sum(1 for d in data["docs"] if not d["error"])
        out.kickoff_missing = list(data["missing"])
    return out


def _get(db: Session, project_id: int, lock: bool = False) -> Project:
    project = db.get(Project, project_id, with_for_update=lock)
    if project is None:
        raise NotFound("project not found")
    return project


def _check_folder(db: Session, settings: dict[str, Any], project_id: int | None) -> dict[str, Any]:
    """Validate settings_json.local_folder (ADR-125): inside the browsable folder, an existing folder, not
    used by another project. Stored relative, with / separators."""
    rel = settings.get("local_folder")
    if not rel:
        settings.pop("local_folder", None)
        return settings
    try:
        rel = localcopy.clean_rel(str(rel))
        path = localcopy.resolve(rel)
    except ValueError as exc:
        raise Invalid(str(exc), code="invalid_folder") from exc
    if path is None:
        raise Invalid("folders on this computer are not available (HOST_BROWSE_DIR, see docs/operations.md)",
                      code="folders_off")
    if not path.is_dir():
        raise Invalid(f"folder not found: {localcopy.host_path(rel)}", code="invalid_folder")
    for other in db.scalars(select(Project).where(Project.id != (project_id or 0))):
        if other.settings_json.get("local_folder") == rel:
            raise Conflict(f"project {other.name!r} already uses this folder (这个文件夹已经属于项目 {other.name})",
                           code="folder_in_use")
    return {**settings, "local_folder": rel}


def _sync(project: Project, create_repo: bool, force_kickoff: bool) -> dict[str, Any]:
    folder = localcopy.project_folder(project)
    data = kickoff.refresh(project.id, folder, force=force_kickoff) if folder is not None else None
    result = localcopy.sync_code(project, create_repo=create_repo)
    if data:
        result["kickoff_docs"] = sum(1 for d in data["docs"] if not d["error"])
        result["kickoff_missing"] = list(data["missing"])
    return result


@router.get("/browse", response_model=BrowseOut)
def browse_folders(path: str = "") -> dict[str, Any]:
    """One level of the user's folders for the Browse dialog (ADR-125). Admin only; hidden and system
    folders are never listed."""
    try:
        return localcopy.browse(path)
    except ValueError as exc:
        raise Invalid(str(exc), code="invalid_folder") from exc
    except FileNotFoundError as exc:
        raise NotFound("folder not found") from exc


@router.post("", response_model=ProjectOut, status_code=201)
def create_project(body: ProjectIn, db: Session = DB) -> ProjectOut:
    data = body.model_dump()
    data["settings_json"] = _check_folder(db, dict(data["settings_json"]), None)
    data["settings_json"].pop(proof.KEY, None)
    if proof.initial(db):
        data["settings_json"][proof.KEY] = proof.initial(db)   # ADR-154: a new project proves it works
    project = Project(**data)
    db.add(project)
    try:
        db.flush()
    except IntegrityError as exc:
        raise Conflict("project name already exists", code="duplicate") from exc
    audit(db, action="project.create", target_type="project", target_id=project.id, after=data)
    db.refresh(project)
    if project.settings_json.get("local_folder"):
        # Read the kickoff documents now. A demo repository is made in a moment, so code/ appears right
        # away; a remote one is cloned with the first task (or "sync"): cloning can take minutes.
        _sync(project, create_repo=not project.repo_url, force_kickoff=True)
    return _out(project)


def _name_from_handoff(filename: str, content: str) -> str:
    """The project name: the handoff's first heading without a leading "Handoff:", else the file name."""
    m = re.search(r"^#\s+(.+?)\s*#*\s*$", content, flags=re.M)
    name = m.group(1) if m else PurePath(filename.replace("\\", "/")).stem
    name = re.sub(r"^(handoff|hand-off|交接(说明|文档)?|移交)\s*[:：\-–—]?\s*", "", name, flags=re.I).strip()
    name = re.sub(r"[*_`]", "", name).strip()
    return name[:120] or PurePath(filename).stem[:120] or "project"


@router.post("/quick-start", response_model=QuickStartOut, status_code=201)
def quick_start(body: QuickStartIn, db: Session = DB) -> dict[str, Any]:
    """Quick start (ADR-126): from one handoff Markdown file, with nothing else to fill in. Names the project
    after the handoff's title, makes its folder in the install folder's projects/ with the handoff in it,
    creates a demo repository (code/ in the folder) and, unless start=false, starts a goal: a planner reads
    the handoff and proposes the first tasks for approval."""
    if not body.filename.lower().endswith((".md", ".markdown", ".txt")):
        raise Invalid("upload the handoff as a Markdown (.md) file (请上传 .md 格式的 handoff)", code="not_markdown")
    base = _name_from_handoff(body.filename, body.content)
    taken = set(db.scalars(select(Project.name)))
    name = next(n for n in (base if i == 1 else f"{base} ({i})" for i in range(1, 1000)) if n not in taken)
    try:
        folder_ref = localcopy.make_quick_folder(name)
    except ValueError as exc:
        raise Invalid(str(exc), code="quick_start_off") from exc
    folder = localcopy.resolve(folder_ref)
    assert folder is not None
    filename = PurePath(body.filename.replace("\\", "/")).name
    if "handoff" not in kickoff.classify(filename):
        filename = "handoff.md"      # so it is recognised as the handoff
    (folder / filename).write_text(body.content, encoding="utf-8")
    settings: dict[str, Any] = {"local_folder": folder_ref}
    if proof.initial(db):
        settings[proof.KEY] = proof.initial(db)   # ADR-154
    project = Project(name=name, description=f"Quick start from {PurePath(body.filename).name}",
                      settings_json=settings)
    db.add(project)
    db.flush()
    audit(db, action="project.quick_start", target_type="project", target_id=project.id,
          after={"name": name, "folder": localcopy.host_path(folder_ref), "handoff": filename})
    db.refresh(project)
    _sync(project, create_repo=True, force_kickoff=True)
    goal_id = None
    if body.start:
        goal = task_svc.create_task(db, {
            "project_id": project.id, "title": f"按 handoff 开工：{name}"[:300],
            "description": ("The handoff in aiops-kickoff/ is the complete, detailed brief for this project: it "
                            "is the requirements and the plan. Break the work it describes into development "
                            "tasks that follow its structure, order and steps as written, each with acceptance "
                            "criteria taken from the handoff. Do not ask for other documents; where it leaves a "
                            "detail open, choose sensibly and say so in the task."),
            "acceptance_criteria": ["Every task follows the handoff",
                                    "Together the tasks cover everything the handoff asks for"],
            "metadata_json": {"kind": "goal", "quick_start": True},
        })
        goal_id = task_svc.start_task(db, goal.id).id
    return {"project": _out(project), "goal_task_id": goal_id, "folder": localcopy.host_path(folder_ref)}


@router.get("", response_model=list[ProjectOut])
def list_projects(db: Session = DB) -> list[ProjectOut]:
    return [_out(p) for p in db.scalars(select(Project).order_by(Project.id))]


@router.get("/{project_id}", response_model=ProjectOut)
def get_project(project_id: int, db: Session = DB) -> ProjectOut:
    return _out(_get(db, project_id))


@router.patch("/{project_id}", response_model=ProjectOut)
def update_project(project_id: int, body: ProjectPatch, db: Session = DB) -> ProjectOut:
    project = _get(db, project_id, lock=True)
    before: dict[str, Any] = {"name": project.name, "description": project.description, "repo_url": project.repo_url,
                              "default_branch": project.default_branch, "settings_json": project.settings_json}
    changes = body.model_dump(exclude_none=True)
    if "settings_json" in changes:
        changes["settings_json"] = _check_folder(db, dict(changes["settings_json"]), project.id)
        # The incubator record is changed only through /incubator (ADR-148); an edit form never drops it.
        for kept in ("incubation", proof.KEY):   # ... nor the proof record (ADR-154, /proof)
            changes["settings_json"].pop(kept, None)
            if kept in before["settings_json"]:
                changes["settings_json"][kept] = before["settings_json"][kept]
    changes = {k: v for k, v in changes.items() if before.get(k) != v}
    repo_url = changes.get("repo_url", project.repo_url)
    if (changes.get("settings_json") or project.settings_json or {}).get("delivery") == "pull_request" and not repo_url:
        raise Conflict("pull_request delivery needs a project with a repo_url", code="invalid_settings")
    new_repo = "repo_url" in changes or "default_branch" in changes
    if new_repo and db.scalar(select(func.count()).select_from(Task).where(Task.project_id == project.id)):
        raise Conflict("this project already has tasks, so its repository and default branch can no longer change; "
                       "create a new project instead (项目已有任务，不能再改仓库地址或默认分支，请新建项目)",
                       code="repo_locked")
    new_folder = before["settings_json"].get("local_folder") != (changes.get("settings_json") or {}).get(
        "local_folder", before["settings_json"].get("local_folder"))
    for key, value in changes.items():
        setattr(project, key, value)
    try:
        db.flush()
    except IntegrityError as exc:
        raise Conflict("project name already exists", code="duplicate") from exc
    audit(db, action="project.update", target_type="project", target_id=project.id,
          before={k: before[k] for k in changes}, after=changes)
    db.refresh(project)
    if new_repo:
        # No task ever used the old repository: drop the platform's copy, the next use makes it again.
        # The user's folder is left alone (it holds their own files).
        shutil.rmtree(gitrepo.project_dir(project.id), ignore_errors=True)
    if new_folder:
        shutil.rmtree(kickoff.store_dir(project.id), ignore_errors=True)
        if project.settings_json.get("local_folder"):
            _sync(project, create_repo=False, force_kickoff=True)
    return _out(project)


@router.get("/{project_id}/kickoff", response_model=KickoffOut)
def get_kickoff(project_id: int, db: Session = DB) -> dict[str, Any]:
    """The kickoff documents read from the project's folder (ADR-125)."""
    _get(db, project_id)
    return kickoff.manifest(project_id) or {}


@router.post("/{project_id}/local-folder/sync", response_model=FolderSyncOut)
def sync_local_folder(project_id: int, db: Session = DB) -> dict[str, Any]:
    """Read the kickoff documents again and create or update <folder>/code (ADR-125). Creates the platform
    repository first if no task has yet (a remote repository is cloned now)."""
    project = _get(db, project_id)
    if not project.settings_json.get("local_folder"):
        raise Invalid("choose the project's folder first (先选择项目文件夹)", code="folder_unset")
    return _sync(project, create_repo=True, force_kickoff=True)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: int, confirm: str = "", db: Session = DB) -> None:
    """Delete a project with all its tasks, runs and history. `confirm` must be the project's name.
    The platform's repository copy in the workspaces volume is removed; the project's own folder on the
    user's computer is never touched. Refused while a task is in progress."""
    project = _get(db, project_id, lock=True)
    if confirm != project.name:
        raise Conflict("type the project name to confirm (请输入项目名称确认)", code="confirm_required")
    busy = db.scalar(select(func.count()).select_from(Task)
                     .where(Task.project_id == project.id, Task.state.in_(BUSY_STATES)))
    if busy:
        raise Conflict(f"{busy} task(s) of this project are in progress; cancel or finish them first "
                       f"(还有 {busy} 个任务在进行中，请先取消或等它们结束)", code="project_busy")
    tasks = db.scalar(select(func.count()).select_from(Task).where(Task.project_id == project.id))
    audit(db, action="project.delete", target_type="project", target_id=project.id,
          before={"name": project.name, "repo_url": project.repo_url, "tasks": tasks,
                  "local_folder_kept": localcopy.status(project)["path"]})
    db.delete(project)
    db.flush()
    shutil.rmtree(gitrepo.project_dir(project_id), ignore_errors=True)


# --------------------------------------------------------------------------- proof of work (ADR-154)

@router.get("/{project_id}/proof")
def get_proof(project_id: int, db: Session = DB) -> dict[str, Any]:
    """Repo, CI runs and smoke: has the project proved it works on the owner's machine."""
    return proof.view(_get(db, project_id)) | {"agent": proof.agent_status(db)}


@router.post("/{project_id}/proof")
def set_proof(project_id: int, body: dict[str, Any], db: Session = DB) -> dict[str, Any]:
    """{"enabled": true|false}. Switching it on lets the platform create a GitHub repository for the project,
    add scripts/ci.sh and the workflow to its default branch and push there (admin only)."""
    on = body.get("enabled")
    if not isinstance(on, bool):
        raise Invalid("enabled must be true or false", code="invalid")
    from app.auth.token import current_actor

    project = proof.enable(db, project_id, on=on, actor=current_actor.get())
    return proof.view(project) | {"agent": proof.agent_status(db)}


@router.post("/{project_id}/proof/rerun")
def rerun_proof(project_id: int, db: Session = DB) -> dict[str, Any]:
    """Run CI again (e.g. after installing a missing tool): the newest run of every branch / pull request that
    failed is queued once more; with none, the newest commit of the default branch."""
    project = _get(db, project_id, lock=True)
    if not proof.enabled(project):
        raise Conflict("自证没开启 (proof is off for this project)", code="proof_off")
    if not proof.rerun_failed(project):
        sha = proof._head(project) if not project.repo_url else None
        if not sha:
            raise Conflict("没有需要重跑的 CI (nothing to run again)", code="proof_nothing")
        proof.request_run(project, sha, project.default_branch, "重跑", again=True)
    db.flush()
    return proof.view(project) | {"agent": proof.agent_status(db)}
