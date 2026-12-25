"""Version 66: logic audit of the answer area, delivery retries and the learning loop (ADR-181).

Each test failed before its fix: a state with no way out, or a record that said something untrue.
"""

import subprocess
from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.models import ConversationMessage, Job, Task, TaskRetro
from app.services import conversations as conv_svc
from app.services import gitrepo, learning
from app.workers import queue
from tests.conftest import drain
from tests.test_phase7_github import _approve, _project, _to_approval, remote  # noqa: F401

API = "/api/v1"


def _start(client, project, scenario):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": scenario,
                                           "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


# --------------------------------------------------------------------------- delivery


def test_a_crash_in_the_delivery_blocks_the_task_and_retry_delivers(client, remote, monkeypatch):  # noqa: F811
    """A push that hangs past its timeout raised TimeoutExpired, which the delivery does not catch. The task
    could not go from awaiting_approval to failed, so it stayed there for ever: approval used, no job, no card."""
    bare, _ = remote
    project = _project(client, bare)
    tid, appr = _to_approval(client, project)
    real_push = gitrepo.push_task_branch

    def hang(*a, **kw):
        raise subprocess.TimeoutExpired(["git", "push"], 600)

    monkeypatch.setattr(gitrepo, "push_task_branch", hang)
    _approve(client, appr)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked", task
    assert task["metadata_json"]["last_failure_kind"] == "delivery_failed"
    assert "TimeoutExpired" in task["state_reason"]
    assert client.get(f"{API}/tasks/{tid}/explain").json()["kind"] == "delivery_failed"
    monkeypatch.setattr(gitrepo, "push_task_branch", real_push)
    r = client.post(f"{API}/tasks/{tid}/retry")
    assert r.status_code == 200 and r.json()["state"] == "awaiting_approval", r.text
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"


def test_a_delivery_whose_worker_keeps_dying_is_blocked_not_stranded(client, project):
    tid = _start(client, project, "pass")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    # Approved, but the delivery job is not run here: below its worker is "lost" on its last attempt.
    assert client.post(f"{API}/approvals/{appr['id']}/approve",
                       json={"target_hash": appr["target_hash"]}).status_code == 200
    with session_scope() as s:
        job = s.query(Job).filter(Job.task_id == tid, Job.kind == "deliver").one()
        job.status, job.attempts = "running", job.max_attempts
        job.locked_by, job.lease_expires_at = "dead-worker", datetime.now(UTC) - timedelta(minutes=1)
    with session_scope() as s:
        queue.reap_expired(s)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "delivery_failed", task
    assert client.post(f"{API}/tasks/{tid}/retry").status_code == 200
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"


def test_a_lost_self_review_does_not_stay_pending(client, project):
    tid = _start(client, project, "pass")
    with session_scope() as s:
        retro = TaskRetro(task_id=tid, project_id=project["id"], outcome="completed", reflection_status="pending")
        s.add(retro)
        s.flush()
        s.add(Job(task_id=tid, kind="reflect", status="running", attempts=3, max_attempts=3, payload={},
                  dedupe_key=f"reflect-test-{tid}", locked_by="dead", lease_expires_at=datetime.now(UTC)
                  - timedelta(minutes=1)))
    with session_scope() as s:
        queue.reap_expired(s)
    with session_scope() as s:
        retro = s.query(TaskRetro).filter(TaskRetro.task_id == tid).one()
        assert retro.reflection_status == "failed"


# --------------------------------------------------------------------------- answer area


def test_a_task_that_fails_for_good_is_not_announced_as_retrying_and_gets_a_conclusion(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 0})
    r = client.post(f"{API}/tasks/batch", json={"start": True, "tasks": [
        {"project_id": project["id"], "title": "crashes", "metadata_json": {"mock_scenario": "dev_crash"}}]})
    tid = r.json()[0]["id"]
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "do it",
                                                   "task_ids": [tid]}).json()
    drain(200)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "failed"
    c = client.get(f"{API}/conversations/{c['id']}").json()
    texts = [m["text"] for m in c["messages"]]
    assert not any("平台会自动重试" in t for t in texts), texts
    assert any("停下了" in t for t in texts), texts
    concl = [m for m in c["messages"] if m["kind"] == "conclusion"]
    assert len(concl) == 1 and concl[0]["status"] == "done", c["messages"]
    assert concl[0]["data"]["outcome"] == {str(tid): "failed"}


