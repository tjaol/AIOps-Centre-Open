"""Version 79: 任务在算力机器上运行 (ADR-204): a task with target machines runs its code there before review.

Covers the stage itself without a live connection (the test plays the api's hub): the task waits for its
machines, the terminal's first step fetches the commit from the one-off code address, the agent works, the
report joins the branch, the profile learns, review sees the results; then bookings, one task per machine,
reconnects after a lost terminal, pause / cancel, machines that never ran anything (blocked, 重试 repeats only the
machine stage), the time limit, the task page endpoints (admin only). And once for real: a real machine agent
with a real shell fetches the bundle over HTTP, checks the commit out in ~/aiops/<project> and the agent works
there, driven by the hub of a real api server.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.db import session_scope
from app.models import AgentRun, AppSetting, ConversationMessage, Machine, MachineBooking, Task, TerminalSession
from app.services import gitrepo
from app.services import task_machines as tm
from app.services import terminal as terminal_svc
from tests.conftest import drain
from tests.test_phase77_terminals import ROOT, _free_port, _steps, wait_online

API = "/api/v1"


@pytest.fixture(autouse=True)
def _fast_driver(monkeypatch, request):
    from app.services import terminal_hub

    monkeypatch.setattr(terminal_svc, "QUIET_SECONDS", 0.6)
    monkeypatch.setattr(terminal_svc, "MIN_WAIT_SECONDS", 0.3)
    # the api's hub drives the machine stage only in the real end-to-end test; the others play the hub
    monkeypatch.setattr(terminal_hub, "BRAINSTORM_TICK_SECONDS", 0.3 if "real" in request.node.name else 3600)


def _machine(name="box", **info) -> int:
    with session_scope() as s:
        m = s.query(Machine).filter(Machine.name == name).one_or_none()
        if m is None:
            m = Machine(name=name, os="linux", connection="ssh", addresses=["127.0.0.1"], username="u",
                        info={"gpu": "RTX 3090 24GB", "platform_url": "https://pc.tail1234.ts.net", **info})
            s.add(m)
            s.flush()
        return m.id


def _task(client, project, mids, **meta) -> int:
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "跑一下 9B 模型的推理",
                                          "acceptance_criteria": ["能跑"],
                                          "metadata_json": {"machines": mids, "mock_scenario": "pass", **meta}})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    assert client.post(f"{API}/tasks/{tid}/start").status_code == 200
    drain()
    return tid


def _task_row(tid):
    with session_scope() as s:
        t = s.get(Task, tid)
        return t.state, t.state_reason, dict(t.metadata_json)


def _open_and_attach(tid, *, expect=True):
    """What the hub does: open a terminal for each ready job and hand the goal to the agent in it."""
    with session_scope() as s:
        ready = [x for x in tm.to_open(s) if x[0] == tid]
    sids = []
    for _, i, mid in ready:
        with session_scope() as s:
            row = terminal_svc.create(s, s.get(Machine, mid))
            sid = row.id
        with session_scope() as s:
            got = tm.attach(s, tid, i, sid)
        assert (got == sid) is expect
        sids.append(sid)
    return sids


def _run_agent(sid):
    """Type the platform's fetch line, show its output, then let the mock agent finish (echo, then done)."""
    now = time.time()
    with session_scope() as s:
        typed = terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=0, now=now)
    assert len(typed) == 1 and typed[0].startswith("mkdir -p ~/aiops/logs ~/aiops/p")
    with session_scope() as s:
        terminal_svc.append_output(s, sid, "abc1234 task code\r\n$ ")
        terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=30, now=now + 5)   # settled: next step
    drain(5)
    with session_scope() as s:
        assert terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=30, now=now + 6) == \
            ["echo mock-agent-was-here"]
        terminal_svc.append_output(s, sid, "mock-agent-was-here\r\n$ ")
        terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=60, now=now + 12)
    drain(5)
    with session_scope() as s:
        terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=60, now=now + 13)
        assert s.get(TerminalSession, sid).agent["state"] == "done"
    return typed[0]


