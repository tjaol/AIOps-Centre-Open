"""Version 80: the answer area can see every platform detail (ADR-205).

The owner asked on 指令与回答 "how is the AI Ops Centre project using the two machines?" and the answer could not
know. Now the answering agent gets an overview of everything plus the detail of what the question is about:
machines (online, GPU, timetable warnings, terminals and the agent's commands, pending confirmations, take-overs,
机器档案), task machine runs, brainstorms on machines, projects, delivery, local CI, usage and cost, retros and
lessons, ideas, approvals, stop cards, agent settings, upgrades, phone push. Facts carry their source; what is not
given is named, and the agents are told not to guess.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.models import (
    Approval,
    Conversation,
    ConversationMessage,
    Machine,
    MachineBooking,
    Task,
    TaskRetro,
    TerminalChunk,
    TerminalSession,
    UsageRecord,
)
from app.services import bookings as bk
from app.services import platform_facts as pf
from app.services import platform_status
from tests.conftest import drain

API = "/api/v1"
GPU = {"ok": True, "at": datetime.now(UTC), "error": "",
       "gpus": [{"index": "0", "name": "NVIDIA GeForce RTX 3090", "util": 87.0, "mem_used": 20000.0,
                 "mem_total": 24576.0, "temp": 70.0}],
       "processes": [{"pid": 4242, "mem": 19000.0, "name": "python", "user": "laowang", "elapsed": "01:00:00",
                      "args": "python train.py --secret-flag"}]}


def _machines() -> tuple[int, int]:
    with session_scope() as s:
        gpu = Machine(name="实验室的训练服务器", os="linux", connection="ssh", addresses=["100.64.0.2"],
                      username="root", info={"gpu": "RTX 3090 24GB", "findings": [
                          {"at": "2026-12-13T19:58:00+00:00", "agent": "Claude", "goal": "看看环境",
                           "summary": "CUDA 12.4，conda 环境 torch 2.5 可用", "commands": ["nvidia-smi"],
                           "complete": True, "brainstorm": {"id": 1, "title": "要不要在 3090 上训小模型"}}]})
        mac = Machine(name="我家的mac", os="macos", connection="agent", info={"cpu": "Apple M2"})
        s.add_all([gpu, mac])
        s.flush()
        return gpu.id, mac.id


def _terminal(mid: int, *, task_id: int | None = None) -> int:
    with session_scope() as s:
        conv = Conversation(kind="terminal", title="终端")
        s.add(conv)
        s.flush()
        row = TerminalSession(machine_id=mid, machine_name="实验室的训练服务器", conversation_id=conv.id,
                              controller="agent",
                              agent={"goal": "装好依赖跑推理", "state": "running", "steps": 3, "max_steps": 60,
                                     "agent_id": "claude-01",
                                     **({"task": {"id": task_id, "title": "跑推理"}} if task_id else {})})
        s.add(row)
        s.flush()
        s.add_all([TerminalChunk(session_id=row.id, source="agent", data="pip install -r requirements.txt"),
                   TerminalChunk(session_id=row.id, source="machine", data="Successfully installed torch\r\n"),
                   TerminalChunk(session_id=row.id, source="agent", data="python infer.py")])
        s.add(ConversationMessage(conversation_id=conv.id, author="agent", role="operator", kind="step",
                                  status="done", text="要删缓存",
                                  data={"command": "rm -rf ~/.cache/huggingface", "confirm": "pending",
                                        "danger": "删除文件"}))
        s.add(ConversationMessage(conversation_id=conv.id, author="platform", kind="progress",
                                  text="你接管了终端，Agent 暂停。"))
        return row.id


def _ask(client, project, text: str, monkeypatch) -> tuple[str, dict]:
    from app.adapters.mock import MockAgentAdapter

    seen: list[dict] = []
    original = MockAgentAdapter.start_run

    async def spy(self, **kw):
        seen.append(kw["context"])
        return await original(self, **kw)

    monkeypatch.setattr(MockAgentAdapter, "start_run", spy)
    cid = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": text}).json()["id"]
    drain()
    conv = client.get(f"{API}/conversations/{cid}").json()
    dev = next(m for m in conv["messages"] if m["role"] == "developer")
    return seen[0]["platform"], dev


def test_machine_question_gets_machines_terminals_runs_and_profiles(client, project, monkeypatch):
    gid, mac = _machines()
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "跑推理"}).json()["id"]
    with session_scope() as s:
        t = s.get(Task, tid)
        t.metadata_json = {**t.metadata_json, "machines": [gid], "machine_run": {
            "active": False, "cycle": 1, "commit_sha": "abcdef1234", "since": "2026-12-13T20:20:00+00:00",
            "ended_at": "2026-12-13T20:40:00+00:00",
            "jobs": [{"machine_id": gid, "machine": "实验室的训练服务器", "os": "linux", "state": "done", "sid": 7,
                      "dir": "~/aiops/p1-demo", "summary": "推理 12 tok/s，显存 19GB",
                      "steps": [{"command": "python infer.py"}, {"command": "rm x", "not_run": "被拒绝"}]}]}}
        m = s.get(Machine, gid)
        bk.record_live(s, m, GPU, [{"kind": "unbooked", "level": "info", "text": "现在没有人预约，但 GPU 在用"}])
        s.add(MachineBooking(machine_id=gid, who="老王", purpose="训练 LoRA",
                             start_at=datetime.now(UTC) + timedelta(hours=1),
                             end_at=datetime.now(UTC) + timedelta(hours=3)))
        s.add(Conversation(kind="brainstorm", title="要不要在 3090 上训小模型",
                           options={"machines": [gid], "allow_changes": False}))
    sid = _terminal(gid, task_id=tid)

    status, dev = _ask(client, project, f"{project['name']} 这个项目用这两台机器用得怎么样？", monkeypatch)
    assert "实验室的训练服务器" in status and "我家的mac" in status
    assert "在线（" in status and "RTX 3090" in status and "laowang 的 python" in status
    assert "--secret-flag" not in status                     # command lines stay out of the prompt
    assert "现在没有人预约，但 GPU 在用" in status
    assert "下一条 老王" in status and "训练 LoRA" in status
    assert "CUDA 12.4" in status and "头脑风暴「要不要在 3090 上训小模型」" in status   # 机器档案 with its source
    assert f"终端 #{sid}" in status and "Agent 在操作" in status and "装好依赖跑推理" in status
    assert "pip install -r requirements.txt" in status and "python infer.py" in status
    assert "在等你确认一条危险命令：rm -rf ~/.cache/huggingface" in status
    assert "你接管过 1 次" in status
    assert f"任务 #{tid}「跑推理」" in status and "推理 12 tok/s" in status and "执行了 1 条命令" in status
    assert "只看不改" in status
    assert "machines" in dev["data"]["platform_topics"] and "projects" in dev["data"]["platform_topics"]


def test_unrelated_question_gets_only_the_overview(client, project, monkeypatch):
    _machines()
    status, dev = _ask(client, project, "登录页用的是什么框架？", monkeypatch)
    assert "算力：2 台机器" in status and "实验室的训练服务器" in status   # the overview line, always
    assert "机器档案" not in status and "终端：共" not in status
    assert "Not given in detail" in status and "算力" in status.split("Not given in detail")[1]
    assert dev["data"]["platform_topics"] == []


def test_task_detail_has_delivery_stop_card_retro_and_machine_run(client, project):
    gid, _ = _machines()
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "修 CI"}).json()["id"]
    with session_scope() as s:
        t = s.get(Task, tid)
        t.state, t.state_reason = "blocked", "machine_unreachable: 实验室的训练服务器：SSH 连不上"
        t.metadata_json = {**t.metadata_json, "machines": [gid], "pushed_branch": f"aiops/task-{tid}",
                           "pull_request_url": "https://github.com/x/y/pull/9"}
        s.add(TaskRetro(task_id=tid, project_id=project["id"], outcome="failed", score=20, rounds=2,
                        shortfalls=["机器连不上"]))
        text = platform_status.snapshot(s, project["id"], f"#{tid} 怎么了")
    assert "PR https://github.com/x/y/pull/9" in text and f"branch aiops/task-{tid}" in text
    assert "retrospective: failed, score 20" in text and "机器连不上" in text
    assert "目标机器 实验室的训练服务器" in text and "还没在机器上跑过" in text
    assert "created " in text


def test_every_subject_builds_with_data(client, project):
    """Each detail block runs on real rows without failing (a broken one would say 读取失败)."""
    gid, _ = _machines()
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "做点事"}).json()["id"]
    drain()
    with session_scope() as s:
        s.add(Approval(task_id=tid, category="final", target_hash="x" * 8, status="pending"))
        from app.models import AgentRun

        run = s.query(AgentRun).first()
        if run is not None:
            s.add(UsageRecord(run_id=run.id, project_id=project["id"], provider="claude_code", model="opus",
                              input_tokens=1000, output_tokens=500, estimated_cost=0.12, source_accuracy="reported"))
    words = " ".join(["机器", "项目", "预算", "CI", "经验", "点子", "审批", "失败", "模型", "头脑风暴", "升级",
                      "指令", "推送"])
    with session_scope() as s:
        text, given = pf.build(s, project["id"], words)
    assert "读取失败" not in text
    assert given == list(pf.TOPICS)
    assert f"任务 #{tid}" in text and "审批 #" in text
    assert "主力开发 Agent" in text and "思考强度" in text
    assert "平台不存推送记录" in text and "备份" in text


def test_detail_is_capped_and_what_was_left_out_is_named(client, project, monkeypatch):
    _machines()
    monkeypatch.setattr(pf, "DETAIL_CHARS", 300)
    with session_scope() as s:
        text, given = pf.build(s, project["id"], "机器 项目 预算")
    assert len(given) < 3 and "放不下了" in text


def test_live_reading_keeps_the_profile_and_monitor_marks_every_machine(client, monkeypatch):
    gid, mac = _machines()
    with session_scope() as s:
        bk.record_live(s, s.get(Machine, gid), GPU, [])
    with session_scope() as s:
        info = s.get(Machine, gid).info
        assert info["findings"][0]["summary"].startswith("CUDA") and info["live"]["online"] is True
        assert "args" not in info["live"]["gpu"]["processes"][0]
    from app.services.terminal_hub import hub

    monkeypatch.setattr(hub, "online", lambda machine_id: machine_id == mac)
    asyncio.run(bk.monitor_once())   # nothing is watched (no booking / share): presence is still written
    with session_scope() as s:
        assert s.get(Machine, mac).info["live"]["online"] is True
        assert s.get(Machine, gid).info["live"]["online"] is None      # SSH without a reading: unknown
        assert s.get(Machine, mac).info["cpu"] == "Apple M2"
        text = "\n".join(pf.machines_block(s))
    assert "我家的mac」：macos，小代理，在线（" in text
    assert "在线状态未知" in text


def test_stale_live_reading_is_not_trusted(client):
    gid, _ = _machines()
    with session_scope() as s:
        bk.record_live(s, s.get(Machine, gid), GPU, [], now=datetime.now(UTC) - timedelta(minutes=30))
    with session_scope() as s:
        m = s.get(Machine, gid)
        assert pf.machine_live(m) is None
        assert "在线状态未知" in "\n".join(pf.machines_block(s))


def test_topics_from_names_and_words(client, project):
    _machines()
    with session_scope() as s:
        assert "machines" in pf.topics_for(s, "实验室的训练服务器 最近在干嘛")
        assert pf.topics_for(s, "How much did it cost this week?") == ["usage"]
        assert "projects" in pf.topics_for(s, f"{project['name']} 到哪一步了")
        assert pf.topics_for(s, "你好") == []


def test_answer_prompt_asks_for_sources_and_no_guessing():
    from app.workflows import chat

    for prompt in (chat.DEVELOPER, chat.REVIEWER, chat.FOLLOW_UP):
        assert "never invent task numbers" in prompt and "no record of it" in prompt


def test_when_accepts_epoch_seconds_from_machine_runs():
    # ADR-204 stores machine_run "since"/"ended_at" as epoch floats; the machines block must not fail on them.
    at = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert pf.when(at.timestamp()) == pf.when(at)
    assert pf.when(int(at.timestamp())) == pf.when(at)
    assert pf.when(None) == "-"
