"""ADR-223: the chat feels like Claude Code desktop — each tool with what it gave back, the model and effort under
the input box, files dragged in and "@" project files, words sent while it works are queued, archive."""

from app.db import session_scope
from app.models import ConversationMessage
from tests.conftest import drain

API = "/api/v1"


def _ask(client, project, text, **extra):
    r = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": text, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _conv(client, cid):
    return client.get(f"{API}/conversations/{cid}").json()


def _answers(client, cid):
    return [m for m in _conv(client, cid)["messages"] if m["author"] == "agent"]


def test_each_tool_keeps_what_it_gave_back_and_the_model(client, project):
    c = _ask(client, project, "看看 README")
    drain()
    a = _answers(client, c["id"])[0]
    step = a["data"]["steps"][0]
    assert step["tool"] == "Read" and step["detail"] == "README.md" and "演示项目" in step["out"]
    assert a["data"]["model"] == "mock-chat"


def test_claude_tool_results_are_read_from_user_messages():
    from types import SimpleNamespace as NS

    from app.adapters.claude import TOOL_OUT_CHARS, tool_results

    msg = NS(content=[NS(tool_use_id="t1", content=[{"type": "text", "text": "x" * (TOOL_OUT_CHARS + 5)}],
                         is_error=False),
                      NS(tool_use_id="t2", content="no such file", is_error=True), NS(text="plain")])
    out = tool_results(msg)
    assert [o["id"] for o in out] == ["t1", "t2"]
    assert out[0]["text"].endswith("…") and len(out[0]["text"]) == TOOL_OUT_CHARS + 1
    assert out[1] == {"type": "tool_result", "id": "t2", "error": True, "text": "no such file"}
    assert tool_results(NS(content="just text")) == []


def test_model_and_effort_for_this_chat(client, project, monkeypatch):
    from app.workflows import agent_run

    seen = []
    real = agent_run._resolve_adapter

    async def spy(agent, model="", effort=""):
        seen.append((agent.id, model, effort))
        return await real(agent, model, effort)

    monkeypatch.setattr(agent_run, "_resolve_adapter", spy)
    c = _ask(client, project, "Q1", developer_agent_id="claude-01", model="claude-opus-5-5", effort="high")
    assert (c["model"], c["effort"]) == ("claude-opus-5-5", "high")
    drain()
    assert seen[-1] == ("claude-01", "claude-opus-5-5", "high")
    r = client.patch(f"{API}/conversations/{c['id']}", json={"effort": "turbo"})
    assert r.status_code == 400 and "effort" in r.text
    r = client.patch(f"{API}/conversations/{c['id']}", json={"model": "", "effort": ""})
    assert (r.json()["model"], r.json()["effort"]) == ("", "")
    client.patch(f"{API}/conversations/{c['id']}", json={"model": "claude-sonnet-5-5"})
    r = client.patch(f"{API}/conversations/{c['id']}", json={"developer_agent_id": "codex-01"})
    assert r.json()["model"] == ""   # the picked model was the other agent's


def test_archive_and_writing_brings_it_back(client, project):
    a = _ask(client, project, "留着")
    b = _ask(client, project, "归档我")
    drain()
    r = client.patch(f"{API}/conversations/{b['id']}", json={"archived": True})
    assert r.json()["archived"] is True
    ids = [c["id"] for c in client.get(f"{API}/conversations?archived=false").json()]
    assert a["id"] in ids and b["id"] not in ids
    assert [c["id"] for c in client.get(f"{API}/conversations?archived=true").json()] == [b["id"]]
    client.post(f"{API}/conversations/{b['id']}/messages", json={"text": "再说一句"})
    assert _conv(client, b["id"])["archived"] is False