def test_task_runs_on_its_machine_then_review_sees_what_happened(client, project):
    mid = _machine()
    tid = _task(client, project, [mid], machine_goal="装好依赖，跑一次推理，记下每秒多少 token")
    state, reason, meta = _task_row(tid)
    run = meta["machine_run"]
    assert state == "running" and "box" in reason and run["active"] and run["jobs"][0]["state"] == "queued"
    assert client.get(f"{API}/reviews", params={"task_id": tid}).json() == []   # no review before the machine
    # the task page sees the stage
    page = client.get(f"{API}/machines/for-task/{tid}").json()
    assert page["machine_ids"] == [mid] and page["stage"]["active"] and page["goal"].startswith("装好依赖")
    [sid] = _open_and_attach(tid)
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        assert row.controller == "agent" and row.agent["task"]["id"] == tid and row.agent["max_steps"] == 60
        goal = s.query(ConversationMessage).filter(ConversationMessage.conversation_id == row.conversation_id,
                                                   ConversationMessage.author == "owner").one().text
    assert f"任务 #{tid}" in goal and "每秒多少 token" in goal and "tmux 会话 aiops-task" in goal
    assert "RTX 3090" in goal and "~/aiops/p" in goal
    # the first step is the platform's own: fetch this commit from the one-off address
    [(status, data, _)] = _steps(sid)
    assert status == "done" and data["preset"] and data["command"].count(run["token"]) == 1
    assert run["commit_sha"] in data["command"] and "--noproxy '*'" in data["command"]
    assert "https://pc.tail1234.ts.net/api/v1/machine-code/" in data["command"]
    # that address serves the commit as a git bundle, without logging in
    r = client.get(f"{API}/machine-code/{run['token']}", headers={"Authorization": ""})
    assert r.status_code == 200 and r.content.startswith(b"# v2 git bundle") or r.content.startswith(b"# v3")
    assert client.get(f"{API}/machine-code/{'x' * 32}", headers={"Authorization": ""}).status_code == 404
    _run_agent(sid)
    with session_scope() as s:
        assert tm.check(s) == [tid]
        assert s.info["aiops_close_terminals"] == [sid]   # the hub closes the finished terminal
    drain()
    state, reason, meta = _task_row(tid)
    assert state == "awaiting_approval", (state, reason)
    assert not meta["machine_run"]["active"]
    res = meta["machine_results"]["machines"][0]
    assert res["outcome"] == "完成" and "mock-agent-was-here" in res["summary"]
    assert res["commands"] == ["echo mock-agent-was-here"]   # the platform's fetch line is not the agent's
    # the code address stops working with the stage
    assert client.get(f"{API}/machine-code/{run['token']}", headers={"Authorization": ""}).status_code == 404
    # the report joined the branch the reviewer reviewed, and the review was told the results
    review = client.get(f"{API}/reviews", params={"task_id": tid}).json()[0]
    files = gitrepo.git(gitrepo.repo_path(project["id"]), "ls-tree", "-r", "--name-only",
                        review["reviewed_commit_sha"])
    assert f"aiops-machine-runs/task-{tid}.md" in files
    text = gitrepo.git(gitrepo.repo_path(project["id"]), "show",
                       f"{review['reviewed_commit_sha']}:aiops-machine-runs/task-{tid}.md")
    assert "## box" in text and "结果：完成" in text and "echo mock-agent-was-here" in text and run["token"] not in text
    with session_scope() as s:
        from app.workflows.common import _task_snapshot

        snap = _task_snapshot(s.get(Task, tid), "review")
        assert snap["machine_results"]["machines"][0]["machine"] == "box"
        assert "box" in snap["target_machines"]["machines"]
        # the machine's profile learned it, for later tasks and discussions
        finding = s.get(Machine, mid).info["findings"][0]
        assert finding["task"]["id"] == tid and "mock-agent-was-here" in finding["summary"]
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert "machine.started" in events and "machine.finished" in events


