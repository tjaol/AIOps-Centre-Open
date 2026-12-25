"""Incubator stages 4-5: total quota cap (ADR-190), graduation (ADR-182), 开工前预演 shadow mode (ADR-183),
cost board, monthly review, archive and revive."""

import json
from datetime import UTC, datetime, timedelta

import app.api.tasks as tasks_api
from app.db import session_scope
from app.models import AgentInstance, AgentRun, Project, Task, TaskRetro, UsageRecord
from app.services import (
    explain,
    graduation,
    incubator,
    incubator_loop,
    portfolio,
    rehearsal,
    runtime_settings,
    waiting,
)
from tests.conftest import drain

API = "/api/v1"
VAGUE_DESC = "导出功能要改进一下，让它更好用，顺便整理代码结构"


def _project(client, name, **body):
    r = client.post(f"{API}/projects", json={"name": name, **body})
    assert r.status_code == 201, r.text
    return r.json()


def _task(client, project_id, title="feature", **body):
    data = {"project_id": project_id, "title": title, "acceptance_criteria": ["works"],
            "metadata_json": {"mock_scenario": "pass"},
            "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01", **body}
    r = client.post(f"{API}/tasks", json=data)
    assert r.status_code == 201, r.text
    return r.json()


def _usage(s, project_id, task_id, tokens, at=None):
    run = AgentRun(task_id=task_id, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                   status="succeeded")
    s.add(run)
    s.flush()
    rec = UsageRecord(run_id=run.id, project_id=project_id, provider="claude_code", input_tokens=tokens,
                      output_tokens=0, source_accuracy="reported", estimated_cost=1.5)
    rec.created_at = at or datetime.now(UTC) + timedelta(minutes=1)   # counts from the enrolment on
    s.add(rec)


# --------------------------------------------------------------------------- ADR-190 total cap


def test_quota_follows_the_platform_limits():
    with session_scope() as s:
        q = portfolio.quota(s)
        assert q["how"] == "fallback" and q["cap"] == portfolio.FALLBACK_CAP and q["share"] == 30
        runtime_settings.update(s, {"daily_token_limit_claude_code": 6_000_000,
                                    "daily_token_limit_codex": 4_000_000}, "admin")
        q = portfolio.quota(s)
        assert q["how"] == "share" and q["platform_quota"] == 10_000_000 and q["cap"] == 3_000_000
        runtime_settings.update(s, {"incubator_daily_token_cap": 500_000}, "admin")
        assert portfolio.quota(s)["cap"] == 500_000 and portfolio.quota(s)["how"] == "fixed"
        runtime_settings.update(s, {"incubator_daily_token_cap": 0, "incubator_quota_share": 0}, "admin")
        assert portfolio.quota(s)["how"] == "off" and portfolio.quota(s)["cap"] == 0


def test_quota_from_accounts_own_limits_when_providers_have_none():
    with session_scope() as s:
        for a in s.query(AgentInstance).filter(AgentInstance.provider_id == "claude_code"):
            a.adapter = "claude_code"
            a.config_json = {**(a.config_json or {}), "daily_token_limit": 1_000_000}
    with session_scope() as s:
        total, source = portfolio.platform_quota(s)
        assert total >= 1_000_000 and source == "accounts"


def test_over_total_holds_incubated_tasks_not_the_platforms_own(client, project):
    pid = project["id"]
    other = _project(client, "platform-work")
    assert client.post(f"{API}/incubator/projects/{pid}", json={"stage": "building"}).status_code == 201
    task = _task(client, pid)
    mine = _task(client, other["id"])
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_daily_token_cap": 1000}, "admin")
        _usage(s, pid, task["id"], 1500)
        s.get(AgentInstance, "claude-01").adapter = "claude_code"
    with session_scope() as s:
        assert portfolio.over_total(s, pid).startswith(portfolio.TOTAL_PREFIX)
        assert portfolio.over_total(s, other["id"]) == ""   # the main platform's work is never held
    assert client.get(f"{API}/incubator").json()["quota"]["over"] is True
    assert client.post(f"{API}/tasks/{task['id']}/start").status_code == 200
    drain()
    t = client.get(f"{API}/tasks/{task['id']}").json()
    assert t["state"] == "blocked" and t["state_reason"].startswith(portfolio.TOTAL_PREFIX)
    with session_scope() as s:
        card = explain.explain(s, s.get(Task, task["id"]))
        assert card["headline"] == "孵化总额度到上限，晚点自动继续" and "自动继续" in card["fix"]
        assert waiting._cap_cleared(s, s.get(Task, task["id"])) is False
        # the usage leaves the 24-hour window: it carries on by itself
        for rec in s.query(UsageRecord).filter(UsageRecord.project_id == pid):
            rec.created_at = datetime.now(UTC) - timedelta(hours=25)
    with session_scope() as s:
        assert waiting._cap_cleared(s, s.get(Task, task["id"])) is True
    assert mine["state"] == "ready"


