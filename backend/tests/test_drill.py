"""ADR-059: the drill steps (app/tools/drill.py) in-process, without the breaking in between.

The real drills, with workers killed and Postgres / the whole stack restarted, run in the CI `stack`
job via ./scripts/drill.sh."""

import pytest

from app.tools import drill, regression
from tests.conftest import drain


@pytest.fixture
def driver(client):
    def request(method, path, body):
        r = client.request(method, path, json=body)
        return r.status_code, (r.json() if r.content else None)

    return regression.Driver(request=request, settle=lambda: drain() or None, timeout=60)


@pytest.mark.parametrize("name", ["db_restart", "reboot"])
def test_prepare_then_verify(driver, name):
    tid = drill.prepare(driver, name)
    assert "merged" in drill.verify(driver, name, tid)
    assert driver.task(tid)["state"] == "completed"


def test_worker_kill_verify_fails_when_no_run_was_lost(driver):
    pid = int(driver.post("/projects", {"name": "drill negative"})["id"])
    tid = driver.new_task(pid, "nothing was killed")
    driver.post(f"/tasks/{tid}/start")
    with pytest.raises(regression.RegressionFailure, match="worker_lost"):
        drill.verify(driver, "worker_kill", tid)


def test_settings_switch_to_the_regressions_and_restore_puts_back_the_shipped_default(client, monkeypatch, capsys):
    """Under the shipped default (approval_policy = none) a tool request approves itself, so worker_kill would
    never find a developer run waiting: `settings` switches to the regression's RUN_SETTINGS and prints what to
    put back; `restore` puts it back (ADR-169: the drills became part of the local CI)."""
    def request(method, path, body):
        r = client.request(method, path, json=body)
        return r.status_code, (r.json() if r.content else None)

    monkeypatch.setattr(drill, "http_request", lambda base_url, token: request)
    assert client.patch("/api/v1/settings", json={"approval_policy": "none"}).status_code == 200
    assert drill.main(["--token", "t", "settings"]) == 0
    saved = capsys.readouterr().out.strip().splitlines()[-1]
    during = client.get("/api/v1/settings").json()["editable"]
    assert during["approval_policy"]["value"] == "all" and during["approval_delegate_agent"]["value"] == ""
    assert during["proof_gate_merge"]["value"] is False
    assert drill.main(["--token", "t", "restore", "--saved", saved]) == 0
    after = client.get("/api/v1/settings").json()["editable"]
    assert after["approval_policy"]["value"] == "none" and after["approval_policy"]["source"] == "saved"
    assert after["approval_delegate_agent"]["source"] == "env" and after["proof_gate_merge"]["source"] == "env"
