"""ADR-206: safe rebuild. The platform waits for a quiet moment (drain: nothing new starts, running work finishes,
a banner says so), then scripts/safe-rebuild.ps1 backs up, builds while the old version serves, swaps, checks
the new version and goes back to the previous images (and database, only when a migration ran) if it fails."""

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
from app.models import (
    AgentRun,
    AppSetting,
    Conversation,
    ConversationMessage,
    Job,
    Machine,
    MachineBooking,
    TerminalSession,
)
from app.services import conversations as conv_svc
from app.services import drain, upgrade
from app.workers import queue
from tests.conftest import jobs_due

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


def _tok():
    with session_scope() as s:
        return upgrade.token(s)


def _drain(client, **body):
    r = client.post(f"{API}/upgrader/drain", json=body, headers={"Authorization": f"Bearer {_tok()}"})
    assert r.status_code == 200, r.text
    return r.json()


def _task(client, project, title="t"):
    return client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title}).json()["id"]


def test_only_the_upgrader_token_drives_the_drain(client):
    _tok()
    for path in ("/upgrader/drain", "/upgrader/selfcheck", "/upgrader/rebuild-report"):
        assert client.post(f"{API}{path}", json={"ok": True}).status_code == 401   # the admin token is not it
        assert client.post(f"{API}{path}", json={"ok": True},
                           headers={"Authorization": "Bearer nope"}).status_code == 401


def test_nothing_new_starts_while_draining_and_it_starts_after(client, project):
    tid = _task(client, project)
    with session_scope() as s:
        queue.enqueue(s, kind="develop", task_id=tid, dedupe_key="d1", payload={})
        jobs_due(s)
    assert _drain(client, minutes=15)["active"] is True
    with session_scope() as s:
        assert queue.claim(s, "w") is None                     # the job waits
    banner = client.get(f"{API}/system/drain").json()
    assert banner["active"] and banner["queued_jobs"] == 1 and banner["stage"] == "waiting"
    _drain(client, on=False)
    with session_scope() as s:
        assert queue.claim(s, "w") is not None                 # and starts once the drain ends


def test_running_work_is_listed_and_quiet_when_it_is_done(client, project):
    tid = _task(client, project, "修登录页")
    with session_scope() as s:
        s.add(Job(kind="develop", task_id=tid, dedupe_key="x", payload={}, status="running"))
        s.add(AgentRun(task_id=tid, attempt=1, agent_instance_id="claude-01", provider_id="claude_code",
                       role="developer", cycle=1, status="running"))
        conv = Conversation(title="3090 跑什么模型", kind="brainstorm")
        s.add(conv)
        s.flush()
        s.add(ConversationMessage(conversation_id=conv.id, author="agent", kind="answer", status="running"))
        m = Machine(name="gpu-server")
        s.add(m)
        s.flush()
        now = datetime.now(UTC)
        s.add(MachineBooking(machine_id=m.id, who="小王", start_at=now - timedelta(hours=1),
                             end_at=now + timedelta(hours=1), source="share"))
        s.add(TerminalSession(machine_id=m.id, machine_name="gpu-server", status="open",
                              agent={"state": "running", "goal": "装 llama.cpp"}))
    texts = [w["text"] for w in _drain(client)["waiting"]]
    assert texts[0] == f"任务 #{tid}「修登录页」正在开发"
    assert "头脑风暴「3090 跑什么模型」正在发言" in texts
    assert "终端「gpu-server」里 Agent 在做：装 llama.cpp" in texts
    assert any(t.startswith("「gpu-server」现在是 小王 的预约时间") for t in texts)
    with session_scope() as s:
        for j in s.query(Job):
            j.status = "done"
        for msg in s.query(ConversationMessage):
            msg.status = "done"
        for t in s.query(TerminalSession):
            t.status = "closed"
        for b in s.query(MachineBooking):
            b.end_at = datetime.now(UTC) - timedelta(minutes=1)
    assert _drain(client, renew=True)["quiet"] is True


