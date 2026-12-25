"""The background loops of an unused platform: what they ask the database, and two of them starting at once."""
import asyncio
import threading
import time
from contextlib import contextmanager

import pytest
from sqlalchemy import event, func, select, text

from app.db import get_engine, session_scope
from app.models import AppSetting, Conversation, ConversationMessage, Lesson, Project, VideoNote
from app.services import (
    distill,
    drain,
    graduation,
    ideas,
    incubator,
    incubator_loop,
    machines,
    model_auto,
    proof,
    runtime_settings,
    selfrepair,
    tasks,
    upgrade,
    video_vision,
    webpush,
)
from app.services.terminal_hub import Hub


@contextmanager
def statements():
    seen: list[str] = []

    def note(conn, cursor, statement, *_):
        seen.append(" ".join(statement.split()))

    event.listen(get_engine(), "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(get_engine(), "before_cursor_execute", note)


# ---- two processes that write the same row for the first time
FIRST_WRITES = {
    "lesson distillation": distill.tick,
    "platform lessons": distill.seed,
    "error ledger": lambda s: selfrepair._save(s, *selfrepair._ledger(s)),
    "waiting to rebuild": lambda s: drain.start(s),
    "upgrade token": upgrade.token,
    "upgrade state": lambda s: upgrade._save(s, {"a": 1}),
    "CI agent token": proof.agent_token,
    "CI agent seen": lambda s: proof.agent_seen(s, f"runner-{threading.get_ident()}"),
    "push devices": lambda s: webpush._save(s, []),
    "hold": tasks.pause_all,
    "idea brief": lambda s: ideas.set_brief(s, "x", "admin"),
    "machine code": lambda s: machines.new_code(s, base_url="https://pc.x.ts.net", os_name="linux", connection="ssh"),
    "a setting": lambda s: runtime_settings.update(s, {"video_frames": 9}, "admin"),
}


@pytest.mark.parametrize("what", FIRST_WRITES)
def test_two_first_writers_do_not_break_each_other(what, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "lesson_seed", True)
    write = FIRST_WRITES[what]
    failed: list[BaseException] = []

    def second() -> None:
        try:
            with session_scope() as s:
                s.execute(text("SET LOCAL application_name = 'second-writer'"))
                write(s)
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)

    with session_scope() as s:
        write(s)
        s.flush()
        other = threading.Thread(target=second)
        other.start()
        with get_engine().connect() as look:   # until it waits for the first one's row
            for _ in range(500):
                if look.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'second-writer' "
                                    "AND wait_event_type = 'Lock'")) or not other.is_alive():
                    break
                look.rollback()
                time.sleep(0.02)
    other.join(30)
    assert not other.is_alive() and not failed, failed


def test_errors_reported_at_once_on_a_new_platform_are_both_kept():
    def add(s, sig):
        row, seen = selfrepair._ledger(s)
        selfrepair._save(s, row, {**seen, sig: {"last_seen": "2026-12-23"}})

    def second() -> None:
        with session_scope() as s:
            add(s, "b")

    other = threading.Thread(target=second)
    with session_scope() as s:
        add(s, "a")
        other.start()
        other.join(0.3)
    other.join(30)
    with session_scope() as s:
        assert set(selfrepair._read(s)) == {"a", "b"}


def test_platform_lessons_are_written_once_and_then_cost_one_read(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "lesson_seed", True)
    with session_scope() as s:
        assert distill.seed(s) == len(distill.PLATFORM_MISTAKES)
    with statements() as seen, session_scope() as s:
        assert distill.seed(s) == 0
    assert len(seen) == 1 and "FOR UPDATE" not in seen[0]
    with session_scope() as s:   # a new entry still arrives
        s.get(AppSetting, distill.SEED_KEY).value = [m["title"] for m in distill.PLATFORM_MISTAKES[1:]]
    with session_scope() as s:
        s.delete(s.scalars(select(Lesson).where(Lesson.title == distill.PLATFORM_MISTAKES[0]["title"])).one())
    with session_scope() as s:
        assert distill.seed(s) == 1


# ---- what an unused platform is asked
def test_lessons_minute_reads_its_state_once(client, project):
    with session_scope() as s:
        distill.tick(s)
    with statements() as seen, session_scope() as s:
        assert distill.tick(s) == ""
    state = [q for q in seen if "FROM app_settings" in q and "FOR UPDATE" in q]
    assert len(state) == 1, seen
    assert not [q for q in seen if q.startswith(("UPDATE", "INSERT"))], seen


def test_machine_work_asks_once_when_there_is_none(client):
    hub = Hub()
    with statements() as seen:
        asyncio.run(hub.drive_machines())
    assert len(seen) == 1, seen


@pytest.mark.parametrize("kind", ["discussion", "task"])
def test_machine_work_is_done_when_there_is_some(client, project, monkeypatch, kind):
    hub, done = Hub(), []

    async def discussions():
        done.append("discussion")

    async def machine_tasks():
        done.append("task")

    monkeypatch.setattr(hub, "drive_brainstorms", discussions)
    monkeypatch.setattr(hub, "drive_tasks", machine_tasks)
    if kind == "task":
        t = client.post("/api/v1/tasks", json={"project_id": project["id"], "title": "t"}).json()
        with session_scope() as s:
            from app.models import Task

            s.get(Task, t["id"]).metadata_json = {"machine_run": {"active": True, "jobs": []}}
    else:
        with session_scope() as s:
            conv = Conversation(title="c", kind="brainstorm")
            s.add(conv)
            s.flush()
            s.add(ConversationMessage(conversation_id=conv.id, author="agent", status="machine"))
    asyncio.run(hub.drive_machines())
    assert done == [kind]


def test_video_vision_asks_once_when_no_video_waits():
    with statements() as seen, session_scope() as s:
        assert video_vision.claim(s) is None
    assert len(seen) == 1 and "video_notes" in seen[0]


def test_video_vision_starts_nothing_while_waiting_to_rebuild():
    with session_scope() as s:
        s.add(VideoNote(key="k", url="https://x/1", status="vision"))
        drain.start(s)
    with session_scope() as s:
        assert video_vision.claim(s) is None
    with session_scope() as s:
        drain.stop(s)
    with session_scope() as s:
        assert video_vision.claim(s) is not None


def test_incubator_minute_locks_only_incubated_projects(client, project):
    with session_scope() as s:
        s.add(Project(owner_id="admin", name="in", settings_json={incubator.KEY: {"stage": "founded"}}))
    for check in (incubator.tick, incubator_loop.step, graduation.step):
        with session_scope() as s:
            check(s)
            with session_scope() as other:   # not held by the check
                free = select(Project.name).with_for_update(skip_locked=True)
                assert other.scalars(free).all() == ["p1"], check


def test_settings_are_read_in_one_query():
    with session_scope() as s:
        runtime_settings.update(s, {"video_frames": 7, "model_auto_threshold": 80}, "admin")
        s.add(AppSetting(key="task_auto_retries", value="nonsense", updated_by="admin"))
    with statements() as seen, session_scope() as s:
        view = runtime_settings.view(s)
    assert len(seen) == 1
    assert view["video_frames"]["value"] == 7 and view["video_frames"]["source"] == "saved"
    with statements() as seen, session_scope() as s:
        assert model_auto.config(s)["threshold"] == 80
    assert len(seen) == 1
    with session_scope() as s:
        assert {k: v["value"] for k, v in view.items()} == {k: runtime_settings.get(s, k) for k in view}
        assert s.scalar(select(func.count()).select_from(AppSetting)) == 3
