"""ADR-163: a platform error that comes back becomes a fix task for the platform itself (task #18, Dec 7:
AbsoluteLinkError in review, and "重试" could not help)."""

import tarfile

from sqlalchemy import select

from app.db import session_scope
from app.models import Job, Task
from app.services import selfrepair
from app.workflows import pipeline
from tests.conftest import drain

API = "/api/v1"


def _broken_review(job):
    def deep_in_the_platform():
        raise tarfile.AbsoluteLinkError(tarfile.TarInfo(".ci-venv/bin/python3"))
    deep_in_the_platform()


def _setup(client, monkeypatch, delivery=None):
    platform = client.post(f"{API}/projects", json={"name": "platform itself"}).json()
    if delivery:
        with session_scope() as s:
            from app.models import Project
            p = s.get(Project, platform["id"])
            p.settings_json = {**p.settings_json, "delivery": delivery}
    client.patch(f"{API}/settings", json={"self_repair_project_id": platform["id"]})
    work = client.post(f"{API}/projects", json={"name": "work"}).json()
    monkeypatch.setitem(pipeline.HANDLERS, "review", _broken_review)
    body = {"project_id": work["id"], "title": "feature", "acceptance_criteria": ["works"],
            "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}
    task = client.post(f"{API}/tasks", json=body).json()
    client.post(f"{API}/tasks/{task['id']}/start")
    drain(100, wait_deferred=60)
    return platform, task


def test_the_same_platform_error_twice_makes_one_fix_task_and_no_useless_retry(client, monkeypatch):
    platform, task = _setup(client, monkeypatch)
    t = client.get(f"{API}/tasks/{task['id']}").json()
    assert t["state"] == "failed"
    defect = t["metadata_json"]["platform_defect"]
    assert defect["where"].startswith("AbsoluteLinkError at app/")   # the deepest frame in the platform code
    assert "重试解决不了" in t["state_reason"] and f"#{defect['fix_task_id']}" in t["state_reason"]
    fix = client.get(f"{API}/tasks/{defect['fix_task_id']}").json()
    assert fix["project_id"] == platform["id"] and fix["state"] == "draft"   # no PR delivery: waits for the owner
    assert fix["metadata_json"]["kind"] == "self_repair"
    assert "AbsoluteLinkError" in fix["description"] and "Traceback" in fix["description"]
    with session_scope() as s:
        reviews = s.scalars(select(Job).where(Job.task_id == task["id"], Job.kind == "review")).all()
    assert len(reviews) <= 2   # once seen twice, not queued again and again
    # A person retries anyway: still broken, the same fix task is named, no second one is made.
    client.post(f"{API}/tasks/{task['id']}/retry")
    drain(100, wait_deferred=60)
    t = client.get(f"{API}/tasks/{task['id']}").json()
    assert t["metadata_json"]["platform_defect"]["fix_task_id"] == defect["fix_task_id"]
    with session_scope() as s:
        fixes = [x for x in s.scalars(select(Task)) if (x.metadata_json or {}).get("kind") == "self_repair"]
    assert len(fixes) == 1


def test_pull_request_delivery_starts_the_fix_by_itself(client, monkeypatch):
    platform, task = _setup(client, monkeypatch, delivery="pull_request")
    defect = client.get(f"{API}/tasks/{task['id']}").json()["metadata_json"]["platform_defect"]
    fix = client.get(f"{API}/tasks/{defect['fix_task_id']}").json()
    assert fix["state"] not in ("draft",)


def test_signature_ignores_the_message_and_keeps_the_place():
    trace = ('Traceback (most recent call last):\n  File "/srv/app/workflows/review.py", line 10, in run\n'
             '  File "/srv/app/services/gitrepo.py", line 363, in export_snapshot\n')
    a = selfrepair.signature("AbsoluteLinkError: 'x/bin/python3' is a link", trace)
    b = selfrepair.signature("AbsoluteLinkError: 'y/bin/python' is a link", trace)
    assert a == b and a[1] == "AbsoluteLinkError at app/services/gitrepo.py:export_snapshot"


def test_off_switch(client, monkeypatch):
    client.patch(f"{API}/settings", json={"self_repair": False})
    _, task = _setup(client, monkeypatch)
    assert "platform_defect" not in client.get(f"{API}/tasks/{task['id']}").json()["metadata_json"]