def test_answers_wait_but_an_agent_already_working_in_a_terminal_finishes(client):
    with session_scope() as s:
        ask = Conversation(title="问一下", kind="question")
        term = Conversation(title="终端 · gpu-server", kind="terminal")
        s.add_all([ask, term])
        s.flush()
        s.add(TerminalSession(machine_name="gpu-server", status="open", conversation_id=term.id,
                              agent={"state": "running"}))
        s.add(ConversationMessage(conversation_id=ask.id, author="agent", kind="answer", status="pending"))
        s.add(ConversationMessage(conversation_id=term.id, author="agent", role="operator", kind="step",
                                  status="pending"))
        ids = {c: m for c, m in s.query(ConversationMessage.conversation_id, ConversationMessage.id)}
        ask_id, term_id = ask.id, term.id
    _drain(client)
    with session_scope() as s:
        assert conv_svc.claim_next(s) == ids[term_id]          # the terminal's next step goes on
    with session_scope() as s:
        assert conv_svc.claim_next(s) is None                   # the new answer waits
    _drain(client, on=False)
    with session_scope() as s:
        assert conv_svc.claim_next(s) == ids[ask_id]


def test_a_drain_ends_by_itself_and_the_owner_can_end_it(client):
    _drain(client, minutes=1)
    with session_scope() as s:
        assert drain.active(s) is True
        assert drain.active(s, now=datetime.now(UTC) + timedelta(minutes=2)) is False   # script died: it expires
    r = client.post(f"{API}/system/drain/stop")
    assert r.status_code == 200 and r.json()["active"] is False
    # the script only renews: it sees the owner's 取消等待 and gives up instead of starting it again
    assert _drain(client, renew=True)["active"] is False


def test_starting_an_agent_in_a_terminal_waits_for_the_rebuild(client, monkeypatch):
    from app.services.terminal_hub import Live, hub

    with session_scope() as s:
        row = TerminalSession(machine_name="gpu-server", status="open")
        s.add(row)
        s.flush()
        sid = row.id
    monkeypatch.setitem(hub.lives, sid, Live(sid=sid, machine_id=0, connection="ssh"))
    _drain(client)
    r = client.post(f"{API}/terminals/{sid}/agent", json={"goal": "看看显卡"})
    assert r.status_code == 409 and "安全重建" in r.json()["detail"]


