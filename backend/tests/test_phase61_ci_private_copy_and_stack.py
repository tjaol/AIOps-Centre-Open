"""ADR-169: CI never changes the folder it is run in (a private copy), and the full-stack drill (build, start,
Mock regression, failure drills) runs on the local CI, apart from the installed platform."""

import os
import subprocess
from pathlib import Path

from app.services import gitrepo, proof

ROOT = Path(__file__).resolve().parents[2]


def _git(cwd, *args):
    return subprocess.run(["git", *gitrepo.GIT_IDENTITY, *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


def _env():
    return {k: v for k, v in os.environ.items() if not k.startswith("AIOPS_")}


def _worktree(tmp_path):
    """A developer's worktree: committed CI files, an uncommitted new file, an ignored folder."""
    repo = tmp_path / "work"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "ci.sh").write_text(proof.CI_SH)
    # The test step leaves things behind (as npm / pip / builds do) and needs the uncommitted file.
    (repo / "scripts" / "test.sh").write_text(
        "test -f new_feature.py || { echo 'uncommitted file not copied'; exit 1; }\n"
        "[ \"${AIOPS_CI_PRIVATE:-}\" != 1 ] || test ! -e ignored/big.bin || { echo 'ignored file copied'; exit 1; }\n"
        "mkdir -p node_modules .venv && touch node_modules/x .venv/y made-by-ci.txt && echo tests ok\n")
    (repo / "scripts" / "smoke.sh").write_text("touch smoke-output.txt && echo smoke ok\n")
    (repo / ".gitignore").write_text("ignored/\n")
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "new_feature.py").write_text("print('wip')\n")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "big.bin").write_text("x")
    return repo


def test_project_ci_runs_in_a_private_copy_and_leaves_the_worktree_as_it_was(tmp_path):
    repo = _worktree(tmp_path)
    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
    r = subprocess.run(["bash", "scripts/ci.sh"], cwd=repo, capture_output=True, text=True, env=_env())
    assert r.returncode == 0, r.stdout + r.stderr
    assert "private copy" in r.stdout and "AIOPS-CI: tests=passed" in r.stdout and "AIOPS-CI: smoke=passed" in r.stdout
    after = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
    assert after == before   # no node_modules, .venv, made-by-ci.txt or smoke output appeared
    assert _git(repo, "status", "--porcelain") == "?? new_feature.py"
    leftover = [p for p in Path(os.environ.get("TMPDIR", "/tmp")).glob("aiops-ci-copy.*")
                if (p / "made-by-ci.txt").exists()]
    assert leftover == []   # the copy is removed afterwards


def test_project_ci_failure_still_fails_from_the_copy(tmp_path):
    repo = _worktree(tmp_path)
    (repo / "scripts" / "test.sh").write_text("echo broken; exit 1\n")
    r = subprocess.run(["bash", "scripts/ci.sh"], cwd=repo, capture_output=True, text=True, env=_env())
    assert r.returncode == 1 and "AIOPS-CI: tests=failed" in r.stdout


def test_in_the_agents_fresh_clone_it_runs_in_place(tmp_path):
    repo = _worktree(tmp_path)
    r = subprocess.run(["bash", "scripts/ci.sh"], cwd=repo, capture_output=True, text=True,
                       env={**_env(), "AIOPS_CI": "1"})
    assert r.returncode == 0 and "private copy" not in r.stdout and (repo / "made-by-ci.txt").exists()


def test_the_agents_fallback_steps_find_the_repository_from_outside(tmp_path):
    """A repository without its own scripts/ci.sh: the agent runs the platform's steps from a file outside it,
    with the clone as the current folder (this used to cd to the wrong folder)."""
    repo = _worktree(tmp_path)
    (repo / "scripts" / "ci.sh").unlink()
    outside = tmp_path / "agent"
    outside.mkdir()
    (outside / "ci.sh").write_text(proof.CI_SH)
    for env in (_env(), {**_env(), "AIOPS_CI": "1"}):
        r = subprocess.run(["bash", str(outside / "ci.sh")], cwd=repo, capture_output=True, text=True, env=env)
        assert r.returncode == 0 and "AIOPS-CI: smoke=passed" in r.stdout, r.stdout + r.stderr