def test_an_announced_retry_that_does_not_happen_is_corrected(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 1})
    r = client.post(f"{API}/tasks/batch", json={"start": True, "tasks": [
        {"project_id": project["id"], "title": "crashes", "metadata_json": {"mock_scenario": "dev_crash"}}]})
    tid = r.json()[0]["id"]
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "do it",
                                                   "task_ids": [tid]}).json()
    drain(200)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "failed"
    msgs = client.get(f"{API}/conversations/{c['id']}").json()["messages"]
    texts = [m["text"] for m in msgs]
    retrying = [i for i, t in enumerate(texts) if "平台会自动重试" in t]
    stopped = [i for i, t in enumerate(texts) if "停下了" in t]
    assert retrying and stopped and stopped[-1] > retrying[-1], texts
    assert [m["kind"] for m in msgs].count("conclusion") == 1


def test_a_reply_whose_worker_keeps_dying_stops(client, project):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "hi"}).json()
    with session_scope() as s:
        msg = s.query(ConversationMessage).filter(ConversationMessage.conversation_id == c["id"],
                                                  ConversationMessage.status == "pending").order_by(
            ConversationMessage.id).first()
        msg.status, msg.attempts = "running", conv_svc.MAX_ATTEMPTS
        msg.locked_until = datetime.now(UTC) - timedelta(minutes=1)
        mid = msg.id
    with session_scope() as s:
        conv_svc.claim_next(s)
    with session_scope() as s:
        msg = s.get(ConversationMessage, mid)
        assert msg.status == "failed" and msg.kind == "error" and "再问一次" in msg.text


# --------------------------------------------------------------------------- learning loop


def test_dispatch_by_results_ignores_simulated_runs(client, project):
    with session_scope() as s:
        for i, (agent, sim, fp) in enumerate([("claude-01", True, True)] * 4 + [("claude-02", False, True)] * 3
                                             + [("claude-01", False, False)] * 3):
            t = Task(project_id=project["id"], title=f"api {i}", state="completed")
            s.add(t)
            s.flush()
            s.add(TaskRetro(task_id=t.id, project_id=project["id"], outcome="completed", category="backend",
                            score=100 if fp else 50, rounds=1 if fp else 3, first_pass=fp, simulated=sim,
                            developer_agent_id=agent))
    with session_scope() as s:
        fit = learning.developer_fit(s, ["claude-01", "claude-02"], "backend")
    assert fit["claude-01"][1] == 3 and fit["claude-02"][0] > fit["claude-01"][0], fit


def test_platform_mistakes_added_later_reach_an_installed_platform(client, monkeypatch):
    """The first seed marked itself done once, so the mistakes added after Dec 7 (ADR-173, ADR-175) never
    became lessons on an installed platform. A lesson the owner deleted stays deleted."""
    from app.config import get_settings
    from app.models import AppSetting, Lesson
    from app.services import distill

    monkeypatch.setattr(get_settings(), "lesson_seed", True)
    first = distill.PLATFORM_MISTAKES[:distill.SEED_V1_COUNT]
    with session_scope() as s:   # what the Dec 7 version left behind: the first four, marked True
        for m in first:
            x = learning.add_lesson(s, project_id=None, text=m["rule"], origin="manual", category=m["category"])
            x.title = m["title"]
        s.add(AppSetting(key=distill.SEED_KEY, value=True, updated_by="platform"))
    with session_scope() as s:   # the owner deleted one of them
        s.delete(s.query(Lesson).filter(Lesson.title == first[0]["title"]).one())
    with session_scope() as s:
        assert distill.seed(s) == len(distill.PLATFORM_MISTAKES) - len(first)
    with session_scope() as s:
        titles = {x.title for x in s.query(Lesson).all()}
        assert {m["title"] for m in distill.PLATFORM_MISTAKES[len(first):]} <= titles
        assert first[0]["title"] not in titles
        assert distill.seed(s) == 0