def test_a_run_only_task_with_no_code_change_still_runs_and_delivers_its_report(client, project):
    mid = _machine()
    tid = _task(client, project, [mid], mock_scenario="no_change")
    state, _, meta = _task_row(tid)
    assert state == "running" and meta["machine_run"]["active"]   # not blocked as "nothing to deliver"
    [sid] = _open_and_attach(tid)
    _run_agent(sid)
    with session_scope() as s:
        tm.check(s)
    drain()
    state, reason, _ = _task_row(tid)
    assert state in ("awaiting_approval", "rework", "reviewing", "running"), reason
    with session_scope() as s:
        dev = s.query(AgentRun).filter(AgentRun.task_id == tid, AgentRun.role == "developer") \
            .order_by(AgentRun.id).first()
        diff = gitrepo.diff(project["id"], dev.base_commit_sha, dev.commit_sha)
    assert f"aiops-machine-runs/task-{tid}.md" in diff


def test_bookings_and_one_task_per_machine(client, project):
    mid = _machine()
    now = datetime.now(UTC)
    with session_scope() as s:
        s.add(MachineBooking(machine_id=mid, who="老王", purpose="跑 LoRA", start_at=now - timedelta(minutes=5),
                             end_at=now + timedelta(hours=1), source="share"))
    tid = _task(client, project, [mid])
    with session_scope() as s:
        assert tm.to_open(s) == []
    _, reason, meta = _task_row(tid)
    job = meta["machine_run"]["jobs"][0]
    assert job["state"] == "waiting" and "老王" in job["note"] and "老王" in reason
    with session_scope() as s:   # the booking ends: the job goes ahead
        b = s.query(MachineBooking).one()
        b.end_at = datetime.now(UTC) - timedelta(minutes=1)
    [sid] = _open_and_attach(tid)
    # a second task for the same machine waits for the first
    tid2 = _task(client, project, [mid])
    with session_scope() as s:
        assert [x for x in tm.to_open(s) if x[0] == tid2] == []
    job2 = _task_row(tid2)[2]["machine_run"]["jobs"][0]
    assert job2["state"] == "waiting" and f"任务 #{tid}" in job2["note"]
    # a booking that starts while the agent works pauses it; when it ends the agent is handed back
    with session_scope() as s:
        s.add(MachineBooking(machine_id=mid, who="老王", start_at=datetime.now(UTC) - timedelta(minutes=5),
                             end_at=datetime.now(UTC) + timedelta(hours=1), source="share"))
    now = time.time()
    with session_scope() as s:
        assert terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=0, now=now) == []
        assert s.get(TerminalSession, sid).agent["state"] == "paused"
        tm.check(s)
    assert _task_row(tid)[2]["machine_run"]["jobs"][0]["booking_pause"] is True
    assert "预约" in _task_row(tid)[1]
    with session_scope() as s:
        for b in s.query(MachineBooking):
            b.end_at = datetime.now(UTC) - timedelta(minutes=1)
    with session_scope() as s:
        tm.check(s)
        assert s.get(TerminalSession, sid).agent["state"] == "running"
    assert _task_row(tid)[2]["machine_run"]["jobs"][0]["booking_pause"] is False


def test_a_lost_terminal_reconnects_without_fetching_again(client, project):
    mid = _machine()
    tid = _task(client, project, [mid])
    [sid] = _open_and_attach(tid)
    with session_scope() as s:
        terminal_svc.close(s, s.get(TerminalSession, sid), "平台重启了")
        assert tm.check(s) == []
    job = _task_row(tid)[2]["machine_run"]["jobs"][0]
    assert job["state"] == "queued" and job["reconnects"] == 1
    [sid2] = _open_and_attach(tid)
    with session_scope() as s:
        row = s.get(TerminalSession, sid2)
        goal = s.query(ConversationMessage).filter(ConversationMessage.conversation_id == row.conversation_id,
                                                   ConversationMessage.author == "owner").one().text
    assert "平台重启了" in goal and "不要从头重来" in goal
    assert _steps(sid2) == [] or not _steps(sid2)[0][1].get("preset")   # no second fetch over running work
    # after MAX_RECONNECTS the machine is given up, with what was seen
    for _ in range(tm.MAX_RECONNECTS):
        with session_scope() as s:
            terminal_svc.close(s, s.get(TerminalSession, sid2), "网络断了")
            tm.check(s)
        if _task_row(tid)[2]["machine_run"]["jobs"][0]["state"] == "queued":
            [sid2] = _open_and_attach(tid)
    meta = _task_row(tid)[2]
    assert not meta["machine_run"]["active"] and "断开了" in meta["machine_run"]["jobs"][0]["note"]