def test_platform_ci_copies_itself_and_runs_the_stack_drill():
    text = (ROOT / "scripts" / "ci.sh").read_text(encoding="utf-8")
    assert "ls-files -z --cached --others --exclude-standard" in text and "AIOPS_CI_PRIVATE=1" in text
    assert "git -C \"$ROOT\" diff --exit-code" not in text   # a private copy has no .git
    assert "bash \"$ROOT/scripts/ci-stack.sh\"" in text and 'say "smoke=passed"' in text and "AIOPS_CI_STACK" in text
    for script in ("ci.sh", "ci-stack.sh"):
        subprocess.run(["bash", "-n", str(ROOT / "scripts" / script)], check=True)


def test_stack_drill_never_uses_the_installed_platforms_names():
    text = (ROOT / "scripts" / "ci-stack.sh").read_text(encoding="utf-8")
    # its own project, image, volumes; no published ports; no web / backup container
    assert 'COMPOSE_PROJECT_NAME="$ID"' in text and '$ID-backend:ci' in text and '"${ID}_$v"' in text
    assert "API_PORT=0 DB_PORT=0 WEB_PORT=0" in text and "aiops-ci-off" in text
    assert "aiops-centre_pgdata" not in text and "scripts/regression.sh" in text and "scripts/drill.sh" in text
    # the compose file still has exactly the volumes and services the override renames / switches off
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for name in ("aiops-centre_pgdata", "aiops-centre_workspaces", "aiops-centre_codex-home",
                 "aiops-centre_claude-home"):
        assert f"name: {name}" in compose
    for svc in ("  db:", "  api:", "  worker:", "  db-backup:", "  web:"):
        assert f"\n{svc}\n" in compose


