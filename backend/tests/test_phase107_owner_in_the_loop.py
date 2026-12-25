"""ADR-265 先对齐再开工, ADR-266 中途能看能改, ADR-267 一句话安排接力."""

import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.adapters.prompts import align_prompt, developer_prompt, reviewer_prompt
from app.db import session_scope
from app.models import AppSetting, Conversation, ConversationMessage, Job, Task
from app.services import align, cards, chat_files, midway, relay
from app.workflows.common import _task_snapshot
from tests.conftest import drain

API = "/api/v1"


def _set(key, value):
    with session_scope() as s:
        row = s.get(AppSetting, key)
        if row is None:
            s.add(AppSetting(key=key, value=value, updated_by="test"))
        else:
            row.value = value


@pytest.fixture
def ask_first():
    _set("align_first", True)


@pytest.fixture
def pushed(monkeypatch):
    """What would be sent to the phone."""
    out = []
    monkeypatch.setattr("app.services.notify.enabled", lambda session=None: True)
    monkeypatch.setattr("app.services.notify.in_quiet_hours", lambda session, now=None: False)
    monkeypatch.setattr("app.services.notify._dispatch", out.extend)
    return out


def _task(client, project, title="给首页做一个用量页面，给我自己看", scenario="pass", start=True, **meta):
    r = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": title, "description": "把两个账号的用量放在一起看，方便我决定谁先干活",
        "acceptance_criteria": [], "submit": True, "metadata_json": {"mock_scenario": scenario, **meta}})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    if start:
        r = client.post(f"{API}/tasks/{tid}/start")
        assert r.status_code == 200, r.text
    return tid


def _get(client, tid):
    return client.get(f"{API}/tasks/{tid}").json()


def _conv(client, cid):
    return client.get(f"{API}/conversations/{cid}").json()


def _cards(client, cid, kind):
    return [m for m in _conv(client, cid)["messages"] if m["kind"] == "card" and m["data"]["card"]["type"] == kind]


def _click(client, cid, mid, action, ok=True, **body):
    r = client.post(f"{API}/conversations/{cid}/cards/{mid}", json={"action": action, **body})
    assert (r.status_code == 200) is ok, r.text
    return r.json()


