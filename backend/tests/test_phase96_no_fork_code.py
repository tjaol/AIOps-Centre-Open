"""ADR-239: the platform runs no Python in a fork of itself. The worker has other threads (heartbeat, API); a lock
one of them holds at the moment of the fork stays locked in the child, and subprocess waits for that child without
a timeout, so the task stayed "running" for ever."""

import ast
import os
import sys
import time
from pathlib import Path

from app.config import get_settings
from app.services import delivery, testing

_slow_fork = False


def _after_fork() -> None:   # stands in for a lock that was held at the fork; bounded, so a regression only fails
    if _slow_fork:
        time.sleep(20)


os.register_at_fork(after_in_child=_after_fork)

SHOW = "import resource as r; print([r.getrlimit(k)[0] for k in (r.RLIMIT_AS, r.RLIMIT_CPU, r.RLIMIT_FSIZE)])"


def test_tests_start_even_when_a_fork_of_the_worker_would_hang(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "_slow_fork", True)
    t0 = time.monotonic()
    result = testing.run_tests(tmp_path, [sys.executable, "-c", "print('ran')"])
    assert result.passed and "ran" in result.output
    assert time.monotonic() - t0 < 15


def test_the_limits_still_apply_to_tests_and_smoke(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "test_sandbox", "off")
    monkeypatch.setattr(s, "test_memory_mb", 700)
    monkeypatch.setattr(s, "test_max_file_mb", 5)
    mb = 1024 * 1024
    out = testing.run_tests(tmp_path, [sys.executable, "-c", SHOW]).output
    assert str([700 * mb, s.test_timeout_seconds + 30, 5 * mb]) in out
    monkeypatch.setattr(delivery, "_clean_copy", lambda wt: _made(tmp_path / "copy"))
    out = delivery.run_smoke(tmp_path, [sys.executable, "-c", SHOW]).output
    assert str([700 * mb, s.smoke_timeout_seconds + 60, 5 * mb]) in out


def _made(path: Path) -> Path:
    path.mkdir()
    return path


def test_a_missing_test_command_is_a_failure_that_names_it(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "test_sandbox", "off")
    result = testing.run_tests(tmp_path, ["no-such-command-here"])
    assert not result.passed and result.exit_code == 127 and "command not found" in result.output


def test_no_preexec_fn_anywhere_in_the_platform():
    app = Path(testing.__file__).resolve().parents[1]
    for path in app.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            assert not (isinstance(node, ast.keyword) and node.arg == "preexec_fn"), f"{path}:{node.value.lineno}"
