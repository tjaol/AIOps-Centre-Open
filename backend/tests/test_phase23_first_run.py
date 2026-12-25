"""Version 23: ./scripts/first-run.sh (ADR-049). The full happy path runs in CI's stack job against the real
containers; here the early failure paths run with fake commands on PATH, so no Docker is needed."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/first-run.sh"


def _fake(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def _run(tmp_path: Path, fakes: dict[str, str], *args: str) -> tuple[int, str, Path]:
    """Run a copy of the repo's scripts in tmp_path with only the given fake commands plus coreutils."""
    work = tmp_path / "repo"
    shutil.copytree(REPO / "scripts", work / "scripts")
    (work / ".env").write_text("ADMIN_TOKEN=secret-token-should-never-be-logged\nWEB_PORT=8080\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tools = ("bash", "sh", "sed", "grep", "cut", "tail", "tee", "date", "mkdir", "awk", "df", "tr", "cat", "dirname")
    for tool in tools:
        found = shutil.which(tool)
        if found:
            os.symlink(found, bin_dir / tool)
    for name, body in fakes.items():
        _fake(bin_dir, name, body)
    r = subprocess.run(["bash", SCRIPT, *args], cwd=work, capture_output=True, text=True, timeout=60,
                       env={"PATH": str(bin_dir), "HOME": str(tmp_path), "LANG": "C.UTF-8"})
    return r.returncode, r.stdout + r.stderr, work


def test_script_is_executable_and_parses():
    path = REPO / SCRIPT
    assert path.stat().st_mode & stat.S_IXUSR
    subprocess.run(["bash", "-n", str(path)], check=True)
    text = path.read_text()
    for step in ("./scripts/start.sh", "./scripts/doctor.sh", "./scripts/regression.sh",
                 "./scripts/smoke-real-agents.sh"):
        assert step in text and (REPO / step).exists()


@pytest.mark.parametrize("fakes, reason", [
    ({}, "没有 docker 命令"),
    ({"docker": "exit 1"}, "Docker 没在运行"),
    ({"docker": 'case "$1" in compose) [ "$2" = version ] && exit 1;; esac; exit 0'}, "docker compose v2"),
    ({"docker": "exit 0", "curl": "exit 7", "lsof": 'echo "COMMAND PID"; echo "nginx 4242"; exit 0'},
     "8080 端口被别的程序占用：nginx (pid 4242)"),
])
def test_stops_with_chinese_reason_and_next_step(tmp_path, fakes, reason):
    code, out, work = _run(tmp_path, fakes, "--no-smoke")
    assert code == 1
    assert "第 1 步（环境） 失败" in out and reason in out and "下一步" in out
    logs = list((work / "logs").glob("first-run-*.log"))
    assert len(logs) == 1 and reason in logs[0].read_text()
    assert "secret-token" not in logs[0].read_text()


def test_unknown_argument_is_refused(tmp_path):
    code, out, _ = _run(tmp_path, {}, "--frobnicate")
    assert code == 2 and "不认识的参数" in out


def test_docs_point_newcomers_at_first_run():
    readme = (REPO / "README.md").read_text()
    real = (REPO / "docs" / "real-agents.md").read_text()
    assert "./scripts/first-run.sh" in readme.split("### 跑一遍演示")[0]
    assert "./scripts/first-run.sh --smoke" in readme and "./scripts/first-run.sh --smoke" in real
    assert "logs/" in (REPO / ".gitignore").read_text().split()