def test_selfcheck_and_report(client, monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.notify.send", lambda msg: sent.append(msg) or True)
    h = {"Authorization": f"Bearer {_tok()}"}
    swapped = datetime.now(UTC)
    since = swapped.isoformat()
    r = client.post(f"{API}/upgrader/selfcheck", json={"since": since}, headers=h).json()
    by = {c["key"]: c for c in r["checks"]}
    assert by["migrations"]["ok"] and by["routes"]["ok"]
    assert by["worker"]["ok"] is False and r["ok"] is False    # no worker has reported since the swap
    with session_scope() as s:
        seen = (swapped + timedelta(seconds=5)).isoformat()
        s.add(AppSetting(key="worker_seen:new:1", value=seen, updated_by="worker"))
    assert client.post(f"{API}/upgrader/selfcheck", json={"since": since}, headers=h).json()["ok"] is True

    client.post(f"{API}/upgrader/rebuild-report", headers=h,
                json={"ok": False, "stage": "check", "message": "新版本自查没通过：还没有 worker 报到",
                      "rolled_back": True, "db_restored": True, "downtime_s": 40})
    assert sent[-1]["title"] == "安全重建失败" and "数据库也恢复了" in sent[-1]["body"]
    client.post(f"{API}/upgrader/rebuild-report", headers=h, json={"ok": True, "stage": "done", "downtime_s": 38})
    assert sent[-1]["title"] == "安全重建完成" and "38 秒" in sent[-1]["body"]
    hist = client.get(f"{API}/system/drain").json()["history"]
    assert [e["ok"] for e in hist] == [True, False]


# ------------------------------------------------------------------ the PC script itself (needs pwsh)
FAKE_DOCKER = r'''#!/bin/sh
# Plays docker for safe-rebuild.ps1. State lives in $FAKE: which version is up, the db revision, images.
echo "$*" >> "$FAKE/calls.txt"
case "$*" in
  info*) exit 0 ;;
  "volume inspect"*) exit 0 ;;
  "compose ps --status running --services") printf 'db\napi\nworker\nweb\ndb-backup\n'; exit 0 ;;
  "compose ps -q api") echo cid-api; exit 0 ;;
  "compose ps -q web") echo cid-web; exit 0 ;;
  "inspect -f {{.Image}} cid-api") cat "$FAKE/api-image"; exit 0 ;;
  "inspect -f {{.Image}} cid-web") echo sha256:web-old; exit 0 ;;
  "inspect -f {{.Config.Image}} cid-api") echo aiops-centre-backend:local; exit 0 ;;
  "inspect -f {{.Config.Image}} cid-web") echo aiops-centre-web; exit 0 ;;
  "tag aiops-centre-backend:rollback aiops-centre-backend:local") echo sha256:api-old > "$FAKE/api-image"; exit 0 ;;
  "tag sha256:"*) [ -f "$FAKE/id-tag-fails" ] && { echo "Error response from daemon: No such image: $2" >&2; exit 1; }
    exit 0 ;;
  "tag aiops-centre-backend:local aiops-centre-backend:rollback"|"tag aiops-centre-web aiops-centre-web:rollback")
    [ -f "$FAKE/name-tag-fails" ] && exit 1; exit 0 ;;
  tag*) exit 0 ;;
  "image inspect"*) exit 0 ;;
  "compose build") [ -f "$FAKE/build-fails" ] && { echo "build broke"; exit 1; }
    echo sha256:api-new > "$FAKE/api-image"; exit 0 ;;
  "compose up -d --no-build --remove-orphans"|"compose up -d")
    if grep -q old "$FAKE/api-image"; then echo old > "$FAKE/serving"; else
      echo new > "$FAKE/serving"; [ -f "$FAKE/new-migrates" ] && echo 0015 > "$FAKE/rev"; fi
    exit 0 ;;
  "compose up -d db-backup"|"compose up -d db db-backup"|"compose stop api worker web") exit 0 ;;
  "compose exec -T db-backup sh -c"*)
    label=$(echo "$*" | sed 's/.*once //')
    touch "$BACKUPS/db-20261214-010000Z-$label.dump"; exit 0 ;;
  "compose exec -T db-backup pg_restore"*) echo 0014 > "$FAKE/rev"; echo restored >> "$FAKE/restores.txt"; exit 0 ;;
  "compose exec -T db psql"*) cat "$FAKE/rev"; exit 0 ;;
esac
echo "fake docker: unknown $*" >&2
exit 0
'''


def _run_script(tmp_path, *, new_ok: bool, migrates: bool = False, build_fails: bool = False,
                busy_polls: int = 0, ci_polls: int = 0, flags: tuple[str, ...] = (),
                args: tuple[str, ...] = ("-NoPull",), prepare=None):
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "api-image").write_text("sha256:api-old\n")
    (fake / "rev").write_text("0014\n")
    (fake / "serving").write_text("old\n")
    if migrates:
        (fake / "new-migrates").touch()
    if build_fails:
        (fake / "build-fails").touch()
    for flag in flags:
        (fake / flag).touch()
    inst = tmp_path / "inst"
    (inst / "scripts").mkdir(parents=True)
    (inst / "projects").mkdir()
    (inst / "backups" / "auto").mkdir(parents=True)
    for f in ("safe-rebuild.ps1", "rebuild.ps1", "restore-db.ps1"):
        shutil.copy(ROOT / "scripts" / f, inst / "scripts")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text(FAKE_DOCKER)
    (bin_ / "powershell.exe").write_text('#!/bin/sh\nexec pwsh "$@"\n')
    (bin_ / "git.exe").write_text('#!/bin/sh\nexec git "$@"\n')
    for b in bin_.iterdir():
        b.chmod(0o755)

    if prepare:
        prepare(inst)

    calls: list[tuple[str, dict]] = []
    polls = {"n": 0}

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body):
            out = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            name = self.path.rsplit("/", 1)[-1]
            calls.append((name, body))
            if name == "drain":
                busy = body.get("on") and polls["n"] < busy_polls
                polls["n"] += 1
                items = [{"text": "任务 #7「修登录页」正在开发"}] if busy else []
                return self._send(200, {"active": bool(body.get("on")), "quiet": not items, "waiting": items})
            if name == "ci-busy":
                busy = [n for n, _ in calls].count("ci-busy") <= ci_polls
                return self._send(200, {"busy": busy, "running": [{"text": "正在测 PR 9"}] if busy else []})
            if name == "selfcheck":
                serving = (fake / "serving").read_text().strip()
                good = serving == "old" or new_ok
                return self._send(200, {"ok": good, "checks": [
                    {"key": "worker", "ok": good, "text": "1 个 worker 在运行" if good else "还没有 worker 报到"}]})
            return self._send(200, {})

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

    server = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (inst / ".env").write_text(f"WEB_PORT={server.server_port}\n")
        (inst / "projects" / ".aiops-upgrader.json").write_text('{"token": "t", "api": "/api/v1/upgrader"}')
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LOCALAPPDATA": str(tmp_path / "la"),
               "FAKE": str(fake), "POWERSHELL_TELEMETRY_OPTOUT": "1", "BACKUPS": str(inst / "backups" / "auto"),
               "USERPROFILE": str(tmp_path)}
        r = subprocess.run(["pwsh", "-NoProfile", "-File", "scripts/safe-rebuild.ps1", "-WaitMinutes", "2", *args],
                           cwd=inst, env=env, capture_output=True, text=True, timeout=240)
    finally:
        server.shutdown()
    docker_calls = (fake / "calls.txt").read_text().splitlines()
    return r, calls, docker_calls, fake