def test_nothing_ran_blocks_with_a_reason_and_retry_repeats_only_the_machine(client, project):
    mid = _machine()
    tid = _task(client, project, [mid])
    with session_scope() as s:
        [(t, i, _)] = tm.to_open(s)
    with session_scope() as s:
        assert tm.attach(s, t, i, None, "没连上：机器关着") is None
        assert tm.check(s) == [tid]
    drain()
    state, reason, meta = _task_row(tid)
    assert state == "blocked" and "机器关着" in reason and meta["last_failure_kind"] == "machine_unreachable"
    ex = client.get(f"{API}/tasks/{tid}/explain").json()
    assert ex["kind"] == "machine_unreachable" and "machines" in ex["actions"] and "重试" in ex["fix"]
    runs_before = len(client.get(f"{API}/tasks/{tid}/runs").json())
    assert client.post(f"{API}/tasks/{tid}/retry").status_code == 200
    drain()
    state, _, meta = _task_row(tid)
    assert state == "running" and meta["machine_run"]["active"] and meta["machine_run"]["jobs"][0]["state"] == "queued"
    assert len(client.get(f"{API}/tasks/{tid}/runs").json()) == runs_before   # no new development round
    # turning the machine off for this task: the retry goes on to review instead
    with session_scope() as s:
        [(t, i, _)] = tm.to_open(s)
        tm.attach(s, t, i, None, "没连上")
        tm.check(s)
    drain()
    assert client.put(f"{API}/machines/for-task/{tid}", json={"machine_ids": [mid], "enabled": False}).status_code \
        == 200
    client.post(f"{API}/tasks/{tid}/retry")
    drain()
    assert _task_row(tid)[0] == "awaiting_approval"


def test_pause_cancel_and_the_time_limit_stop_the_agents(client, project):
    mid = _machine()
    tid = _task(client, project, [mid])
    [sid] = _open_and_attach(tid)
    assert client.post(f"{API}/tasks/{tid}/pause").status_code == 200
    with session_scope() as s:
        tm.check(s)
        assert s.get(TerminalSession, sid).agent["state"] == "stopped"
        assert s.info["aiops_close_terminals"] == [sid]
    state, _, meta = _task_row(tid)
    assert state == "paused" and meta["paused_resume"]["kind"] == "machine" and not meta["machine_run"]["active"]
    assert client.post(f"{API}/tasks/{tid}/resume").status_code == 200
    drain()
    state, _, meta = _task_row(tid)
    assert state == "running" and meta["machine_run"]["active"]   # the machine stage starts again
    [sid2] = _open_and_attach(tid)
    with session_scope() as s:   # the time limit: stopped, the task goes on with what was seen
        assert tm.check(s, now=time.time() + tm.JOB_LIMIT_SECONDS + 5) == [tid]
        assert s.get(TerminalSession, sid2).agent["state"] == "stopped"
    job = _task_row(tid)[2]["machine_run"]["jobs"][0]
    assert job["state"] == "stopped" and "小时" in job["note"]
    # cancel during the stage
    tid2 = _task(client, project, [mid])
    [sid3] = _open_and_attach(tid2)
    client.post(f"{API}/tasks/{tid2}/cancel")
    with session_scope() as s:
        tm.check(s)
        assert s.get(TerminalSession, sid3).agent["state"] == "stopped"