def test_loop_starts_no_trial_over_the_total(client, project):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    task = _task(client, pid)
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_daily_token_cap": 1000}, "admin")
        _usage(s, pid, task["id"], 5000)
    with session_scope() as s:
        assert incubator_loop.step(s) == []
        assert "孵化总额度用完" in incubator.record(s.get(Project, pid))["loop"]["last_issue"]
        assert s.query(Task).filter(Task.project_id == pid, Task.metadata_json.has_key("incubator_trial")).count() == 0


# --------------------------------------------------------------------------- ADR-182 graduation


def _graduating(client, pid, scores=(85, 90)):
    assert client.post(f"{API}/incubator/projects/{pid}", json={"stage": "evaluating"}).status_code == 201
    for sc in scores:
        client.post(f"{API}/incubator/projects/{pid}/evaluations", json={"score": sc})
    r = client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "graduating"})
    assert r.status_code == 200, r.text


def _proposal_files(body):
    def fake(db, task_id):
        return None, "", "sha", [(f"deliverables/task-{task_id}/graduation.json", json.dumps(body).encode(), True)]
    return fake


def test_graduation_flow_needs_the_owner(client, project, monkeypatch):
    pid = project["id"]
    platform = _project(client, "AIOps_Centre", repo_url="https://github.com/octo/AIOps_Centre.git")
    _graduating(client, pid)
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_enabled": False}, "admin")
        assert graduation.step(s) == [(pid, "notified:candidate")]   # pushed once
        assert graduation.step(s) == []                                # auto off: no proposal by itself
    card = next(c for c in client.get(f"{API}/incubator").json()["projects"] if c["project_id"] == pid)
    g = card["graduation"]
    assert [c["key"] for c in g["criteria"]] == ["stable", "useful", "fits", "affordable"]
    assert g["criteria"][0]["ok"] is True and g["ready"] is False

    # Not ready: the owner's approval is refused (and a platform actor never approves)
    r = client.post(f"{API}/incubator/projects/{pid}/graduation/approve", json={})
    assert r.status_code == 409 and "还没达到毕业标准" in r.json()["detail"]
    with session_scope() as s:
        try:
            graduation.approve(s, pid, actor="platform")
            raise AssertionError("platform approved a graduation")
        except Exception as exc:   # noqa: BLE001
            assert "本人" in str(exc)

    r = client.post(f"{API}/incubator/projects/{pid}/graduation/proposal")
    assert r.status_code == 201, r.text
    proposal_task = r.json()["task_id"]
    with session_scope() as s:
        t = s.get(Task, proposal_task)
        assert t.metadata_json["kind"] == "document" and "反方" in t.description and t.project_id == pid
        t.state = "completed"
    monkeypatch.setattr(tasks_api, "_deliverable_files", _proposal_files(
        {"switch": "rehearsal_mode", "default_on": False, "new_dependencies": [], "secrets": [], "network": [],
         "extra_token_pct": 0, "evidence": "影子模式命中 40%", "rollback": "关开关", "summary": "开工前预演"}))
    with session_scope() as s:
        assert (pid, "proposal") in graduation.step(s)
    assert client.post(f"{API}/incubator/projects/{pid}/graduation/wants", json={"wants": True}).status_code == 200
    with session_scope() as s:
        out = graduation.step(s)
        assert (pid, "notified:ready") in out
        assert graduation.step(s) == []   # pushed once
    card = next(c for c in client.get(f"{API}/incubator").json()["projects"] if c["project_id"] == pid)
    assert card["graduation"]["ready"] is True

    # 已毕业 only after the merge task
    r = client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "graduated"})
    assert r.status_code == 409 and "批准并入主平台" in r.json()["detail"]
    r = client.post(f"{API}/incubator/projects/{pid}/graduation/approve", json={"reason": "先影子模式"})
    assert r.status_code == 201, r.text
    merge = r.json()["task_id"]
    with session_scope() as s:
        t = s.get(Task, merge)
        assert t.project_id == platform["id"] and "默认关" in t.title and "OFF by default" in t.description
    r = client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "graduated"})
    assert r.status_code == 409 and f"#{merge}" in r.json()["detail"]
    with session_scope() as s:
        s.get(Task, merge).state = "completed"
    r = client.post(f"{API}/incubator/projects/{pid}/stage", json={"stage": "graduated"})
    assert r.status_code == 200 and r.json()["stage"] == "graduated"