def test_stack_drill_refuses_to_run_in_a_normal_folder(tmp_path):
    """It writes .env: never in an install folder or a worktree, only in CI's private copy."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ci-stack.sh").write_text((ROOT / "scripts" / "ci-stack.sh").read_text(encoding="utf-8"))
    (tmp_path / ".env").write_text("ADMIN_TOKEN=mine\n")
    r = subprocess.run(["bash", "scripts/ci-stack.sh"], cwd=tmp_path, capture_output=True, text=True, env=_env())
    assert r.returncode == 2 and "private copy" in r.stderr
    assert (tmp_path / ".env").read_text() == "ADMIN_TOKEN=mine\n"


# --------------------------------------------------------------------------- ADR-172: parts side by side


def _ci_with_fake_parts(tmp_path):
    """The platform's scripts/ci.sh in a throwaway folder, with each part replaced by `sleep; exit` read from
    FAKE_<PART>="<exit code> <seconds>", and a docker that answers yes: the order, the verdict lines and the exit
    code of the real orchestration, without Postgres, node or a stack."""
    repo = tmp_path / "ci"
    (repo / "scripts").mkdir(parents=True)
    text = (ROOT / "scripts" / "ci.sh").read_text(encoding="utf-8")
    for part, call in (("backend", "part_backend; exit 0"), ("frontend", "part_frontend; exit 0"),
                       ("stack", 'exec bash "$ROOT/scripts/ci-stack.sh"')):
        line = f"  {part}) {call} ;;"
        assert line in text, line
        fake = (f'  {part}) set -- ${{FAKE_{part.upper()}:-0 0}}; echo "{part} says hello"; sleep "$2"; '
                f'echo "{part} done"; exit "$1" ;;')
        text = text.replace(line, fake)
    (repo / "scripts" / "ci.sh").write_text(text, encoding="utf-8")
    (repo / "scripts" / "work-brief.py").write_text("import sys\nsys.exit(0)\n")
    (repo / "scripts" / "bash32-lint.py").write_text("import sys\nsys.exit(0)\n")   # ADR-207
    (repo / "x.command").write_text("true\n")
    (repo / ".env.example").write_text("ADMIN_TOKEN=x\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "docker").chmod(0o755)

    def run(**fake):
        env = _env() | {"AIOPS_CI": "1", "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                         "XDG_CACHE_HOME": str(tmp_path / "cache")}
        env |= {f"FAKE_{k.upper()}": v for k, v in fake.items() if k in ("backend", "frontend", "stack")}
        if fake.get("stack_off"):
            env["AIOPS_CI_STACK"] = "0"
        if fake.get("parallel_off"):
            env["AIOPS_CI_PARALLEL"] = "0"
        return subprocess.run(["bash", "scripts/ci.sh"], cwd=repo, capture_output=True, text=True, env=env,
                              timeout=60)
    return run


def test_ci_parts_run_at_the_same_time_and_print_their_logs_in_order(tmp_path):
    import time

    run = _ci_with_fake_parts(tmp_path)
    t0 = time.monotonic()
    r = run(backend="0 2", frontend="0 2", stack="0 2")
    took = time.monotonic() - t0
    assert r.returncode == 0, r.stdout + r.stderr
    assert took < 5.5, f"the three 2-second parts took {took:.1f}s: not side by side"
    out = r.stdout
    # whole logs, one after the other, then the verdict lines the platform reads, last
    order = [out.index(s) for s in ("backend says hello", "backend done", "frontend says hello", "frontend done",
                                    "stack says hello", "stack done", "AIOPS-CI: tests=passed",
                                    "AIOPS-CI: smoke=passed")]
    assert order == sorted(order), out
    assert out.rstrip().endswith("AIOPS-CI: smoke=passed")


def test_ci_parts_verdicts_and_exit_codes(tmp_path):
    run = _ci_with_fake_parts(tmp_path)
    r = run(backend="1 0")                       # red code; the stack still ran and passed
    assert r.returncode == 1 and "AIOPS-CI: tests=failed" in r.stdout and "AIOPS-CI: smoke=passed" in r.stdout
    r = run(stack="1 0")
    assert r.returncode == 1 and "AIOPS-CI: tests=passed" in r.stdout and "AIOPS-CI: smoke=failed" in r.stdout
    r = run(stack="2 0")                         # the stack could not start here: environment, not code
    assert r.returncode == 2 and "AIOPS-CI: tests=passed" in r.stdout and "smoke=" not in r.stdout
    r = run(frontend="2 0", stack="1 0")         # red code wins over a machine problem
    assert r.returncode == 1 and "AIOPS-CI: tests=failed" in r.stdout
    r = run(stack_off=True)
    assert r.returncode == 0 and "AIOPS-CI: smoke=skipped" in r.stdout and "stack says hello" not in r.stdout


def test_ci_parts_one_by_one_when_asked(tmp_path):
    run = _ci_with_fake_parts(tmp_path)
    r = run(parallel_off=True, backend="1 0")
    assert r.returncode == 1 and "one after another" in r.stdout and "AIOPS-CI: smoke=passed" in r.stdout, r.stdout


def test_backend_venv_is_kept_outside_the_clone_and_never_written_by_a_run():
    text = (ROOT / "scripts" / "ci.sh").read_text(encoding="utf-8")
    assert '"$CACHE/aiops-ci-venv"' in text and "requirements.lock" in text and "flock 9" in text
    assert "pip install -q --no-deps -e ." not in text   # an editable install would point the shared venv at a clone
    assert "python3 -m venv .ci-venv" not in text


def test_stopping_ci_stops_every_part_and_what_runs_under_it(tmp_path):
    """The agent's timeout or Ctrl+C stops ci.sh: no part may go on running (pytest workers did, once)."""
    import signal
    import time

    run = _ci_with_fake_parts(tmp_path)
    assert run is not None
    env = _env() | {"AIOPS_CI": "1", "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                    "XDG_CACHE_HOME": str(tmp_path / "cache"),
                    "FAKE_BACKEND": "0 37.25", "FAKE_FRONTEND": "0 37.25", "FAKE_STACK": "0 37.25"}
    proc = subprocess.Popen(["bash", "scripts/ci.sh"], cwd=tmp_path / "ci", env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)

    def sleepers():
        return subprocess.run(["pgrep", "-f", "sleep 37.25"], capture_output=True, text=True).stdout.split()

    deadline = time.monotonic() + 20
    while len(sleepers()) < 3 and time.monotonic() < deadline:
        time.sleep(0.2)
    assert len(sleepers()) == 3
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=20)
    assert proc.returncode != 0
    time.sleep(0.5)
    assert sleepers() == []