def test_task_machine_settings_are_admin_only_and_checked(client, project):
    mid = _machine()
    bad = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x",
                                            "metadata_json": {"machines": [999999]}})
    assert bad.status_code == 422
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x"}).json()["id"]
    obs = {"Authorization": "Bearer observer-token-1234567"}
    assert client.get(f"{API}/machines/for-task/{tid}", headers=obs).status_code == 403
    r = client.put(f"{API}/machines/for-task/{tid}", json={"machine_ids": [mid], "goal": "跑基准"})
    assert r.status_code == 200 and r.json()["machine_ids"] == [mid] and r.json()["enabled"] is True
    assert client.put(f"{API}/machines/for-task/{tid}", json={"machine_ids": [999999]}).status_code == 422
    # a goal task is broken down, never run on a machine
    with session_scope() as s:
        t = s.get(Task, tid)
        t.metadata_json = {**t.metadata_json, "kind": "goal"}
        assert not tm.wanted(t)


def test_without_a_platform_address_the_machine_says_how_to_fix_it(client, project):
    with session_scope() as s:
        m = Machine(name="old", os="linux", connection="ssh", addresses=["127.0.0.1"], username="u", info={})
        s.add(m)
        s.flush()
        mid = m.id
        assert s.get(AppSetting, "phone_access") is None
    tid = _task(client, project, [mid])
    _open_and_attach(tid, expect=False)
    job = _task_row(tid)[2]["machine_run"]["jobs"][0]
    assert job["state"] == "failed" and "手机访问" in job["note"]
    with session_scope() as s:   # the phone-access address is the fallback
        s.add(AppSetting(key="phone_access", value={"url": "https://pc.tail9.ts.net"}, updated_by="admin"))
    with session_scope() as s:
        m = s.get(Machine, mid)
        assert tm.code_url(s, m, "t" * 30) == f"https://pc.tail9.ts.net/api/v1/machine-code/{'t' * 30}"


