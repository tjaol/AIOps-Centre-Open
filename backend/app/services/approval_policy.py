"""Only major versions wait in the approval inbox (ADR-130).

With `approval_policy = major_only` (the default) the platform decides for each plan, breakdown and final
approval whether it is a "major version". Major ones wait for a human as before; every other one is
approved at once by the platform (decided_by "auto-policy", the reasons kept on the approval) and the
work goes on by itself, in dependency order. `approval_policy = all` restores the old behaviour.

What counts as major (each rule is a setting on the settings page):
  breakdown  a goal's breakdown into a new batch of tasks (a release plan)          `major_breakdown`
  final      the change touches at least `major_changed_files` files, or at least
             `major_changed_lines` added + removed lines, or deletes at least
             `major_deleted_files` files (0 turns a rule off); or it raises the major
             number of a version (package.json, pyproject.toml, Cargo.toml, VERSION…)
             or adds "BREAKING CHANGE"; or the platform's tests did not pass
  any        a task created with metadata `major: true` always asks; `major: false` never asks

Never automatic, whatever the policy: tool approvals (an agent's command outside the safe list; a security
boundary, spec §10.1(2)) and escalations (review failed too many times: a human decides what next).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models import Task
from app.services import runtime_settings

AUTO_ACTOR = "auto-policy"
POLICY_CATEGORIES = ("plan", "breakdown", "final")

_VERSION_FILES = re.compile(
    r"(^|/)(package\.json|pyproject\.toml|Cargo\.toml|setup\.cfg|setup\.py|VERSION|version\.txt|"
    r"[^/]+\.csproj|pom\.xml|build\.gradle(\.kts)?|composer\.json|Chart\.yaml)$"
)
_VERSION_LINE = re.compile(
    r"""^\s*(?:"version"\s*:\s*"|version\s*[:=]\s*["']?|<version>|<Version>|__version__\s*=\s*["']|)v?(\d+)\.\d+"""
)


@dataclass
class Verdict:
    major: bool
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"major": self.major, "reasons": self.reasons}


def major_only(session: Session) -> bool:
    """Small versions pass by themselves: true for major_only and for none (ADR-134)."""
    return runtime_settings.get(session, "approval_policy") in ("major_only", "none")


def full_auto(session: Session) -> bool:
    """ADR-134 "默认全过": nothing waits for a person except a truly dangerous command."""
    return runtime_settings.get(session, "approval_policy") == "none"


def delegate_agent_id(session: Session) -> str:
    """ADR-131: the agent that decides approvals in the human's place ("" = the human decides)."""
    return str(runtime_settings.get(session, "approval_delegate_agent") or "")


def hands_off(session: Session) -> bool:
    """No human step between a breakdown and its subtasks: they start by themselves, in dependency order."""
    return major_only(session) or bool(delegate_agent_id(session))


def _override(task: Task) -> Verdict | None:
    flag = task.metadata_json.get("major")
    if flag is True:
        return Verdict(True, ["这个任务被标成“大版本”"])
    if flag is False:
        return Verdict(False, ["这个任务被标成“小版本”"])
    return None


def major_version_bump(diff_text: str) -> str | None:
    """The file whose leading version number goes up in this diff (1.4.2 → 2.0.0), else None."""
    current = ""
    old: dict[str, int] = {}
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[4:].removeprefix("b/").strip()
            continue
        if line.startswith("--- ") or not _VERSION_FILES.search(current):
            continue
        if not line.startswith(("+", "-")):
            continue
        m = _VERSION_LINE.match(line[1:])
        if not m:
            continue
        number = int(m.group(1))
        if line[0] == "-":
            old.setdefault(current, number)
        elif current in old and number > old[current]:
            return current
    return None


def breaking_change(diff_text: str) -> bool:
    return any(line.startswith("+") and "BREAKING CHANGE" in line for line in diff_text.splitlines())


def diff_numbers(diff_text: str) -> tuple[int, int, int]:
    """(files changed, lines added + removed, files deleted) of a unified git diff."""
    files = lines = deleted = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("deleted file mode"):
            deleted += 1
        elif line.startswith(("+++ ", "--- ")):
            continue
        elif line.startswith(("+", "-")):
            lines += 1
    return files, lines, deleted


def judge(session: Session, category: str, task: Task, *, diff_text: str = "",
          tests_passed: bool = True) -> Verdict:
    """Is this approval a major version (a human must look) or not (the platform approves it)?"""
    if not major_only(session):
        return Verdict(True, ["设置为“所有变更都要审批”"])
    if category not in POLICY_CATEGORIES:
        return Verdict(True, ["这类审批始终由人决定"])
    forced = _override(task)
    if forced is not None:
        return forced
    if full_auto(session):
        return Verdict(False, ["设置为全部自动通过"])
    if category == "breakdown":
        if runtime_settings.get(session, "major_breakdown"):
            return Verdict(True, ["目标拆成一批新任务（新版本规划）"])
        return Verdict(False, ["设置为拆分不需要审批"])
    if category == "plan":
        return Verdict(False, ["单个任务的开工计划，属于小版本"])
    reasons: list[str] = []
    if not tests_passed:
        reasons.append("平台测试没有通过")
    files, lines, deleted = diff_numbers(diff_text)
    max_files = int(runtime_settings.get(session, "major_changed_files"))
    max_lines = int(runtime_settings.get(session, "major_changed_lines"))
    max_deleted = int(runtime_settings.get(session, "major_deleted_files"))
    if max_files and files >= max_files:
        reasons.append(f"改了 {files} 个文件（≥ {max_files}）")
    if max_lines and lines >= max_lines:
        reasons.append(f"改了 {lines} 行（≥ {max_lines}）")
    if max_deleted and deleted >= max_deleted:
        reasons.append(f"删除了 {deleted} 个文件（≥ {max_deleted}）")
    bumped = major_version_bump(diff_text)
    if bumped:
        reasons.append(f"{bumped} 的主版本号升级")
    if breaking_change(diff_text):
        reasons.append("包含 BREAKING CHANGE")
    from app.services import delivery  # ADR-153

    if delivery.gate_on(session) and delivery.unverified_lines(diff_text):
        reasons.append("交付文档写着“未真实执行/未联调”：没在真实环境跑通过")
    if reasons:
        return Verdict(True, reasons)
    return Verdict(False, [f"小版本：{files} 个文件、{lines} 行改动，测试通过"])
