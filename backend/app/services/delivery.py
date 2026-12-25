"""Deliveries that work for the owner, not only in the platform's test sandbox (ADR-153).

The owner's own review of a finished project (LocalCI Hub, Dec 2026) found it had never been used: the one-click
start failed at its first step (python3-venv missing in WSL), a command could only run interactively as root
while the helper that would have avoided it was written but never called, and the tool refused whole
repositories when one job was uncertain. Every platform test had passed, because

  - the tests run in the platform's Linux container, with the dependencies the platform installed itself
    (ADR-135), so a missing prerequisite on the owner's machine never shows;
  - no step ever installs the delivery from scratch and runs its entry point the way the owner will;
  - reviewers were asked about correctness and safety, never about "can the owner use it" or "is it too
    conservative to reach the goal";
  - a delivery that says of itself "not executed against the real environment" still counted as done.

This module holds the platform side of the fix:
  - target_env(): where the owner runs things, told to every developer, reviewer and planner prompt;
  - run_smoke(): after the tests pass, a clean copy of the commit (no platform-installed packages, no
    leftovers) runs the project's smoke script, which installs from scratch and runs the first real step;
    a failure counts as a test failure, so the fixer / rework loop handles it;
  - unverified_lines(): documentation lines a change adds that say the work was not run for real; the final
    approval card shows them in red.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.services import runtime_settings
from app.services.redact import redact_text, truncate
from app.services.testing import TestResult, _bwrap_args, limited, sandbox_works

SMOKE_SCRIPT = "scripts/smoke.sh"


def gate_on(s: Session) -> bool:
    return bool(runtime_settings.get(s, "delivery_gate"))


def target_env(s: Session, project_settings: dict[str, Any] | None) -> str:
    """The project's own description of the owner's machine, else the platform default."""
    own = str((project_settings or {}).get("target_env") or "").strip()
    return own[:1000] if own else str(runtime_settings.get(s, "default_target_env"))


def smoke_command(project_settings: dict[str, Any] | None, worktree: Path | str) -> list[str] | None:
    """The project's smoke_command, else scripts/smoke.sh when the delivery has one, else None."""
    cmd = (project_settings or {}).get("smoke_command")
    if isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd):
        return list(cmd)
    if isinstance(cmd, str) and cmd.strip():
        return cmd.split()
    if (Path(worktree) / SMOKE_SCRIPT).is_file():
        return ["bash", SMOKE_SCRIPT]
    return None


def _clean_copy(worktree: Path | str) -> Path:
    """The committed tree only (git archive HEAD): no venv, caches or kickoff files left by earlier steps."""
    base = Path(get_settings().workspace_root) / "_smoke"
    base.mkdir(parents=True, exist_ok=True)
    dest = base / uuid.uuid4().hex[:12]
    dest.mkdir()
    archive = subprocess.run(["git", "-C", str(worktree), "archive", "--format=tar", "HEAD"],
                             capture_output=True, check=True, timeout=120)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True, timeout=120)
    return dest