def _until(check, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError("did not happen in time")


def _conv_of(tid):
    with session_scope() as s:
        return s.get(Task, tid).metadata_json.get("conversation_id")


# --------------------------------------------------------------------------- 先对齐，再开工


def test_a_bigger_task_shows_a_sketch_before_it_starts(client, project, ask_first, pushed):
    tid = _task(client, project)
    drain()
    assert _get(client, tid)["state"] == "ready"   # nothing is written yet
    cid = _conv_of(tid)
    msg = _cards(client, cid, "align")[0]
    card = msg["data"]["card"]
    assert card["state"] == "open" and card["view"]["type"] == "html" and len(card["questions"]) == 2
    assert card["until"] and card["not_doing"] == ["不改别的页面"]
    file = client.get(f"{API}/conversations/uploads/{card['view']['token']}")
    assert "草图" in file.text and file.headers["content-type"].startswith("text/plain")   # never runs as a page
    row = next(w for w in client.get(f"{API}/waiting").json() if w["kind"] == "align")
    assert row["url"] == f"/answers/{cid}" and row["message_id"] == msg["id"]
    assert [m["event"] for m in pushed] == ["work.align"]

    out = _click(client, cid, msg["id"], "go", answers=["按月", ""], text="颜色跟总览一样")
    card = next(m for m in out["messages"] if m["id"] == msg["id"])["data"]["card"]
    assert card["state"] == "confirmed" and [a["a"] for a in card["answers"]] == ["按月", "先不做"]
    assert not [w for w in client.get(f"{API}/waiting").json() if w["kind"] == "align"]
    _click(client, cid, msg["id"], "go", ok=False)   # once
    with session_scope() as s:
        snap = _task_snapshot(s.get(Task, tid), "develop")
    for prompt in (developer_prompt("", {"task": snap}), reviewer_prompt("", {"task": snap, "diff": ""})):
        assert "Answer: 按月" in prompt and "颜色跟总览一样" in prompt and "草图：这里是一张表" in prompt
        assert "不改别的页面" in prompt
    drain()
    assert _get(client, tid)["state"] in ("awaiting_approval", "completed")
    assert len(_cards(client, cid, "align")) == 1   # not asked again


def test_small_clear_or_platform_work_starts_at_once(client, project, ask_first):
    with session_scope() as s:
        def make(**kw):
            meta = kw.pop("meta", {})
            t = Task(project_id=project["id"], title="t", description=kw.get("description", ""),
                     acceptance_criteria=kw.get("criteria", []), metadata_json=meta, priority=3)
            return align.wanted(s, t)
        assert not make(description="改按钮文字", criteria=["按钮写“保存”"])
        assert make(description="做一个新的统计页面，放在总览旁边，能看每个项目的用量")
        assert not make(description="加一个 sub()，和 add() 放在一起，出错时抛 TypeError",
                        criteria=["sub(3, 1) == 2", "sub('a', 1) 抛 TypeError"])   # what is done is written down
        for meta in ({"kind": "ci_fix"}, {"kind": "self_repair"}, {"parent_goal_id": 1}, {"chat_commit": "abc"},
                     {"incubator_loop": True}):
            assert not make(description="做一个新的统计页面，放在总览旁边，能看每个项目的用量", meta=meta)


@pytest.mark.parametrize("scenario,state", [("align_clear", "not_needed"), ("align_fail", "no_sketch")])
def test_nothing_to_ask_or_no_sketch_never_holds_the_work_up(client, project, ask_first, scenario, state):
    tid = _task(client, project, scenario=scenario)
    drain()
    t = _get(client, tid)
    assert t["metadata_json"]["align"]["state"] == state and t["state"] != "ready"
    assert "conversation_id" not in t["metadata_json"]   # no card, no conversation


def test_no_answer_goes_on_with_the_recommended_ones(client, project, ask_first):
    tid = _task(client, project)
    drain()
    cid = _conv_of(tid)
    msg = _cards(client, cid, "align")[0]
    with session_scope() as s:
        assert align.tick(s) == []
    with session_scope() as s:
        m = s.get(ConversationMessage, msg["id"])
        cards.update(s, m, {"until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()})
    with session_scope() as s:
        assert align.tick(s) == [msg["id"]]
    card = _cards(client, cid, "align")[0]["data"]["card"]
    assert card["state"] == "auto" and {a["by"] for a in card["answers"]} == {"platform"}
    assert _get(client, tid)["state"] == "queued"


def test_what_cannot_be_undone_keeps_waiting(client, project):
    with session_scope() as s:
        conv = Conversation(project_id=project["id"], title="清理", kind="question")
        s.add(conv)
        s.flush()
        p = align.parse({"understanding": "删旧数据", "questions": [
            {"question": "删哪些？", "options": ["一年前的", "全部"], "recommended": 7, "irreversible": True}]})
        card = cards.of(align.ask(s, conv, p, agent_id=None))
    assert card["until"] is None and card["questions"][0]["recommended"] == 0


def test_change_draws_it_again_and_a_lost_sketch_job_lets_go(client, project, ask_first):
    tid = _task(client, project)
    drain()
    cid = _conv_of(tid)
    _click(client, cid, _cards(client, cid, "align")[0]["id"], "change", ok=False)   # what should change?
    _click(client, cid, _cards(client, cid, "align")[0]["id"], "change", text="不要表，要两条横条")
    drain()
    first, second = _cards(client, cid, "align")
    assert first["data"]["card"]["state"] == "replaced" and second["data"]["card"]["state"] == "open"
    assert "不要表，要两条横条" in second["data"]["card"]["understanding"]
    assert "不要表" in align_prompt("", {"task": {}, "feedback": ["不要表"]})
    # the job that draws is gone (its worker died for good): the task does not wait for ever
    _click(client, cid, second["id"], "change", text="再改")
    with session_scope() as s:
        s.query(Job).filter_by(kind="align", status="queued").delete()
        t = s.get(Task, tid)
        align._save(t, at=(datetime.now(UTC) - timedelta(minutes=20)).isoformat())
    with session_scope() as s:
        assert tid in align.tick(s)
    assert _get(client, tid)["state"] == "queued"


def test_a_given_up_align_job_starts_the_task(client, project, ask_first, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr("app.workflows.align.gitrepo.head_sha", boom)
    tid = _task(client, project, start=False)
    client.post(f"{API}/tasks/{tid}/start")
    from app.workers.worker import run_one

    assert run_one("w")
    t = _get(client, tid)
    assert t["state"] == "queued" and t["metadata_json"]["align"]["state"] == "no_sketch"


def test_cancelled_task_closes_its_card(client, project, ask_first):
    tid = _task(client, project)
    drain()
    cid = _conv_of(tid)
    client.post(f"{API}/tasks/{tid}/cancel", json={})
    assert _cards(client, cid, "align")[0]["data"]["card"]["state"] == "closed"
    assert client.get(f"{API}/waiting").json() == []


def test_the_chat_agent_asks_with_the_same_card(client, project, ask_first):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "这是个大活：做用量页",
                                                  "mode": "accept_edits"}).json()
    drain()
    msg = _cards(client, c["id"], "align")[0]
    answer = [m for m in _conv(client, c["id"])["messages"] if m["author"] == "agent"][0]
    assert "aiops-align" not in answer["text"] and msg["data"]["card"]["view"]["type"] == "html"
    out = _click(client, c["id"], msg["id"], "skip")
    assert out["thinking"]
    drain()
    last = [m for m in _conv(client, c["id"])["messages"] if m["author"] == "agent"][-1]
    assert last["data"]["changes"]["files"][0]["path"] == "chat_notes.md"   # it works now
    assert len(_cards(client, c["id"], "align")) == 1


# --------------------------------------------------------------------------- 中途能看，随时能改


@pytest.mark.parametrize("text,change", [
    ("按钮改成绿色", True), ("别用表格，用卡片", True), ("标题再大一点。", True), ("怎么改成蓝的都行，别用红的", True),
    ("做到哪了", False), ("为什么用这个颜色", False), ("还要多久？", False), 
    ("好的", False), ("嗯", False), ("ok", False),
    ("", False)])
def test_a_change_is_told_apart_from_a_question(text, change):
    assert midway.is_change(text) is change


def test_words_reach_the_running_agent_and_the_first_version_shows(client, project, pushed, monkeypatch):
    monkeypatch.setattr("app.workflows.agent_run.CANCEL_POLL_SECONDS", 0.1)
    tid = _task(client, project, scenario="preview_and_words", start=False)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "做用量页",
                                                  "task_ids": [tid]}).json()
    drain()
    client.post(f"{API}/tasks/{tid}/start")
    worker = threading.Thread(target=drain)
    worker.start()
    preview = _until(lambda: _cards(client, c["id"], "preview"))[0]["data"]["card"]
    assert preview["ready"] == ["页面骨架"] and preview["view"]["type"] == "html"
    r = client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "按钮改成绿色"})
    assert r.status_code == 201 and not r.json()["thinking"]   # no second answer: it went to the agent
    words = _until(lambda: [m for m in _cards(client, c["id"], "words") if m["data"]["card"]["state"] != "waiting"])
    assert words[0]["data"]["card"]["items"][0]["task_id"] == tid
    worker.join(60)
    assert _cards(client, c["id"], "words")[0]["data"]["card"]["state"] == "done"
    t = _get(client, tid)
    assert t["metadata_json"]["owner_words"][0]["text"] == "按钮改成绿色"
    runs = [r for r in client.get(f"{API}/tasks/{tid}/runs").json() if r["role"] == "developer"]
    assert len(runs) == 1   # taken in by the same run, no new round
    diff = _diff(tid)
    assert "按钮改成绿色" in diff and "aiops-preview" not in diff   # done, and the pictures are not committed
    assert "work.preview" in [m["event"] for m in pushed]
    # merged: the result card, and one push for it instead of two
    appr = client.get(f"{API}/approvals?status=pending").json()[0]
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    assert _get(client, tid)["state"] == "completed"
    res = _cards(client, c["id"], "result")[0]
    assert res["data"]["card"]["view"]["type"] == "html" and res["data"]["card"]["delivered"]
    ends = [m["event"] for m in pushed if m["title"] in ("任务已合并", "做好了，看看是不是你要的")]
    assert ends == ["work.result"], [(m["event"], m["title"], m["url"]) for m in pushed]
    # 差一点: a new task goes on from it
    out = _click(client, c["id"], res["id"], "almost", text="数字再大一点")
    new = [x for x in out["tasks"] if x["id"] != tid]
    assert len(new) == 1 and "数字再大一点" in new[0]["title"] and new[0]["state"] == "queued"


