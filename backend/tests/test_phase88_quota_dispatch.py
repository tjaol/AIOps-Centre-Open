"""Version 88: work goes to the Claude account with more of its real plan quota left (ADR-220, 智能分配)."""

from datetime import UTC, datetime, timedelta

from app.adapters.claude import rate_limit_payload, usage_rows
from app.db import session_scope
from app.models import AgentInstance, AgentRun, Task, TaskEvent, UsageRecord
from app.services import assignment, preferred, quota
from app.services.events import append_event

API = "/api/v1"


def _claude_accounts(*, b_enabled=True):
    """Both Claude accounts on the real adapter (no run is started in these tests) and healthy."""
    with session_scope() as s:
        for aid in ("claude-01", "claude-02"):
            a = s.get(AgentInstance, aid)
            a.adapter, a.health, a.enabled = "claude_code", "healthy", (aid == "claude-01" or b_enabled)


def _reading(agent_id, used_pct, *, window="five_hour", reset_in=timedelta(hours=2), status="allowed",
             source="run"):
    with session_scope() as s:
        a = s.get(AgentInstance, agent_id)
        quota.record(s, a, window, used_pct=used_pct, resets_at=datetime.now(UTC) + reset_in, status=status,
                     source=source)


def _task(client, project, title="add a login page"):
    return client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title}).json()["id"]


def _pick(tid, role="developer", exclude_provider=None):
    with session_scope() as s:
        a = assignment.choose_agent(s, task=s.get(Task, tid), role=role, exclude_provider=exclude_provider)
        return a.id if a else None


def test_reads_the_sdk_rate_limit_event_and_the_usage_report():
    class Info:
        status, resets_at, rate_limit_type, utilization = "allowed_warning", 1_800_000_000, "seven_day", 0.83

    assert rate_limit_payload(Info()) == {"type": "rate_limit", "status": "allowed_warning",
                                          "resets_at": 1_800_000_000, "window": "seven_day", "utilization": 0.83}
    lines = ['{"type":"system","subtype":"init"}', "not json",
             '{"type":"assistant","message":{"content":[]},"usage_report":{"session":{},"rate_limits":{"limits":['
             '{"kind":"session","group":"session","percent":23.5,"resets_at":"2026-12-19T15:00:00Z","severity":"normal",'
             '"is_active":true},{"kind":"weekly_all","group":"weekly","percent":41,"resets_at":"2026-12-22T00:00:00Z",'
             '"severity":"normal","is_active":false},{"kind":"weekly_scoped","group":"weekly","percent":70,'
             '"resets_at":null,"scope":{"model":{"display_name":"Opus"}},"severity":"warning","is_active":false}]}}}']
    rows = usage_rows(lines)
    assert [(r["kind"], r["percent"]) for r in rows] == [("session", 23.5), ("weekly_all", 41.0),
                                                         ("seven_day_opus", 70.0)]
    assert usage_rows(['{"usage_report":{"rate_limits":null}}']) == []
    assert [quota.window_name(k) for k in ("session", "weekly_all", "seven_day_opus", None)] == [
        "five_hour", "seven_day", "seven_day_opus", "five_hour"]


def test_readings_give_what_is_left_and_a_reset_window_is_full_again(client):
    _claude_accounts()
    with session_scope() as s:
        quota.record_event(s, "claude-01", {"status": "allowed", "utilization": 0.62, "window": "five_hour",
                                            "resets_at": int((datetime.now(UTC) + timedelta(hours=1)).timestamp())})
        quota.record_event(s, "claude-01", {"status": "allowed", "utilization": 0.9, "window": "seven_day",
                                            "resets_at": int((datetime.now(UTC) + timedelta(days=2)).timestamp())})
        st = quota.state(s, s.get(AgentInstance, "claude-01"))
        assert (st["left_pct"], st["window"], st["source"]) == (10, "seven_day", "real")   # the tighter window
    _reading("claude-02", 30, reset_in=timedelta(minutes=-1))
    with session_scope() as s:
        assert quota.state(s, s.get(AgentInstance, "claude-02"))["left_pct"] is None   # reset: no longer tells
        assert quota.view(s, s.get(AgentInstance, "codex-01")) is None   # not a Claude account
    body = client.get(f"{API}/dashboard").json()
    a = next(x for x in body["agents"] if x["id"] == "claude-01")
    assert a["quota"]["left_pct"] == 10 and a["quota"]["window"] == "seven_day"


