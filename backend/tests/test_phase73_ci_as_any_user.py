"""Version 73: bash scripts/ci.sh passes when a person runs it by hand as their own user, not only as the local
CI agent or a LocalCI runner (ADR-195): caches and temp folders do not collide between users, and the test
sandbox neither hides the interpreter in $HOME nor trips over a missing folder outside /tmp."""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.services import testing

ROOT = Path(__file__).resolve().parents[2]


def test_quick_checks_do_not_share_cache_folders_between_users(tmp_path):
    # Another user's ruff / mypy caches under the shared temp folder (on the PC: /tmp/aiops-ruff and
    # /tmp/aiops-mypy, owned by ci-runner-03). Plain files here, so they are unusable even for root.
    (tmp_path / "aiops-ruff").write_text("another user's\n")
    (tmp_path / "aiops-mypy").write_text("another user's\n")
    # CI has just type-checked the same files: start from that cache instead of from nothing (ADR-260). mypy still
    # compares every file with it, and without one (or with an old one) it checks everything itself.
    if (ROOT / "backend" / ".mypy_cache").is_dir():
        shutil.copytree(ROOT / "backend" / ".mypy_cache", tmp_path / f"aiops-quick-check-{os.getuid()}" / "mypy")
    r = subprocess.run(["bash", "scripts/quick-check.sh"], cwd=ROOT, capture_output=True, text=True, timeout=600,
                       env={"PATH": "/usr/bin:/bin", "PYTHON": sys.executable, "HOME": str(tmp_path),
                            "TMPDIR": str(tmp_path)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "quick checks passed" in r.stdout
    mine = [p.name for p in tmp_path.iterdir() if p.is_dir()]
    assert mine == [f"aiops-quick-check-{os.getuid()}"]


def _venv(prefix: str) -> SimpleNamespace:
    return SimpleNamespace(prefix=prefix, base_prefix="/usr", executable=f"{prefix}/bin/python")


def test_sandbox_keeps_an_interpreter_in_home_visible(monkeypatch):
    # bash scripts/ci.sh as a person: the venv is ~/.cache/aiops-ci-venv/<key>, and the sandbox hides $HOME.
    home = "/usr/share"   # exists everywhere, outside /tmp
    monkeypatch.setenv("HOME", home)
    monkeypatch.setattr(testing, "sys", _venv(f"{home}/aiops-ci-venv/0123"))
    args = testing._bwrap_args("/tmp/wt")
    hide, keep = args.index("--tmpfs", args.index("/tmp") + 1), args.index(f"{home}/aiops-ci-venv/0123")
    assert args[hide + 1] == home and args[keep - 1] == "--ro-bind" and hide < keep


def test_sandbox_never_shows_a_hidden_folder_itself(monkeypatch):
    monkeypatch.setenv("HOME", "/usr/share")
    monkeypatch.setattr(testing, "sys", _venv("/usr/share"))   # an interpreter whose prefix is $HOME itself
    assert "--ro-bind" not in testing._bwrap_args("/tmp/wt")[3:]   # only the read-only root at the start


def test_sandbox_skips_folders_that_do_not_exist(monkeypatch):
    # TMPDIR=/var/tmp/...: WORKSPACE_ROOT is outside /tmp, and the tests remove it before each test.
    missing = f"/nonexistent-aiops-{uuid.uuid4().hex}"
    monkeypatch.setattr(get_settings(), "workspace_root", missing)
    monkeypatch.setattr(get_settings(), "local_projects_root", missing + "-local")
    monkeypatch.setenv("HOME", missing + "-home")
    args = testing._bwrap_args("/tmp/wt")
    assert not [a for a in args if a.startswith(missing)]
    assert args.count("--tmpfs") == 1   # /tmp only


def test_sandboxed_tests_run_with_the_interpreter_hidden_and_workspace_missing(tmp_path, monkeypatch):
    if not testing.sandbox_works():
        pytest.skip("bubblewrap not usable here")
    if sys.prefix == sys.base_prefix or Path(sys.prefix).parent == Path("/"):
        pytest.skip("needs a venv (bash scripts/ci.sh always has one)")
    # The folder holding the venv plays $HOME: hidden by the sandbox, as ~/.cache is when a person runs ci.sh.
    monkeypatch.setenv("HOME", str(Path(sys.prefix).parent))
    monkeypatch.setattr(get_settings(), "workspace_root", f"/nonexistent-aiops-{uuid.uuid4().hex}")
    wt = tmp_path / "wt"
    (wt / "tests").mkdir(parents=True)
    (wt / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    result = testing.run_tests(wt, None)
    assert result.passed, result.output
    assert "[sandbox: bubblewrap" in result.output
