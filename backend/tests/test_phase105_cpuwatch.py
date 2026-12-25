"""ADR-257: what kept the api busy is written down while it happens, and an agent's program is asked once."""

import asyncio
import logging
import os
import threading

import pytest

from app.api import ws
from app.db import session_scope
from app.models import AgentInstance, AppSetting
from app.services import agent_health, cpuwatch

API = "/api/v1"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.now += seconds


class Machine:
    """A container whose CPU counter and programs the test sets."""

    def __init__(self) -> None:
        self.clock, self.used, self.looks, self.saved = Clock(), 50.0, 0, []
        self.traffic = cpuwatch.Traffic(self.clock)
        self.watch = cpuwatch.CpuWatch(read=lambda: self.used, look=self.look, clock=self.clock, wait=self.clock.wait,
                                       save=lambda n: self.saved.append(dict(n)), seen=self.traffic)
        self.watch.step()

    def look(self):
        self.looks += 1
        n = self.looks % 2 == 0   # the second of the two
        return {1: ("uvicorn", 10.0 + 0.6 * n), 7: ("node", 1.0 + 0.9 * n), 8: ("sh", 0.0), 9: ("git", 0.1 * n)}

    def window(self, percent: float) -> None:
        self.clock.now += 15
        self.used += percent / 100 * 15
        self.watch.step()


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == cpuwatch.log.name]


def test_a_spike_is_one_line_with_programs_and_addresses_and_one_when_it_is_over(caplog):
    m = Machine()
    m.window(20)
    assert m.looks == 0 and not m.saved   # an ordinary window looks at nothing else
    m.traffic.open[1] = {"method": "GET", "path": "/api/v1/projects/77/usage",
                         "route": type("R", (), {"path": "/api/v1/projects/{project_id}/usage"})}
    m.traffic.done["GET /api/v1/dashboard"] = [12, 3.4]
    m.window(163)
    m.window(180)
    m.window(8)
    lines = _lines(caplog)
    assert len(lines) == 2 and all(r.levelno == logging.WARNING for r in caplog.records)
    assert "163%" in lines[0] and "node 90%, uvicorn 60%, git 10%" in lines[0]
    assert "GET /api/v1/projects/{project_id}/usage" in lines[0] and "77" not in lines[0]
    assert "GET /api/v1/dashboard x12 (3.4 s)" in lines[0]
    assert "at most 169%" in lines[1] and "about 31 s" in lines[1]   # 15 s at 180%, and the second of looking
    assert [n["seconds"] for n in m.saved] == [None, 31] and m.saved[0]["at"] == m.saved[1]["at"]


def test_not_more_than_one_note_in_ten_minutes(caplog):
    m = Machine()
    for percent in (150, 10, 150, 10, 150, 10):
        m.window(percent)
    assert len(_lines(caplog)) == 2 and m.looks == 2
    m.clock.now += 600
    m.used += 6
    m.watch.step()
    m.window(150)
    assert len(_lines(caplog)) == 3


def test_the_line_and_every_traceback_reach_the_containers_log(monkeypatch, capsys):
    """uvicorn sets up only its own loggers. Listening for errors silenced all others (ADR-253)."""
    from app.services import errwatch

    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    with errwatch.watching("api"):
        cpuwatch.log.warning("CPU at 163%")
        try:
            raise ValueError("broken")
        except ValueError:
            cpuwatch.log.exception("a loop failed")
    printed = capsys.readouterr().err
    assert "CPU at 163%" in printed and "ValueError: broken" in printed
    assert logging.getLogger().handlers == []
    errwatch.reset()


def test_nothing_to_read_stops_the_watch(tmp_path):
    assert cpuwatch.cpu_seconds(((str(tmp_path / "no"), "usage_usec", 1e6),)) is None
    assert cpuwatch.CpuWatch(read=lambda: None).step() is False


def test_both_kinds_of_counter(tmp_path):
    (tmp_path / "v2").write_text("usage_usec 2500000\nuser_usec 1\n")
    (tmp_path / "v1").write_text("3500000000\n")
    v2, v1 = (str(tmp_path / "v2"), "usage_usec", 1e6), (str(tmp_path / "v1"), "", 1e9)
    assert cpuwatch.cpu_seconds((v2, v1)) == 2.5
    assert cpuwatch.cpu_seconds(((str(tmp_path / "gone"), "usage_usec", 1e6), v1)) == 3.5


def test_programs_by_name_never_by_command_line(tmp_path):
    tick = os.sysconf("SC_CLK_TCK")
    (tmp_path / "12").mkdir()
    (tmp_path / "12" / "comm").write_text("node\n")
    (tmp_path / "12" / "cmdline").write_text("node\0--token=secret")
    (tmp_path / "12" / "stat").write_text(f"12 (a ) b) S 1 1 1 0 -1 4 0 0 0 0 {3 * tick} {tick} 0 0 20 0")
    (tmp_path / "13").mkdir()   # ended while we looked
    assert cpuwatch.processes(str(tmp_path)) == {12: ("node", 4.0)}


