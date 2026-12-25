"""ADR-263: Claude B is on Pro and has no Fable. What an account may use is known per account, and a model it refuses
is replaced inside the same run (task 50, run 354: "Fable 5.2 requires usage credits" twice, then a failed task)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.adapters.base import AdapterError, ModelRefused, is_model_refusal, provider_error
from app.db import session_scope
from app.models import AgentInstance, AgentRun, ModelChoice, Task
from app.services import account_models, answer_speed, model_auto, runtime_settings, waiting
from tests.test_adapters import _result, fake_claude, fake_codex, run  # noqa: F401
from tests.test_phase86_model_auto import CLAUDE_LIST, _pick, _run, _stored, _task, real_claude  # noqa: F401

API = "/api/v1"
SAID = "Fable 5.2 requires usage credits. Switch to another model to continue."
RUN_354 = f"agent_error: Claude Code run ended with success: {SAID}"


def _pro_list():
    """What Claude Code lists for both of the owner's accounts (2026-12-23), whatever their plan."""
    stored = _stored()
    for m in stored["models"]:
        if m["value"] == "fable":
            m["description"] = "Fable 5.2 · Most capable for your hardest tasks · Requires usage credits"
    return stored


def _set(agent_id="claude-01", **fields):
    with session_scope() as s:
        row = s.get(AgentInstance, agent_id)
        for k, v in fields.items():
            setattr(row, k, v)


# ------------------------------------------------------------------ telling a refusal apart
def test_what_counts_as_a_refused_model():
    for text in (SAID, "Usage credits required for 1M context",
                 "There's an issue with the selected model (claude-x). "
                 "It may not exist or you may not have access to it.",
                 "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."):
        assert is_model_refusal(text), text
        assert isinstance(provider_error("codex turn failed", text), ModelRefused)
        assert not waiting.is_provider_limit(text), text      # waiting would not help
    for text in ("Claude AI usage limit reached", "429 too many requests", "API Error: 500 overloaded", "", None):
        assert not is_model_refusal(text), text
    assert type(provider_error("x", "boom")) is AdapterError
    assert waiting.was_model_refused(RUN_354) and waiting.was_model_refused(f"model_refused: {SAID}")
    # an agent's own words in another kind of error are not the provider's
    assert not waiting.was_model_refused("agent_error: invalid verdict: the page says it requires usage credits")


def test_names_of_one_model():
    same = account_models.same_model
    assert same("fable", "claude-fable-5-2") and same("claude-fable-5-2", "fable") and same("gpt-6-luna", "gpt-6-luna")
    assert not same("sonnet", "sonnet[1m]")                  # the 1M variant costs credits, the plain one does not
    assert not same("claude-opus-5-5", "claude-opus-5-6") and not same("opus", "fable") and not same("gpt-a", "gpt-b")


# ------------------------------------------------------------------ the account's plan and models
def test_the_plan_is_read_and_the_email_is_not_kept(client, fake_claude, monkeypatch):  # noqa: F811
    sdk, Client, created, ws = fake_claude

    async def info(self):
        return {"models": CLAUDE_LIST, "account": {"email": "someone@example.com", "subscriptionType": "Claude Pro"}}

    monkeypatch.setattr(Client, "get_server_info", info, raising=False)
    _set(adapter="claude_code")
    got = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert got["plan"] == "Pro" and got["error"] == ""
    with session_scope() as s:
        assert "example.com" not in str(s.get(AgentInstance, "claude-01").models_json)
    assert [account_models.plan_in_name(n) for n in ("Claude B (Pro)", "Claude A（Max） ", "Claude (work)", "")] == [
        "pro", "max", "", ""]
    assert [account_models.plan_label(p) for p in ("max", "promax", "ChatGPT Plus", "edu_plus", "")] == [
        "Max", "Promax", "Plus", "Edu Plus", ""]


def test_codex_plan_and_a_login_without_one(fake_codex, tmp_path):  # noqa: F811
    make, transcript, ws = fake_codex
    adapter = make("developer")
    assert run(adapter.list_models()) and adapter.plan == ""   # an API key: refused, the list is still read