needs_pwsh = pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell (pwsh) is not installed")


@needs_pwsh
def test_script_waits_builds_before_switching_and_reports(tmp_path):
    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, busy_polls=2, ci_polls=1)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "修登录页" in r.stdout                                    # told what it waited on
    names = [n for n, _ in calls]
    # ADR-256: waited for the tests first, while the platform still took new work
    assert "先等测试跑完再重建" in r.stdout and "PR 9" in r.stdout and names[:2] == ["ci-busy", "ci-busy"]
    assert names[2] == "drain" and calls[2][1]["on"] is True
    assert calls[-2][0] == "drain" and calls[-2][1]["on"] is False   # drain ended
    assert names[-1] == "rebuild-report" and calls[-1][1]["ok"] is True
    # backup, then build while the old one serves, then swap
    order = [i for i, c in enumerate(docker) if c.startswith(("compose exec -T db-backup", "compose build",
                                                               "compose up -d --no-build"))]
    assert [docker[i].split()[1:3] for i in order][:3] == [["exec", "-T"], ["build"], ["up", "-d"]]
    assert "tag sha256:api-old aiops-centre-backend:rollback" in docker
    assert (fake / "serving").read_text().strip() == "new"


@needs_pwsh
def test_script_goes_back_to_the_old_images_without_touching_the_db_when_nothing_migrated(tmp_path):
    r, calls, docker, fake = _run_script(tmp_path, new_ok=False)
    assert r.returncode == 3, r.stdout + r.stderr
    assert (fake / "serving").read_text().strip() == "old"
    assert not (fake / "restores.txt").exists()
    rep = calls[-1][1]
    assert rep["ok"] is False and rep["rolled_back"] is True and rep["db_restored"] is False
    assert "还没有 worker 报到" in rep["message"]


