"""ADR-253: the platform finds its own errors (api, workers, web pages, browser extension, after an update) and gets
them fixed, without going round in circles."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.db import session_scope
from app.models import AppSetting, Project, Task
from app.services import browser_ext, errwatch, github, release_check, runtime_settings, selfrepair
from tests.conftest import drain

API = "/api/v1"
PANEL = ("TypeError: Cannot read properties of undefined (reading 'length')\n"
         "    at setPage (chrome-extension://dcoianjljaffnaoifhpibbhjgbbdcfol/panel.js:154:21)\n"
         "    at refreshPage (chrome-extension://dcoianjljaffnaoifhpibbhjgbbdcfol/panel.js:135:3)")
WEB = ("TypeError: x.map is not a function\n    at Lessons (http://127.0.0.1:8080/assets/Insights-Ab3_x-9Z.js:1:2345)\n"
       "    at Us (http://127.0.0.1:8080/assets/react-Cd4_x-9Z.js:8:999)")


@pytest.fixture(autouse=True)
def _fresh():
    errwatch.reset()
    yield
    errwatch.reset()


@pytest.fixture
def platform(client):
    """The project with the platform's own code."""
    pid = client.post(f"{API}/projects", json={"name": "platform itself"}).json()["id"]
    client.patch(f"{API}/settings", json={"self_repair_project_id": pid})
    return pid


def _err(stack, **more):
    return {"message": stack.split("\n")[0], "stack": stack, **more}


def _web(client, version="index-AAAAAAAA", stack=WEB, **more):
    r = client.post(f"{API}/client-errors", json={"version": version, **more,
                                                  "errors": [_err(stack, page="/insights")]})
    assert r.status_code == 200, r.text
    return r.json()["noted"]


def _items(client):
    return client.get(f"{API}/self-repair").json()["items"]


def _fixes():
    with session_scope() as s:
        return [t.id for t in s.scalars(select(Task).order_by(Task.id))
                if (t.metadata_json or {}).get("kind") == "self_repair"]


def _set(task_id, state, **meta):
    with session_scope() as s:
        task = s.get(Task, task_id)
        task.state = state
        task.metadata_json = {**task.metadata_json, **meta}


# ------------------------------------------------------------------ where errors come from


def test_an_error_in_a_page_seen_twice_becomes_one_fix_task(client, platform):
    assert _web(client) == 1
    [item] = _items(client)
    assert (item["status"], item["count"], item["fix_task_id"]) == ("watching", 1, None)
    assert item["where"] == "TypeError at Insights:Lessons"   # our own chunk without its hash
    _web(client)
    _web(client)
    [item] = _items(client)
    assert item["status"] == "fixing" and item["count"] == 3
    assert _fixes() == [item["fix_task_id"]]
    task = client.get(f"{API}/tasks/{item['fix_task_id']}").json()
    assert task["project_id"] == platform and "frontend/src" in task["description"]
    assert "x.map is not a function" in task["description"] and "127.0.0.1" not in task["description"]
    assert task["metadata_json"]["token_budget"] == 2_000_000


def test_the_same_page_error_in_another_build_is_the_same_error(client, platform):
    _web(client)
    _web(client, version="index-BBBBBBBB", stack=WEB.replace("Ab3_x-9Z", "Zz9_y-1A").replace("2345", "777"))
    assert [i["count"] for i in _items(client)] == [2]