def test_rejected_means_used_up_and_a_later_allowed_reading_frees_it(client):
    _claude_accounts()
    reset = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    with session_scope() as s:
        quota.record_event(s, "claude-01", {"status": "rejected", "window": "five_hour", "resets_at": reset})
        assert quota.state(s, s.get(AgentInstance, "claude-01"))["left_pct"] == 0
        assert quota.reset_time(s, "claude-01") == datetime.fromtimestamp(reset, UTC)
        quota.record_event(s, "claude-01", {"status": "allowed", "window": "five_hour", "resets_at": reset})
        assert quota.state(s, s.get(AgentInstance, "claude-01"))["left_pct"] is None


def test_a_refused_model_is_not_the_plan_used_up(client, project):
    """ADR-262, as Claude Code reported it on the owner's Pro account: Fable needs usage credits. The account was then
    shown with 0 % left, and the "ceiling" learnt from it kept it there after the next allowed run."""
    _claude_accounts()
    tid = _task(client, project)
    credits = int((datetime.now(UTC) + timedelta(days=8)).timestamp())
    reset = int((datetime.now(UTC) + timedelta(hours=3)).timestamp())
    with session_scope() as s:
        run = AgentRun(task_id=tid, agent_instance_id="claude-02", provider_id="claude_code", role="developer",
                       status="succeeded")
        s.add(run)
        s.flush()
        s.add(UsageRecord(run_id=run.id, project_id=project["id"], provider="claude_code", model="x",
                          input_tokens=200_000, output_tokens=0, source_accuracy="exact"))
        s.flush()
        quota.record_event(s, "claude-02", {"status": "rejected", "window": "", "resets_at": credits})
        agent = s.get(AgentInstance, "claude-02")
        assert quota.state(s, agent)["left_pct"] is None and "ceiling_5h" not in (agent.quota_json or {})
        agent.quota_json = {"ceiling_5h": 182_785}   # what the version before had learnt
        assert quota.state(s, agent)["left_pct"] == 0
        quota.record_event(s, "claude-02", {"status": "allowed", "window": "five_hour", "resets_at": reset})
        assert quota.state(s, agent)["left_pct"] is None


def test_new_work_goes_to_the_account_with_more_quota_left(client, project):
    _claude_accounts()
    tid = _task(client, project)
    _reading("claude-01", 80)   # 20 % left
    _reading("claude-02", 10)   # 90 % left
    assert _pick(tid, exclude_provider="codex") == "claude-02"
    _reading("claude-01", 5)
    _reading("claude-02", 60)
    assert _pick(tid, exclude_provider="codex") == "claude-01"


def test_an_account_under_the_reserve_takes_no_heavy_work_but_still_light_work(client, project):
    _claude_accounts(b_enabled=False)
    tid = _task(client, project)
    _reading("claude-01", 95)   # 5 % left, reserve 10 %
    assert _pick(tid) == "codex-01"
    with session_scope() as s:
        why = quota.low(s, s.get(AgentInstance, "claude-01"), "developer")
        assert "claude-01 has only 5% of its 5-hour quota left" in why and "resets" in why
        assert quota.low(s, s.get(AgentInstance, "claude-01"), "reviewer") == ""   # 3 % floor for light work
    # nobody else can: it still gets the work rather than nothing
    assert _pick(tid, exclude_provider="codex") == "claude-01"


def test_dispatch_by_quota_can_be_switched_off(client, project):
    _claude_accounts()
    assert client.patch(f"{API}/settings", json={"quota_reserve_pct": 80}).status_code == 422
    assert client.patch(f"{API}/settings", json={"quota_dispatch": False}).status_code == 200
    tid = _task(client, project)
    _reading("claude-01", 95)
    _reading("claude-02", 0)
    assert _pick(tid, exclude_provider="codex") == "claude-01"   # by id, as before
    body = client.get(f"{API}/agents/models").json()
    assert body["quota_dispatch"] is False and body["quota_reserve_pct"] == 10


