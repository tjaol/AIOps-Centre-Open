"""Graduating an incubated project into the main platform (每日点子孵化 · 阶段 4, ADR-182).

A project in 毕业候选 goes through four steps; only the merge needs the owner:

1. 毕业标准 (`status`): the plan's four conditions, each checked against the platform's own records:
   稳定 (two evaluations in a row at the graduation bar, CI proof when that is on), 有用 (the shadow run of its
   platform module predicted at least ``incubator_shadow_hit_pct`` % of the real problems, or the owner said he
   wants it), 合得进去 (the proposal makes it a switch module, off by default, with no new dependency, secret or
   network need), 划算 (extra tokens per platform task at most ``incubator_extra_cost_pct`` %).
2. 毕业提案 (`propose`): a document task in the incubated project. The agent fills the template
   (docs/templates/graduation-proposal.md: value evidence, merge plan, switch, rollback, cost, the case against)
   and hands in ``graduation.json``; the platform's cross review is the 正反方评审 (the reviewer must argue
   against merging). Created by itself when 自动孵化 is on, otherwise by the owner's click.
3. 并入主平台 (`approve`, the owner only): a development task in the platform's own project, built as a switch
   module that is off by default and leaves the regression run unchanged. Its delivery is a pull request that
   the owner merges himself.
4. 已毕业: the owner marks it once the merge task is completed. The incubated project is kept, marked graduated.

The owner gets a push when a project becomes a graduation candidate and again when it meets every condition.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy.orm import Session

from app.models import Project, Task
from app.services import incubator, runtime_settings
from app.services.audit import audit
from app.services.errors import Conflict, DomainError, NotFound

log = logging.getLogger(__name__)

KEY = "graduation"           # inside the incubation record
PROPOSAL_FILE = "graduation.json"
MODULES = {"rehearsal": "开工前预演"}   # platform modules an incubated project can graduate as (ADR-183)
TEMPLATE = """# 毕业提案：{name}

## 一句话
（它在主平台里做什么，给谁省了什么）

## 价值证据
- 试用评分（最近两轮）：
- 影子模式 / 剧本试用的结果：命中率、样本数、具体例子
- 主人说过要它吗：

## 合并方案
- 做成哪个开关（设置项名称），默认关闭
- 改动哪些文件 / 模块；关闭时和现在完全一样
- 打开后先影子模式一周（只记录、不影响任务），再正式打开

## 不引入的东西
- 新的第三方依赖：无 / 列出
- 密钥、账号、联网：无 / 列出
- 安全边界的变化：无 / 列出

## 成本
- 每个任务多用多少 Token（%）、依据

## 回退方法
- 关掉开关即可回到现在的行为；还要做什么