def test_migrations_take_a_database_url_with_a_percent_sign(monkeypatch):
    """ADR-172: CI's tests reach Postgres through a socket folder, ?host=%2Ftmp%2F...; alembic's config is a
    ConfigParser, which read the % as interpolation and failed before any test ran."""
    from alembic import command
    from alembic.config import Config

    from app.config import get_settings

    url = get_settings().database_url
    with_percent = url + ("&" if "?" in url else "?") + "application_name=ci%20test"
    monkeypatch.setattr(get_settings(), "database_url", with_percent)
    cfg = Config(str(ROOT / "backend" / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    command.current(cfg)   # raised ValueError: invalid interpolation syntax


def test_a_second_run_on_the_machine_goes_one_by_one(tmp_path):
    """The agent's two slots: only one run at a time runs its parts side by side (two loaded the machine to 39)."""
    import fcntl

    run = _ci_with_fake_parts(tmp_path)
    (tmp_path / "cache").mkdir(exist_ok=True)
    with open(tmp_path / "cache" / "aiops-ci-parallel.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = run()
    assert r.returncode == 0 and "this one runs them one after another" in r.stdout, r.stdout
    r = run()   # the other run is done: side by side again
    assert r.returncode == 0 and "at the same time" in r.stdout, r.stdout


def _flat_layout_repo(tmp_path, pyproject: str):
    """Two top-level packages and a pyproject.toml: `pip install -e .` fails with setuptools' flat-layout
    "multiple top-level packages" error (the owner's PC, Dec 11). A fake python3 on PATH plays venv and pip
    (editable installs fail, others succeed) and runs the real pytest, so no network is needed."""
    repo = tmp_path / "flat"
    for pkg in ("app", "tools"):
        (repo / pkg).mkdir(parents=True)
        (repo / pkg / "__init__.py").write_text("VALUE = 1\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("from app import VALUE\n\ndef test_value():\n    assert VALUE == 1\n")
    (repo / "pyproject.toml").write_text(pyproject)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "smoke.sh").write_text("echo smoke ok\n")
    fake = tmp_path / "fakebin"
    fake.mkdir()
    real = subprocess.run(["bash", "-c", "command -v python3"], capture_output=True, text=True).stdout.strip()
    import sys
    (fake / "python3").write_text(
        "#!/bin/bash\n"
        "if [ \"$1 $2\" = '-m venv' ]; then mkdir -p \"$3/bin\" && cp \"$0\" \"$3/bin/python\" && exit 0; fi\n"
        "if [ \"$1 $2\" = '-m pip' ]; then case \" $* \" in\n"
        "  *' -e '*) echo 'error: Multiple top-level packages' >&2; exit 1;;\n"
        "esac; exit 0; fi\n"
        "if [ \"$1 $2\" = '-m pytest' ]; then shift 2\n"
        f"  exec {sys.executable} -m pytest -p no:cacheprovider \"$@\"; fi\n"
        f"exec {real} \"$@\"\n")
    (fake / "python3").chmod(0o755)
    env = {**_env(), "AIOPS_CI": "1", "PATH": f"{fake}:{os.environ['PATH']}", "PYTHONPATH": ""}
    return repo, env


def test_pyproject_with_only_tool_settings_is_not_installed_tests_run_from_source(tmp_path):
    repo, env = _flat_layout_repo(tmp_path, "[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
    (repo / "ci.sh").write_text(proof.CI_SH)
    r = subprocess.run(["bash", "ci.sh"], cwd=repo, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no [project] table" in r.stdout and "AIOPS-CI: tests=passed" in r.stdout


def test_a_declared_package_that_does_not_install_is_a_real_failure_with_a_hint(tmp_path):
    repo, env = _flat_layout_repo(tmp_path, "[project]\nname = 'flat'\nversion = '0.1'\n")
    (repo / "ci.sh").write_text(proof.CI_SH)
    r = subprocess.run(["bash", "ci.sh"], cwd=repo, capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "AIOPS-CI: tests=failed" in r.stdout
    assert "Fix the packaging" in r.stderr
