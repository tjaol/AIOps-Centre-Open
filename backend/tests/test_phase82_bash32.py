"""ADR-207: shell scripts also run on the Mac, whose /bin/bash is 3.2. Task #44 (Dec 14) ran CI on the Mac and
stopped with "unbound variable" on an empty array under set -u, a second bash 3.2 error after PR 118's
"$NAME followed by Chinese text". scripts/bash32-lint.py finds this whole class statically (CI runs it in the
scripts step); with AIOPS_BASH32=<path to a bash 3.2> the rule itself is checked against the real shell."""

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

from app.adapters.prompts import MAC_BASH_NOTE, operator_prompt

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("bash32_lint", ROOT / "scripts" / "bash32-lint.py")
assert _spec and _spec.loader
lint = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lint)

# Each breaks bash 3.2 (empty array under set -u / bash 4 feature) and must be flagged.
BAD = [
    'set -u; a=(); for x in "${a[@]}"; do :; done',
    'set -u; a=(); echo "${a[*]}"',
    'set -u; p=(); "${p[@]}" true',
    'set -u; f() { local p=(); echo "${p[@]}"; }; f',
    'declare -A m',
    'mapfile -t lines < /dev/null',
    'x=AB; echo "${x,,}"',
]
# The same things written so bash 3.2 runs them.
GOOD = [
    'set -u; a=(); for x in ${a[@]+"${a[@]}"}; do exit 1; done; echo ok',
    'set -u; a=(); echo "${a[*]-}"',
    'set -u; p=(); ${p[@]+"${p[@]}"} true',
    'set -u; f() { local p=(); echo ${p[@]+"${p[@]}"}; }; f',
    'set -u; a=(); [ "${#a[@]}" -eq 0 ]',
    'set -u; a=("x y" z); n=0; for v in ${a[@]+"${a[@]}"}; do n=$((n+1)); done; [ "$n" = 2 ]',
    'set -u; echo "$# ${*:-}"; for x in "$@"; do :; done',
    "echo '${a[@]}'  # a quoted string, not an expansion",
]


def test_every_script_in_the_repo_runs_on_bash_32():
    files = lint.tracked_scripts()
    assert any(f.name == "ci.sh" for f in files) and any(f.suffix == ".command" for f in files)
    problems = {f"{f.relative_to(ROOT)}:{n}: {why}" for f in files for n, why in lint.check_text(f.read_text("utf-8"))}
    assert not problems, "\n".join(sorted(problems))


@pytest.mark.parametrize("code", BAD)
def test_lint_flags_what_bash_32_cannot_run(code):
    assert lint.check_text(code), code


@pytest.mark.parametrize("code", GOOD)
def test_lint_accepts_the_bash_32_way(code):
    assert not lint.check_text(code), lint.check_text(code)


def test_lint_flags_a_name_right_before_chinese_text():
    assert lint.check_text('echo "日志：$svc（最后 80 行）"')
    assert not lint.check_text('echo "日志：${svc}（最后 80 行）"')


def test_ci_runs_the_lint():
    assert "python3 scripts/bash32-lint.py" in (ROOT / "scripts/ci.sh").read_text("utf-8")
    assert "python3 scripts/bash32-lint.py" in (ROOT / ".github/workflows/ci.yml").read_text("utf-8")


def test_terminal_agents_on_a_mac_are_told_about_bash_32():
    mac = operator_prompt("x", {"machine": {"name": "Mac", "os": "macos"}})
    linux = operator_prompt("x", {"machine": {"name": "3090", "os": "linux"}})
    assert MAC_BASH_NOTE in mac and '${a[@]+"${a[@]}"}' in mac
    assert MAC_BASH_NOTE not in linux


BASH32 = os.environ.get("AIOPS_BASH32", "")
real = pytest.mark.skipif(not BASH32, reason="set AIOPS_BASH32 to a bash 3.2 binary to check against the real shell")


def _run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([BASH32, "-c", code], capture_output=True, text=True, timeout=20)


@real
def test_the_rule_matches_real_bash_32():
    assert "3.2" in _run("echo $BASH_VERSION").stdout
    for code in BAD[:4]:
        r = _run(code)
        assert r.returncode != 0 and "unbound variable" in r.stderr, code
    for code in GOOD:
        r = _run(code)
        assert r.returncode == 0, (code, r.stderr)


@real
def test_every_script_parses_on_real_bash_32():
    for f in lint.tracked_scripts():
        r = subprocess.run([BASH32, "-n", str(f)], capture_output=True, text=True, timeout=20)
        assert r.returncode == 0, (f, r.stderr)