@needs_pwsh
def test_script_restores_the_db_only_after_a_migration_and_keeps_a_copy_first(tmp_path):
    r, calls, docker, fake = _run_script(tmp_path, new_ok=False, migrates=True)
    assert r.returncode == 3, r.stdout + r.stderr
    assert (fake / "restores.txt").read_text().strip() == "restored"
    saved = [c for c in docker if "once rollback-saved" in c]
    restore = [i for i, c in enumerate(docker) if "pg_restore" in c]
    assert saved and docker.index(saved[0]) < restore[0]          # today's data kept before restoring
    assert (fake / "rev").read_text().strip() == "0014" and (fake / "serving").read_text().strip() == "old"
    assert calls[-1][1]["db_restored"] is True


@needs_pwsh
def test_script_build_failure_changes_nothing(tmp_path):
    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, build_fails=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert not any(c.startswith("compose up -d --no-build") for c in docker)
    assert (fake / "serving").read_text().strip() == "old"
    assert calls[-1][1]["stage"] == "build"


@needs_pwsh
def test_script_saves_the_old_images_by_name_when_docker_cannot_tag_the_id(tmp_path):
    """Dec 14, first real run on Docker Desktop: "No such image: sha256:…" when tagging by the container's image id.
    The old version must still be kept (by name), and a failed new version must still go back to it."""
    r, calls, docker, fake = _run_script(tmp_path, new_ok=False, flags=("id-tag-fails",))
    assert r.returncode == 3, r.stdout + r.stderr
    assert "tag aiops-centre-backend:local aiops-centre-backend:rollback" in docker
    assert "tag aiops-centre-web aiops-centre-web:rollback" in docker
    assert (fake / "serving").read_text().strip() == "old"            # went back to the old images


@needs_pwsh
def test_script_does_not_rebuild_when_it_cannot_keep_the_old_images(tmp_path):
    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, flags=("id-tag-fails", "name-tag-fails"))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "没法自动退回" in r.stdout
    assert "compose build" not in docker and (fake / "serving").read_text().strip() == "old"
    assert calls[-1][1]["ok"] is False and calls[-2][1]["on"] is False    # wait ended, reported


# ---- ADR-237: one double-click also pulls the latest code


def _git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _behind(inst, *, script_line: str = "Say '这是新版脚本'"):
    """inst becomes a checkout of main, one commit behind its origin; that commit changes the script itself."""
    (inst / ".gitignore").write_text(".env\nprojects/\nbackups/\n")
    (inst / "app.txt").write_text("old\n")
    _git(inst, "init", "-q", "-b", "main")
    _git(inst, "add", "-A")
    _git(inst, "commit", "-qm", "旧版本")
    origin = inst.parent / "origin.git"
    _git(inst.parent, "clone", "-q", "--bare", str(inst), str(origin))
    _git(inst, "remote", "add", "origin", str(origin))
    work = inst.parent / "work"
    _git(inst.parent, "clone", "-q", str(origin), str(work))
    script = work / "scripts" / "safe-rebuild.ps1"
    text = script.read_bytes().decode("utf-8-sig")
    mark = "# ---- 平台没在运行"
    assert mark in text
    script.write_bytes(text.replace(mark, f"{script_line}\r\n{mark}").encode("utf-8-sig"))
    (work / "app.txt").write_text("new\n")
    _git(work, "commit", "-qam", "新功能：看视频更快")
    _git(work, "push", "-q", "origin", "main")


def _nothing_happened(r, calls, docker):
    assert r.returncode == 5, r.stdout + r.stderr
    assert "这次不重建" in r.stdout and "怎么办" in r.stdout and "-NoPull" in r.stdout
    assert calls == [] and not any(c.startswith("compose") for c in docker)


