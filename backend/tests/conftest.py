import os
import shutil
import tempfile

os.environ.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://aiops:aiops@localhost:5432/aiops_test")


def _per_worker_database() -> None:
    """pytest-xdist (`-n 8`): each worker process gets its own database, aiops_test_gw0, gw1, ..., made on
    first use, because every test empties all tables. Without xdist nothing changes."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(os.environ["TEST_DATABASE_URL"])
    name = f"{url.database}_{worker}"
    admin = url.set(drivername="postgresql", database=url.database).render_as_string(hide_password=False)
    with psycopg.connect(admin, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(f'CREATE DATABASE "{name}"')
    os.environ["TEST_DATABASE_URL"] = url.set(database=name).render_as_string(hide_password=False)


_per_worker_database()
os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
os.environ["ADMIN_TOKEN"] = "test-token-123456"
os.environ["OBSERVER_TOKEN"] = "observer-token-1234567"
os.environ["WORKSPACE_ROOT"] = tempfile.mkdtemp(prefix="aiops-test-ws-")
os.environ["MACHINE_KEY_DIR"] = tempfile.mkdtemp(prefix="aiops-test-machine-key-")   # ADR-201: per test run
os.environ["RUN_TIMEOUT_SECONDS"] = "30"  # generous: parallel runs (xdist) load the machine
os.environ["JOB_LEASE_SECONDS"] = "30"
os.environ["TOOL_APPROVAL_TIMEOUT_SECONDS"] = "3"
os.environ["RATE_LIMIT_PER_MINUTE"] = "0"  # tests that need it turn it on
os.environ["TASK_AUTO_RETRIES"] = "0"  # tests that need it turn it on (ADR-072)
os.environ["TASK_COST_BUDGET_USD"] = "0"  # tests that need a budget set one; the shipped default is 300
os.environ["APPROVAL_DELEGATE_AGENT"] = ""  # tests that need ADR-131/132 set one; the shipped default is auto
os.environ["APPROVAL_POLICY"] = "all"  # tests that need ADR-130 turn on major_only; the shipped default is major_only
os.environ["AUTO_EXTRA_REVIEW_CYCLES"] = "0"  # tests that need ADR-132 turn it on; the shipped default is 3
os.environ["ESCALATION_EXTRA_CYCLES"] = "1"  # the shipped default is 3
os.environ["TEST_INSTALL_DEPENDENCIES"] = "0"  # tests that need ADR-135 turn it on (no network in tests)
os.environ["BACKGROUND_LOOPS"] = "0"  # tests call monitor_once / run_once themselves (lessons 10j)
os.environ["DIGEST_TIMEZONE"] = "UTC"  # tests reason in UTC; the shipped default as well
os.environ["INCUBATOR_ENABLED"] = "true"  # ADR-176: shipped default is off; the incubator tests run it on
os.environ["INCUBATOR_IDEAS_AT"] = ""  # ADR-149 nightly idea round: tests set it; the shipped default is 23:00
os.environ["DELIVERY_GATE"] = "false"  # ADR-153: tests that need it turn it on; the shipped default is on
os.environ["LESSON_SEED"] = "false"  # ADR-166: tests that need it turn it on; the shipped default is on
os.environ["DISTILL_AI"] = "false"  # ADR-166: tests that need it turn it on; the shipped default is on
os.environ["ALIGN_FIRST"] = "false"  # ADR-265: tests that need it turn it on; the shipped default is on
os.environ["PROOF_CI"] = "false"  # ADR-154: tests that need it turn it on; the shipped default is on
os.environ["VIDEO_VISION_MACHINE"] = "-1"  # ADR-209: shipped default 0 (auto)
os.environ["INCUBATOR_NIGHT_ONLY"] = "false"  # ADR-150: tests start loop tasks at once; the shipped default is on
# Tests never use real provider credentials.
for _name in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_B", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
              "OPENAI_API_KEY", "CODEX_API_KEY"):
    os.environ.pop(_name, None)

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.db import get_engine, session_scope  # noqa: E402
from app.models import Base  # noqa: E402
from app.services.seed import seed_agents  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="session", autouse=True)
def _migrate():
    cfg = Config(os.path.join(HERE, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(HERE, "migrations"))
    with get_engine().begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    command.upgrade(cfg, "head")
    yield


@pytest.fixture(autouse=True)
def _clean_db(_migrate):
    shutil.rmtree(os.environ["WORKSPACE_ROOT"], ignore_errors=True)
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with get_engine().begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    with session_scope() as s:
        seed_agents(s)
    from app.auth import limits

    limits.reset()
    # ADR-254: each test starts with a platform that has just been used. A test that runs the real loops leaves its
    # level behind, and ten minutes later in a slow run every socket began with "asleep" (main, run on 2b8adcc).
    from app.api import ws
    from app.services import idle

    idle.watch = idle.Watch()
    ws._shared = None
    from app.services import agent_health

    agent_health.reset()
    yield


@pytest.fixture(autouse=True)
def _quick_job_retries(monkeypatch):
    """A job that failed on a platform error is queued again 30 s x attempt later (pipeline.py). drain() waits
    for such retries in real time, so a test that sees two of them slept 90 s (ADR-172: the slowest tests of
    the local CI were only waiting). 1 s keeps the same order of events: a retry is still "later"."""
    from app.workflows import pipeline

    monkeypatch.setattr(pipeline, "JOB_RETRY_DELAY_SECONDS", 1)


@pytest.fixture
def client():
    from app.main import app

    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer test-token-123456"
        yield c


def jobs_due(session) -> None:
    """Every queued job may start now. A test that claims a job itself calls this first: the job's start time is the
    database clock at the moment it was queued, and the clock can step back before the claim (lessons 10o)."""
    from sqlalchemy import func, text, update

    from app.models import Job

    session.execute(update(Job).where(Job.status == "queued")
                    .values(run_after=func.now() - text("interval '1 minute'")))


def drain(max_jobs: int = 50, wait_deferred: float = 10.0) -> int:
    """Run queued jobs synchronously like the worker would. A job put back for a few seconds (agent at its
    concurrency limit while an earlier run is still being closed, ...) is still part of this drain: wait for
    it instead of stopping early, which made results depend on how loaded the machine was."""
    import time
    from datetime import UTC, datetime

    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Job
    from app.workers.worker import run_chat, run_one

    n = idle = 0
    while n < max_jobs:
        if run_chat() or run_one("test-worker"):
            n, idle = n + 1, 0
            continue
        with session_scope() as s:
            nxt = s.scalar(select(func.min(Job.run_after)).where(Job.status == "queued"))
        wait = (nxt - datetime.now(UTC)).total_seconds() if nxt is not None else None
        idle += 1
        if wait is None or wait > wait_deferred or (wait <= 0 and idle > 3):
            break   # nothing more, a job for later, or one the claim does not hand out
        time.sleep(max(wait, 0) + 0.05)
    return n


@pytest.fixture
def project(client):
    r = client.post("/api/v1/projects", json={"name": "p1"})
    assert r.status_code == 201, r.text
    return r.json()
