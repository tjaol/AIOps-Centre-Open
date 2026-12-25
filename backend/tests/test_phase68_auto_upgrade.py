"""ADR-186: automatic upgrade of the owner's install after a merge. The platform decides when (switch off by
default, nothing running, no local changes, a failed version is not retried); scripts/auto-upgrade.ps1 on the
PC pulls, rebuilds, and rolls back code and database when the new version does not come up."""

import json
import os
import shutil
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from app.db import session_scope
from app.models import AgentRun
from app.services import upgrade

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


def _token():
    with session_scope() as s:
        return upgrade.token(s)


def _ask(client, **body):
    base = {"host": "pc", "head": "a" * 40, "target": "b" * 40, "behind": 2, "dirty": False}
    r = client.post(f"{API}/upgrader/check", json={**base, **body},
                    headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_upgrader_token_only_opens_the_upgrader(client):
    tok = _token()
    assert client.post(f"{API}/upgrader/check", json={"head": "a", "target": "b"},
                       headers={"Authorization": "Bearer nope"}).status_code == 401
    # the admin token is not the upgrader's, and the upgrader's opens nothing else
    assert client.post(f"{API}/upgrader/check", json={"head": "a", "target": "b"}).status_code == 401
    assert client.get(f"{API}/tasks", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_off_by_default_then_waits_for_running_work(client, project):
    assert _ask(client) == {"go": False, "reason": "自动升级没打开（设置页可以打开）"}
    assert client.patch(f"{API}/settings", json={"auto_upgrade_enabled": True}).status_code == 200
    assert _ask(client, head="b" * 40)["reason"] == "已经是最新版本"
    assert "本地改动" in _ask(client, dirty=True)["reason"]
    assert _ask(client)["go"] is True

    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    with session_scope() as s:
        s.add(AgentRun(task_id=tid, attempt=1, agent_instance_id="claude-01", provider_id="claude_code",
                       role="developer", cycle=1, status="running"))
    answer = _ask(client, target="c" * 40)
    assert answer["go"] is False and "在运行" in answer["reason"]
    # busy for longer than the limit: go anyway (interrupted runs are retried like after a restart)
    with session_scope() as s:
        later = datetime.now(UTC) + timedelta(hours=upgrade.AUTO_UPGRADE_MAX_WAIT_HOURS, minutes=1)
        assert upgrade.check(s, host="pc", head="a" * 40, target="c" * 40, behind=1, dirty=False,
                             now=later)["go"] is True


def test_a_failed_version_is_not_tried_again_and_the_owner_is_told(client, monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.notify.send", lambda msg: sent.append(msg) or True)
    client.patch(f"{API}/settings", json={"auto_upgrade_enabled": True})
    assert _ask(client)["go"] is True
    r = client.post(f"{API}/upgrader/report", headers={"Authorization": f"Bearer {_token()}"},
                    json={"ok": False, "from_sha": "a" * 40, "to_sha": "b" * 40, "stage": "rebuild",
                          "message": "新版本重建或自检没通过（exit 1）", "rolled_back": True, "log": "boom"})
    assert r.status_code == 200
    assert sent[-1]["title"] == "平台自动升级失败" and "已退回" in sent[-1]["body"]
    assert "上次升级失败" in _ask(client)["reason"]
    assert _ask(client, target="d" * 40)["go"] is True      # a newer version is tried
    view = client.get(f"{API}/system/upgrade").json()
    assert view["enabled"] and view["online"] and view["history"][0]["ok"] is False
    client.post(f"{API}/upgrader/report", headers={"Authorization": f"Bearer {_token()}"},
                json={"ok": True, "from_sha": "a" * 40, "to_sha": "d" * 40, "duration_s": 95})
    assert sent[-1]["title"] == "平台已自动升级"
    assert client.get(f"{API}/system/upgrade").json()["head"] == "d" * 40


# ------------------------------------------------------------------ the PC program itself (needs pwsh)
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell (pwsh) is not installed")
def test_the_pc_program_rolls_back_a_version_that_does_not_come_up(tmp_path):
    def git(cwd, *a):
        subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=a", *a], cwd=cwd, check=True,
                       capture_output=True)

    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "git.exe").symlink_to(shutil.which("git"))
    (bin_ / "powershell.exe").write_text('#!/bin/sh\nexec pwsh "$@"\n')
    (bin_ / "powershell.exe").chmod(0o755)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    inst = tmp_path / "inst"
    git(tmp_path, "clone", "-q", "origin.git", "inst")
    git(inst, "checkout", "-q", "-B", "main")
    (inst / "scripts").mkdir()
    (inst / "projects").mkdir()
    (inst / "backups" / "auto").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "auto-upgrade.ps1", inst / "scripts")
    (inst / "scripts" / "rebuild.ps1").write_text(
        "param([switch]$SkipBackup)\nSet-Location (Join-Path $PSScriptRoot '..')\n"
        "if (-not $SkipBackup) { New-Item -ItemType File -Force 'backups/auto/db-x-pre-rebuild.dump' | Out-Null }\n"
        "$v = Get-Content version.txt\nAdd-Content ../steps.txt \"rebuild $v\"\nif ($v -eq 'bad') { exit 1 }\nexit 0\n")
    (inst / "scripts" / "restore-db.ps1").write_text(
        "param([string]$File, [switch]$Yes)\n"
        "Add-Content (Join-Path $PSScriptRoot '../../steps.txt') \"restore $File\"\n")
    (inst / "version.txt").write_text("good\n")
    (inst / ".gitignore").write_text("projects/\nbackups/\n.env\n")
    git(inst, "add", "-A")
    git(inst, "commit", "-qm", "v1")
    git(inst, "push", "-q", "origin", "main")
    dev = tmp_path / "dev"
    git(tmp_path, "clone", "-q", "-b", "main", "origin.git", "dev")
    (dev / "version.txt").write_text("bad\n")
    git(dev, "commit", "-qam", "v2")
    git(dev, "push", "-q", "origin", "main")

    got: dict[str, dict] = {}

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got[self.path.rsplit("/", 1)[-1]] = body
            out = json.dumps({"go": True, "reason": "没有任务在运行，开始升级"} if self.path.endswith("/check") else {})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out.encode())

        def do_GET(self):
            self.send_response(200)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (inst / ".env").write_text(f"WEB_PORT={server.server_port}\n")
        (inst / "projects" / ".aiops-upgrader.json").write_text('{"token": "t", "api": "/api/v1/upgrader"}')
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LOCALAPPDATA": str(tmp_path / "la"),
               "COMPUTERNAME": "pc"}
        r = subprocess.run(["pwsh", "-NoProfile", "-File", "scripts/auto-upgrade.ps1", "-Once"], cwd=inst, env=env,
                           capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert r.returncode == 1, r.stdout + r.stderr
    assert got["check"]["behind"] == 1 and got["check"]["dirty"] is False
    assert got["report"]["ok"] is False and got["report"]["rolled_back"] is True
    assert (inst / "version.txt").read_text().strip() == "good"          # code went back
    steps = (tmp_path / "steps.txt").read_text().split("\n")
    assert steps[:3] == ["rebuild bad", "rebuild good", "restore db-x-pre-rebuild.dump"]