def test_the_pro_account_never_gets_fable_by_itself(client, project, real_claude):  # noqa: F811
    tid = _task(client, project)
    assert _pick(tid, cycle=2)["model"] == "fable"            # an account that has it
    _set(models_json=_pro_list())
    _set(display_name="Claude B (Pro)")
    assert _pick(tid, cycle=2)["model"] == "opus"             # the name says it, nothing to fill in
    _set(display_name="Claude B")
    assert _pick(tid, cycle=2)["model"] == "fable"            # plan unknown: the list's words alone prove nothing
    assert client.put(f"{API}/agents/claude-01/plan", json={"plan": "platinum"}).status_code == 400
    assert client.put(f"{API}/agents/codex-01/plan", json={"plan": "pro"}).status_code == 400
    assert client.put(f"{API}/agents/claude-01/plan", json={"plan": "max"}).json()["plan"] == "Max"
    assert _pick(tid, cycle=2)["model"] == "fable"
    assert client.put(f"{API}/agents/claude-01/plan", json={"plan": "pro"}).json()["plan_set"] == "pro"
    for cycle in (2, 3, 4, 5):
        assert _pick(tid, cycle=cycle)["model"] == "opus"
    # the level the owner gave Fable is for the provider, so it does not hand it to this account
    with session_scope() as s:
        runtime_settings.update(s, {"model_auto_model_levels": {"claude_code:fable": 4}}, "t")
    assert _pick(tid, cycle=5)["model"] == "opus"
    with session_scope() as s:
        agent = s.get(AgentInstance, "claude-01")
        assert answer_speed.route(s, agent, "深入分析", want="deep")["model"] == "opus"
    row = next(a for a in client.get(f"{API}/agents/models").json()["agents"] if a["id"] == "claude-01")
    fable = next(m for m in row["account"]["models"] if m["value"] == "fable")
    assert row["account"]["plan"] == "Pro" and fable["blocked"] == "credits" and fable["level"] == 0


def test_one_account_without_a_model_does_not_hide_it_from_the_other(client, real_claude):  # noqa: F811
    _set(models_json=_pro_list(), config_json={"model": "auto", "plan": "pro"})
    _set("claude-02", adapter="claude_code", models_json=_stored())
    with session_scope() as s:
        rows = {m["value"]: m for m in model_auto._provider_models(s, {})["claude_code"]}
    assert rows["fable"]["blocked"] == "" and rows["fable"]["level"] == 4 and len(rows) == len(CLAUDE_LIST)


def test_a_refusal_is_kept_a_day_and_forgotten_when_the_owner_reads_again(client, real_claude, monkeypatch):  # noqa: F811
    with session_scope() as s:
        account_models.note_refused(s, "claude-01", "claude-fable-5-2", SAID)
    with session_scope() as s:
        agent = s.get(AgentInstance, "claude-01")
        assert account_models.is_refused(agent, "fable") and not account_models.is_refused(agent, "opus")
        assert account_models.instead(s, agent, "fable") == "opus"
        account_models.store(agent, _stored())                       # the daily read keeps it
        assert account_models.is_refused(agent, "fable")
        later = datetime.now(UTC) + timedelta(hours=25)
        assert not account_models.live_refusals(agent.models_json, later)

    async def read(agent):
        return _stored()

    monkeypatch.setattr(account_models, "read", read)
    got = client.post(f"{API}/agents/claude-01/models/refresh").json()
    assert not any(m["blocked"] for m in got["models"])


# ------------------------------------------------------------------ inside a run
@pytest.fixture
def picky(fake_claude, monkeypatch):  # noqa: F811
    """A Claude account that refuses the models in `no`, as Claude Code reports it; `asked` = what was asked for."""
    from app.adapters.claude import ClaudeCodeAdapter

    sdk, Client, created, ws = fake_claude
    no, asked = {"fable"}, []

    async def answer(client):
        model = client.options.model or "default"
        asked.append(model)
        return _result(sdk, is_error=True, result=SAID) if model in no else _result(sdk)

    async def healthy(self):
        return {"status": "healthy", "detail": "test"}

    Client.script = [answer]
    monkeypatch.setattr(ClaudeCodeAdapter, "check_health", healthy)
    return no, asked, ws


def _drive_run(tid, ws, cycle=2):
    from app.workflows import agent_run

    with session_scope() as s:
        r = AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                     cycle=cycle)
        s.add(r)
        s.flush()
        rid, agent = r.id, s.get(AgentInstance, "claude-01")
        s.expunge(agent)
    context = {"task": {"id": tid, "title": "t"}}
    return rid, agent_run._run_adapter(agent, rid, tid, "developer", str(ws), "dev", context)