def test_sync_lines_for_each_system():
    class P:
        id, name = 7, "Rehearsal Desk!"

    class T:
        id = 12

    class M:
        os = "linux"

    line = tm.sync_command(T(), P(), M(), "https://x/api/v1/machine-code/tok", "abc123")
    assert "~/aiops/p7-rehearsal-desk" in line and "git checkout -q -f -B aiops-task-12 abc123" in line
    r = subprocess.run(["bash", "-n", "-c", line], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    from app.services import machines as machine_svc

    assert machine_svc.danger(line) == ""
    M.os = "windows"
    win = tm.sync_command(T(), P(), M(), "https://x/api/v1/machine-code/tok", "abc123")
    assert "curl.exe" in win and "~\\aiops\\p7-rehearsal-desk" in win and "Set-Location" in win


@pytest.mark.skipif(sys.platform == "win32", reason="the line is for macOS / Linux")
def test_sync_line_works_when_tmp_has_someone_elses_bundle(tmp_path):
    """CI run 49163187958 (2026-12-13): the bundle went to /tmp/aiops-task-<id>.bundle, local-runner-04 had left one
    there, and local-runner-03's curl could not overwrite it ("Permission denied"), so the task never got its code.
    The line keeps the bundle under the user's own ~/aiops; a file in /tmp it cannot write must not matter."""
    import shutil

    if shutil.which("git") is None or shutil.which("curl") is None:
        pytest.skip("needs git and curl")
    src = tmp_path / "src"
    src.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
    subprocess.run([*git, "init", "-q", str(src)], check=True)
    (src / "feature.py").write_text("print('hi')\n")
    subprocess.run([*git, "-C", str(src), "add", "."], check=True)
    subprocess.run([*git, "-C", str(src), "commit", "-qm", "c"], check=True)
    sha = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    bundle = tmp_path / "code.bundle"
    subprocess.run(["git", "-C", str(src), "bundle", "create", "-q", str(bundle), "--all"], check=True)

    class P:
        id, name = 7, "Rehearsal Desk!"

    class T:
        id = 900000 + os.getpid() % 90000   # not a real task id: its /tmp file is ours to make and remove

    class M:
        os = "linux"

    stale = Path(f"/tmp/aiops-task-{T.id}.bundle")
    stale.write_text("another account's bundle")
    stale.chmod(0o444)   # unwritable, like a file another user owns
    try:
        line = tm.sync_command(T(), P(), M(), bundle.as_uri(), sha)
        assert "/tmp/aiops-task-" not in line
        home = tmp_path / "home"
        home.mkdir()
        r = subprocess.run(["bash", "-c", line], env={**os.environ, "HOME": str(home)}, capture_output=True,
                           text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        folder = home / "aiops" / "p7-rehearsal-desk"
        assert (folder / "feature.py").is_file()
        assert (home / "aiops" / "logs" / f"aiops-task-{T.id}.bundle").is_file()
    finally:
        stale.chmod(0o644)
        stale.unlink(missing_ok=True)


# --------------------------------------------------------------------------- for real


@pytest.mark.skipif(sys.platform == "win32", reason="the machine agent is for macOS / Linux")
def test_real_machine_agent_fetches_the_code_and_works_in_it(tmp_path):
    """A real api server (its hub drives the stage), a real machine agent with a real shell: the platform's first
    line fetches the bundle over HTTP into ~/aiops/<project>, the agent works there, the task goes to review."""
    import httpx
    import uvicorn

    from app.main import app
    from app.services import machines

    # The first use loads the SSH library and makes the key: 14 s when local CI (nice 10) shares a busy machine.
    # Here, where no request is waiting for it (lessons 10w).
    machines.public_key()

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    base = f"http://127.0.0.1:{port}"
    h = {"Authorization": "Bearer test-token-123456"}
    agent = None
    try:
        code = httpx.post(f"{base}{API}/machines/enroll-codes", headers=h, timeout=20,
                          json={"os": "linux", "connection": "agent", "name": "pty-box", "base_url": base}).json()
        tok = httpx.post(f"{base}{API}/machine-setup/enroll", timeout=20,
                         json={"code": code["code"], "hostname": "pty-box", "gpu": "none"}).json()
        home = tmp_path / "home"
        (home / ".aiops-machine-agent").mkdir(parents=True)
        (home / ".aiops-machine-agent" / "config.json").write_text(json.dumps(
            {"url": base, "token": tok["token"], "machine_id": tok["machine_id"], "name": "pty-box"}))
        program = ROOT / "backend/app/services/machine_setup/machine-agent.py"
        env = {**os.environ, "HOME": str(home), "SHELL": "/bin/bash", "AIOPS_SHELL_HOME": str(home)}
        agent = subprocess.Popen([sys.executable, str(program)], env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        wait_online(lambda: httpx.get(f"{base}{API}/machines", headers=h, timeout=20).json(), agent)
        project = httpx.post(f"{base}{API}/projects", json={"name": "real-run"}, headers=h, timeout=20).json()
        tid = httpx.post(f"{base}{API}/tasks", headers=h, timeout=20, json={
            "project_id": project["id"], "title": "run it", "acceptance_criteria": ["runs"],
            "metadata_json": {"machines": [tok["machine_id"]], "mock_scenario": "pass"}}).json()["id"]
        httpx.post(f"{base}{API}/tasks/{tid}/start", headers=h, timeout=20)
        end = time.time() + 90
        state = ""
        while time.time() < end:
            drain(5)
            state = httpx.get(f"{base}{API}/tasks/{tid}", headers=h, timeout=20).json()["state"]
            if state in ("awaiting_approval", "blocked", "failed"):
                break
            time.sleep(0.3)
        page = httpx.get(f"{base}{API}/machines/for-task/{tid}", headers=h, timeout=20).json()
        assert state == "awaiting_approval", (state, page)
        folder = home / "aiops" / f"p{project['id']}-real-run"
        job = page["stage"]["jobs"][0]
        log = httpx.get(f"{base}{API}/terminals/{job['sid']}/log", headers=h, timeout=20).text
        assert (folder / f"feature_{tid}.py").is_file(), log[-3000:]
        head = subprocess.run(["git", "-C", str(folder), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        assert head == f"aiops-task-{tid}"
        assert (home / "aiops" / "logs").is_dir()
        assert job["state"] == "done" and "mock-agent-was-here" in job["summary"]
        assert "git log -1 --oneline" in log
    finally:
        if agent is not None:
            agent.terminate()
            try:
                agent.wait(10)
            except subprocess.TimeoutExpired:
                agent.kill()
        server.should_exit = True
        th.join(10)