def test_requests_are_counted_by_documented_address(client, monkeypatch):
    seen = cpuwatch.Traffic()
    monkeypatch.setattr(cpuwatch, "traffic", seen)
    project = client.post(f"{API}/projects", json={"name": "p"}).json()["id"]
    client.get(f"{API}/projects/{project}/proof")
    client.get(f"{API}/nothing-here-12345")
    assert not seen.open
    addresses = set(seen.done)
    assert "GET /projects/{project_id}/proof" in addresses and "GET (no such address)" in addresses
    assert "12345" not in str(addresses)
    assert len(seen.window()) == 3 and not seen.done


def test_the_last_twenty_are_kept_shown_and_change_no_page(client):
    before = ws.fingerprints()
    for i in range(23):
        cpuwatch.keep({"at": f"2026-12-23T10:{i:02}:00+00:00", "percent": 101 + i, "seconds": None,
                       "processes": [{"name": "node", "percent": 90}], "answering": [], "busiest": []})
    cpuwatch.keep({"at": "2026-12-23T10:22:00+00:00", "percent": 200, "seconds": 45, "processes": [],
                   "answering": [], "busiest": [{"address": "GET /x", "times": 2, "seconds": 1.5}]})
    shown = client.get(f"{API}/self-repair").json()
    assert len(shown["cpu"]) == 20 and shown["items"] == []   # busy is not an error
    assert shown["cpu"][0]["percent"] == 200 and shown["cpu"][0]["seconds"] == 45
    assert shown["cpu"][-1]["percent"] == 104
    assert ws.fingerprints() == before
    with session_scope() as s:
        assert s.get(AppSetting, cpuwatch.KEY) is not None


# ------------------------------------------------------------------------------------------- one question per agent


class Program:
    def __init__(self) -> None:
        self.asked, self.status = 0, "healthy"

    async def check_health(self):
        self.asked += 1
        return {"status": self.status, "detail": "cli 1.0", "version": "1.0"}


@pytest.fixture
def program(monkeypatch):
    p = Program()
    monkeypatch.setattr(agent_health, "get_adapter", lambda agent: p)
    clock = Clock()
    monkeypatch.setattr(agent_health, "clock", clock)
    p.clock = clock
    with session_scope() as s:
        s.get(AgentInstance, "codex-01").adapter = "codex"
    return p


def test_opening_the_check_again_shares_the_answer_and_the_button_asks_anew(client, program):
    first = client.get(f"{API}/agents/codex-01/health").json()
    assert client.get(f"{API}/agents/codex-01/health").json() == first
    checks = client.get(f"{API}/selfcheck").json()["checks"]
    assert [c["level"] for c in checks if c["key"] == "agent" and c["values"]["id"] == "codex-01"] == ["ok"]
    assert program.asked == 1
    client.get(f"{API}/selfcheck?fresh=true")
    client.get(f"{API}/agents/codex-01/health?fresh=true")
    assert program.asked == 3
    program.clock.now += 61
    client.get(f"{API}/agents/codex-01/health")
    assert program.asked == 4


def test_a_bad_answer_is_soon_asked_again_and_another_setting_at_once(client, program):
    program.status = "unhealthy"
    client.get(f"{API}/agents/codex-01/health")
    client.get(f"{API}/agents/codex-01/health")
    assert program.asked == 1
    program.clock.now += 11   # the owner has signed in meanwhile
    program.status = "healthy"
    assert client.get(f"{API}/agents/codex-01/health").json()["health"] == "healthy"
    with session_scope() as s:
        s.get(AgentInstance, "codex-01").config_json = {"model": "other"}
    client.get(f"{API}/agents/codex-01/health")
    assert program.asked == 3


def test_two_at_the_same_time_are_one_question(monkeypatch):
    began, go = threading.Event(), threading.Event()
    asked = []

    class Slow:
        async def check_health(self):
            asked.append(1)
            began.set()
            await asyncio.to_thread(go.wait, 20)
            return {"status": "healthy", "detail": ""}

    monkeypatch.setattr(agent_health, "get_adapter", lambda agent: Slow())
    agent = AgentInstance(id="a", adapter="codex", config_json={})
    answers = []

    def ask(fresh: bool) -> None:
        answers.append(asyncio.run(agent_health.check(agent, fresh=fresh)))

    first = threading.Thread(target=ask, args=(False,))
    first.start()
    assert began.wait(20)

    async def gives_up() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(agent_health.check(agent), 0.01)

    asyncio.run(gives_up())   # one who stops waiting does not take the answer from the others
    second = threading.Thread(target=ask, args=(True,))
    second.start()
    go.set()
    first.join(20)
    second.join(20)
    assert len(answers) == 2 and answers[0] == answers[1]
    assert len(asked) <= 2   # the second thread may have started after the first answer was there


def test_a_check_that_was_cut_off_is_asked_again(monkeypatch):
    class Hangs:
        async def check_health(self):
            await asyncio.Event().wait()

    agent = AgentInstance(id="a", adapter="codex", config_json={})
    monkeypatch.setattr(agent_health, "get_adapter", lambda a: Hangs())

    async def cut_off() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(agent_health.check(agent), 0.01)

    asyncio.run(cut_off())
    program = Program()
    monkeypatch.setattr(agent_health, "get_adapter", lambda a: program)
    assert asyncio.run(agent_health.check(agent))["status"] == "healthy"