def test_a_refused_model_is_replaced_in_the_same_run(client, project, real_claude, picky):  # noqa: F811
    no, asked, ws = picky
    tid = _task(client, project)
    rid, outcome = _drive_run(tid, ws)
    assert (outcome.status, asked) == ("succeeded", ["fable", "opus"])
    with session_scope() as s:
        choice = s.get(ModelChoice, rid)
        assert choice.model == "opus" and choice.auto
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert events.count("run.model_refused") == 1 and "run.failed" not in events
    _drive_run(tid, ws)
    assert asked == ["fable", "opus", "opus"]                 # the next run does not ask for it again


def test_a_model_set_by_hand_gives_way_too(client, project, real_claude, picky):  # noqa: F811
    no, asked, ws = picky
    _set(config_json={"model": "fable"})
    tid = _task(client, project)
    rid, outcome = _drive_run(tid, ws, cycle=1)
    assert outcome.status == "succeeded" and asked == ["fable", "opus"]
    with session_scope() as s:
        choice = s.get(ModelChoice, rid)
        assert choice.model == "opus" and not choice.auto and "fable" in choice.reason_json["note"]


def test_an_account_that_refuses_everything_ends_the_run(client, project, real_claude, picky):  # noqa: F811
    no, asked, ws = picky
    no |= {"opus", "sonnet", "haiku", "default"}
    _rid, outcome = _drive_run(_task(client, project), ws)
    assert outcome.status == "failed" and outcome.error.startswith("model_refused: ")
    assert asked == ["fable", "opus", "sonnet"]


def test_then_another_agent_takes_the_retry(client, project, real_claude, monkeypatch):  # noqa: F811
    from app.workflows import agent_run, common
    from app.workflows.common import StreamOutcome

    tid = _task(client, project)
    rid = _run(tid, model="fable", status="running")
    with session_scope() as s:
        s.get(Task, tid).state = "running"
        other = s.get(AgentInstance, "claude-02").id
    monkeypatch.setattr(waiting, "failover_plan", lambda s, *a: (s.get(AgentInstance, other), None))
    moved = []
    monkeypatch.setattr(common, "hand_over",
                        lambda s, task, role, frm, to, rev, *, why: moved.append((role, frm, to.id)))
    client.patch(f"{API}/settings", json={"task_auto_retries": 1})
    agent_run._fail_run(tid, rid, StreamOutcome("failed", f"model_refused: {SAID}"), "develop")
    assert moved == [("developer", "claude-01", "claude-02")]


def test_answers_change_the_model_too(client, real_claude, picky):  # noqa: F811
    from app.workflows import chat

    no, asked, ws = picky
    with session_scope() as s:
        agent = s.get(AgentInstance, "claude-01")
        s.expunge(agent)
    for _ in range(2):
        asyncio.run(chat._ask(agent, -1, str(ws), "x", {"task": {"id": 1}, "question": "q"}, model="fable"))
    assert asked == ["fable", "opus", "opus"]


# ------------------------------------------------------------------ what it says about the model and to the owner
def test_a_refusal_is_not_the_models_fault(client, project, real_claude):  # noqa: F811
    client.patch(f"{API}/settings", json={"model_auto_explore_pct": 0})
    tid = _task(client, project)
    _run(tid, model="opus", status="failed", error=RUN_354)
    got = _pick(tid)
    assert got["model"] == "opus" and not [x for x in got["reason"]["steps"] if x["why"] == "earlier_failed"]
    with session_scope() as s:
        assert [m["judged"] for m in model_auto.metrics(s) if m["model"] == "opus"] == [0]


def test_the_card_names_the_model(client, project):
    from app.services.explain import explain

    tid = _task(client, project)
    with session_scope() as s:
        task = s.get(Task, tid)
        task.state, task.state_reason = "failed", f"developer run 354 failed: {RUN_354}"
        task.metadata_json = {**task.metadata_json, "last_failure_kind": "develop"}
        card = explain(s, task)
    assert card["kind"] == "model_refused" and "Fable 5.2" in card["cause"] and "retry" in card["actions"]