def test_proposal_that_needs_network_does_not_fit(client, project, monkeypatch):
    pid = project["id"]
    _graduating(client, pid)
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_enabled": True}, "admin")
        out = graduation.step(s)
        assert (pid, "proposal_task") in out   # 自动孵化 on: the proposal is written by itself
        p = s.get(Project, pid)
        tid = incubator.record(p)["graduation"]["proposal_task"]
        s.get(Task, tid).state = "completed"
    monkeypatch.setattr(tasks_api, "_deliverable_files", _proposal_files(
        {"switch": "x_mode", "default_on": True, "network": ["api.example.com"], "extra_token_pct": 25}))
    with session_scope() as s:
        graduation.step(s)
        st = graduation.status(s, s.get(Project, pid))
        fits = next(c for c in st["criteria"] if c["key"] == "fits")
        cost = next(c for c in st["criteria"] if c["key"] == "affordable")
        assert not fits["ok"] and "默认是开的" in fits["detail"] and "联网" in fits["detail"]
        assert not cost["ok"] and "25.0%" in cost["detail"]


# --------------------------------------------------------------------------- ADR-183 开工前预演


def test_rehearsal_off_by_default_and_shadow_records_only(client, project):
    vague = _task(client, project["id"], title="改进导出", description=VAGUE_DESC,
                  acceptance_criteria=["更好用"])
    assert client.post(f"{API}/tasks/{vague['id']}/start").status_code == 200
    with session_scope() as s:
        assert "rehearsal" not in s.get(Task, vague["id"]).metadata_json   # off: nothing
        runtime_settings.update(s, {"rehearsal_mode": "shadow"}, "admin")
    again = _task(client, project["id"], title="改进导出 2", description=VAGUE_DESC,
                  acceptance_criteria=["更好用"])
    small = _task(client, project["id"], title="typo", description="fix a typo", 
                  acceptance_criteria=["README 里的拼写错误已改正"])
    for t in (again, small):
        assert client.post(f"{API}/tasks/{t['id']}/start").status_code == 200
    with session_scope() as s:
        r = s.get(Task, again["id"]).metadata_json["rehearsal"]
        assert r["size"] == "medium" and r["tokens"] == 0 and len(r["risks"]) <= rehearsal.MAX_NORMAL
        qs = {x.get("q") for x in r["risks"]}
        assert {"done", "who", "when"} <= qs   # all three questions left open
        assert s.get(Task, small["id"]).metadata_json["rehearsal"]["risks"] == []   # 小事不预演
    drain()
    with session_scope() as s:
        assert s.get(Task, again["id"]).state != "failed"   # shadow mode changes nothing