def _diff(tid):
    from sqlalchemy import select

    from app.models import AgentRun, RunArtifact
    with session_scope() as s:
        return s.scalar(select(RunArtifact.content).join(AgentRun, AgentRun.id == RunArtifact.run_id).where(
            AgentRun.task_id == tid, RunArtifact.kind == "diff").order_by(RunArtifact.id.desc()).limit(1))


def test_words_said_during_the_review_are_not_merged_past(client, project):
    from app.workers.worker import run_chat, run_one

    tid = _task(client, project)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "做用量页",
                                                  "task_ids": [tid]}).json()
    while run_chat():
        pass
    assert run_one("w")   # the development
    assert _get(client, tid)["state"] == "reviewing"
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "按钮改成绿色"})
    assert run_one("w")   # the review passes, but the words were never read
    t = _get(client, tid)
    assert t["state"] == "rework" and "中途说的话" in t["state_reason"]
    with session_scope() as s:
        job = s.query(Job).filter_by(task_id=tid, status="queued").one()
        assert job.payload["human_feedback"][0]["suggestion"] == "按钮改成绿色"
    drain()
    assert _cards(client, c["id"], "words")[0]["data"]["card"]["state"] == "done"
    assert _get(client, tid)["state"] == "awaiting_approval"


def test_words_can_be_taken_back_until_they_are_read(client, project):
    tid = _task(client, project)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "做", "task_ids": [tid]}).json()
    from app.workers.worker import run_chat
    while run_chat():
        pass
    out = client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "帮我另外算一下电费"}).json()
    mid = [m for m in out["messages"] if m["kind"] == "card"][0]["id"]
    out = _click(client, c["id"], mid, "separate")
    assert out["thinking"]   # answered like any message
    with session_scope() as s:
        assert midway.texts(s.get(Task, tid)) == []
    out = client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "按钮改成绿色"}).json()
    mid = [m for m in out["messages"] if m["kind"] == "card"][-1]["id"]
    drain()
    _click(client, c["id"], mid, "separate", ok=False)


