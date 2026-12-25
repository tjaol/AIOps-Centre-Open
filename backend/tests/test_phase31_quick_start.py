"""Version 31 (ADR-126): quick start from one handoff Markdown file."""

import pytest

from app.config import get_settings
from app.services import kickoff
from tests.conftest import drain

API = "/api/v1"
HANDOFF = "# Handoff：预演台\n\n接任务时预演可能的疏忽。用 SQLite，先做命令行版。\n"


@pytest.fixture
def quick(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setenv("QUICK_PROJECTS_ROOT", str(root))
    monkeypatch.setenv("QUICK_PROJECTS_HOST_PATH", r"C:\Users\octo\Desktop\AIOpsCentre\projects")
    get_settings.cache_clear()
    yield root
    get_settings.cache_clear()


def test_one_handoff_file_is_enough(client, quick):
    r = client.post(f"{API}/projects/quick-start", json={"filename": "kickoff.md", "content": HANDOFF})
    assert r.status_code == 201, r.text
    body = r.json()
    p = body["project"]
    assert p["name"] == "预演台"
    assert body["folder"] == p["local_path"] == r"C:\Users\octo\Desktop\AIOpsCentre\projects\预演台"
    folder = quick / "预演台"
    assert (folder / "handoff.md").read_text() == HANDOFF        # renamed so it counts as the handoff
    assert (folder / "code" / "calc.py").is_file()
    assert p["kickoff_docs"] == 1 and p["kickoff_missing"] == []   # the handoff is the requirements
    assert "SQLite" in kickoff.prompt_block(p["id"])
    # The goal is planned right away; the planner's proposal waits for approval.
    goal = client.get(f"{API}/tasks/{body['goal_task_id']}").json()
    assert goal["metadata_json"]["kind"] == "goal"
    drain()
    assert client.get(f"{API}/tasks/{body['goal_task_id']}").json()["state"] == "awaiting_approval"


def test_same_title_twice_gets_its_own_project_and_folder(client, quick):
    a = client.post(f"{API}/projects/quick-start", json={"filename": "交接.md", "content": HANDOFF, "start": False})
    b = client.post(f"{API}/projects/quick-start", json={"filename": "交接.md", "content": HANDOFF, "start": False})
    assert a.json()["project"]["name"] == "预演台" and b.json()["project"]["name"] == "预演台 (2)"
    assert (quick / "预演台" / "交接.md").is_file() and (quick / "预演台 (2)" / "交接.md").is_file()
    assert a.json()["goal_task_id"] is None


def test_name_falls_back_to_the_file_name(client, quick):
    r = client.post(f"{API}/projects/quick-start",
                    json={"filename": "my/app: v2.md", "content": "no heading here", "start": False})
    assert r.json()["project"]["name"] == "app: v2"
    assert (quick / "app_ v2" / "handoff.md").is_file()     # ':' is not allowed in Windows folder names


def test_only_markdown_and_only_when_set_up(client, quick, monkeypatch):
    r = client.post(f"{API}/projects/quick-start", json={"filename": "deck.pptx", "content": "x"})
    assert r.status_code == 422 and r.json()["code"] == "not_markdown"
    monkeypatch.delenv("QUICK_PROJECTS_ROOT")
    get_settings.cache_clear()
    r = client.post(f"{API}/projects/quick-start", json={"filename": "h.md", "content": HANDOFF})
    assert r.status_code == 422 and r.json()["code"] == "quick_start_off"


def test_observer_cannot_quick_start(client, quick):
    r = client.post(f"{API}/projects/quick-start", json={"filename": "h.md", "content": HANDOFF},
                    headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 403