@needs_pwsh
def test_script_pulls_first_and_goes_on_with_the_new_script(tmp_path):
    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, args=(), prepare=_behind)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "新功能：看视频更快" in r.stdout
    assert r.stdout.count("这是新版脚本") == 1              # the rest ran from the script that was just pulled
    assert (tmp_path / "inst" / "app.txt").read_text() == "new\n"
    assert docker.count("compose build") == 1 and calls[-1][1]["ok"] is True


@needs_pwsh
def test_script_still_rebuilds_when_the_code_is_already_the_latest(tmp_path):
    def prepare(inst):
        _behind(inst)
        _git(inst, "pull", "-q", "--ff-only", "origin", "main")

    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, args=(), prepare=prepare)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "代码已经是最新" in r.stdout and docker.count("compose build") == 1


@needs_pwsh
@pytest.mark.parametrize("case", ["offline", "branch", "own-commit", "conflict"])
def test_script_says_why_and_does_not_rebuild_old_code_when_it_cannot_pull(tmp_path, case):
    said = {"offline": "连不上 GitHub", "branch": "现在在分支 other 上", "own-commit": "GitHub 上没有的提交",
            "conflict": "本地文件和新代码冲突"}[case]

    def prepare(inst):
        _behind(inst)
        if case == "offline":
            _git(inst, "remote", "set-url", "origin", str(inst.parent / "gone.git"))
        elif case == "branch":
            _git(inst, "switch", "-qc", "other")
        elif case == "own-commit":
            _git(inst, "commit", "-q", "--allow-empty", "-m", "mine")
        else:
            (inst / "app.txt").write_text("mine\n")

    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, args=(), prepare=prepare)
    _nothing_happened(r, calls, docker)
    assert said in r.stdout
    assert (tmp_path / "inst" / "app.txt").read_text() == ("mine\n" if case == "conflict" else "old\n")


@needs_pwsh
def test_script_keeps_unrelated_local_changes_and_says_so(tmp_path):
    def prepare(inst):
        _behind(inst)
        (inst / ".gitignore").write_text(".env\nprojects/\nbackups/\nmine/\n")

    r, calls, docker, fake = _run_script(tmp_path, new_ok=True, args=(), prepare=prepare)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "没提交的本地改动" in r.stdout and ".gitignore" in r.stdout
    assert "mine/" in (tmp_path / "inst" / ".gitignore").read_text()
    assert (tmp_path / "inst" / "app.txt").read_text() == "new\n"


def test_the_batch_file_survives_being_replaced_by_the_pull():
    """cmd reads a batch file from disk as it goes: everything from the script on is one block that ends in exit."""
    text = (ROOT / "安全重建.cmd").read_text(encoding="utf-8")
    lines = [x.strip() for x in text.splitlines() if x.strip() and not x.strip().lower().startswith("rem ")]
    block = lines[lines.index("("):]
    assert "safe-rebuild.ps1" in block[1] and "%*" in block[1]
    assert block[2:] == ["pause", "exit /b", ")"]


def test_no_script_draws_a_progress_bar_over_chinese_text():
    """ADR-243: Windows PowerShell's web progress bar saves the window from its third line on and writes it back with
    every Chinese character doubled. Each script sets it off before its first web call (a child has its own setting)."""
    checked = 0
    for path in [*(ROOT / "scripts").glob("*.ps1"), *(ROOT / "backend" / "app").rglob("*.ps1")]:
        text = path.read_text(encoding="utf-8-sig")
        calls = [i for c in ("Invoke-WebRequest", "Invoke-RestMethod") if (i := text.find(c)) >= 0]
        if calls:
            checked += 1
            assert 0 <= text.find("$ProgressPreference = 'SilentlyContinue'") < min(calls), path.name
    assert checked >= 5