def test_main_developer_short_of_quota_falls_back_with_the_reason(client, project):
    _claude_accounts()
    assert client.patch(f"{API}/settings", json={"preferred_developer": "claude-01"}).status_code == 200
    tid = _task(client, project)
    _reading("claude-01", 97)
    with session_scope() as s:
        agent, _, fallback, _ = preferred.pick(s, s.get(Task, tid), None)
        assert agent is None and "3% of its 5-hour quota" in fallback


def test_heavy_task_skips_an_account_too_short_for_it(client, project):
    _claude_accounts()
    with session_scope() as s:
        a = s.get(AgentInstance, "claude-02")
        a.quota_json = {"ceiling_5h": 1_000_000}
        for i in range(3):
            t = Task(project_id=project["id"], title=f"add a login page {i}", description="", state="completed")
            s.add(t)
            s.flush()
            r = AgentRun(task_id=t.id, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                         status="succeeded")
            s.add(r)
            s.flush()
            s.add(UsageRecord(run_id=r.id, project_id=project["id"], provider="claude_code", input_tokens=400_000,
                              output_tokens=100_000, source_accuracy="reported"))
    tid = _task(client, project)
    _reading("claude-02", 70)   # 30 % of 1,000,000 = 300,000 left; the task usually takes 500,000
    with session_scope() as s:
        why = quota.low(s, s.get(AgentInstance, "claude-02"), "developer", s.get(Task, tid))
        assert "about 300,000 tokens" in why and "500,000" in why
        assert quota.low(s, s.get(AgentInstance, "claude-02"), "reviewer", s.get(Task, tid)) == ""


def test_a_limit_is_over_once_its_window_has_reset(client, project):
    _claude_accounts()
    tid = _task(client, project)
    with session_scope() as s:
        append_event(s, s.get(Task, tid), "task.provider_limit", {"agent_id": "claude-01"})
    _reading("claude-01", None, status="rejected", reset_in=timedelta(minutes=30))
    with session_scope() as s:
        assert assignment.recently_limited(s, ["claude-01"]) == {"claude-01"}
    _reading("claude-01", None, status="rejected", reset_in=timedelta(minutes=-1))
    with session_scope() as s:
        assert assignment.recently_limited(s, ["claude-01"]) == set()
        # a limit event with no reading at all keeps the old 5-hour rule
        assert s.query(TaskEvent).filter(TaskEvent.event_type == "task.provider_limit").count() == 1
        assert assignment.recently_limited(s, ["codex-01"]) == set()


def test_answers_and_brainstorms_avoid_an_account_almost_out(client, project):
    from app.services import brainstorm, conversations

    _claude_accounts()
    _reading("claude-01", 99)
    with session_scope() as s:
        assert conversations.pick_agent(s, None, "review", exclude_provider="codex").id == "claude-02"
        assert [a.id for a in brainstorm.candidates(s)][:2] == ["claude-02", "claude-01"]


def test_probe_reads_each_account_and_backs_off_when_the_login_cannot(client, monkeypatch):
    import app.adapters.registry as registry

    _claude_accounts()
    answers = {"claude-01": [{"kind": "session", "percent": 40.0, "resets_at": (datetime.now(UTC)
                                                                                + timedelta(hours=3)).isoformat()}],
               "claude-02": []}

    class Fake:
        def __init__(self, agent_id):
            self.agent_id = agent_id

        async def read_usage(self):
            return answers[self.agent_id]

    monkeypatch.setattr(registry, "get_adapter", lambda agent, *a, **k: Fake(agent.id))
    assert quota.probe_if_due() == ["claude-01", "claude-02"]
    with session_scope() as s:
        a, b = s.get(AgentInstance, "claude-01"), s.get(AgentInstance, "claude-02")
        assert quota.state(s, a)["left_pct"] == 60 and a.quota_json["five_hour"]["source"] == "probe"
        assert b.quota_json["probe"]["unsupported"] and "user:profile" in b.quota_json["probe"]["error"]
        later = datetime.now(UTC) + timedelta(minutes=20)
        assert quota.probe_due(a, later) and not quota.probe_due(b, later)
        assert quota.probe_due(b, datetime.now(UTC) + timedelta(hours=7))
    assert quota.probe_if_due() == []   # just read
