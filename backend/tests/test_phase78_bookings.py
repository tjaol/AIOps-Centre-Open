"""Version 78: a shared booking timetable for the owner's machines (ADR-202).

Booking and cancelling (no overlaps, sensible limits), a share link that reaches one machine's timetable and
nothing else, agents that keep off someone else's booking, the GPU reading, and the watch that warns when the
machine is not used the way the timetable says.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.auth import limits
from app.db import session_scope
from app.models import Machine, MachineBooking, TerminalSession
from app.services import bookings as booking_svc
from app.services import terminal as terminal_svc
from app.services.errors import DomainError
from tests.conftest import drain

API = "/api/v1"
GPU_OUT = """0, NVIDIA GeForce RTX 3090, 87, 18000, 24576, 71
@@apps
4242, 17000, /usr/bin/python3
4243, 900, /home/lao/miniconda3/bin/python
@@ps
 4242 alex 01:02:03 python3 train.py --token=sk-ant-api03-secretsecretsecretsecret
 4243 lao   05:00 python infer.py
"""


@pytest.fixture(autouse=True)
def _clean_gpu_cache():
    booking_svc._gpu.clear()
    booking_svc._pushed.clear()
    limits.reset()
    yield
    booking_svc._gpu.clear()


def _machine(name="gpu-server", connection="ssh", os_name="linux") -> int:
    with session_scope() as s:
        m = Machine(name=name, os=os_name, connection=connection, addresses=["127.0.0.1"], username="alex",
                    info={"gpu": "RTX 3090"})
        s.add(m)
        s.flush()
        return m.id


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _hours(h: float) -> datetime:
    return booking_svc._now() + timedelta(hours=h)


def _book(client, mid, start, end, who="Alex", purpose="训练", base=None):
    return client.post(f"{base or f'{API}/machines/{mid}'}/bookings",
                       json={"who": who, "purpose": purpose, "start_at": _iso(start), "end_at": _iso(end)})


@pytest.fixture
def still_clock(monkeypatch) -> datetime:
    """The timetable's clock stands still, so "in three hours" is the same moment each time it is worked out. Two
    reads of the real clock are not in order when it steps back in between (CI run 50643130492, lessons 10o)."""
    now = datetime.now(UTC)
    monkeypatch.setattr(booking_svc, "_now", lambda: now)
    return now


@pytest.fixture
def no_gpu(monkeypatch):
    async def fake(machine):
        return {"ok": False, "at": datetime.now(UTC), "error": "连不上", "gpus": [], "processes": []}
    monkeypatch.setattr(booking_svc, "_read_gpu", fake)


@pytest.fixture
def gpu(monkeypatch):
    calls = []

    async def fake(machine):
        calls.append(machine["id"])
        return {"ok": True, "at": datetime.now(UTC), "error": "", **booking_svc.parse_gpu(GPU_OUT)}
    monkeypatch.setattr(booking_svc, "_read_gpu", fake)
    return calls


# --------------------------------------------------------------------------- booking


def test_book_no_overlap_and_limits(client, no_gpu, still_clock):
    mid = _machine()
    r = _book(client, mid, _hours(1), _hours(3))
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["mine"] and first["can_cancel"] and not first["on_now"]
    clash = _book(client, mid, _hours(2), _hours(4), who="老王")
    assert clash.status_code == 409 and "和 Alex 的预约冲突" in clash.json()["detail"]
    # touching ends are fine
    assert _book(client, mid, _hours(3), _hours(4), who="老王").status_code == 201
    assert _book(client, mid, _hours(5), _hours(5.1)).json()["code"] == "too_short"
    assert _book(client, mid, _hours(5), _hours(4)).json()["code"] == "bad_range"
    assert _book(client, mid, _hours(5), _hours(5 + 24 * 8)).json()["code"] == "too_long"
    assert _book(client, mid, _hours(-3), _hours(-1)).json()["code"] == "in_past"
    assert _book(client, mid, _hours(24 * 70), _hours(24 * 70 + 1)).json()["code"] == "too_far"
    assert _book(client, mid, _hours(5), _hours(6), who="  ").status_code == 422
    # a start an hour ago means "from now"
    r = _book(client, mid, _hours(-1), _hours(0.5))
    assert r.status_code == 201 and r.json()["on_now"]
    sched = client.get(f"{API}/machines/{mid}/schedule").json()
    assert [b["who"] for b in sched["bookings"]] == ["Alex", "Alex", "老王"]
    assert sched["status"]["state"] == "booked" and sched["status"]["now"]["who"] == "Alex"
    assert sched["status"]["next"]["id"] == first["id"]
    machines = client.get(f"{API}/machines").json()
    assert machines[0]["booking_now"]["who"] == "Alex" and machines[0]["booking_next"]["id"] == first["id"]


def test_cancel_future_and_end_running_early(client, no_gpu, still_clock):
    mid = _machine()
    later = _book(client, mid, _hours(2), _hours(3)).json()
    now_b = _book(client, mid, _hours(-0.05), _hours(1)).json()
    r = client.delete(f"{API}/machines/{mid}/bookings/{later['id']}")
    assert r.status_code == 200
    r = client.delete(f"{API}/machines/{mid}/bookings/{now_b['id']}")
    assert r.status_code == 200 and not r.json()["can_cancel"]
    with session_scope() as s:
        b = s.get(MachineBooking, now_b["id"])
        assert b.cancelled_at is None and b.end_at == still_clock   # ended early, still on the timetable
        assert s.get(MachineBooking, later["id"]).cancelled_at is not None
    assert client.delete(f"{API}/machines/{mid}/bookings/{later['id']}").status_code == 404
    # the slot is free again
    assert _book(client, mid, _hours(2), _hours(3), who="老王").status_code == 201


@pytest.mark.parametrize("shared", [False, True])
def test_a_clock_that_steps_back_does_not_confuse_the_answer(client, no_gpu, monkeypatch, shared):
    """Each answer is worked out from one reading of the clock. With two, a booking "from now" was not on yet, and
    one that had just been ended could still be cancelled (lessons 10o)."""
    mid = _machine()
    base = None
    if shared:
        share = client.post(f"{API}/machines/{mid}/shares", json={"label": "老王", "machine_user": "lao"}).json()
        base = f"{API}/shared-machines/{share['token']}"
    start = datetime.now(UTC)
    reads = iter(range(1000))
    monkeypatch.setattr(booking_svc, "_now", lambda: start - timedelta(seconds=next(reads)))   # back at every read
    r = _book(client, mid, start - timedelta(hours=1), start + timedelta(hours=1), base=base)
    assert r.status_code == 201 and r.json()["on_now"]
    with session_scope() as s:
        s.get(MachineBooking, r.json()["id"]).start_at = start - timedelta(minutes=30)
    r = client.delete(f"{base or f'{API}/machines/{mid}'}/bookings/{r.json()['id']}")
    assert r.status_code == 200 and not r.json()["can_cancel"] and not r.json()["on_now"]


# --------------------------------------------------------------------------- share link


def test_share_link_sees_and_books_one_machine_only(client, gpu):
    mid = _machine()
    other = _machine("mac", connection="agent", os_name="macos")
    own = _book(client, mid, _hours(1), _hours(2), purpose="私事").json()
    share = client.post(f"{API}/machines/{mid}/shares", json={"label": "老王", "machine_user": "lao"}).json()
    token = share["token"]
    assert len(token) >= 30 and share["machine_user"] == "lao"
    anon = client.__class__(client.app)   # no login at all
    base = f"{API}/shared-machines/{token}"
    r = anon.get(base)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["machine"] == {"id": mid, "name": "gpu-server", "os": "linux", "gpu_model": "RTX 3090"}
    assert view["share_label"] == "老王" and view["bookings"][0]["mine"] is False
    assert view["bookings"][0]["can_cancel"] is False
    # GPU processes without their command lines (they can hold secrets)
    procs = view["status"]["gpu"]["processes"]
    assert {p["user"] for p in procs} == {"alex", "lao"} and all("args" not in p for p in procs)
    owner_view = client.get(f"{API}/machines/{mid}/schedule").json()
    assert "sk-ant" not in str(owner_view) and "train.py" in str(owner_view)
    # book, cancel own, not the owner's
    mine = _book(anon, mid, _hours(3), _hours(5), who="老王", purpose="跑 LoRA", base=base)
    assert mine.status_code == 201 and mine.json()["mine"]
    assert _book(anon, mid, _hours(1.5), _hours(2.5), who="老王", base=base).status_code == 409
    assert anon.delete(f"{base}/bookings/{own['id']}").status_code == 403
    assert anon.delete(f"{base}/bookings/{mine.json()['id']}").status_code == 200
    # the owner sees who booked through the link
    mine2 = _book(anon, mid, _hours(3), _hours(4), who="老王", base=base).json()
    rows = client.get(f"{API}/machines/{mid}/schedule").json()["bookings"]
    assert any(b["id"] == mine2["id"] and b["source"] == "share" for b in rows)
    # nothing else of the platform
    for path in ("/machines", f"/machines/{mid}/schedule", "/terminals", "/projects", f"/machines/{other}/schedule"):
        assert anon.get(f"{API}{path}").status_code == 401, path
    assert anon.get(f"{API}/shared-machines/{token[:-2]}xx").status_code == 404
    # the owner stops the link: it stops working, bookings stay
    assert client.delete(f"{API}/machines/{mid}/shares/{share['id']}").status_code == 204
    assert anon.get(base).status_code == 404
    assert client.get(f"{API}/machines/{mid}/shares").json() == []
    assert any(b["id"] == mine2["id"] for b in client.get(f"{API}/machines/{mid}/schedule").json()["bookings"])
    # an observer cannot make links
    obs = client.post(f"{API}/machines/{mid}/shares", json={},
                      headers={"Authorization": "Bearer observer-token-1234567"})
    assert obs.status_code == 403


def test_wrong_links_count_as_failed_logins(client, no_gpu, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "auth_failure_limit", 3)
    anon = client.__class__(client.app)
    for _ in range(3):
        assert anon.get(f"{API}/shared-machines/{'x' * 32}").status_code == 404
    assert anon.get(f"{API}/shared-machines/{'x' * 32}").status_code == 429


# --------------------------------------------------------------------------- agents keep off


def _terminal(mid) -> int:
    with session_scope() as s:
        return terminal_svc.create(s, s.get(Machine, mid)).id


def _share_booking(mid, start_h, end_h, who="老王") -> int:
    with session_scope() as s:
        share = booking_svc.new_share(s, mid, who, "lao")
        b = MachineBooking(machine_id=mid, who=who, purpose="跑 LoRA", start_at=_hours(start_h), end_at=_hours(end_h),
                           source="share", share_id=share.id)
        s.add(b)
        s.flush()
        return b.id


def test_agent_does_not_start_in_someone_elses_booking(client, no_gpu):
    mid = _machine()
    sid = _terminal(mid)
    _book(client, mid, _hours(-0.1), _hours(1))   # the owner's own booking does not stop his agent
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="看看显卡")
        terminal_svc.stop_agent(s, s.get(TerminalSession, sid))
    with session_scope() as s:
        for b in s.query(MachineBooking):
            s.delete(b)
    _share_booking(mid, -0.1, 1)
    with session_scope() as s, pytest.raises(DomainError) as exc:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="看看显卡")
    assert "老王 的预约时间" in str(exc.value) and "跑 LoRA" in str(exc.value)


def test_agent_stops_before_its_next_command_when_a_booking_begins(client, no_gpu):
    mid = _machine()
    sid = _terminal(mid)
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="检查终端能不能用")
    drain(5)
    _share_booking(mid, -0.01, 1)
    now = time.time()
    with session_scope() as s:
        assert terminal_svc.advance(s, sid, last_output_at=now - 10, output_chars=0, now=now) == []
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        assert row.controller == "owner" and row.agent["state"] == "paused"
        said = " ".join(m["text"] for m in terminal_svc.session_out(s, row)["messages"])
        assert "没敲：echo mock-agent-was-here" in said and "老王 的预约时间" in said
    with session_scope() as s, pytest.raises(DomainError):
        terminal_svc.hand_back(s, s.get(TerminalSession, sid))


# --------------------------------------------------------------------------- GPU and the watch


def test_parse_gpu_and_cache(client, gpu):
    parsed = booking_svc.parse_gpu(GPU_OUT)
    assert parsed["gpus"] == [{"index": "0", "name": "NVIDIA GeForce RTX 3090", "util": 87.0, "mem_used": 18000.0,
                               "mem_total": 24576.0, "temp": 71.0}]
    assert parsed["processes"][0]["user"] == "alex" and parsed["processes"][0]["name"] == "python3"
    assert "sk-ant-api03" not in parsed["processes"][0]["args"]
    assert parsed["processes"][1]["name"] == "python" and parsed["processes"][1]["elapsed"] == "05:00"
    assert booking_svc.parse_gpu("garbage")["gpus"] == []
    mid = _machine()
    client.get(f"{API}/machines/{mid}/schedule")
    client.get(f"{API}/machines/{mid}/schedule")
    assert gpu == [mid]   # read once a minute at most
    client.get(f"{API}/machines/{mid}/schedule?fresh=true")
    assert gpu == [mid, mid]
    st = client.get(f"{API}/machines/{mid}/schedule").json()["status"]
    assert st["gpu_busy"] is True and st["state"] == "busy"
    # machines whose GPU cannot be read this way are not asked
    mac = _machine("mac", connection="agent", os_name="macos")
    st = client.get(f"{API}/machines/{mac}/schedule").json()["status"]
    assert st["gpu"] is None and st["state"] == "idle"


def _warnings(mid, procs):
    with session_scope() as s:
        m = s.get(Machine, mid)
        gpu = {"ok": True, "gpus": [{"util": 50}], "processes": procs}
        return booking_svc.warnings(s, m, gpu)


def test_warnings_when_the_timetable_is_not_kept(client, no_gpu):
    alex = {"pid": 1, "user": "alex", "name": "python3", "mem": 17000.0}
    lao = {"pid": 2, "user": "lao", "name": "python", "mem": 900.0}
    mid = _machine()
    # nobody booked, GPU busy: a gentle note
    w = _warnings(mid, [alex])
    assert [x["kind"] for x in w] == ["unbooked"] and w[0]["level"] == "info"
    # 老王's booking on, the owner's process still running: a warning
    bid = _share_booking(mid, -0.5, 1)
    w = _warnings(mid, [alex, lao])
    assert [x["kind"] for x in w] == ["other_in_booking"] and "alex 的 python3" in w[0]["text"]
    assert _warnings(mid, [lao]) == []
    # 老王's booking ended, his process runs on: overrun
    with session_scope() as s:
        s.get(MachineBooking, bid).end_at = _hours(-0.1)
    w = _warnings(mid, [lao])
    assert [x["kind"] for x in w] == ["overrun"] and "老王 的预约" in w[0]["text"]
    # The owner's own booking on, 老王's process running
    _book(client, mid, _hours(-0.05), _hours(2))
    w = _warnings(mid, [lao, alex])
    assert [x["kind"] for x in w] == ["other_in_booking"] and "lao 的 python" in w[0]["text"]


def test_watch_pushes_each_warning_once(client, monkeypatch):
    from app.services import notify

    sent = []
    monkeypatch.setattr(notify, "enabled", lambda db=None: True)
    monkeypatch.setattr(notify, "in_quiet_hours", lambda db, now=None: False)
    monkeypatch.setattr(notify, "send", lambda msg: sent.append(msg) or True)

    async def fake(machine):
        return {"ok": True, "at": datetime.now(UTC), "error": "", "gpus": [{"util": 90}],
                "processes": [{"pid": 1, "user": "alex", "name": "python3", "mem": 100.0}]}
    monkeypatch.setattr(booking_svc, "_read_gpu", fake)
    mid = _machine()
    _machine("idle-box")   # no timetable: not watched
    _share_booking(mid, -0.5, 1)
    assert asyncio.run(booking_svc.monitor_once()) == 1
    booking_svc._gpu.clear()
    assert asyncio.run(booking_svc.monitor_once()) == 0   # same warning, not again
    deadline = time.time() + 5
    while not sent and time.time() < deadline:
        time.sleep(0.05)
    assert sent and "gpu-server：没按时刻表用" in sent[0]["title"] and "/machines/" in sent[0]["url"]
    st = client.get(f"{API}/machines/{mid}/schedule").json()["status"]
    assert st["warnings"][0]["kind"] == "other_in_booking"
