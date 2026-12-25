"""scripts/npm-audit.sh: CI's npm audit tries again only when npm's audit service did not answer (lessons 10i).

Main's frontend went red on 2026-12-15 (run 49543397739): npm's audit service answered 400 for a lockfile that
passed six minutes later. A real finding must still fail at once.
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "npm-audit.sh"
SHELL = os.environ.get("AIOPS_BASH32") or "bash"   # the Mac's bash 3.2 when given (lessons 10h)

NO_ANSWER = ("npm warn audit 400 Bad Request - POST https://registry.npmjs.org/-/npm/v1/security/audits/quick - "
             "Bad Request\nnpm error audit endpoint returned an error")
FINDING = "# npm audit report\n\nexample  <=1.0.0\nSeverity: high\n\n1 high severity vulnerability"
FAKE_NPM = """#!/bin/sh
n=$(cat "$FAKE/calls" 2>/dev/null || echo 0)
echo $((n + 1)) > "$FAKE/calls"
echo "$*" >> "$FAKE/args"
cat "$FAKE/out$n"
exit "$(cat "$FAKE/rc$n")"
"""


def _audit(tmp_path: Path, answers: list[tuple[int, str]]) -> tuple[subprocess.CompletedProcess, int, str]:
    """Run the script with a fake npm that gives these (exit code, output) answers in turn."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for i, (rc, out) in enumerate(answers):
        (tmp_path / f"out{i}").write_text(out)
        (tmp_path / f"rc{i}").write_text(str(rc))
    npm = bin_dir / "npm"
    npm.write_text(FAKE_NPM)
    npm.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE": str(tmp_path),
           "AIOPS_AUDIT_DELAYS": "0 0"}
    run = subprocess.run([SHELL, str(SCRIPT), "--omit=dev", "--audit-level=high"], env=env,
                         capture_output=True, text=True, timeout=60)
    return run, int((tmp_path / "calls").read_text()), (tmp_path / "args").read_text()


def test_an_audit_service_that_did_not_answer_is_asked_again(tmp_path):
    run, calls, args = _audit(tmp_path, [(1, NO_ANSWER), (0, "found 0 vulnerabilities")])
    assert run.returncode == 0 and calls == 2, run.stdout + run.stderr
    assert "did not answer (try 1)" in run.stderr
    assert args.splitlines() == ["audit --omit=dev --audit-level=high"] * 2


def test_a_finding_fails_at_once(tmp_path):
    run, calls, _ = _audit(tmp_path, [(1, FINDING), (0, "found 0 vulnerabilities")])
    assert run.returncode == 1 and calls == 1
    assert "1 high severity vulnerability" in run.stdout


def test_a_service_that_keeps_not_answering_fails_after_three_tries(tmp_path):
    run, calls, _ = _audit(tmp_path, [(1, NO_ANSWER)] * 4)
    assert run.returncode == 1 and calls == 3
    assert "still did not answer after 3 tries" in run.stderr


def test_ci_runs_the_audit_through_the_script():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "run: bash ../scripts/npm-audit.sh --omit=dev --audit-level=high" in ci
    assert "run: npm audit " not in ci
