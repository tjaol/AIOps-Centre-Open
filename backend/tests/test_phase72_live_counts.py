"""ADR-193: the overview's numbers match the board and change without a page reload.

The owner (12 Dec): the overview showed 失败 / 阻塞 2 while the board showed nothing to handle. The two tasks were in
other projects (the tile counts every project, the board showed one); the tile now names them. A change that writes
no task event (deleting a task) now reaches open pages over the WebSocket as "data.changed"."""

from sqlalchemy import update

from app.api import ws as ws_module
from app.db import session_scope
from app.models import Conversation, ConversationMessage, Task

API = "/api/v1"
TOKEN = {"token": "test-token-123456"}


def _task(client, project_id: int, title: str, state: str | None = None) -> int:
    r = client.post(f"{API}/tasks", json={"project_id": project_id, "title": title, "acceptance_criteria": ["x"],
                                          "submit": False})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    if state:
        with session_scope() as s:
            s.execute(update(Task).where(Task.id == tid).values(state=state))
    return tid


def test_dashboard_names_the_projects_behind_failed_and_blocked(client):
    a = client.post(f"{API}/projects", json={"name": "工作疏忽预警"}).json()
    b = client.post(f"{API}/projects", json={"name": "文件名冲突合并助手"}).json()
    c = client.post(f"{API}/projects", json={"name": "CI 失败自动诊断卡"}).json()
    _task(client, a["id"], "done", "completed")
    _task(client, a["id"], "gone", "cancelled")
    _task(client, b["id"], "budget", "blocked")
    _task(client, c["id"], "conflict", "blocked")
    _task(client, c["id"], "crash", "failed")
    d = client.get(f"{API}/dashboard").json()
    assert d["task_states"].get("failed", 0) + d["task_states"].get("blocked", 0) == 3
    assert d["problem_projects"] == [
        {"project_id": b["id"], "name": "文件名冲突合并助手", "failed": 0, "blocked": 1},
        {"project_id": c["id"], "name": "CI 失败自动诊断卡", "failed": 1, "blocked": 1},
    ]
    # Every task the tile counts is on the board's 全部项目 view (GET /tasks without a project).
    shown = [t for t in client.get(f"{API}/tasks").json() if t["state"] in ("failed", "blocked")]
    assert len(shown) == 3


def test_fingerprint_moves_on_changes_that_write_no_event(client, project):
    tid = _task(client, project["id"], "to delete")
    before = ws_module.fingerprint()
    assert ws_module.fingerprint() == before            # stable while nothing changes
    assert client.delete(f"{API}/tasks/{tid}").status_code == 200
    after = ws_module.fingerprint()
    assert after != before
    client.patch(f"{API}/projects/{project['id']}", json={"name": "renamed"})
    assert ws_module.fingerprint() != after


def test_socket_signals_a_change_without_an_event(client, project, monkeypatch):
    monkeypatch.setattr(ws_module, "FINGERPRINT_EVERY_SECONDS", 0.0)
    tid = _task(client, project["id"], "to delete")
    latest = client.get(f"{API}/events/cursor").json()["latest_id"]
    with client.websocket_connect(f"{API}/ws/all?after_id={latest}") as ws:
        ws.send_json(TOKEN)
        assert client.delete(f"{API}/tasks/{tid}").status_code == 200
        msg = ws.receive_json()
    assert msg == {"event_id": latest, "event_type": "data.changed", "parts": ["work"]}


def test_each_part_moves_on_its_own(client, project):
    """ADR-229: the browser re-reads only what shows the part that changed."""
    def moved(change) -> list[str]:
        before = ws_module.fingerprints()
        change()
        after = ws_module.fingerprints()
        return [k for k in ws_module.PARTS if before[k] != after[k]]

    def say() -> None:
        with session_scope() as s:
            conv = Conversation(title="t", kind="question")
            s.add(conv)
            s.flush()
            s.add(ConversationMessage(conversation_id=conv.id, author="owner", text="hi"))

    assert moved(lambda: None) == []
    assert moved(lambda: _task(client, project["id"], "new")) == ["work"]
    assert moved(say) == ["talk"]
    assert moved(lambda: client.patch(f"{API}/settings", json={"approval_policy": "all"})) == ["setup"]
