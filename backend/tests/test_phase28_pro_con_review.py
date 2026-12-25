"""Version 28: pro/con review with a gap checklist; Claude A (Ultra) / B (Pro) naming (ADR-062)."""

from app.db import session_scope
from app.models import Approval
from tests.conftest import drain

API = "/api/v1"


def _task(client, project, scenario, *, challenge=True, dev="claude-01", rev="codex-01"):
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": scenario, "acceptance_criteria": ["works"],
        "developer_agent_id": dev, "reviewer_agent_id": rev,
        "metadata_json": {"mock_scenario": scenario, "challenge": challenge}}).json()["id"]
    assert client.post(f"{API}/tasks/{tid}/start").status_code == 200
    return tid


def _reviews(client, tid):
    return sorted(client.get(f"{API}/reviews", params={"task_id": tid}).json(), key=lambda r: r["id"])


def _final(tid):
    with session_scope() as db:
        a = db.query(Approval).filter_by(task_id=tid, category="final").one()
        return dict(a.snapshot)


def test_con_side_runs_after_the_pro_side_passes(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    tid = _task(client, project, "pass")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval"
    # Codex passed Claude A's work; Claude B (the only agent that neither wrote nor passed it) challenged it.
    assert task["challenger_agent_id"] == "claude-02"
    reviews = _reviews(client, tid)
    assert [(r["stance"], r["reviewer_agent_id"], r["verdict"]) for r in reviews] == [
        ("pro", "codex-01", "pass"), ("con", "claude-02", "pass")]
    snap = _final(tid)
    assert snap["review_id"] == reviews[0]["id"]
    assert snap["challenge"]["review_id"] == reviews[1]["id"] and snap["challenge"]["gaps"] == []


def test_con_objections_force_rework_and_are_checked_off_next_round(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    tid = _task(client, project, "challenge_rejects_once")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval"
    stances = [(r["stance"], r["verdict"], r["cycle"]) for r in _reviews(client, tid)]
    # cycle 1: pro rejects; cycle 2: pro passes, con objects; cycle 3: pro passes, con passes.
    assert stances == [("pro", "changes_requested", 1), ("pro", "pass", 2), ("con", "changes_requested", 2),
                       ("pro", "pass", 3), ("con", "pass", 3)]
    gaps = _final(tid)["challenge"]["gaps"]
    assert gaps and all(g["status"] == "closed" for g in gaps)
    # The developer's rework prompt got the con side's findings (the develop job carried that review).
    events = client.get(f"{API}/tasks/{tid}/events").json()
    assert any(e["event_type"] == "review.challenge_requested" for e in events)


def test_challenger_prefers_another_provider_and_never_the_author(client, project):
    """Claude A develops, Claude B reviews is impossible (same provider); with Codex developing and
    Claude A reviewing, the challenger is Claude B: a third agent, never the author or the passer."""
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    tid = _task(client, project, "pass", dev="codex-01", rev="claude-01")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["challenger_agent_id"] == "claude-02"


def test_without_a_third_agent_the_task_still_reaches_approval_and_says_so(client, project):
    tid = _task(client, project, "pass")       # claude-02 is disabled: no third agent
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    assert _final(tid)["challenge"] == {"skipped": "no third agent available", "gaps": []}


def test_off_by_default(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    tid = _task(client, project, "pass", challenge=None)
    drain()
    assert [r["stance"] for r in _reviews(client, tid)] == ["pro"]
    assert "challenge" not in _final(tid)
