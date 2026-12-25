"""ADR-197: an approved task waiting for the local CI agent does not look like it waits for the owner; the agent
being offline is an alert with the fix; the Windows scripts the agent depends on are structurally sound."""

import re
from datetime import timedelta
from pathlib import Path

from app.db import session_scope
from app.services import attention, proof
from tests.test_phase55_proof import (  # noqa: F401  (fixtures)
    API,
    _agent,
    _approve,
    _proof,
    _task_to_approval,
    _wake_deferred,
    fake_github,
    on,
)

ROOT = Path(__file__).resolve().parents[2]


def _task(client, tid):
    return client.get(f"{API}/tasks/{tid}").json()


def _board(client, tid):
    return next(t for t in client.get(f"{API}/tasks").json() if t["id"] == tid)


def _pass_all(client, hdr):
    while (job := client.post(f"{API}/ci/claim", json={}, headers=hdr)).status_code == 200:
        client.post(f"{API}/ci/runs/{job.json()['run_id']}/result", headers=hdr,
                    json={"passed": True, "exit_code": 0, "log": "AIOPS-CI: tests=passed\nAIOPS-CI: smoke=passed\n"})


def test_approved_task_waits_for_local_ci_not_for_the_owner(on, fake_github):  # noqa: F811
    client = on
    pid = client.post(f"{API}/projects", json={"name": "gated"}).json()["id"]
    proof.tick()
    tid = _task_to_approval(client, pid)
    # Before the approval: someone has to decide, on the detail and on the board alike.
    assert _task(client, tid)["waiting_on"] == "approval"
    assert _board(client, tid)["waiting_on"] == "approval"
    assert client.get(f"{API}/dashboard").json()["delivering"] == 0

    _approve(client, tid)
    task = _task(client, tid)
    assert task["state"] == "awaiting_approval"
    assert task["waiting_on"] == "local_ci" and _board(client, tid)["waiting_on"] == "local_ci"
    # No agent has ever connected: the reason says what it waits for and the one thing to do.
    assert "等本机 CI" in task["state_reason"] and "本机CI.cmd" in task["state_reason"]
    assert "human" not in task["state_reason"]
    assert client.get(f"{API}/dashboard").json()["delivering"] == 1
    assert client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json() == []

    # The overview's alert: CI has waited a while, no agent asks for work; names the task and the fix.
    with session_scope() as s:
        assert not [i for i in attention.attention_items(s) if i["kind"].startswith("ci_agent")]   # not yet 5 min
        later = proof.oldest_queued(s) + timedelta(minutes=6)
        items = [i for i in attention.attention_items(s, now=later) if i["kind"].startswith("ci_agent")]
    assert len(items) == 1 and items[0]["kind"] == "ci_agent_never"
    assert items[0]["severity"] == "error" and tid in items[0]["task_ids"] and f"#{tid}" in items[0]["tasks"]
    assert "本机CI.cmd" in items[0]["fix"]

    # The agent comes back: the reason says nobody has to do anything, the alert goes away.
    hdr = _agent(client)
    client.get(f"{API}/ci/ping", params={"runner": "pc-wsl"}, headers=hdr)
    _wake_deferred()
    assert _task(client, tid)["state_reason"].endswith("（不用你操作）")
    with session_scope() as s:
        later = proof.oldest_queued(s) + timedelta(minutes=6)
        assert not [i for i in attention.attention_items(s, now=later) if i["kind"].startswith("ci_agent")]

    _pass_all(client, hdr)
    _wake_deferred()
    task = _task(client, tid)
    assert task["state"] == "completed" and task["waiting_on"] is None
    assert client.get(f"{API}/dashboard").json()["delivering"] == 0


def test_auto_approved_task_says_the_platform_approved_it(on, fake_github):  # noqa: F811
    client = on
    client.patch(f"{API}/settings", json={"approval_policy": "none"})
    pid = client.post(f"{API}/projects", json={"name": "auto"}).json()["id"]
    proof.tick()
    tid = _task_to_approval(client, pid)
    task = _task(client, tid)
    assert task["state"] == "awaiting_approval" and task["waiting_on"] == "local_ci"
    assert "等本机 CI" in task["state_reason"]
    with session_scope() as s:
        later = proof.oldest_queued(s) + timedelta(minutes=6)
        kinds = {i["kind"] for i in attention.attention_items(s, now=later)}
    assert "ci_agent_never" in kinds
    assert "old_approval" not in kinds