def test_stop_on_the_first_version_then_go_on_with_words(client, project, monkeypatch):
    monkeypatch.setattr("app.workflows.agent_run.CANCEL_POLL_SECONDS", 0.1)
    tid = _task(client, project, scenario="preview_and_words")
    worker = threading.Thread(target=drain)
    worker.start()
    cid = _until(lambda: _conv_of(tid))   # a task from the board gets a conversation for its cards
    msg = _until(lambda: _cards(client, cid, "preview"))[0]
    _click(client, cid, msg["id"], "stop")
    assert _get(client, tid)["state"] == "paused"
    worker.join(60)
    _click(client, cid, msg["id"], "fix", text="不要表格")
    t = _get(client, tid)
    assert t["state"] == "queued"
    with session_scope() as s:
        assert midway.texts(s.get(Task, tid)) == [f"#{tid} 不要表格"] or "不要表格" in midway.texts(s.get(Task, tid))[0]


def test_a_working_chat_hears_the_next_message(client, project, monkeypatch):
    monkeypatch.setattr("app.workflows.chat.MIDWAY_EVERY", 1)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "写笔记，等我说",
                                                  "mode": "accept_edits"}).json()
    worker = threading.Thread(target=drain)
    worker.start()
    _until(lambda: any(m["status"] == "running" for m in _conv(client, c["id"])["messages"]))
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "用中文写"})
    worker.join(60)
    msgs = _conv(client, c["id"])["messages"]
    answers = [m for m in msgs if m["author"] == "agent"]
    assert len(answers) == 1 and "中途听到：用中文写" in answers[0]["text"]
    assert [m for m in msgs if m["text"] == "用中文写"][0]["data"]["steered"] == answers[0]["id"]