def test_attachments_reach_the_agent(client, project, monkeypatch):
    from app.workflows import chat

    used = []
    real = chat._chat_workspace
    monkeypatch.setattr(chat, "_chat_workspace", lambda p, cid: used.append(real(p, cid)) or used[-1])
    r = client.post(f"{API}/conversations/uploads", files={"file": ("截 图.png", b"\x89PNG fake", "image/png")})
    assert r.status_code == 201, r.text
    up = r.json()
    assert up["name"] == "截_图.png" and up["size"] == 9 and up["type"] == "image/png"
    got = client.get(f"{API}/conversations/uploads/{up['token']}")
    assert got.status_code == 200 and got.content == b"\x89PNG fake" and got.headers["content-type"] == "image/png"
    assert client.get(f"{API}/conversations/uploads/{'0' * 32}").status_code == 404
    assert client.get(f"{API}/conversations/uploads/..%2Fetc").status_code == 404

    c = _ask(client, project, "", attachments=[up["token"]])   # a picture alone is a message too
    owner = _conv(client, c["id"])["messages"][0]
    assert owner["text"] == "（见附件）" and owner["data"]["attachments"][0]["token"] == up["token"]
    drain()
    placed = used[-1] / "_attachments" / f"{up['token'][:6]}-截_图.png"
    assert placed.read_bytes() == b"\x89PNG fake"
    from app.services import conversations as svc

    with session_scope() as s:
        later = (s.query(ConversationMessage).filter_by(conversation_id=c["id"])
                 .order_by(ConversationMessage.id.desc()).first())
        hist = svc.history(s, c["id"], later.id + 1)
    assert f"_attachments/{up['token'][:6]}-截_图.png" in hist[0]["text"]
    r = client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "", "attachments": ["nope"]})
    assert r.status_code == 404


def test_upload_limits(client, monkeypatch):
    from app.services import chat_files

    monkeypatch.setattr(chat_files, "MAX_BYTES", 10)
    r = client.post(f"{API}/conversations/uploads", files={"file": ("a.txt", b"x" * 11, "text/plain")})
    assert r.status_code == 400 and "太大" in r.text
    assert client.post(f"{API}/conversations/uploads", files={"file": ("a.txt", b"", "text/plain")}).status_code == 400


def test_at_lists_project_files(client, project, tmp_path):
    from app.services import gitrepo

    repo = gitrepo.repo_path(project["id"])
    repo.mkdir(parents=True, exist_ok=True)
    gitrepo.git(repo, "init", "-q", "-b", "main")
    for f in ("src/login/Login.tsx", "src/App.tsx", "README.md", "docs/login.md"):
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text("x")
    gitrepo.git(repo, "add", "-A")
    gitrepo.git(repo, "commit", "-q", "-m", "init")
    r = client.get(f"{API}/conversations/files", params={"project_id": project["id"], "q": "login"})
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"src/login/Login.tsx", "docs/login.md"}   # names starting with it, shortest first
    assert client.get(f"{API}/conversations/files", params={"project_id": project["id"], "q": "src/app"}).json() \
        == ["src/App.tsx"]
    assert client.get(f"{API}/conversations/files", params={"project_id": 9999}).status_code == 404


def test_words_sent_while_it_works_are_answered_together(client, project):
    c = _ask(client, project, "第一句")
    for text in ("第二句", "第三句"):
        client.post(f"{API}/conversations/{c['id']}/messages", json={"text": text})
    with session_scope() as s:
        waiting = (s.query(ConversationMessage)
                   .filter_by(conversation_id=c["id"], author="agent", status="pending").all())
        assert len(waiting) == 1   # not started yet: one answer for all three sentences
    drain()
    answers = _answers(client, c["id"])
    assert len(answers) == 1 and "第三句" in answers[0]["text"]
    # while an answer is being written, new words wait for it and are answered next
    with session_scope() as s:
        s.add(ConversationMessage(conversation_id=c["id"], author="agent", agent_id="claude-01", role="developer",
                                  kind="answer", status="running", data={"purpose": "follow_up"}))
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "第四句"})
    with session_scope() as s:
        rows = s.query(ConversationMessage).filter_by(conversation_id=c["id"], author="agent").all()
        assert sorted(m.status for m in rows) == ["done", "pending", "running"]