def test_offline_agent_is_named_with_how_long_it_has_been_away(on, fake_github, monkeypatch):  # noqa: F811
    client = on
    pid = client.post(f"{API}/projects", json={"name": "away"}).json()["id"]
    proof.tick()
    hdr = _agent(client)
    client.get(f"{API}/ci/ping", params={"runner": "pc-wsl"}, headers=hdr)
    tid = _task_to_approval(client, pid)
    _approve(client, tid)
    later = proof._now() + timedelta(minutes=30, seconds=30)
    monkeypatch.setattr(proof, "_now", lambda: later)
    _wake_deferred()
    reason = _task(client, tid)["state_reason"]
    assert "30 分钟没出现" in reason and "本机CI.cmd" in reason
    with session_scope() as s:
        item = next(i for i in attention.attention_items(s, now=later) if i["kind"].startswith("ci_agent"))
    assert item["kind"] == "ci_agent_offline" and item["minutes"] == 30 and item["runner"] == "pc-wsl"
    assert _proof(client, pid)["agent"]["online"] is False


# --------------------------------------------------------------------------- Windows batch files


def batch_problems(text: str) -> list[str]:
    """What cmd.exe would trip over without saying so: a `call :x` / `goto x` with no label (the hidden window
    swallows "cannot find the batch label"), a ( block that never closes, a label inside an open block.
    Since PR 97 (Dec 11) 本机CI.cmd called a label it had deleted, so the background agent never started, by
    double-click or at logon (ADR-197)."""
    out: list[str] = []
    depth = 0
    labels: set[str] = set()
    targets: list[tuple[int, str]] = []
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or re.match(r"(?i)^(rem(\s|$)|::)", line):
            continue
        if line.startswith(":"):
            labels.add(line[1:].split()[0].lower())
            if depth:
                out.append(f"line {no}: label {line} inside an open ( block")
            continue
        targets += [(no, m.group(1).lower()) for m in re.finditer(r"(?i)\b(?:goto\s+:?|call\s+:)([\w-]+)", line)]
        for ch in re.sub(r'"[^"]*"', "", line).replace("^(", "").replace("^)", ""):
            depth += (ch == "(") - (ch == ")")
            if depth < 0:
                out.append(f"line {no}: ) without (")
                depth = 0
    if depth:
        out.append(f"{depth} ( never closed")
    return out + [f"line {no}: no label :{t}" for no, t in targets if t != "eof" and t not in labels]


def test_the_reason_says_what_really_follows_the_check():
    """A project that delivers by pull request is not merged by the platform (ADR-262)."""
    from app.services.waiting_on import local_ci_reason

    assert "通过后自动合并" in local_ci_reason("abcdef12", {"online": True})
    assert "通过后自动开 PR" in local_ci_reason("abcdef12", {"online": True}, pull_request=True)


def test_every_windows_batch_file_is_structurally_sound():
    files = sorted(ROOT.glob("*.cmd")) + sorted((ROOT / "scripts").glob("*.cmd"))
    assert any(p.name == "本机CI.cmd" for p in files)
    for path in files:
        assert batch_problems(path.read_text(encoding="utf-8")) == [], path.name


def test_the_checker_catches_the_dec_11_breakage():
    broken = "\n".join([
        ":run_hidden", "2>nul (", '  9>"%LOCK%" (', "    call :loop", 'set "FAST=0"', ":loop_again",
        "goto loop_again", ":stop", "exit /b 0"])
    problems = batch_problems(broken)
    assert "line 4: no label :loop" in problems and "2 ( never closed" in problems
    assert any("label :loop_again inside an open ( block" in p for p in problems)


def test_local_ci_background_loop_starts_and_logon_entry_points_at_it():
    text = (ROOT / "本机CI.cmd").read_text(encoding="utf-8")
    hidden = text.split(":run_hidden", 1)[1].split("\n:loop\r\n" if "\r\n" in text else "\n:loop\n", 1)
    assert len(hidden) == 2, "the --run-hidden block must call a :loop label that exists"
    assert "call :loop" in hidden[0] and "wsl --cd" in hidden[1] and "goto loop_again" in hidden[1]
    # The logon entry (Startup\AIOps-local-CI.vbs) runs this file with --run-hidden.
    assert "--run-hidden" in text.split(":make_hidden", 1)[1] and 'copy /y "%HIDDEN%" "%STARTUP%"' in text
