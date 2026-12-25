"""Version 78: 头脑风暴 + 算力 (ADR-203): brainstorm agents look at (and, when allowed, work on) the owner's machines.

Covers the look-only command check, a look-only terminal agent waiting for the owner on a change, the turn
waiting for its machine work and speaking with what was seen (job bookkeeping without a live connection), the
owner stopping / following up while machines are busy, the wait limit, admin-only access, and the whole thing
end to end against a real in-process SSH server driven by the api's hub.
"""

from __future__ import annotations

import time

import pytest

from app.db import session_scope
from app.models import Conversation, ConversationMessage, Machine, TerminalSession
from app.services import brainstorm as bs_svc
from app.services import brainstorm_machines as bm
from app.services import machines as machine_svc
from app.services import terminal as terminal_svc
from tests.conftest import drain
from tests.test_phase77_terminals import _advance, _ssh_machine, _steps, sshd  # noqa: F401 - fixture

API = "/api/v1"


@pytest.fixture(autouse=True)
def _fast_driver(monkeypatch, request):
    from app.services import terminal_hub

    monkeypatch.setattr(terminal_svc, "QUIET_SECONDS", 0.6)
    monkeypatch.setattr(terminal_svc, "MIN_WAIT_SECONDS", 0.3)
    # the api's hub drives machine work only in the end-to-end test; the others play the hub themselves
    monkeypatch.setattr(terminal_hub, "BRAINSTORM_TICK_SECONDS", 0.3 if "sshd" in request.fixturenames else 3600)


def test_look_only_commands():
    for look in ("nvidia-smi", "nvidia-smi --query-gpu=name,memory.total --format=csv", "df -h; free -h",
                 "ls -la ~ | head", 'python3 -c "import torch; print(torch.cuda.is_available())"',
                 "pip list 2>/dev/null | grep -i llama", "ls -d ~/llama.cpp && cd ~/llama.cpp && git log -1",
                 "du -sh ~/models/* 2>/dev/null | sort -h | tail", "conda env list", "sysctl -n hw.memsize",
                 "system_profiler SPDisplaysDataType", "which llama-server || echo none", "cmake --version",
                 "ollama list", "git config --get user.name", "echo hi > /dev/null", "ls >/dev/null 2>&1",
                 "Get-ChildItem C:\\Users", "LANG=C ls", 'echo "a > b"', "tmux ls", "docker ps -a"):
        assert machine_svc.changes(look) == "", look
    for change in ("pip install llama-cpp-python", "git clone https://x", "cat a > b", "x 2> err.log",
                   "brew install cmake", "ollama pull qwen", "mkdir x", "wget https://x", "tail -f log &",
                   "conda env create -f env.yml", 'python3 -c "import os; os.system(1)"', "python train.py",
                   "find . -name x -exec rm {} ;", "sed -i s/a/b/ f", "nvidia-smi -pl 200", "ls; rm x",
                   "echo $(whoami)", "tmux new -s x", "make -j", "cmake -B build", "huggingface-cli download x",
                   "git checkout main", "sysctl -w x=1", "tee out.txt"):
        assert machine_svc.changes(change), change


def _machine(name="box") -> int:
    with session_scope() as s:
        m = s.query(Machine).filter(Machine.name == name).one_or_none()
        if m is None:
            m = Machine(name=name, os="linux", connection="ssh", addresses=["127.0.0.1"], username="u",
                        info={"gpu": "RTX 3090 24GB"})
            s.add(m)
            s.flush()
        return m.id


def test_look_only_agent_asks_before_a_change(client):
    with session_scope() as s:
        row = terminal_svc.create(s, s.get(Machine, _machine()))
        sid = row.id
        terminal_svc.start_agent(s, row, goal="install something", extra={"look_only": True})
    drain(5)
    now = time.time()
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now) == []
    _, data, _ = _steps(sid)[0]
    assert data["confirm"] == "pending" and "只看不改" in data["danger"]
    # without look-only the same (not dangerous) command is typed straight away
    with session_scope() as s:
        row = terminal_svc.create(s, s.get(Machine, _machine()))
        sid2 = row.id
        terminal_svc.start_agent(s, row, goal="install something")
    drain(5)
    assert _advance(sid2, quiet_since=now - 10, chars=0, now=now) == ["pip install mock-pkg"]
    # the owner's own 让 Agent 做 on a terminal a brainstorm used clears the brainstorm's marks
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        terminal_svc.start_agent(s, row, goal="x")
        assert "look_only" not in row.agent and "brainstorm" not in row.agent