def test_rehearsal_hit_rate(client, project):
    with session_scope() as s:
        runtime_settings.update(s, {"rehearsal_mode": "shadow"}, "admin")
    ids = []
    for i in range(3):
        t = _task(client, project["id"], title=f"t{i}", description=VAGUE_DESC,
                  acceptance_criteria=["更好用"])
        client.post(f"{API}/tasks/{t['id']}/start")
        ids.append(t["id"])
    with session_scope() as s:
        def retro(tid, first_pass, shortfalls):
            s.query(TaskRetro).filter(TaskRetro.task_id == tid).delete()
            s.add(TaskRetro(task_id=tid, project_id=project["id"], outcome="completed", first_pass=first_pass,
                            shortfalls=shortfalls, tokens=1000))
        retro(ids[0], False, ["评审指出：需求理解有误，做出来的不是要的"])       # predicted (◇ premise)
        retro(ids[1], False, ["评审指出：数据库迁移漏了索引"])                     # not predicted
        retro(ids[2], True, [])                                                  # clean, but flagged
    st = client.get(f"{API}/incubator/rehearsal").json()
    assert st["mode"] == "shadow" and st["rehearsed"] >= 3
    assert st["problem_tasks"] == 2 and st["predicted"] == 1 and st["hit_rate"] == 0.5
    assert st["clean_tasks"] == 1 and st["flagged_clean"] == 1 and st["extra_cost_pct"] == 0.0


def test_rehearsal_module_feeds_graduation_evidence(client, project):
    pid = project["id"]
    _graduating(client, pid)
    assert client.post(f"{API}/incubator/projects/{pid}/module", json={"module": "rehearsal"}).status_code == 200
    with session_scope() as s:
        st = graduation.status(s, s.get(Project, pid))
        useful = next(c for c in st["criteria"] if c["key"] == "useful")
        cost = next(c for c in st["criteria"] if c["key"] == "affordable")
        assert st["module_name"] == "开工前预演" and not useful["ok"] and "样本" in useful["detail"]
        assert cost["ok"]   # rules only: 0 extra tokens
    assert client.post(f"{API}/incubator/projects/{pid}/module", json={"module": "nope"}).status_code == 422


# --------------------------------------------------------------------------- cost board, monthly, archive


def test_cost_board_and_monthly_review(client, project):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    client.post(f"{API}/incubator/projects/{pid}/evaluations", json={"score": 60})
    task = _task(client, pid)
    with session_scope() as s:
        used_at = datetime.now(UTC) + timedelta(minutes=1)
        _usage(s, pid, task["id"], 120_000, at=used_at)
    board = client.get(f"{API}/incubator/costs").json()
    row = board["projects"][0]
    assert row["tokens"] == 120_000 and row["tokens_per_point"] == 2000 and board["total_cost_usd"] == 1.5
    month = used_at.strftime("%Y-%m")
    rep = client.get(f"{API}/incubator/monthly", params={"month": month}).json()
    assert rep["totals"]["tokens"] == 120_000 and "孵化月报" in rep["markdown"] and "p1" in rep["markdown"]
    assert client.get(f"{API}/incubator/monthly", params={"month": "12/2026"}).status_code == 422
    with session_scope() as s:
        runtime_settings.update(s, {"digest_timezone": "UTC"}, "admin")
        first = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
        assert portfolio.monthly_tick(s, first) == "2026-12"
        assert portfolio.monthly_tick(s, first + timedelta(hours=1)) == ""   # once a month
        assert portfolio.monthly_tick(s, datetime(2027, 1, 2, 10, tzinfo=UTC)) == ""


def test_archive_and_revive(client, project):
    pid = project["id"]
    client.post(f"{API}/incubator/projects/{pid}", json={"stage": "trial"})
    with session_scope() as s:
        p = s.get(Project, pid)
        data = incubator.record(p)
        incubator._save(p, {**data, "loop": {"round": 2, "trial_task": 99, "last_issue": "x"}})
    r = client.post(f"{API}/incubator/projects/{pid}/revive", json={})
    assert r.status_code == 409 and "冻结或归档" in r.json()["detail"]
    r = client.post(f"{API}/incubator/projects/{pid}/archive", json={"reason": "不需要了"})
    assert r.status_code == 200 and r.json()["stage"] == "archived"
    with session_scope() as s:
        try:
            portfolio.revive(s, pid, actor="platform")
            raise AssertionError("platform revived a project")
        except Exception as exc:   # noqa: BLE001
            assert "本人" in str(exc)
    r = client.post(f"{API}/incubator/projects/{pid}/revive", json={"stage": "trial", "token_budget": 3_000_000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stage"] == "trial" and body["token_budget"] == 3_000_000
    assert body["loop"].get("trial_task") is None and body["loop"].get("round") == 2
    assert body["history"][-1]["reason"].startswith("复活")