def test_preview_does_not_follow_links_out_of_the_folder(tmp_path):
    folder = tmp_path / midway.FOLDER
    folder.mkdir()
    secret = tmp_path / "secret.md"
    secret.write_text("token")
    (folder / "first.md").symlink_to(secret)
    (folder / "first.json").write_text("{}")
    note, view = midway._read(folder, "first")
    assert note == {} and view is None


# --------------------------------------------------------------------------- 一句话安排接力


@pytest.mark.parametrize("text,plan", [
    ("加一个导出按钮，Claude 做完让 Codex 查，改到没问题再叫我", ("claude_code", "codex", False)),
    ("Codex 先做，Claude 查：把标题改短", ("codex", "claude_code", False)),
    ("把标题改短，做完让 Codex 审一下，没问题直接合并，不用叫我", ("claude_code", "codex", True)),
    ("让 Codex 查一下日志为什么报错", None),
    ("把标题改短", None),
    ("检查一下首页", None)])
def test_the_sentence_is_understood(client, project, text, plan):
    from app.models import AgentInstance
    with session_scope() as s:
        got = relay.parse(s, project["id"], text)
        if plan is None:
            assert got is None
        else:
            who = [s.get(AgentInstance, got[k]).provider_id for k in ("maker", "checker")]
            assert (*who, got["merge"]) == plan


def test_relay_goes_back_and_forth_and_calls_once(client, project, pushed):
    c = client.post(f"{API}/conversations", json={
        "project_id": project["id"], "text": "画给我看：加一行。Claude 做完让 Codex 查，改到没问题再叫我"}).json()
    assert c["mode"] == "auto" and _cards(client, c["id"], "relay")[0]["data"]["card"]["state"] == "running"
    drain()
    card = _cards(client, c["id"], "relay")[0]["data"]["card"]
    assert card["state"] == "finished"
    assert [s["kind"] for s in card["steps"]] == ["make", "check", "make", "check"]
    assert card["steps"][0]["agent_name"] != card["steps"][1]["agent_name"] and card["round"] == 2
    assert [f["state"] for f in card["findings"]] == ["fixed"]
    assert [m["event"] for m in pushed if m["event"] in ("work.result", "chat.done", "work.relay")] == ["work.result"]
    res = _cards(client, c["id"], "result")[0]
    assert res["data"]["card"]["view"]["type"] == "html" and not res["data"]["card"]["delivered"]
    with session_scope() as s:   # the checker saw the changed files, not the main branch
        conv = s.get(Conversation, c["id"])
        assert "raise ValueError" in (Path(chat_work_path(conv)) / "chat_notes.md").read_text()
    # 差一点: the same two go on
    _click(client, c["id"], res["id"], "almost", text="再加一行")
    drain()
    res = _cards(client, c["id"], "result")[-1]
    assert res["data"]["card"]["state"] == "open"
    out = _click(client, c["id"], res["id"], "accept")   # 就是它: tests, review, merge
    assert out["delivered"] and out["tasks"]


def chat_work_path(conv):
    from app.services import chat_work
    return chat_work.path(conv.project_id, conv.id)


def test_relay_stops_after_three_checks_and_asks(client, project, pushed):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "改一下",
                                                  "relay": {"maker": "codex-01", "checker": "claude-01"}}).json()
    with session_scope() as s:
        conv = s.get(Conversation, c["id"])
        conv.options = {**conv.options, "mock_scenario": "always_reject"}
    drain()
    msg = _cards(client, c["id"], "relay")[0]
    card = msg["data"]["card"]
    assert card["state"] == "need_owner" and card["round"] == 3 and card["maker"] == "codex-01"
    assert [w["kind"] for w in client.get(f"{API}/waiting").json()] == ["relay"]
    assert [m["event"] for m in pushed] == ["work.relay"]
    _click(client, c["id"], msg["id"], "show")
    res = _cards(client, c["id"], "result")[0]["data"]["card"]
    assert "没改完" in res["warn"]