def _pair(client):
    asked = client.post(f"{API}/ext/pair", json={"name": "Edge"}).json()
    client.post(f"{API}/browser-extension/approve", json={"code": asked["code"]})
    token = client.post(f"{API}/ext/pair/poll", json={"device_code": asked["device_code"]}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_the_extension_error_of_dec_23_is_found_and_an_old_extension_is_not_fixed_again(client, platform):
    ext = _pair(client)
    body = {"version": browser_ext.EXTENSION_VERSION, "errors": [_err(PANEL, page="panel.html")]}
    for _ in range(2):
        assert client.post(f"{API}/ext/errors", json=body, headers=ext).json() == {"noted": 1}
    [item] = _items(client)
    assert item["where"] == "TypeError at panel.js:setPage" and item["status"] == "fixing"
    assert "browser-extension/" in client.get(f"{API}/tasks/{item['fix_task_id']}").json()["description"]
    old = {"version": "1.0.0", "errors": [_err(PANEL.replace("setPage", "oldThing").replace("panel.js", "films.js"))]}
    for _ in range(3):
        client.post(f"{API}/ext/errors", json=old, headers=ext)
    assert {i["status"] for i in _items(client)} == {"old", "fixing"} and len(_fixes()) == 1
    assert client.post(f"{API}/ext/errors", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_the_extension_version_here_is_the_one_in_its_manifest():
    manifest = Path(__file__).resolve().parents[2] / "browser-extension" / "manifest.json"
    if not manifest.exists():
        pytest.skip("only the backend is here (its container)")
    assert json.loads(manifest.read_text(encoding="utf-8"))["version"] == browser_ext.EXTENSION_VERSION


def test_other_programs_in_our_page_and_the_surroundings_are_not_our_bugs(client, platform):
    foreign = "TypeError: boom\n    at x (chrome-extension://abcdefghijklmnop/inject.js:1:1)"
    assert _web(client, stack=foreign) == 0
    for _ in range(3):
        _web(client, stack=WEB.replace("x.map is not a function", "Failed to fetch"))
        _web(client, stack=WEB.replace("x.map", "y.map"), stale=True)   # a page left open over an update
    assert sorted(i["status"] for i in _items(client)) == ["environment", "old"]
    assert _fixes() == []


def test_a_broken_api_call_and_any_logged_exception_are_counted(client, platform, monkeypatch):
    from app.services import learning

    monkeypatch.setattr(learning, "lesson_view", lambda x: 1 / 0)
    with session_scope() as s:
        from app.models import Lesson
        s.add(Lesson(project_id=None, title="t", text="always test the upgrade", status="active"))
    from app.main import app
    with TestClient(app, raise_server_exceptions=False) as c:
        c.headers["Authorization"] = client.headers["Authorization"]
        r = c.get(f"{API}/learning/lessons")
        assert r.status_code == 500 and "自动记下来" in r.json()["detail"]
    assert errwatch.flush() == 1   # once, though more than one place logs it
    with errwatch.watching("worker"):
        try:
            raise ValueError("bad state")
        except ValueError:
            logging.getLogger("aiops.worker").exception("%s failed", "a timed check")
        errwatch.note("api", "ws", WebSocketDisconnect(1005))   # somebody closed the page
        logging.getLogger("x").error("no exception: nothing to count")
    assert errwatch.flush() == 1
    # (the app of the `client` fixture listens in this process too, so the second one's source is either)
    assert {i["where"].split(" at ")[0] for i in _items(client)} == {"ZeroDivisionError", "ValueError"}


def test_an_error_every_second_is_written_down_now_and_then_with_its_count(client, platform, monkeypatch):
    def boom():
        try:
            raise ValueError("bad state")
        except ValueError as exc:
            errwatch.note("worker", "tick", exc)
    for _ in range(50):
        boom()
    assert errwatch.flush() == selfrepair.REPEATS
    monkeypatch.setattr(errwatch, "QUIET", 0.0)
    boom()
    errwatch.flush()
    assert _items(client)[0]["count"] == 51 and len(_fixes()) == 1


def test_what_an_error_quotes_is_not_kept():
    text = selfrepair.clean(
        'IntegrityError: duplicate key\nDETAIL:  Key (text)=(my private question) already exists.\n'
        "[SQL: INSERT INTO m (text) VALUES (%(t)s)]\n[parameters: {'t': 'my private question'}]\n"
        "(Background on this error at: https://sqlalche.me/e/20/gkpj)")
    assert "private" not in text and "sqlalche.me" not in text and "duplicate key" in text
    js = selfrepair.clean('SyntaxError: Unexpected token \'<\', "<html>secret"... is not valid JSON at '
                          'https://bank.example/a?b=c')
    assert "secret" not in js and "bank" not in js
    assert "aox_" not in selfrepair.clean("Error: token=aox_abcdefghijklmnopqrstuvwxyz")


# ------------------------------------------------------------------ no going round in circles


def test_a_merged_fix_waits_for_the_new_version_and_is_tried_twice_at_most(client, platform, monkeypatch):
    _web(client, "index-v1")
    _web(client, "index-v1")
    first = _fixes()[0]
    url = "https://github.com/o/r/pull/7"
    _set(first, "completed", pull_request_url=url)
    state = {"now": "open"}
    monkeypatch.setattr(github, "pull_state", lambda u: state["now"])
    selfrepair.follow_pulls(force=True)
    _web(client, "index-v1")
    _web(client, "index-v2")   # an update without the fix: the pull request is still open
    assert _items(client)[0]["status"] == "pull" and _fixes() == [first]
    state["now"] = "merged"
    selfrepair.follow_pulls(force=True)
    assert _items(client)[0]["status"] == "fixed"
    _web(client, "index-v2")   # merged, not updated yet
    assert _fixes() == [first] and _items(client)[0]["status"] in ("again", "fixed")
    _web(client, "index-v3")   # the new version has it still: once more, and the task says so
    second = _fixes()[1]
    assert "came back in a newer version" in client.get(f"{API}/tasks/{second}").json()["description"]
    _set(second, "completed")
    _web(client, "index-v4")
    _web(client, "index-v5")
    assert len(_fixes()) == 2 and _items(client)[0]["status"] == "stuck"
    kinds = [i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "platform_error"]
    assert len(kinds) == 1 and kinds[0]["where"] == "TypeError at Insights:Lessons"


def test_a_fix_the_owner_cancelled_is_not_made_again(client, platform):
    _web(client)
    _web(client)
    _set(_fixes()[0], "cancelled")
    for v in ("index-v2", "index-v3"):
        _web(client, v)
    assert len(_fixes()) == 1 and _items(client)[0]["status"] == "unfixed"


def test_a_daily_limit_and_the_rest_the_next_day(client, platform):
    client.patch(f"{API}/settings", json={"self_repair_daily_max": 1})
    for name in ("Lessons", "Docs"):
        for _ in range(2):
            _web(client, stack=WEB.replace("Lessons", name).replace("x.map", f"{name}.map"))
    assert len(_fixes()) == 1
    assert sorted(i["status"] for i in _items(client)) == ["fixing", "waiting"]
    assert selfrepair.tick() == []
    with session_scope() as s:
        s.get(Task, _fixes()[0]).created_at = datetime.now(UTC) - timedelta(days=2)
    assert len(selfrepair.tick()) == 1 and len(_fixes()) == 2
    assert "Docs" in client.get(f"{API}/tasks/{_fixes()[1]}").json()["title"]


def test_an_error_only_fix_tasks_run_into_starts_no_other(client, platform):
    _web(client)
    _web(client)
    with session_scope() as s:
        fix = s.get(Task, _fixes()[0])
        for _ in range(3):
            selfrepair.report(s, task=fix, job_kind="develop", error="KeyError: 'x'",
                              trace='File "/app/app/services/tasks.py", line 1, in go')
    assert selfrepair.tick() == [] and len(_fixes()) == 1


def test_the_owner_can_have_it_fixed_at_once_or_leave_it(client, platform):
    _web(client)
    sig = _items(client)[0]["signature"]
    assert client.post(f"{API}/self-repair/{sig}/ignore", json={"on": True}).status_code == 204
    _web(client)
    assert _items(client)[0]["status"] == "ignored" and _fixes() == []
    r = client.post(f"{API}/self-repair/{sig}/fix")
    assert r.status_code == 200 and _fixes() == [r.json()["task_id"]]
    assert client.post(f"{API}/self-repair/{sig}/fix").status_code == 409


def test_without_the_platforms_project_errors_are_listed_and_said_so(client):
    _web(client)
    _web(client)
    assert _items(client)[0]["status"] == "no_project" and _fixes() == []
    assert client.post(f"{API}/self-repair/{_items(client)[0]['signature']}/fix").status_code == 409


def test_the_record_of_the_version_before_still_works(client, platform):
    """After the update the ledger has rows written by the old code: no source, kind, versions or trace."""
    with session_scope() as s:
        now = datetime.now(UTC).isoformat()
        s.add(AppSetting(key=selfrepair.KEY, value={"abc": {"where": "KeyError at app/x.py:y", "count": 1,
                                                            "first_seen": now, "last_seen": now, "tasks": []},
                                                    "def": {"where": "KeyError at app/z.py:y", "count": 5, "tasks": [1],
                                                            "first_seen": now, "last_seen": now, "last_error": "e",
                                                            "fix_task_id": 999}}, updated_by="system"))
    assert len(_items(client)) == 2
    assert selfrepair.tick() == []
    client.get(f"{API}/attention").raise_for_status()


# ------------------------------------------------------------------ after an update


def test_after_an_update_every_read_only_address_is_asked_with_real_things(client, platform, monkeypatch):
    task = client.post(f"{API}/tasks", json={"project_id": platform, "title": "t", "acceptance_criteria": ["x"],
                                             "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}).json()
    client.post(f"{API}/tasks/{task['id']}/start")
    drain()
    from app.main import app
    with session_scope() as s:
        assert release_check.due(s)
        asked = [a for _, a in release_check.addresses(s, app.openapi()["paths"])]
    assert f"/tasks/{task['id']}" in asked and "/dashboard" in asked
    assert not [a for a in asked if "export" in a or "stream" in a or a.startswith(("/ext", "/selfcheck", "/ci"))]
    result = client.portal.call(lambda: release_check.run_once(app, pause=0))
    assert result["failed"] == [] and result["checked"] == len(asked) > 50
    with session_scope() as s:
        assert not release_check.due(s)
        assert release_check.due(s, datetime.now(UTC) + timedelta(days=2))
    from app.api import system
    monkeypatch.setattr(system.attention, "attention_items", lambda db: 1 / 0)
    result = client.portal.call(lambda: release_check.run_once(app, pause=0))
    assert result["failed"] == [{"path": "/attention", "status": 500}]
    errwatch.flush()
    [item] = _items(client)
    assert item["status"] == "fixing" and item["source"] == "api"   # asked twice, so it is really there
    assert client.get(f"{API}/self-repair").json()["release"]["failed"][0]["path"] == "/attention"


def test_an_address_that_never_answers_does_not_stop_the_check(client, monkeypatch):
    monkeypatch.setattr(release_check, "ONE", 0.05)

    async def silent(scope, receive, send):
        await asyncio.sleep(5)

    assert client.portal.call(lambda: release_check._status(silent, "/x")) == 599


def test_an_observer_may_report_and_look_but_not_start_work(client):
    seen = {"Authorization": "Bearer observer-token-1234567"}
    assert client.post(f"{API}/client-errors", json={"errors": []}, headers=seen).status_code == 200
    assert client.get(f"{API}/self-repair", headers=seen).status_code == 200
    assert client.post(f"{API}/self-repair/x/fix", headers=seen).status_code == 403


def test_off_means_nothing_is_kept(client, platform):
    client.patch(f"{API}/settings", json={"self_repair": False})
    _web(client)
    _web(client)
    assert _items(client) == [] and _fixes() == []
    with session_scope() as s:
        assert not release_check.due(s) and runtime_settings.get(s, "self_repair_daily_max") == 3
        assert s.scalar(select(Project).where(Project.id == platform)) is not None


def test_switching_it_off_and_on_forgets_nothing(client, platform):
    """The errors lay in the row of the setting itself (until Dec 23): switching it off wiped which error has its fix
    task and which one the owner cancelled, so the same task was made again."""
    _web(client)
    _web(client)
    [fix] = _fixes()
    client.post(f"{API}/tasks/{fix}/cancel")
    client.patch(f"{API}/settings", json={"self_repair": False})
    client.patch(f"{API}/settings", json={"self_repair": True})
    _web(client)
    _web(client)
    [item] = _items(client)
    assert item["count"] == 4 and item["fix_task_id"] == fix and _fixes() == [fix]
    client.patch(f"{API}/settings", json={"self_repair": None})   # 恢复默认
    assert len(_items(client)) == 1


def test_the_errors_noted_by_the_version_before_move_over(client, platform):
    old = {"abc": {"where": "ValueError at app/x.py:y", "count": 2, "first_seen": "2026-12-23T01:00:00+00:00",
                   "last_seen": "2026-12-23T02:00:00+00:00", "last_error": "ValueError: x", "tasks": [],
                   "ignored": True}}
    with session_scope() as s:
        s.add(AppSetting(key="self_repair", value=old, updated_by="system"))
    assert [i["status"] for i in _items(client)] == ["ignored"]   # before anything new came in
    _web(client)
    assert sorted(i["status"] for i in _items(client)) == ["ignored", "watching"]
    with session_scope() as s:
        assert s.get(AppSetting, "self_repair") is None and runtime_settings.get(s, "self_repair") is True
    assert client.get(f"{API}/settings").json()["editable"]["self_repair"]["source"] == "env"