def run_smoke(worktree: Path | str, command: list[str]) -> TestResult:
    """Install and run the delivery from scratch, the way the owner would, in a clean copy."""
    settings = get_settings()
    started = time.monotonic()
    try:
        copy = _clean_copy(worktree)
    except (OSError, subprocess.SubprocessError) as exc:
        return TestResult(command, False, None, f"smoke: could not make a clean copy: {exc}", 0.0, False)
    home = copy / ".smoke-home"
    home.mkdir()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8",
           "CI": "1", "LOCALCI_SMOKE": "1", "AIOPS_SMOKE": "1", "DEBIAN_FRONTEND": "noninteractive",
           **{k: v for k, v in os.environ.items()
              if k.lower() in ("http_proxy", "https_proxy", "no_proxy", "pip_index_url", "pip_extra_index_url")}}
    header = ("[delivery smoke (ADR-153): clean copy of the commit, no platform-installed packages, "
              f"no terminal; network {'on' if settings.smoke_network else 'off'}]\n")
    if settings.test_sandbox != "off" and sandbox_works():
        run_cmd = [*_bwrap_args(str(copy.resolve()), network=settings.smoke_network), *command]
    elif settings.test_sandbox == "required":
        shutil.rmtree(copy, ignore_errors=True)
        return TestResult(command, False, None, "smoke: sandbox required but bubblewrap is not usable", 0.0, False)
    else:
        run_cmd = command
        header += "[WARNING: smoke ran WITHOUT a sandbox]\n"
    try:
        proc = subprocess.run(limited(run_cmd, cpu_seconds=settings.smoke_timeout_seconds + 60), cwd=str(copy),
                              capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
                              timeout=settings.smoke_timeout_seconds)
        output = header + (proc.stdout or "") + (proc.stderr or "")
        code: int | None = proc.returncode
        passed = proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout.decode(errors="ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        output, code, passed = f"{header}smoke: timeout after {settings.smoke_timeout_seconds}s\n{partial}", None, False
    except FileNotFoundError as exc:
        output, code, passed = f"{header}smoke command not found: {exc}", None, False
    finally:
        shutil.rmtree(copy, ignore_errors=True)
    output, cut = truncate(redact_text(output, [settings.admin_token]), settings.max_artifact_bytes // 2)
    return TestResult(command, passed, code, output, round(time.monotonic() - started, 2), cut)


def combine(tests: TestResult, smoke: TestResult | None) -> TestResult:
    """One report for the run: the tests, then the smoke run. Passed only if both passed."""
    if smoke is None:
        return tests
    verdict = "PASSED" if smoke.passed else "FAILED — the delivery does not install or start from scratch"
    output = (f"{tests.output}\n\n===== delivery smoke: $ {' '.join(smoke.command)} =====\n"
              f"exit={smoke.exit_code} {verdict} ({smoke.duration_s}s)\n{smoke.output}")
    return TestResult(tests.command, tests.passed and smoke.passed,
                      tests.exit_code if not tests.passed else (smoke.exit_code if not smoke.passed else 0),
                      output, round(tests.duration_s + smoke.duration_s, 2), tests.truncated or smoke.truncated)


def run_checks(worktree: Path | str, tests: TestResult, smoke_cmd: list[str] | None) -> TestResult:
    """The smoke run only follows passing tests: there is nothing to start when they fail."""
    if smoke_cmd is None or not tests.passed:
        return tests
    return combine(tests, run_smoke(worktree, smoke_cmd))


# --------------------------------------------------------------------------- "not executed" deliveries

_DOC = re.compile(r"\.(md|markdown|txt|rst|adoc)$", re.I)
_UNVERIFIED = re.compile(
    r"未(?:经)?(?:真实|实际)?(?:执行|运行|联调|验证|跑通|测试)(?:过)?(?:真实|实际)?(?:联调|环境|验证)?"
    r"|没有?(?:真实|实际)(?:执行|运行|联调|跑通)"
    r"|not\s+(?:been\s+)?(?:executed|run|tested|verified)\s+(?:on|in|against)\s+(?:a\s+|the\s+)?real"
    r"|\bNOT\s+EXECUTED\b|\bNOT\s+VERIFIED\b",
    re.I,
)
MAX_FLAGS = 20


def unverified_lines(diff_text: str) -> list[dict[str, str]]:
    """Lines a change adds to documentation that say the work was not run for real."""
    found: list[dict[str, str]] = []
    current = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
            continue
        if not line.startswith("+") or not current or not _DOC.search(current):
            continue
        text = line[1:].strip()
        if _UNVERIFIED.search(text):
            found.append({"file": current, "text": text[:300]})
            if len(found) >= MAX_FLAGS:
                break
    return found


# --------------------------------------------------------------------------- platform-wide lessons

# Generalised from an outside review of LocalCI Hub (Dec 2026). Platform-wide (project_id None), written
# once; the owner can switch any of them off on the "成效与经验" page and they stay off.
DELIVERY_LESSONS: list[tuple[str, str]] = [
    ("ops",
     "一键启动/安装脚本的第一步必须在目标环境从零跑通：先检查前置条件（如 W"
     "SL 里的 python3-venv、pip），缺了就自动安装或给出一条"
     "可复制的命令 —— 做法：加 doctor/bootstrap，并在 s"
     "cripts/smoke.sh 里从干净副本验证"),
    ("backend",
     "写好的辅助函数必须接到真正的调用路径上（例如自动获取注册令牌），不能让调"
     "用方走交互输入/root 这种在非交互环境必然失败的路 —— 做法：命令"
     "默认非交互；需要 root 时用 wsl -u root 等明确方式并在"
     "文档写清"),
    ("ops",
     "隔离与权限不能挡住目标的常规用法（例如 CI Runner 禁 Dock"
     "er、NoNewPrivileges 让 sudo 失效、工具缓存目录不"
     "可写） —— 做法：按用途给最小但够用的权限，并把取舍写进文档"),
    ("backend",
     "兼容性判断要看实际内容而不只看一个字段（例如迁移 Job 时要看 ste"
     "ps 里的 sudo/docker/apt-get，不只看 runs-o"
     "n） —— 做法：逐项检查真正会失败的点，并为每一类给出测试"),
    ("backend",
     "不要因为常见写法就一律要人工确认（例如 matrix 只变 python"
     "-version、runs-on 固定时完全可以自动处理） —— 做法："
     "只有真正无法确定的那部分才交给人"),
    ("backend",
     "一个单元里只有部分拿不准时，先处理能确定的部分，只把拿不准的那部分报告出"
     "来，不要整块放弃（例如一个 Job 拿不准就整个仓库不处理）"),
    ("general",
     "没在真实环境跑通就不算完成：交付文档里写着“未执行真实联调/NOT EX"
     "ECUTED”时要写清剩下哪一步、为什么、一条命令怎么补，其余能跑的都要"
     "先跑过并附证据"),
]
_SEED_KEY = "seeded_delivery_lessons_v1"


def seed_lessons(s: Session) -> int:
    """Write the delivery lessons once (marked in app_settings). Returns how many were added."""
    from app.models import AppSetting
    from app.services.learning import add_lesson

    if s.get(AppSetting, _SEED_KEY) is not None or not gate_on(s):
        return 0
    for category, text in DELIVERY_LESSONS:
        add_lesson(s, project_id=None, text=text, origin="manual", category=category)
    s.add(AppSetting(key=_SEED_KEY, value=True, updated_by="platform"))
    s.flush()
    return len(DELIVERY_LESSONS)