## 反方意见（评审必须写）
- 最强的三条“不该合并”的理由，以及回应
"""


def _data(project: Project) -> dict[str, Any]:
    data = incubator.record(project) or {}
    g = data.get(KEY)
    return dict(g) if isinstance(g, dict) else {}


def _save(project: Project, g: dict[str, Any]) -> None:
    data = incubator.record(project)
    if data is not None:
        project.settings_json = {**(project.settings_json or {}), incubator.KEY: {**data, KEY: g}}


def _criterion(key: str, label: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"key": key, "label": label, "ok": ok, "detail": detail}


def status(session: Session, project: Project, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """The four graduation conditions, each with what was checked (Chinese, shown as is)."""
    data = data or incubator.record(project) or {}
    raw = data.get(KEY)
    g: dict[str, Any] = raw if isinstance(raw, dict) else {}
    proposal = g.get("proposal") if isinstance(g.get("proposal"), dict) else None
    module = str(data.get("module") or "")
    bar = int(runtime_settings.get(session, "incubator_graduate_score"))
    hit_bar = int(runtime_settings.get(session, "incubator_shadow_hit_pct"))
    cost_bar = int(runtime_settings.get(session, "incubator_extra_cost_pct"))

    scores = [int(e["score"]) for e in data.get("evaluations", []) if isinstance(e, dict) and "score" in e]
    stable = len(scores) >= 2 and min(scores[-2:]) >= bar
    detail = f"最近两次评分 {', '.join(map(str, scores[-2:])) or '—'}，毕业线 {bar}"
    if stable and runtime_settings.get(session, "proof_ci"):
        from app.services import proof

        why = proof.missing(project)
        if why:
            stable, detail = False, f"{detail}；还没自证能用：{why}"
    out = [_criterion("stable", "稳定", stable, detail)]

    shadow: dict[str, Any] | None = None
    if module == "rehearsal":
        from app.services import rehearsal

        shadow = rehearsal.stats(session)
    if g.get("owner_wants"):
        out.append(_criterion("useful", "有用", True, "你说过要它"))
    elif shadow is not None:
        rate, n = shadow["hit_rate"], shadow["problem_tasks"]
        ok = rate is not None and n >= rehearsal_min_samples() and rate * 100 >= hit_bar
        out.append(_criterion("useful", "有用", ok,
                              f"影子模式提前预测到 {shadow['predicted']}/{n} 个出过问题的任务"
                              + (f"（{rate * 100:.0f}%）" if rate is not None else "")
                              + f"，要求 ≥{hit_bar}%、至少 {rehearsal_min_samples()} 个样本"))
    elif proposal and proposal.get("evidence"):
        out.append(_criterion("useful", "有用", False,
                              f"提案的证据：{str(proposal['evidence'])[:200]}。没有影子模式数据，要你确认“我要它”"))
    else:
        out.append(_criterion("useful", "有用", False,
                              "还没有证据：给它指定对应的平台模块跑影子模式，或者你确认“我要它”"))

    if proposal is None:
        task_id = g.get("proposal_task")
        fits = _criterion("fits", "合得进去", False,
                          f"毕业提案任务 #{task_id} 还没完成" if task_id else "还没有毕业提案")
    else:
        problems = []
        if not proposal.get("switch"):
            problems.append("没写开关")
        if proposal.get("default_on"):
            problems.append("开关默认是开的")
        for key, zh in (("new_dependencies", "新依赖"), ("secrets", "密钥"), ("network", "联网")):
            if proposal.get(key):
                problems.append(f"需要{zh}：{proposal[key]}")
        fits = _criterion("fits", "合得进去", not problems,
                          "；".join(problems) if problems
                          else f"开关 {proposal.get('switch')}，默认关；不加依赖、密钥、联网")
    out.append(fits)

    if shadow is not None:
        pct = shadow["extra_cost_pct"]
        out.append(_criterion("affordable", "划算", pct <= cost_bar,
                              f"影子模式每个任务多用 {pct:.1f}% Token（上限 {cost_bar}%）"))
    elif proposal is not None and isinstance(proposal.get("extra_token_pct"), int | float):
        pct = float(proposal["extra_token_pct"])
        out.append(_criterion("affordable", "划算", pct <= cost_bar,
                              f"提案估计每个任务多用 {pct:.1f}% Token（上限 {cost_bar}%）"))
    else:
        out.append(_criterion("affordable", "划算", False, "还不知道每个任务多用多少 Token（提案或影子模式给出）"))

    ready = all(c["ok"] for c in out)
    merge_task = g.get("merge_task")
    merge_state = ""
    if merge_task:
        t = session.get(Task, int(merge_task))
        merge_state = t.state if t is not None else "missing"
    return {"criteria": out, "ready": ready, "missing": [f"{c['label']}：{c['detail']}" for c in out if not c["ok"]],
            "proposal_task": g.get("proposal_task"), "proposal": proposal, "merge_task": merge_task,
            "merge_state": merge_state, "owner_wants": bool(g.get("owner_wants")), "module": module,
            "module_name": MODULES.get(module, ""), "shadow": shadow}


def rehearsal_min_samples() -> int:
    from app.services import rehearsal

    return rehearsal.MIN_SAMPLES


def _get(session: Session, project_id: int) -> tuple[Project, dict[str, Any]]:
    project = session.get(Project, project_id, with_for_update=True)
    if project is None:
        raise NotFound("project not found")
    data = incubator.record(project)
    if data is None:
        raise NotFound("这个项目不在孵化里 (not in the incubator)")
    return project, data


def propose(session: Session, project_id: int, *, actor: str) -> Task:
    """Create the graduation proposal task (a document task in the incubated project)."""
    from app.services import tasks as task_svc

    project, data = _get(session, project_id)
    if data["stage"] != "graduating":
        raise Conflict("只有毕业候选的项目写毕业提案 (the project is not a graduation candidate)",
                       code="incubation_gate")
    g = _data(project)
    old = session.get(Task, int(g["proposal_task"])) if g.get("proposal_task") else None
    if old is not None and old.state not in ("completed", "cancelled", "failed"):
        return old
    module = MODULES.get(str(data.get("module") or ""), "")
    description = (
        f"Write the graduation proposal of the incubated project “{project.name}”: should it be merged into the "
        "main AI Ops Centre platform as a switch module" + (f" (the platform step “{module}”)" if module else "")
        + "? Write in simplified Chinese for the owner.\n\n"
        "Read the project's code, README, trial reports and evaluations. Fill the template below in "
        "`graduation-proposal.md`, and hand in `graduation.json`:\n"
        '{"switch": "<setting name>", "default_on": false, "new_dependencies": [], "secrets": [], "network": [], '
        '"extra_token_pct": <number>, "evidence": "<one line>", "rollback": "<one line>", "summary": "<one line>"}\n'
        "Lists stay empty when nothing is needed. Be honest: a proposal that says no is a good result.\n\n"
        "The reviewer plays the other side (反方): find the strongest reasons NOT to merge, and send the proposal "
        "back unless they are answered in the 反方意见 section.\n\n" + TEMPLATE.format(name=project.name))
    task = task_svc.create_task(session, {
        "project_id": project.id, "title": f"毕业提案：{project.name}"[:300], "description": description,
        "acceptance_criteria": [f"{PROPOSAL_FILE} has switch, default_on, new_dependencies, secrets, network, "
                                "extra_token_pct, evidence, rollback",
                                "graduation-proposal.md fills every section of the template",
                                "The 反方意见 section lists the three strongest reasons not to merge, each answered"],
        "metadata_json": {"kind": "document", "incubator_graduation": True}})
    try:
        task_svc.start_task(session, task.id)
    except DomainError:
        pass   # stays ready; the card shows why
    g.update(proposal_task=task.id)
    g.pop("proposal", None)
    _save(project, g)
    audit(session, action="incubation.propose", target_type="project", target_id=project.id, actor_id=actor,
          after={"task_id": task.id})
    return task


def read_proposal(session: Session, task: Task) -> dict[str, Any] | None:
    from app.api.tasks import _deliverable_files

    try:
        _, _, _, files = _deliverable_files(session, task.id)
    except Exception:  # noqa: BLE001 - no repository / commit: nothing to read
        return None
    texts = sorted(((name, data.decode("utf-8", "replace")) for name, data, is_text in files if is_text),
                   key=lambda f: not f[0].endswith(PROPOSAL_FILE))
    for _name, content in texts:
        for raw in [content] + re.findall(r"```(?:json)?\s*(.*?)```", content, flags=re.S):
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict) and "switch" in parsed:
                return _clean(parsed)
    return None


def _clean(p: dict[str, Any]) -> dict[str, Any]:
    def listed(v: Any) -> list[str]:
        if isinstance(v, list):
            return [str(x)[:200] for x in v if x][:10]
        return [str(v)[:200]] if v else []

    out: dict[str, Any] = {"switch": str(p.get("switch") or "")[:100], "default_on": bool(p.get("default_on")),
                           "new_dependencies": listed(p.get("new_dependencies")), "secrets": listed(p.get("secrets")),
                           "network": listed(p.get("network"))}
    try:
        out["extra_token_pct"] = max(0.0, float(p.get("extra_token_pct")))   # type: ignore[arg-type]
    except (TypeError, ValueError):
        pass
    for key in ("evidence", "rollback", "summary"):
        out[key] = str(p.get(key) or "")[:1000]
    return out


def approve(session: Session, project_id: int, *, force: bool = False, reason: str = "", actor: str) -> Task:
    """The owner's OK to build it into the main platform: a development task in the platform's own project."""
    from app.services import selfrepair
    from app.services import tasks as task_svc

    if not incubator._person(actor):
        raise Conflict("并入主平台只能由你本人确认 (only a person can approve a graduation)", code="incubation_gate")
    project, data = _get(session, project_id)
    if data["stage"] != "graduating":
        raise Conflict("只有毕业候选的项目可以并入主平台", code="incubation_gate")
    st = status(session, project, data)
    if not st["ready"] and not force:
        raise Conflict("还没达到毕业标准：" + "；".join(st["missing"]), code="incubation_gate")
    g = _data(project)
    old = session.get(Task, int(g["merge_task"])) if g.get("merge_task") else None
    if old is not None and old.state not in ("cancelled", "failed"):
        return old
    platform = selfrepair.platform_project(session)
    if platform is None:
        raise Conflict("找不到平台自己的项目（仓库 AIOps_Centre）：在“项目”页加上它，"
                       "或在设置里填 self_repair_project_id",
                       code="no_platform_project")
    p = st["proposal"] or {}
    module = st["module_name"]
    switch = p.get("switch") or (f"{st['module']}_mode" if st["module"] else "")
    description = "\n".join(x for x in (
        f"Graduate the incubated project “{project.name}” (project #{project.id}) into this platform"
        + (f" as the step “{module}”" if module else "") + ".",
        f"Proposal: {p.get('summary', '')}" if p.get("summary") else "",
        f"Evidence: {p.get('evidence', '')}" if p.get("evidence") else "",
        f"Rollback: {p.get('rollback', '')}" if p.get("rollback") else "",
        f"Proposal task: #{g.get('proposal_task')}" if g.get("proposal_task") else "",
        f"Owner's note: {reason}" if reason else "",
        "",
        "Rules: build it as a runtime setting" + (f" `{switch}`" if switch else "")
        + " that is OFF by default; with it off the platform behaves exactly as now and the full regression "
        "(`bash scripts/ci.sh`) stays green. When "
        "turned on it runs in shadow mode first (records only, changes no task). No new third-party dependency, "
        "secret or network need. Write an ADR with the rollback. The delivery is a pull request the owner merges.",
    ) if x is not None)
    task = task_svc.create_task(session, {
        "project_id": platform.id, "title": f"并入主平台：{project.name}（开关模块，默认关）"[:300],
        "description": description,
        "acceptance_criteria": [
            "A runtime setting switches it, default off; with it off nothing changes (regression green)",
            "Turned on, it starts in shadow mode: records only, no effect on tasks",
            "No new dependency, secret or network need",
            "ADR with how to roll it back",
            "Tests for on, off and shadow"],
        "metadata_json": {"incubator_graduate_of": project.id}})
    try:
        task_svc.start_task(session, task.id)
    except DomainError:
        pass
    g.update(merge_task=task.id, approved_by=actor)
    _save(project, g)
    audit(session, action="incubation.graduate_approve", target_type="project", target_id=project.id, actor_id=actor,
          after={"task_id": task.id, "forced": bool(force and not st["ready"])})
    return task


def set_owner_wants(session: Session, project_id: int, wants: bool, *, actor: str) -> Project:
    if not incubator._person(actor):
        raise Conflict("只有你本人能说“我要它” (only a person)", code="incubation_gate")
    project, _ = _get(session, project_id)
    g = _data(project)
    g["owner_wants"] = bool(wants)
    _save(project, g)
    audit(session, action="incubation.owner_wants", target_type="project", target_id=project.id, actor_id=actor,
          after={"owner_wants": bool(wants)})
    return project


def set_module(session: Session, project_id: int, module: str, *, actor: str) -> Project:
    if module and module not in MODULES:
        raise Conflict(f"没有这个平台模块：{module}", code="invalid_module")
    project, data = _get(session, project_id)
    project.settings_json = {**(project.settings_json or {}), incubator.KEY: {**data, "module": module}}
    audit(session, action="incubation.module", target_type="project", target_id=project.id, actor_id=actor,
          after={"module": module})
    return project


def graduated_refusal(session: Session, project: Project, data: dict[str, Any]) -> str:
    """incubator.gate for 已毕业: the merge task must be done first (a person may still force it)."""
    raw = data.get(KEY)
    g: dict[str, Any] = raw if isinstance(raw, dict) else {}
    tid = g.get("merge_task")
    if not tid:
        return "还没有“并入主平台”的任务：先点“批准并入主平台”"
    t = session.get(Task, int(tid))
    if t is None or t.state != "completed":
        return f"并入主平台的任务 #{tid} 还没合并（{t.state if t else '不存在'}）"
    return ""


def step(session: Session) -> list[tuple[int, str]]:
    """Once a minute: read finished proposals, write the proposal by itself when 自动孵化 is on, and push the owner
    when a project becomes a candidate and when it meets every condition (once each)."""
    done: list[tuple[int, str]] = []
    auto = bool(runtime_settings.get(session, "incubator_enabled"))
    for project in session.scalars(incubator.incubated().order_by(Project.id).with_for_update(skip_locked=True)):
        data = incubator.record(project)
        if not data or data["stage"] != "graduating":
            continue
        try:
            with session.begin_nested():
                done += _step_project(session, project, auto)
        except DomainError as exc:
            log.warning("graduation step of project %s: %s", project.id, exc)
    return done


def _step_project(session: Session, project: Project, auto: bool) -> list[tuple[int, str]]:
    done: list[tuple[int, str]] = []
    g = _data(project)
    notified = list(g.get("notified") or [])
    if "candidate" not in notified:
        notified.append("candidate")
        g["notified"] = notified
        _save(project, g)
        _push(session, project, f"{project.name} 进入毕业候选",
              "连续两次评分达到毕业线。打开孵化页看毕业标准和提案；并入主平台要你确认。")
        done.append((project.id, "notified:candidate"))
    task = session.get(Task, int(g["proposal_task"])) if g.get("proposal_task") else None
    if task is None and auto:
        propose(session, project.id, actor="platform")
        done.append((project.id, "proposal_task"))
    elif task is not None and task.state == "completed" and not g.get("proposal"):
        parsed = read_proposal(session, task)
        g = _data(project)
        g["proposal"] = parsed or {"switch": "", "evidence": "", "unreadable": True}
        _save(project, g)
        done.append((project.id, "proposal" if parsed else "proposal_unreadable"))
    st = status(session, project)
    g = _data(project)
    if st["ready"] and "ready" not in (g.get("notified") or []):
        g["notified"] = [*(g.get("notified") or []), "ready"]
        _save(project, g)
        _push(session, project, f"{project.name} 达到毕业标准", "四条毕业标准都满足了，等你点“批准并入主平台”。")
        done.append((project.id, "notified:ready"))
    return done


def _push(session: Session, project: Project, title: str, body: str) -> None:
    from app.services import portfolio

    portfolio._push(session, title, body, f"/incubator?project={project.id}")
