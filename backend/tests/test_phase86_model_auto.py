"""Version 86: models read from each agent's account, the platform's automatic pick, and its numbers (ADR-215)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.db import session_scope
from app.models import AgentInstance, AgentRun, ModelChoice, Review, Task, UsageRecord
from app.services import account_models, model_auto
from tests.test_adapters import FakeClaudeClient, _result, fake_claude, fake_codex, run  # noqa: F401

API = "/api/v1"

# What Claude Code 2.1.x answers for an account (trimmed), read on 2026-12-16.
CLAUDE_LIST = [
    {"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)",
     "description": "Use the default model (currently Opus 5.5) · $4/$20 per Mtok",
     "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
    {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus",
     "description": "Opus 5.5 · Best for everyday, complex tasks · $4/$20 per Mtok",
     "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
    {"value": "fable", "resolvedModel": "claude-fable-5-1", "displayName": "Fable",
     "description": "Fable 5.1 · Most capable for your hardest and longest-running tasks · $10/$50 per Mtok"},
    {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet",
     "description": "Sonnet 5.5 · Efficient for routine tasks · $2/$10 per Mtok"},
    {"value": "haiku", "resolvedModel": "claude-haiku-5-5", "displayName": "Haiku",
     "description": "Haiku 5.5 · Fastest for quick answers · $0.10/$0.50 per Mtok ($0.50/$2.50 for prompts over 100k)"},
]


def _stored():
    return {"models": [{"value": m["value"], "name": m["displayName"], "description": m["description"],
                        "resolved": m["resolvedModel"], "efforts": m.get("supportedEffortLevels", []),
                        "is_default": m["value"] == "default"} for m in CLAUDE_LIST],
            "fetched_at": datetime.now(UTC).isoformat(), "error": ""}


@pytest.fixture
def real_claude(client):
    """claude-01 on its real adapter with an account list already read, model = auto."""
    with session_scope() as s:
        a = s.get(AgentInstance, "claude-01")
        a.adapter, a.models_json, a.config_json = "claude_code", _stored(), {"model": "auto"}
    return "claude-01"


def _task(client, project, title="t"):
    return client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title}).json()["id"]


def _run(task_id, *, model="sonnet", role="developer", status="succeeded", verdict=None, cycle=1, auto=True,
         tokens=(1000, 100), agent="claude-01", error="", level=None, reason=None):
    """A finished real run with its choice row, review verdict and reported tokens."""
    with session_scope() as s:
        r = AgentRun(task_id=task_id, agent_instance_id=agent, provider_id="claude_code", role=role, cycle=cycle,
                     status=status, adapter="claude_code", model=f"claude-{model}-5-5", error=error,
                     started_at=datetime.now(UTC) - timedelta(minutes=1))   # the report leaves out runs "after now"
        s.add(r)
        s.flush()
        s.add(ModelChoice(run_id=r.id, task_id=task_id, agent_instance_id=agent, provider_id="claude_code",
                          role=role, model=model, source="agent", auto=auto, reason_json=reason or {},
                          tier=level or {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 4}[model]))
        project_id = s.get(Task, task_id).project_id
        s.add(UsageRecord(run_id=r.id, project_id=project_id, provider="claude_code", model=r.model,
                          input_tokens=tokens[0], output_tokens=tokens[1], source_accuracy="reported"))
        if verdict:
            rev = AgentRun(task_id=task_id, agent_instance_id="codex-01", provider_id="codex", role="reviewer",
                           cycle=cycle, status="succeeded", adapter="mock")
            s.add(rev)
            s.flush()
            s.add(Review(task_id=task_id, run_id=rev.id, developer_run_id=r.id, reviewer_agent_id="codex-01",
                         developer_agent_id=agent, cycle=cycle, verdict=verdict, reviewed_commit_sha="a" * 40))
        return r.id


def _pick(task_id, role="developer", cycle=1, run_id=None):
    with session_scope() as s:
        run_row = s.get(AgentRun, run_id) if run_id else AgentRun(id=10_000, task_id=task_id, role=role, cycle=cycle)
        return model_auto.pick(s, s.get(AgentInstance, "claude-01"), role, s.get(Task, task_id), run_row)


# ------------------------------------------------------------------ 1. the account's own models
def test_claude_account_models_are_read_without_a_prompt(fake_claude):  # noqa: F811
    sdk, Client, created, ws = fake_claude
    asked = []

    class Listing(Client):
        async def get_server_info(self):
            return {"models": CLAUDE_LIST, "account": {"tokenSource": "x"}}

        async def query(self, prompt):
            asked.append(prompt)

    import claude_agent_sdk

    claude_agent_sdk.ClaudeSDKClient = Listing   # fake_claude's monkeypatch restores the real one
    from app.adapters.claude import ClaudeCodeAdapter

    models = run(ClaudeCodeAdapter({"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"}).list_models())
    assert [m["value"] for m in models] == ["default", "opus", "fable", "sonnet", "haiku"]
    assert models[1]["resolved"] == "claude-opus-5-5" and models[1]["efforts"][-1] == "max"
    assert models[0]["is_default"] and not models[1]["is_default"]
    assert asked == []                                   # no prompt, so no tokens
    opts = created[0].options
    assert opts.setting_sources == [] and opts.env["DATABASE_URL"] == ""   # its own account, no platform secrets


def test_codex_account_models_come_from_model_list(fake_codex):  # noqa: F811
    make, transcript, ws = fake_codex
    models = run(make("developer").list_models())
    assert [m["value"] for m in models] == ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna", "gpt-5.5"]   # both pages
    assert models[0]["is_default"] and models[0]["efforts"] == ["low", "high"]
    sent = [t["data"]["method"] for t in transcript() if t["kind"] == "in" and "method" in t["data"]]
    assert "model/list" in sent and "thread/start" not in sent
    assert not [t for t in transcript() if t["kind"] == "violation"]


def test_levels_are_guessed_from_name_price_and_description():
    with session_scope() as s:
        a = s.get(AgentInstance, "claude-01")
        a.models_json = _stored()
        got = {m["value"]: m for m in account_models.view(a)["models"]}
    assert [got[v]["level"] for v in ("haiku", "sonnet", "opus", "fable")] == [1, 2, 3, 4]
    assert got["default"]["level"] == 0                  # an alias of another row: not picked by itself
    assert (got["opus"]["price_in"], got["opus"]["price_out"]) == (4.0, 20.0)
    assert account_models.guess_level("gpt-6-luna") == 1 and account_models.guess_level("gpt-6.2-astra") == 4
    assert account_models.guess_level("gpt-9", "Our most capable model") == 4
    assert account_models.guess_level("something-new") == 2
    codex = account_models._decorate("codex", {"value": "gpt-5.5", "description": "Legacy coding model."}, {})
    assert codex["legacy"] and codex["level"] == 0       # the provider calls it legacy: not picked unless told to
    assert account_models._decorate("codex", {"value": "gpt-5.5", "description": "Legacy coding model."},
                                    {"codex:gpt-5.5": 2})["level"] == 2


def test_page_shows_builtin_list_until_the_account_was_read(client, monkeypatch):
    v = client.get(f"{API}/agents/claude-01/models").json()
    assert v["source"] == "builtin" and {"opus", "sonnet"} <= {m["value"] for m in v["models"]}
    # Mock adapter: nothing to ask, and it says so
    v = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert v["source"] == "builtin" and "real Claude Code / Codex adapter" in v["error"]

    with session_scope() as s:
        s.get(AgentInstance, "claude-01").adapter = "claude_code"

    async def listing(self):
        return _stored()["models"]

    from app.adapters.claude import ClaudeCodeAdapter

    monkeypatch.setattr(ClaudeCodeAdapter, "list_models", listing)
    v = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert v["source"] == "account" and v["error"] == "" and v["fetched_at"]
    assert [m["value"] for m in v["models"]][:2] == ["default", "opus"]
    row = next(a for a in client.get(f"{API}/agents/models").json()["agents"] if a["id"] == "claude-01")
    assert row["account"]["source"] == "account"

    async def broken(self):
        raise RuntimeError("not logged in")

    monkeypatch.setattr(ClaudeCodeAdapter, "list_models", broken)
    v = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert v["source"] == "account" and "not logged in" in v["error"]   # the last good list stays
    assert client.put(f"{API}/agents/claude-01/model", json={"model": "auto"}).status_code == 200


# ------------------------------------------------------------------ 2. the pick
def test_pick_starts_from_the_profile_and_the_owners_own_table(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0})
    tid = _task(client, project)
    assert _pick(tid, "developer")["model"] == "opus"          # balanced: development at level 3
    assert _pick(tid, "reviewer")["model"] == "sonnet"
    client.patch(f"{API}/settings", json={"model_auto_profile": "saver"})
    assert _pick(tid, "developer")["model"] == "sonnet" and _pick(tid, "tester")["model"] == "haiku"
    client.patch(f"{API}/settings", json={"model_auto_role_levels": {"developer": 4}})
    got = _pick(tid, "developer")
    assert got["model"] == "fable" and got["reason"]["base"] == 4
    # the owner takes a model out of the automatic choice: the next stronger one stands in
    client.patch(f"{API}/settings", json={"model_auto_role_levels": {},
                                          "model_auto_model_levels": {"claude_code:sonnet": 0}})
    assert _pick(tid, "developer")["model"] == "opus"
    assert client.patch(f"{API}/settings", json={"model_auto_role_levels": {"boss": 2}}).status_code == 422
    assert client.patch(f"{API}/settings", json={"model_auto_model_levels": {"claude_code:opus": 9}}).status_code == 422


def test_rework_and_failed_runs_move_up(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0, "model_auto_profile": "saver"})
    tid = _task(client, project)
    assert _pick(tid, cycle=1)["model"] == "sonnet"
    got = _pick(tid, cycle=2)
    assert got["model"] == "opus" and got["reason"]["steps"][0] == {"why": "rework", "cycle": 2}
    assert _pick(tid, cycle=4)["model"] == "fable"
    other = _task(client, project, "u")
    _run(other, model="sonnet", status="failed", error="exit code 1")
    assert _pick(other)["reason"]["steps"][0]["why"] == "earlier_failed" and _pick(other)["model"] == "opus"
    limited = _task(client, project, "v")
    _run(limited, model="sonnet", status="failed", error="You've hit your usage limit")
    assert _pick(limited)["model"] == "sonnet"                 # a limit says nothing about the model


def test_results_move_the_pick_down_and_up(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0, "model_auto_min_samples": 3})
    tid = _task(client, project)
    assert _pick(tid)["model"] == "opus"
    for _ in range(2):
        _run(_task(client, project, "s"), model="sonnet", verdict="pass")
    assert _pick(tid)["model"] == "opus"                       # two results are not enough yet
    _run(_task(client, project, "s"), model="sonnet", verdict="pass")
    got = _pick(tid)
    assert got["model"] == "sonnet"                            # proven on development: the cheaper one is used
    assert got["reason"]["steps"][0]["why"] == "proven_cheaper" and got["reason"]["steps"][0]["rate"] == 1.0
    # ... and it stops being trusted when its work starts coming back from review
    for _ in range(3):
        _run(_task(client, project, "s"), model="sonnet", verdict="changes_requested")
    assert _pick(tid)["model"] == "opus"
    # the model at the role's own level doing badly: one level up
    for _ in range(3):
        _run(_task(client, project, "o"), model="opus", verdict="changes_requested")
    got = _pick(tid)
    assert got["model"] == "fable" and got["reason"]["steps"][0]["why"] == "low_rate"
    # learning off: back to the plain table
    client.patch(f"{API}/settings", json={"model_auto_learn": False})
    assert _pick(tid)["model"] == "opus" and _pick(tid)["reason"]["steps"] == []


def test_exploration_tries_the_cheaper_model_on_a_share_of_first_rounds(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 50})
    tid = _task(client, project)
    ids = [_run(tid, model="opus", status="running", role="reviewer", auto=False) for _ in range(40)]
    tid2 = _task(client, project, "fresh")
    picks = []
    with session_scope() as s:
        for rid in ids:
            fake = AgentRun(id=rid, task_id=tid2, role="developer", cycle=1)
            picks.append(model_auto.pick(s, s.get(AgentInstance, "claude-01"), "developer", s.get(Task, tid2), fake))
    tried = [p for p in picks if p["reason"].get("explore")]
    assert 8 <= len(tried) <= 32 and all(p["model"] == "sonnet" for p in tried)
    assert all(p["model"] == "opus" for p in picks if not p["reason"].get("explore"))
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0})
    assert not _pick(tid2)["reason"].get("explore")


# ------------------------------------------------------------------ 3. numbers, reflection, feedback
def test_correctness_per_model_and_role(client, project, real_claude):
    _run(_task(client, project), model="sonnet", verdict="pass", tokens=(1000, 200))
    _run(_task(client, project), model="sonnet", verdict="changes_requested", tokens=(3000, 200))
    _run(_task(client, project), model="sonnet")                                  # no review yet: not judged
    _run(_task(client, project), model="sonnet", status="failed", error="usage limit reached")   # not the model
    _run(_task(client, project), model="opus", role="reviewer")
    _run(_task(client, project), model="opus", role="reviewer", status="failed", error="crashed")
    page = client.get(f"{API}/agents/model-auto").json()
    rows = {(m["model"], m["role"]): m for m in page["metrics"]}
    dev = rows[("sonnet", "developer")]
    assert (dev["runs"], dev["judged"], dev["right"], dev["rate"]) == (4, 2, 1, 0.5)
    assert dev["avg_tokens"] == (1200 + 3200 + 1100 * 2) // 4 and dev["enough"] is False
    assert rows[("opus", "reviewer")]["rate"] == 0.5
    assert page["config"]["threshold"] == 80 and page["roles"][0] == "planner"
    assert page["models"]["claude_code"][1]["value"] == "opus"
    # a run that only reported the full model id lands on the same row
    with session_scope() as s:
        s.add(AgentRun(task_id=_task(client, project), agent_instance_id="claude-01", provider_id="claude_code",
                       role="reviewer", status="succeeded", adapter="claude_code", model="claude-opus-5-5"))
    rows = {(m["model"], m["role"]): m for m in client.get(f"{API}/agents/model-auto").json()["metrics"]}
    assert rows[("opus", "reviewer")]["runs"] == 3


def test_feedback_counts_and_changes_the_next_pick(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0, "model_auto_min_samples": 1})
    tid = _task(client, project)
    rid = _run(tid, model="opus", verdict="pass")
    assert _pick(tid)["model"] == "opus"
    r = client.post(f"{API}/agents/model-auto/feedback/{rid}", json={"feedback": "too_strong", "note": "小改动"})
    assert r.status_code == 200 and r.json()["feedback"] == "too_strong"
    got = _pick(tid)
    assert got["model"] == "sonnet" and got["reason"]["steps"][0]["why"] == "owner_too_strong"
    # "too weak" on a run that passed review still counts against the model, and moves this task up
    client.post(f"{API}/agents/model-auto/feedback/{rid}", json={"feedback": "too_weak"})
    assert _pick(tid)["model"] == "fable"
    page = client.get(f"{API}/agents/model-auto").json()
    row = next(m for m in page["metrics"] if m["model"] == "opus" and m["role"] == "developer")
    assert row["too_weak"] == 1 and row["rate"] == 0.0
    assert page["recent"][0]["feedback"] == "too_weak" and page["reflection"]["feedback"]["too_weak"] == 1
    # taking it back restores the platform's own judgement
    client.post(f"{API}/agents/model-auto/feedback/{rid}", json={"feedback": ""})
    assert _pick(tid)["model"] == "opus"
    assert client.post(f"{API}/agents/model-auto/feedback/{rid}", json={"feedback": "meh"}).status_code == 422
    assert client.post(f"{API}/agents/model-auto/feedback/999999", json={"feedback": "good"}).status_code == 404
    # three "too strong" on a role's model with no "too weak": every task's pick moves one level down
    for _ in range(3):
        x = _run(_task(client, project, "x"), model="opus", role="planner")
        client.post(f"{API}/agents/model-auto/feedback/{x}", json={"feedback": "too_strong"})
    fresh = _task(client, project, "fresh")
    got = _pick(fresh, "planner")
    assert got["model"] == "sonnet" and got["reason"]["steps"][0]["why"] == "owner_says_strong"


def test_reflection_says_what_was_concluded_and_what_it_saved(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_min_samples": 2})
    for _ in range(2):
        _run(_task(client, project), model="sonnet", verdict="pass", tokens=(1_000_000, 100_000),
             reason={"explore": True})
    _run(_task(client, project), model="opus", verdict="pass", auto=False)
    ref = client.get(f"{API}/agents/model-auto").json()["reflection"]
    assert (ref["auto_runs"], ref["judged"], ref["right"], ref["rate"]) == (2, 2, 2, 1.0)
    assert (ref["explored"], ref["explored_judged"], ref["explored_right"]) == (2, 2, 2)
    dev = next(c for c in ref["conclusions"] if c["role"] == "developer")
    assert dev == {"provider_id": "claude_code", "role": "developer", "base_model": "opus", "model": "sonnet",
                   "kind": "down", "why": "proven_cheaper", "rate": 1.0, "judged": 2}
    # 2 runs of 1M in + 0.1M out: sonnet $2/$10 = $6, at the default (Opus $4/$20) = $12
    assert ref["saving"] == {"runs": 2, "spent_usd": 6.0, "at_default_usd": 12.0, "saved_usd": 6.0, "saved_pct": 50}


# ------------------------------------------------------------------ a run with "auto"
def test_auto_reaches_the_cli_as_a_real_model_and_is_recorded(client, project, real_claude, fake_claude, monkeypatch):  # noqa: F811
    from app.adapters.claude import ClaudeCodeAdapter
    from app.models import TaskEvent
    from app.workflows import agent_run

    sdk, Client, created, ws = fake_claude
    Client.script = [_result(sdk)]

    async def healthy(self):
        return {"status": "healthy", "detail": "test"}

    monkeypatch.setattr(ClaudeCodeAdapter, "check_health", healthy)
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0})
    tid = _task(client, project)
    with session_scope() as s:
        r = AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer")
        s.add(r)
        s.flush()
        rid = r.id
        agent = s.get(AgentInstance, "claude-01")
        s.expunge(agent)
    asyncio.run(agent_run._drive(agent, rid, tid, "developer", str(ws), "dev", {"task": {"id": tid, "title": "t"}}))
    assert created[0].options.model == "opus"            # never the word "auto"
    with session_scope() as s:
        from sqlalchemy import select

        row = s.get(ModelChoice, rid)
        assert (row.model, row.auto, row.tier, row.source) == ("opus", True, 3, "agent")
        ev = s.scalars(select(TaskEvent).where(TaskEvent.event_type == "run.model")).one()
        assert ev.payload["model"] == "opus" and ev.payload["auto"] is True and ev.payload["reason"]["base"] == 3


def test_a_failed_pick_never_stops_the_run(client, project, real_claude, monkeypatch):
    from app.adapters.registry import get_adapter
    from app.workflows import agent_run

    def boom(*a, **k):
        raise RuntimeError("statistics table is broken")

    monkeypatch.setattr(model_auto, "pick", boom)
    tid = _task(client, project)
    with session_scope() as s:
        agent = s.get(AgentInstance, "claude-01")
        s.expunge(agent)
    picked, note = asyncio.run(agent_run._auto_model(agent, 1, tid, "developer"))
    assert picked is None and "using the account's default" in note
    assert "model" not in get_adapter(agent).config       # "auto" is never passed to the CLI


def test_account_list_is_read_before_the_first_pick_and_again_after_a_day(client, project, monkeypatch):
    from app.adapters.claude import ClaudeCodeAdapter
    from app.workflows import agent_run

    calls = []

    async def listing(self):
        calls.append(1)
        return _stored()["models"]

    monkeypatch.setattr(ClaudeCodeAdapter, "list_models", listing)
    with session_scope() as s:
        a = s.get(AgentInstance, "claude-01")
        a.adapter, a.config_json = "claude_code", {"model": "auto"}
        s.flush()
        s.expunge(a)
    tid = _task(client, project)
    picked, _ = asyncio.run(agent_run._auto_model(a, 1, tid, "reviewer"))
    assert picked["model"] == "sonnet" and picked["reason"]["list"] == "account" and calls == [1]
    asyncio.run(agent_run._auto_model(a, 1, tid, "reviewer"))
    assert calls == [1]                                   # fresh: not asked again
    a.models_json = {**a.models_json, "fetched_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat()}
    asyncio.run(agent_run._auto_model(a, 1, tid, "reviewer"))
    assert calls == [1, 1]


# ================================================================== ADR-216: five more signals
def test_difficulty_is_estimated_before_the_run(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0})
    hard = _task(client, project, "重构支付模块的并发处理")
    easy = _task(client, project, "改一下首页文案")
    plain = _task(client, project, "加一个导出按钮")
    with session_scope() as s:
        assert model_auto.difficulty(s, s.get(Task, hard), "developer")["level"] == "hard"
        assert model_auto.difficulty(s, s.get(Task, easy), "developer")["level"] == "easy"
        assert model_auto.difficulty(s, s.get(Task, plain), "developer")["level"] == "normal"
        s.get(Task, easy).metadata_json = {"difficulty": "hard"}        # the owner's word wins
        assert model_auto.difficulty(s, s.get(Task, easy), "developer") == {"level": "hard", "by": "owner"}
        s.get(Task, easy).metadata_json = {}
    assert _pick(hard)["model"] == "opus" and "difficulty" not in _pick(hard)["reason"]   # off by default
    client.patch(f"{API}/settings", json={"model_auto_difficulty": True})
    got = _pick(hard)
    assert got["model"] == "fable" and got["reason"]["steps"][0]["why"] == "difficulty_hard"   # no failed round first
    got = _pick(easy)
    assert got["model"] == "sonnet" and got["reason"]["steps"][0]["why"] == "difficulty_easy"
    assert _pick(plain)["model"] == "opus"
    assert _pick(easy, cycle=2)["model"] == "fable"                        # rework still moves up
    assert _pick(easy, cycle=2)["reason"]["steps"][0]["why"] == "rework"


def test_review_difficulty_goes_by_the_size_of_the_change(client, project, real_claude, monkeypatch):
    from app.services import gitrepo

    tid = _task(client, project)
    with session_scope() as s:
        s.add(AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                       status="succeeded", adapter="claude_code", base_commit_sha="a" * 40, commit_sha="b" * 40))
    big = "\n".join(f"60\t10\tsrc/f{i}.py" for i in range(9))
    monkeypatch.setattr(gitrepo, "git", lambda *a, **k: big)
    with session_scope() as s:
        assert model_auto.difficulty(s, s.get(Task, tid), "reviewer") == {
            "level": "hard", "by": "change", "files": 9, "lines": 630}
    monkeypatch.setattr(gitrepo, "git", lambda *a, **k: "3\t1\tREADME.md\n-\t-\tlogo.png")
    with session_scope() as s:
        assert model_auto.difficulty(s, s.get(Task, tid), "reviewer")["level"] == "easy"

    def gone(*a, **k):
        raise RuntimeError("bad object")

    monkeypatch.setattr(gitrepo, "git", gone)
    with session_scope() as s:
        assert model_auto.difficulty(s, s.get(Task, tid), "reviewer")["by"] == "text"   # falls back, never raises


def test_effort_is_picked_too():
    pe = model_auto.pick_effort
    all5 = ["low", "medium", "high", "xhigh", "max"]
    assert pe(all5, "developer", "normal", 1)["effort"] == "medium"
    assert pe(all5, "developer", "easy", 1)["effort"] == "low"
    assert pe(all5, "developer", "hard", 1) == {"effort": "high", "why": ["difficulty_hard"]}
    assert pe(all5, "tester", "normal", 1)["effort"] == "low"
    assert pe(all5, "developer", "hard", 2)["effort"] == "xhigh"
    assert pe(all5, "developer", "hard", 5)["effort"] == "xhigh"          # never max by itself
    assert pe(["medium", "high"], "developer", "easy", 1)["effort"] == "medium"   # only what the model supports
    assert pe([], "developer", "normal", 1)["effort"] == "medium"          # list unknown: the usual names
    assert pe(["ultra"], "developer", "normal", 1)["effort"] == ""


def test_auto_effort_reaches_the_cli_as_a_real_level(client, project, real_claude, fake_claude, monkeypatch):  # noqa: F811
    from app.adapters.claude import ClaudeCodeAdapter
    from app.adapters.registry import get_adapter
    from app.workflows import agent_run

    sdk, Client, created, ws = fake_claude
    Client.script = [_result(sdk)]

    async def healthy(self):
        return {"status": "healthy", "detail": "test"}

    monkeypatch.setattr(ClaudeCodeAdapter, "check_health", healthy)
    assert client.put(f"{API}/agents/claude-01/model", json={"model": "sonnet", "effort": "auto"}).status_code == 200
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "重构登录的状态机"}).json()["id"]
    with session_scope() as s:
        r = AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer")
        s.add(r)
        s.flush()
        rid = r.id
        agent = s.get(AgentInstance, "claude-01")
        s.expunge(agent)
    assert "effort" not in get_adapter(agent).config                       # "auto" is never passed on
    asyncio.run(agent_run._drive(agent, rid, tid, "developer", str(ws), "dev", {"task": {"id": tid, "title": "t"}}))
    opts = created[0].options
    assert opts.model == "sonnet" and opts.effort == "high" and opts.env["CLAUDE_CODE_EFFORT_LEVEL"] == "high"
    with session_scope() as s:
        row = s.get(ModelChoice, rid)
        assert row.auto is False and row.reason_json["effort"] == "high"
        assert row.reason_json["effort_auto"]["why"] == ["difficulty_hard"]
    page = client.get(f"{API}/agents/model-auto").json()
    assert page["recent"][0]["effort"] == "high"
    assert next(a for a in page["agents"] if a["id"] == "claude-01")["effort_auto"] is True


def test_nearly_used_up_quota_moves_one_level_down(client, project, real_claude):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0})
    tid = _task(client, project)
    with session_scope() as s:
        a = s.get(AgentInstance, "claude-01")
        a.config_json = {**a.config_json, "daily_token_limit": 10_000}
    _run(_task(client, project, "used"), model="opus", role="reviewer", tokens=(8000, 500), auto=False)
    assert _pick(tid)["model"] == "opus"                                   # off by default
    client.patch(f"{API}/settings", json={"model_auto_quota_pct": 80})
    got = _pick(tid)
    assert got["model"] == "sonnet" and got["reason"]["steps"][-1] == {"why": "quota", "to": 2, "pct": 85}
    client.patch(f"{API}/settings", json={"model_auto_quota_pct": 90})
    assert _pick(tid)["model"] == "opus"
    with session_scope() as s:
        assert model_auto.quota_used_pct(s, s.get(AgentInstance, "codex-01")) is None   # no cap set: nothing known
    page = client.get(f"{API}/agents/model-auto").json()
    assert next(a for a in page["agents"] if a["id"] == "claude-01")["quota_pct"] == 85


def test_a_model_new_to_the_account_is_tried_first(client, project, real_claude, monkeypatch):
    from app.adapters.claude import ClaudeCodeAdapter

    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0, "model_auto_min_samples": 2})
    first = _stored()["models"]
    newer = [first[0], {"value": "opus-next", "name": "Opus Next", "description": "Opus 6 · $4/$20 per Mtok",
                        "resolved": "claude-opus-6", "efforts": [], "is_default": False}, *first[1:]]
    lists = [first, newer]

    async def listing(self):
        return lists[0]

    monkeypatch.setattr(ClaudeCodeAdapter, "list_models", listing)
    v = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert all(m["trial"] == "" for m in v["models"])                      # the first read: nothing is "new"
    lists.pop(0)
    v = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert {m["value"]: m["trial"] for m in v["models"]}["opus-next"] == "trying"
    tid = _task(client, project)
    # switch off: as before, the first model the account lists at a level is the one used
    assert _pick(tid)["model"] == "opus-next"
    client.patch(f"{API}/settings", json={"model_auto_try_new": True})
    ids = [_run(tid, model="haiku", status="running", role="answerer", auto=False) for _ in range(40)]
    fresh = _task(client, project, "fresh")
    with session_scope() as s:
        picks = [model_auto.pick(s, s.get(AgentInstance, "claude-01"), "developer", s.get(Task, fresh),
                                 AgentRun(id=rid, task_id=fresh, role="developer", cycle=1)) for rid in ids]
    tried = [p for p in picks if p["reason"].get("trial")]
    assert 1 <= len(tried) <= 12 and all(p["model"] == "opus-next" for p in tried)   # a few runs only
    assert all(p["model"] == "opus" for p in picks if not p["reason"].get("trial"))
    assert all(p["model"] != "opus-next" for p in (_pick(fresh, cycle=2),))           # never on rework
    # good enough on its trial runs: it becomes a normal candidate
    for _ in range(2):
        _run(_task(client, project, "n"), model="opus-next", verdict="pass", level=3)
    assert _pick(fresh)["model"] == "opus-next"
    v = client.get(f"{API}/agents/claude-01/models").json()
    assert {m["value"]: m["trial"] for m in v["models"]}["opus-next"] == "passed"


def test_a_new_model_that_fails_its_trial_is_not_used(client, project, real_claude, monkeypatch):
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0, "model_auto_min_samples": 2,
                                          "model_auto_try_new": True})
    with session_scope() as s:
        a = s.get(AgentInstance, "claude-01")
        stored = _stored()
        stored["models"].insert(1, {"value": "opus-next", "name": "x", "description": "", "resolved": "",
                                    "efforts": [], "is_default": False})
        a.models_json = {**stored, "known": [m["value"] for m in stored["models"]],
                         "trial": {"opus-next": {"since": "2026-12-16T00:00:00+00:00", "state": "trying"}}}
    for _ in range(2):
        _run(_task(client, project, "n"), model="opus-next", verdict="changes_requested", level=3)
    tid = _task(client, project)
    assert _pick(tid)["model"] == "opus"
    v = {m["value"]: m for m in client.get(f"{API}/agents/claude-01/models").json()["models"]}
    assert v["opus-next"]["trial"] == "failed"
    # the owner can still give it a level by hand; its bad results then count like any model's (one level up)
    client.patch(f"{API}/settings", json={"model_auto_model_levels": {"claude_code:opus-next": 3}})
    got = _pick(tid)
    assert got["model"] == "fable" and got["reason"]["steps"][0]["model"] == "opus-next"
    client.patch(f"{API}/settings", json={"model_auto_learn": False})
    assert _pick(tid)["model"] == "opus-next"


def test_weekly_report_compares_models_and_names_the_best_value(client, project, real_claude):
    for _ in range(3):
        _run(_task(client, project), model="sonnet", verdict="pass", tokens=(1_000_000, 100_000))
    _run(_task(client, project), model="sonnet", verdict="changes_requested", tokens=(1_000_000, 100_000))
    for _ in range(3):
        _run(_task(client, project), model="opus", verdict="pass", tokens=(1_000_000, 100_000))
    r = client.get(f"{API}/agents/model-auto/report?days=7").json()
    rows = {m["model"]: m for m in r["rows"]}
    assert (rows["sonnet"]["runs"], rows["sonnet"]["right"], rows["sonnet"]["rework"]) == (4, 3, 1)
    assert rows["sonnet"]["cost"] == 12.0 and rows["sonnet"]["cost_per_right"] == 4.0    # $2/$10 per Mtok
    assert rows["opus"]["cost"] == 18.0 and rows["opus"]["cost_per_right"] == 6.0        # $4/$20 per Mtok
    # sonnet is cheaper per right run, but 75% is under the 80% bar: it is not called the best value
    assert r["best"]["claude_code"]["model"] == "opus"
    assert "最划算的是 **opus**" in r["markdown"] and "| sonnet（claude_code） | 4 | 75%（3/4） | 1 |" in r["markdown"]
    _run(_task(client, project), model="sonnet", verdict="pass", tokens=(1_000_000, 100_000))
    assert client.get(f"{API}/agents/model-auto/report").json()["best"]["claude_code"]["model"] == "sonnet"


def test_weekly_report_is_written_once_a_week_when_switched_on(client, project, real_claude):
    _run(_task(client, project), model="sonnet", verdict="pass")
    monday = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    with session_scope() as s:
        assert model_auto.weekly_if_due(s, monday) is False               # off by default
    assert client.get(f"{API}/agents/model-auto").json()["weekly"] is None
    client.patch(f"{API}/settings", json={"model_auto_weekly_report": True})
    with session_scope() as s:
        assert model_auto.weekly_if_due(s, monday) is True
    with session_scope() as s:
        assert model_auto.weekly_if_due(s, monday + timedelta(days=3)) is False    # same week: once
    weekly = client.get(f"{API}/agents/model-auto").json()["weekly"]
    assert weekly["week"] == "2026-W52" and weekly["report"]["markdown"].startswith("# 模型对比")
    with session_scope() as s:
        assert model_auto.weekly_if_due(s, monday + timedelta(days=7)) is True     # next Monday
    # the stored report is not one of the settings the page lists or resets
    assert "model_report_weekly" not in client.get(f"{API}/settings").json()["editable"]