def test_relay_delivers_by_itself_when_told_to(client, project):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "改一下",
                                                  "relay": {"merge": True}}).json()
    drain()
    out = _conv(client, c["id"])
    assert out["delivered"] and out["tasks"] and not _cards(client, c["id"], "result")


def test_relay_stop_switch_and_words(client, project, monkeypatch):
    from app.workers.worker import run_chat

    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "改一下",
                                                  "relay": {"maker": "claude-01", "checker": "codex-01"}}).json()
    assert run_chat()   # made; the check waits
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "标题也改短"})
    msg = _cards(client, c["id"], "relay")[0]
    r = client.post(f"{API}/conversations/{c['id']}/cards/{msg['id']}", json={"action": "switch", "text": "claude-01"})
    assert r.status_code == 400 and "no_reviewer" in r.text   # nobody checks their own work
    drain()
    card = _cards(client, c["id"], "relay")[0]["data"]["card"]
    assert card["state"] == "finished"
    with session_scope() as s:
        text = (Path(chat_work_path(s.get(Conversation, c["id"]))) / "chat_notes.md").read_text()
    assert "标题也改短" in text   # said during the check: the maker did another round
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "改一下", "relay": {}}).json()
    out = client.post(f"{API}/conversations/{c['id']}/stop").json()
    card = next(m for m in out["messages"] if m["kind"] == "card")["data"]["card"]
    assert card["state"] == "stopped" and not out["thinking"]
    assert drain() == 0


def test_review_command_reads_what_the_chat_changed(client, project, monkeypatch):
    seen = {}
    from app.adapters.mock import MockAgentAdapter
    real = MockAgentAdapter.start_run

    async def spy(self, **kw):
        if kw["context"].get("purpose") == "review":
            seen["diff"] = kw["context"].get("chat_diff")
            seen["file"] = (Path(kw["workspace"]) / "chat_notes.md").read_text()
        return await real(self, **kw)
    monkeypatch.setattr(MockAgentAdapter, "start_run", spy)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "加一行笔记",
                                                  "mode": "accept_edits"}).json()
    drain()
    client.post(f"{API}/conversations/{c['id']}/review")
    drain()
    assert "加一行笔记" in seen["diff"] and "加一行笔记" in seen["file"]


def test_a_long_answer_calls_the_phone(client, project, pushed):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "加一行",
                                                  "mode": "accept_edits"}).json()
    with session_scope() as s:
        m = s.query(ConversationMessage).filter_by(conversation_id=c["id"], author="agent").one()
        m.created_at = datetime.now(UTC) - timedelta(seconds=90)
    drain()
    assert [m["event"] for m in pushed] == ["chat.done"] and "做完了" in pushed[0]["title"]
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "再加一行"})
    drain()
    assert len(pushed) == 1   # a quick one does not


def test_views_are_kept_small_and_safe():
    assert cards.save_view("x.svg", "<svg onload=alert(1)>") is None
    assert cards.save_view("x.html", "  ") is None
    v = cards.save_view("x.html", "a" * (cards.MAX_VIEW_CHARS + 10))
    assert chat_files.path(v["token"])[0].stat().st_size == cards.MAX_VIEW_CHARS


def test_a_savepoint_does_not_send_or_lose_a_push(client, pushed):
    from app.services import notify
    with session_scope() as s:
        notify.collect_page(s, "一", "", "/", "x")
        with s.begin_nested():
            pass
        nested = s.begin_nested()
        nested.rollback()
        time.sleep(0.1)
        assert pushed == [] and len(s.info["aiops_notify"]) == 1
    _until(lambda: [m["title"] for m in pushed] == ["一"])


def test_the_board_says_it_waits_for_the_owner(client, project, ask_first):
    tid = _task(client, project)
    drain()
    assert _get(client, tid)["waiting_on"] == "confirm"
    cid = _conv_of(tid)
    _click(client, cid, _cards(client, cid, "align")[0]["id"], "skip")
    assert _get(client, tid)["waiting_on"] is None
