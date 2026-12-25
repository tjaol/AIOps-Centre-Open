"""Version 21: scheduled watchdog push and the launchd files (ADR-047)."""

import plistlib
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import get_settings
from app.db import session_scope
from app.models import AgentRun
from app.services import notify
from app.tools import watchdog

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


def _stuck_run(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t", "acceptance_criteria": ["x"]}
                      ).json()["id"]
    old = datetime.now(UTC) - timedelta(minutes=40)
    with session_scope() as db:
        run = AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                       status="running", started_at=old, last_heartbeat_at=old)
        db.add(run)
        db.flush()
        return run.id


def test_pushes_new_problems_once_then_after_six_hours(client, project, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(get_settings(), "workspace_root", str(tmp_path))
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg: sent.append(msg) or True)

    watchdog.run(quiet=True)
    assert sent == []                                    # all clear: nothing pushed

    run_id = _stuck_run(client, project)
    now = datetime.now(UTC)
    watchdog.run(quiet=True, now=now)
    assert len(sent) == 1 and "1 个问题" in sent[0]["title"] and "Run 卡住了" in sent[0]["body"]
    watchdog.run(quiet=True, now=now + timedelta(minutes=10))
    assert len(sent) == 1                                # same problem, not again yet
    watchdog.run(quiet=True, now=now + timedelta(hours=6, minutes=1))
    assert len(sent) == 2                                # still there six hours later: remind

    with session_scope() as db:
        db.get(AgentRun, run_id).status = "failed"
    watchdog.run(quiet=True, now=now + timedelta(hours=7))
    assert len(sent) == 2 and (tmp_path / ".watchdog-state.json").read_text() == "{}"


def test_decide():
    now = datetime.now(UTC)
    a = {"kind": "stale_run", "run_id": 1, "severity": "error"}
    b = {"kind": "task_failed", "task_id": 2, "severity": "error"}
    assert watchdog.decide([], {}, now) is False
    assert watchdog.decide([a], {}, now) is True
    state = {"sent_at": now.isoformat(), "keys": [watchdog._key(a)]}
    assert watchdog.decide([a], state, now + timedelta(hours=1)) is False
    assert watchdog.decide([a, b], state, now + timedelta(hours=1)) is True   # a new problem
    assert watchdog.decide([a], state, now + timedelta(hours=6)) is True
    # A failed task is pushed once; it is not a condition that goes away by itself.
    sent_b = {"sent_at": now.isoformat(), "keys": [watchdog._key(b)]}
    assert watchdog.decide([b], sent_b, now + timedelta(hours=30)) is False


def test_message_is_short_and_points_at_the_dashboard():
    items = [{"kind": "task_failed", "task_id": i, "severity": "error", "reason": "x" * 500} for i in range(12)]
    msg = watchdog.message(items)
    assert msg["title"] == "AI Ops Centre：12 个问题需要处理"
    assert msg["body"].count("\n") == 8 and "还有 4 项" in msg["body"] and len(msg["body"]) < 1500
    assert msg["url"].endswith("/")


def test_install_schedule_writes_valid_launchd_files():
    out = subprocess.run(["bash", str(ROOT / "scripts/install-schedule.sh"), "print", "--backup-at", "4:05",
                          "--every", "15"], capture_output=True, text=True, check=True).stdout
    backup, watch = (plistlib.loads(part.strip().encode()) for part in out.split("---"))
    assert backup["Label"] == "com.aiops.backup" and backup["ProgramArguments"][-1].endswith("scripts/backup.sh")
    assert backup["StartCalendarInterval"] == {"Hour": 4, "Minute": 5}
    assert watch["Label"] == "com.aiops.watchdog" and watch["StartInterval"] == 900 and watch["RunAtLoad"] is True
    only = subprocess.run(["bash", str(ROOT / "scripts/install-schedule.sh"), "print", "--no-backup"],
                          capture_output=True, text=True, check=True).stdout
    assert "com.aiops.backup" not in only and plistlib.loads(only.encode())["StartInterval"] == 600
    bad = subprocess.run(["bash", str(ROOT / "scripts/install-schedule.sh"), "print", "--backup-at", "25:00"],
                         capture_output=True, text=True)
    assert bad.returncode != 0 and "HH:MM" in bad.stdout


def test_quiet_hours_hold_the_watchdog_until_they_end(client, project, monkeypatch, tmp_path):
    """ADR-120: a problem found at night is pushed once the quiet window ends, not lost."""
    monkeypatch.setattr(get_settings(), "workspace_root", str(tmp_path))
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg: sent.append(msg) or True)
    client.patch(f"{API}/settings", json={"push_quiet_hours": "23:00-07:30", "digest_timezone": "UTC"})
    _stuck_run(client, project)
    night = (datetime.now(UTC) + timedelta(days=1)).replace(hour=2, minute=0)
    watchdog.run(quiet=True, now=night)
    assert sent == []
    watchdog.run(quiet=True, now=night.replace(hour=8))
    assert len(sent) == 1
