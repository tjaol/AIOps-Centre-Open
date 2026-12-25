"""ADR-176/177: the incubator's master switch. Off (the shipped default) = no idea round, no loop tasks."""
from datetime import UTC, datetime

from app.config import Settings
from app.db import session_scope
from app.services import ideas, incubator_loop, runtime_settings

API = "/api/v1"


def test_shipped_default_is_off(monkeypatch):
    monkeypatch.delenv("INCUBATOR_ENABLED", raising=False)
    assert Settings().incubator_enabled is False


def test_off_blocks_rounds_and_loop(client):
    assert client.patch(f"{API}/settings", json={"incubator_enabled": False}).status_code == 200
    try:
        # ADR-177: the switch stops only what runs by itself; a round the owner asks for still runs.
        r = client.post(f"{API}/incubator/ideas/round")
        assert r.status_code == 201, r.text
        assert client.get(f"{API}/incubator").json()["enabled"] is False
        assert client.get(f"{API}/incubator/ideas").json()["enabled"] is False
        with session_scope() as s:
            runtime_settings.update(s, {"incubator_ideas_at": "00:00"}, "admin")
            assert "round" not in ideas.tick(s, datetime.now(UTC))   # the round time has passed, still none
            assert incubator_loop.step(s) == []
            runtime_settings.update(s, {"incubator_ideas_at": ""}, "admin")
    finally:
        assert client.patch(f"{API}/settings", json={"incubator_enabled": True}).status_code == 200
    assert client.get(f"{API}/incubator").json()["enabled"] is True


def test_launch_and_usage_found_in_the_code(client, project):
    """ADR-177: the card's 启动项目 / 使用方法 come from the project's own start script and usage document."""
    from app.services import launch

    assert launch._best(["README.md", "docs/使用说明.md", "start.sh", "启动.cmd", "scripts/run_tests.sh",
                         "scripts/smoke.sh", "src/start.py", "setup.cmd"], launch._start_rank) == "启动.cmd"
    assert launch._best(["README.md", "docs/使用说明.md"], launch._usage_rank) == "docs/使用说明.md"
    assert launch._best(["scripts/run_tests.sh", "stop.cmd"], launch._start_rank) == ""

    from app.services import gitrepo
    with session_scope() as s:
        from app.models import Project
        p = s.get(Project, project["id"])
        repo = gitrepo.ensure_repo(p)
    (repo / "启动.cmd").write_text("@echo off\r\necho hi\r\n", encoding="utf-8")
    (repo / "README.md").write_text("# 用法\n双击 启动.cmd\n", encoding="utf-8")
    gitrepo.commit_all(repo, "start script")
    assert client.post(f"{API}/incubator/projects/{project['id']}", json={"stage": "trial"}).status_code == 201
    card = next(c for c in client.get(f"{API}/incubator").json()["projects"] if c["project_id"] == project["id"])
    assert card["launch"]["start_file"] == "启动.cmd" and card["launch"]["usage_file"] == "README.md"
    doc = client.get(f"{API}/incubator/projects/{project['id']}/usage").json()
    assert doc["file"] == "README.md" and "双击" in doc["content"]
