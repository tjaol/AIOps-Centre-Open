"""Version 46: the platform installs a project's declared dependencies before its tests (ADR-135)."""

import subprocess

from app.config import get_settings
from app.services import testing


def _project(tmp_path):
    (tmp_path / "requirements.txt").write_text("# deps\nfakepkg>=1.0\n-r other.txt\n-e .\nhttp://x/y.whl\n\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="p"\ndependencies=["fakepkg>=1.0", "other[extra]==2"]\n')
    (tmp_path / "test_it.py").write_text("import fakepkg\n\ndef test_it():\n    assert fakepkg.VALUE == 42\n")
    return tmp_path


def test_requirements_are_read_from_both_files(tmp_path):
    assert testing.project_requirements(_project(tmp_path)) == ["fakepkg>=1.0", "other[extra]==2"]


def _fake_pip(monkeypatch, calls, ok=True):
    real = subprocess.run

    def run(args, *a, **kw):
        if "pip" in args:
            calls.append(args)
            assert "--only-binary=:all:" in args
            target = args[args.index("--target") + 1]
            if ok:
                import os
                os.makedirs(f"{target}/fakepkg", exist_ok=True)
                with open(f"{target}/fakepkg/__init__.py", "w") as f:
                    f.write("VALUE = 42\n")
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 1, "", "ERROR: No matching distribution found for fakepkg")
        return real(args, *a, **kw)

    monkeypatch.setattr(testing.subprocess, "run", run)


def test_missing_package_is_installed_and_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "test_install_dependencies", True)
    calls: list = []
    _fake_pip(monkeypatch, calls)
    (tmp_path / "wt").mkdir()
    project = _project(tmp_path / "wt")
    r1 = testing.run_tests(project, None)
    assert r1.passed, r1.output
    assert "[dependencies: installed 2" in r1.output
    r2 = testing.run_tests(project, None)
    assert r2.passed and "cached" in r2.output and len(calls) == 1


def test_a_failed_install_is_reported_and_tests_still_run(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "test_install_dependencies", True)
    _fake_pip(monkeypatch, [], ok=False)
    (tmp_path / "wt").mkdir()
    r = testing.run_tests(_project(tmp_path / "wt"), None)
    assert not r.passed and "install failed" in r.output and "No matching distribution" in r.output


def test_switched_off_nothing_is_installed(tmp_path, monkeypatch):
    calls: list = []
    _fake_pip(monkeypatch, calls)
    (tmp_path / "wt").mkdir()
    testing.run_tests(_project(tmp_path / "wt"), None)
    assert calls == []