def _start(client, mid, **extra):
    r = client.post(f"{API}/brainstorms", json={"topic": "3090 上能跑 9B 模型吗？", "rounds": 1,
                                                "machine_ids": [mid], **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _turns(cid):
    with session_scope() as s:
        return [(m.id, m.status, dict(m.data or {}), m.text, m.kind) for m in s.query(ConversationMessage)
                .filter(ConversationMessage.conversation_id == cid, ConversationMessage.author == "agent")
                .order_by(ConversationMessage.id)]


def _first_turn_waits(client, mid, **extra):
    b = _start(client, mid, **extra)
    assert b["options"]["machines"] == [mid] and b["options"]["machine_names"] == {str(mid): "box"}
    drain(1)   # the first speaker asks to look at the machine
    first = _turns(b["id"])[0]
    assert first[1] == bm.WAITING and first[2]["machine_work"][0]["state"] == "queued"
    assert first[2]["machine_intro"].startswith("我先去 box")
    assert client.get(f"{API}/brainstorms/{b['id']}").json()["thinking"] is True
    drain(3)   # nothing else runs while it waits: the others read what it saw
    assert [t[1] for t in _turns(b["id"])][1:] == ["pending", "pending"]
    return b, first


def _attach(msg_id):
    """What the hub does: open a terminal for the job and hand the goal to the agent in it."""
    with session_scope() as s:
        [(m, i, machine, reuse)] = [x for x in bm.to_open(s) if x[0] == msg_id]
        row = terminal_svc.create(s, s.get(Machine, machine))
        sid = row.id
    with session_scope() as s:
        assert bm.attach(s, msg_id, i, sid) == sid
    return sid


def test_a_turn_looks_at_the_machine_then_speaks_with_what_it_saw(client):
    mid = _machine()
    b, first = _first_turn_waits(client, mid)
    sid = _attach(first[0])
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        assert row.controller == "agent" and row.agent["look_only"] is True
        assert row.agent["brainstorm"]["id"] == b["id"] and row.agent["max_steps"] == bm.STEPS_PER_JOB
        conv = s.get(Conversation, b["id"])
        assert conv.options["terminals"] == {str(mid): sid}
        goal = s.query(ConversationMessage).filter(ConversationMessage.conversation_id == row.conversation_id,
                                                   ConversationMessage.author == "owner").one()
        assert "头脑风暴" in goal.text and "只看不改" in goal.text and goal.data["brainstorm"]["id"] == b["id"]
    # the agent works in the terminal (mock: echo a marker, then done)
    drain(5)
    now = time.time()
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now) == ["echo mock-agent-was-here"]
    with session_scope() as s:
        bm.check(s)   # progress shows on the turn while it works
    job = _turns(b["id"])[0][2]["machine_work"][0]
    assert job["state"] == "running" and job["sid"] == sid and job["last_command"] == "echo mock-agent-was-here"
    with session_scope() as s:
        terminal_svc.append_output(s, sid, "$ echo mock-agent-was-here\r\nmock-agent-was-here\r\n$ ")
    _advance(sid, quiet_since=now, chars=40, now=now + 3)
    drain(5)
    _advance(sid, quiet_since=now, chars=40, now=now + 4)
    with session_scope() as s:
        assert s.get(TerminalSession, sid).agent["state"] == "done"
        assert bm.check(s) == [first[0]]
    turn = _turns(b["id"])[0]
    assert turn[1] == "pending" and turn[2]["machine_work"][0]["state"] == "done"
    steps = turn[2]["machine_work"][0]["steps"]
    assert steps[0]["command"] == "echo mock-agent-was-here"
    assert "mock-agent-was-here" in turn[2]["machine_work"][0]["screen"]
    drain(5)
    turns = _turns(b["id"])
    assert turns[0][1] == "done" and "在 box 上看到" in turns[0][3] and "做完了" in turns[0][3]
    assert turns[0][2]["usage"]["input_tokens"] == 200   # both asks are counted
    # the second speaker heard what was run on the machine, and did not look again
    with session_scope() as s:
        conv = s.get(Conversation, b["id"])
        second = s.get(ConversationMessage, turns[1][0])
        heard = bs_svc.history(s, conv, second.id)
    assert any("[on box: ran echo mock-agent-was-here" in h["text"] for h in heard)
    assert turns[1][1] == "done" and not turns[1][2].get("machine_work")
    assert turns[2][1] == "done" and turns[2][4] == "summary"
    # what it found joins the machine's profile (机器档案): later discussions and tasks start from it
    with session_scope() as s:
        m = s.get(Machine, mid)
        f = m.info["findings"][0]
        assert f["brainstorm"]["id"] == b["id"] and f["commands"] == ["echo mock-agent-was-here"] and f["complete"]
        assert "做完了" in f["summary"] and m.info["gpu"] == "RTX 3090 24GB"
        assert bm.brief(m)["known"][0].endswith(f["summary"][:400])
        text = bm.profile_text(s, [mid])
    assert "box" in text and "RTX 3090" in text and "echo mock-agent-was-here" in text
    # 建成任务: the task carries the machines and their profile
    from app.models import Task

    pid = client.post(f"{API}/projects", json={"name": "bs-machines"}).json()["id"]
    r = client.post(f"{API}/conversations/{b['id']}/to-task", json={"title": "在 box 上跑 9B", "project_id": pid})
    assert r.status_code == 201, r.text
    with session_scope() as s:
        task = s.query(Task).filter(Task.title == "在 box 上跑 9B").one()
        assert task.metadata_json["machines"] == [mid]
        assert "目标机器" in task.description and "echo mock-agent-was-here" in task.description
        assert "讨论总结" in task.description


def test_prompts_carry_the_machines_and_what_was_seen():
    from app.adapters.prompts import ANSWER_SCHEMA, answer_prompt, parse_answer

    assert "machine_work" in ANSWER_SCHEMA["required"]
    out = parse_answer({"reply": "", "intent": "chat", "plan": [], "suggested_task": "",
                        "machine_work": [{"machine": "gpu-server", "goal": "nvidia-smi"}, {"machine": "x"}]})
    assert out["machine_work"] == [{"machine": "gpu-server", "goal": "nvidia-smi"}]
    text = answer_prompt("hi", {"history": [], "machines": [{"name": "gpu-server", "os": "linux", "connection": "ssh",
                                                             "gpu": "RTX 3090"}],
                                "machine_rounds_left": 0,
                                "observations": [{"machine": "gpu-server", "goal": "GPU", "outcome": "完成",
                                                  "steps": [{"say": "24GB", "command": "nvidia-smi"}],
                                                  "screen": "NVIDIA GeForce RTX 3090"}]})
    assert "gpu-server: linux, via ssh; gpu RTX 3090" in text and "cannot ask for more machine work" in text
    assert "$ nvidia-smi" in text and "NVIDIA GeForce RTX 3090" in text
    assert "gpu-server" not in answer_prompt("hi", {"history": []})


def test_instructions_say_look_only_or_changes(client):
    mid = _machine()
    b = _start(client, mid)
    with session_scope() as s:
        conv = s.get(Conversation, b["id"])
        turns = s.query(ConversationMessage).filter(ConversationMessage.conversation_id == conv.id,
                                                    ConversationMessage.author == "agent").order_by(
            ConversationMessage.id).all()
        assert "look-only" in bs_svc.instructions(s, conv, turns[0])
        assert "only as observed" in bs_svc.instructions(s, conv, turns[-1])
        bm.set_machines(s, conv, [mid], True)
        assert "allowed changes" in bs_svc.instructions(s, conv, turns[0])
        bm.set_machines(s, conv, [], False)
        assert "machine_work" not in bs_svc.instructions(s, conv, turns[0])


def test_stop_and_follow_up_cut_machine_work_short(client):
    mid = _machine()
    b, first = _first_turn_waits(client, mid)
    sid = _attach(first[0])
    # a follow-up: the machine work stops, the turn speaks with what it has, then the new round
    r = client.post(f"{API}/brainstorms/{b['id']}/messages", json={"text": "先别查了，直接说"})
    assert r.status_code == 201
    with session_scope() as s:
        assert s.get(TerminalSession, sid).agent["state"] == "stopped"
        assert bm.check(s) == [first[0]]
    turn = _turns(b["id"])[0]
    assert turn[1] == "pending" and turn[2]["machine_work"][0]["note"] == "Agent 被停下了"
    drain(10)
    assert "在 box 上看到" in _turns(b["id"])[0][3]
    # 停止 while a turn waits on a machine drops the turn
    b2, first2 = _first_turn_waits(client, mid)
    sid2 = _attach(first2[0])
    client.post(f"{API}/brainstorms/{b2['id']}/stop")
    assert _turns(b2["id"])[0][1] == "skipped"
    with session_scope() as s:
        assert s.get(TerminalSession, sid2).agent["state"] == "stopped"
    assert client.get(f"{API}/brainstorms/{b2['id']}").json()["thinking"] is False


def test_wait_limit_and_closed_terminals_let_the_turn_go_on(client):
    mid = _machine()
    b, first = _first_turn_waits(client, mid)
    sid = _attach(first[0])
    with session_scope() as s:
        terminal_svc.take_over(s, s.get(TerminalSession, sid))   # paused: the turn keeps waiting ...
        assert bm.check(s) == []
        # ... but not for ever
        assert bm.check(s, now=time.time() + bm.WAIT_LIMIT_SECONDS + 5) == [first[0]]
    job = _turns(b["id"])[0][2]["machine_work"][0]
    assert job["state"] == "stopped" and "20 分钟" in job["note"]
    drain(10)
    # a terminal that could not be opened: the turn speaks without that machine
    b2, first2 = _first_turn_waits(client, mid)
    with session_scope() as s:
        [(m, i, _, reuse)] = [x for x in bm.to_open(s) if x[0] == first2[0]]
        assert reuse is None   # terminals belong to one discussion
    with session_scope() as s:
        bm.attach(s, m, i, None, "没连上：机器关着")
        assert bm.check(s) == [first2[0]]
    job = _turns(b2["id"])[0][2]["machine_work"][0]
    assert job["state"] == "failed" and "机器关着" in job["note"]


def test_machines_are_admin_only_and_must_exist(client):
    mid = _machine()
    setup = client.get(f"{API}/brainstorms/setup").json()
    assert [m["name"] for m in setup["machines"]] == ["box"] and setup["machines"][0]["status"] == "unknown"
    obs = {"Authorization": "Bearer observer-token-1234567"}
    assert client.get(f"{API}/brainstorms/setup", headers=obs).json()["machines"] == []
    b = client.post(f"{API}/brainstorms", json={"topic": "x", "rounds": 1}).json()
    r = client.put(f"{API}/brainstorms/{b['id']}/machines", json={"machine_ids": [mid]}, headers=obs)
    assert r.status_code == 403
    assert client.put(f"{API}/brainstorms/{b['id']}/machines", json={"machine_ids": [999999]}).status_code == 422
    r = client.put(f"{API}/brainstorms/{b['id']}/machines", json={"machine_ids": [mid], "allow_changes": True})
    assert r.status_code == 200 and r.json()["options"]["machines"] == [mid] and r.json()["options"]["allow_changes"]
    assert any("可以改动机器" in m["text"] for m in r.json()["messages"] if m["author"] == "platform")


def test_end_to_end_over_ssh(client, sshd):  # noqa: F811 - fixture
    """The api's hub opens the terminal, the agent works in it, the turn speaks with what it saw."""
    mid = _ssh_machine(client, sshd)
    b = client.post(f"{API}/brainstorms", json={"topic": "看看机器", "rounds": 1, "machine_ids": [mid]}).json()
    end = time.time() + 60
    turns = []
    while time.time() < end:
        drain(5)
        turns = _turns(b["id"])
        if turns and turns[-1][1] == "done":
            break
        time.sleep(0.3)
    assert [t[1] for t in turns] == ["done", "done", "done"], turns
    job = turns[0][2]["machine_work"][0]
    assert job["state"] == "done" and "echo mock-agent-was-here" in sshd.typed
    assert "在 fake 上看到" in turns[0][3]
    t = client.get(f"{API}/terminals/{job['sid']}").json()
    assert t["agent"]["brainstorm"]["id"] == b["id"] and t["controller"] == "owner"
