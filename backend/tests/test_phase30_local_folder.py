"""Version 30 (ADR-125): the project's own folder with kickoff documents, Browse, edit and delete."""

import os

import docx
import pytest
from pptx import Presentation

from app.adapters.prompts import developer_prompt
from app.config import get_settings
from app.services import gitrepo, kickoff, localcopy
from tests.conftest import drain

API = "/api/v1"
OBSERVER = {"Authorization": "Bearer observer-token-1234567"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    (root / ".ssh").mkdir(parents=True)
    (root / "AppData").mkdir()
    (root / "Desktop").mkdir()
    monkeypatch.setenv("LOCAL_PROJECTS_ROOT", str(root))
    monkeypatch.setenv("LOCAL_PROJECTS_HOST_PATH", r"C:\Users\me")
    get_settings.cache_clear()
    localcopy._last_head.clear()
    yield root
    get_settings.cache_clear()


def _kickoff_folder(home, name="预演台"):
    folder = home / "Desktop" / name
    (folder / "资料").mkdir(parents=True)
    (folder / "handoff.md").write_text("# Handoff\n\nBuild the 预演台 rehearsal desk. Use SQLite.\n")
    d = docx.Document()
    d.add_heading("需求", level=1)
    d.add_paragraph("必须支持中文界面。")
    d.save(folder / "资料" / "需求说明.docx")
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "概念"
    slide.placeholders[1].text = "把风险变成开工前要问的问题"
    prs.save(folder / "概念讲述.pptx")
    (folder / "broken.pdf").write_bytes(b"not a pdf")
    (folder / "~$锁文件.docx").write_bytes(b"lock")
    return folder


def _deliver(client, pid, title="feature"):
    tid = client.post(f"{API}/tasks", json={"project_id": pid, "title": title,
                                            "acceptance_criteria": ["works"]}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    pending = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    if not pending:   # say why, instead of an IndexError
        task = client.get(f"{API}/tasks/{tid}").json()
        events = [(e["event_type"], e["payload"]) for e in client.get(f"{API}/tasks/{tid}/events").json()][-6:]
        pytest.fail(f"task {tid} is {task['state']} ({task['state_reason']}): {events}")
    appr = pending[0]
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    return tid


def test_browse_lists_folders_hides_system_ones_and_stays_inside(client, home):
    r = client.get(f"{API}/projects/browse").json()
    assert r["enabled"] and r["host_path"] == r"C:\Users\me" and r["parent"] is None
    assert [d["name"] for d in r["dirs"]] == ["Desktop"]
    _kickoff_folder(home)
    r = client.get(f"{API}/projects/browse", params={"path": "Desktop"}).json()
    assert r["dirs"] == [{"name": "预演台", "path": "Desktop/预演台"}] and r["parent"] == ""
    assert r["host_path"] == r"C:\Users\me\Desktop"
    for bad in ("..", "Desktop/../..", ".ssh", "AppData"):
        assert client.get(f"{API}/projects/browse", params={"path": bad}).status_code == 422
    assert client.get(f"{API}/projects/browse", headers=OBSERVER).status_code == 403


def test_browse_off_without_root(client):
    assert client.get(f"{API}/projects/browse").json()["enabled"] is False


def test_project_from_kickoff_folder(client, home):
    folder = _kickoff_folder(home)
    r = client.post(f"{API}/projects", json={"name": "预演台", "settings_json": {"local_folder": r"Desktop\预演台"}})
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["settings_json"]["local_folder"] == "Desktop/预演台"
    assert p["local_path"] == r"C:\Users\me\Desktop\预演台" and p["local_state"] == "ok"
    assert p["kickoff_docs"] == 3 and p["kickoff_missing"] == []
    assert (folder / "code" / "calc.py").is_file()           # demo repository, copied at once
    docs = {d["path"]: d for d in client.get(f"{API}/projects/{p['id']}/kickoff").json()["docs"]}
    assert set(docs) == {"handoff.md", "资料/需求说明.docx", "概念讲述.pptx", "broken.pdf"}
    assert docs["handoff.md"]["kinds"] == ["handoff"] and "requirements" in docs["资料/需求说明.docx"]["kinds"]
    assert docs["broken.pdf"]["error"]
    store = kickoff.store_dir(p["id"])
    assert "必须支持中文界面" in (store / docs["资料/需求说明.docx"]["file"]).read_text()
    assert "把风险变成开工前要问的问题" in (store / docs["概念讲述.pptx"]["file"]).read_text()
    # Every agent prompt points to the documents and quotes handoff and requirements.
    block = kickoff.prompt_block(p["id"])
    assert "aiops-kickoff/INDEX.md" in block and "Use SQLite" in block and "必须支持中文界面" in block
    prompt = developer_prompt("do it", {"task": {"id": 1, "title": "t", "kickoff": block}})
    assert "Use SQLite" in prompt


def test_kickoff_reaches_every_run_but_is_never_committed(client, home, monkeypatch):
    _kickoff_folder(home)
    p = client.post(f"{API}/projects", json={"name": "k", "settings_json": {"local_folder": "Desktop/预演台"}}).json()
    placed = []
    real = kickoff.place
    def spy(pid, dest):
        real(pid, dest)
        placed.append(str(dest))
        assert (dest / "aiops-kickoff" / "INDEX.md").is_file()

    monkeypatch.setattr(kickoff, "place", spy)
    _deliver(client, p["id"])
    # The developer's worktree and the reviewer's snapshot both got the documents.
    assert any("/worktrees/" in d for d in placed) and any("/worktrees/" not in d for d in placed)
    assert "aiops-kickoff" not in gitrepo.git(gitrepo.repo_path(p["id"]), "ls-files")


def test_a_handoff_alone_is_enough(client, home):
    (home / "Desktop" / "h").mkdir()
    (home / "Desktop" / "h" / "handoff.md").write_text("# Handoff\n\nBuild it.\n")
    p = client.post(f"{API}/projects", json={"name": "h", "settings_json": {"local_folder": "Desktop/h"}}).json()
    assert p["kickoff_missing"] == []
    assert "the handoff is the requirements" in kickoff.prompt_block(p["id"])


def test_folder_without_handoff_is_reported(client, home):
    (home / "Desktop" / "empty").mkdir()
    (home / "Desktop" / "empty" / "notes.md").write_text("some notes")
    p = client.post(f"{API}/projects", json={"name": "e", "settings_json": {"local_folder": "Desktop/empty"}}).json()
    assert p["kickoff_docs"] == 1 and p["kickoff_missing"] == ["handoff"]


def test_code_folder_follows_merges_and_keeps_local_changes(client, home):
    folder = _kickoff_folder(home)
    p = client.post(f"{API}/projects", json={"name": "c", "settings_json": {"local_folder": "Desktop/预演台"}}).json()
    code = folder / "code"
    _deliver(client, p["id"])
    localcopy.refresh_all()                                   # the api's background loop
    assert gitrepo.head_sha(code) == gitrepo.head_sha(gitrepo.repo_path(p["id"]))
    (code / "calc.py").write_text("# my own edit\n")
    _deliver(client, p["id"], "second")
    localcopy.refresh_all()
    assert (code / "calc.py").read_text() == "# my own edit\n"
    r = client.post(f"{API}/projects/{p['id']}/local-folder/sync").json()
    assert r["state"] == "skipped" and "changed files" in r["detail"]
    gitrepo.git(code, "checkout", "--", "calc.py")
    assert client.post(f"{API}/projects/{p['id']}/local-folder/sync").json()["detail"] == "updated"
    # Kickoff documents changed on disk are picked up by the loop.
    (folder / "handoff.md").write_text("# Handoff\n\nNow use PostgreSQL.\n")
    os.utime(folder / "handoff.md", (9e9, 9e9))
    localcopy.refresh_all()
    assert "PostgreSQL" in kickoff.prompt_block(p["id"])


def test_folder_rules(client, home):
    _kickoff_folder(home)
    bad = client.post(f"{API}/projects", json={"name": "x", "settings_json": {"local_folder": "Desktop/nope"}})
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_folder"
    bad = client.post(f"{API}/projects", json={"name": "x", "settings_json": {"local_folder": "../etc"}})
    assert bad.status_code == 422
    client.post(f"{API}/projects", json={"name": "a", "settings_json": {"local_folder": "Desktop/预演台"}})
    r = client.post(f"{API}/projects", json={"name": "b", "settings_json": {"local_folder": "Desktop/预演台"}})
    assert r.status_code == 409 and r.json()["code"] == "folder_in_use"


def test_no_folder_is_fine(client, project):
    assert project["local_state"] == "unset" and project["local_path"] == "" and project["kickoff_docs"] == 0
    r = client.post(f"{API}/projects/{project['id']}/local-folder/sync")
    assert r.status_code == 422 and r.json()["code"] == "folder_unset"


def test_edit_project(client, home):
    _kickoff_folder(home)
    p = client.post(f"{API}/projects", json={"name": "old"}).json()
    r = client.patch(f"{API}/projects/{p['id']}", json={"name": "new name", "description": "d"})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "new name" and r.json()["description"] == "d"
    # Choose the folder later, from Edit.
    r = client.patch(f"{API}/projects/{p['id']}", json={"settings_json": {"local_folder": "Desktop/预演台"}})
    assert r.status_code == 200 and r.json()["kickoff_docs"] == 3
    other = client.post(f"{API}/projects", json={"name": "taken"}).json()
    assert client.patch(f"{API}/projects/{other['id']}", json={"name": "new name"}).json()["code"] == "duplicate"
    # No tasks yet: repository and branch may change; the platform copy is made again.
    r = client.patch(f"{API}/projects/{p['id']}", json={"default_branch": "trunk"})
    assert r.status_code == 200 and not gitrepo.repo_path(p["id"]).exists()
    _deliver(client, p["id"])
    r = client.patch(f"{API}/projects/{p['id']}", json={"repo_url": "https://github.com/x/y"})
    assert r.status_code == 409 and r.json()["code"] == "repo_locked"
    r = client.patch(f"{API}/projects/{p['id']}", json={"default_branch": "trunk", "description": "e"})
    assert r.status_code == 200


def test_delete_project_keeps_folder(client, home):
    folder = _kickoff_folder(home)
    p = client.post(f"{API}/projects", json={"name": "gone",
                                             "settings_json": {"local_folder": "Desktop/预演台"}}).json()
    tid = _deliver(client, p["id"])
    assert client.delete(f"{API}/projects/{p['id']}").json()["code"] == "confirm_required"
    assert client.delete(f"{API}/projects/{p['id']}", params={"confirm": "gone"}).status_code == 204
    assert client.get(f"{API}/projects/{p['id']}").status_code == 404
    assert client.get(f"{API}/tasks/{tid}").status_code == 404
    assert not gitrepo.project_dir(p["id"]).exists()
    assert (folder / "handoff.md").is_file() and (folder / "code" / "calc.py").is_file()


def test_delete_refused_while_a_task_runs(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                            "acceptance_criteria": ["a"]}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    r = client.delete(f"{API}/projects/{project['id']}", params={"confirm": "p1"})
    assert r.status_code == 409 and r.json()["code"] == "project_busy"


def test_observer_cannot_delete(client, project):
    r = client.delete(f"{API}/projects/{project['id']}", params={"confirm": "p1"}, headers=OBSERVER)
    assert r.status_code == 403
