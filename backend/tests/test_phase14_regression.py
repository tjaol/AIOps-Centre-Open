"""Version 14: the Mock end-to-end regression (app/tools/regression.py), in-process (ADR-040)."""

import time

import pytest

from app.tools import regression
from tests.conftest import drain

API = "/api/v1"


def _driver(client, timeout=60):
    def request(method, path, body):
        r = client.request(method, path, json=body)
        return r.status_code, (r.json() if r.content else None)

    return regression.Driver(request=request, settle=lambda: drain() or None, timeout=timeout)


def test_all_scenarios_pass(client):
    results = regression.run_all(_driver(client))
    failed = [(n, detail) for n, ok, detail in results if not ok]
    assert not failed, failed
    assert [n for n, _, _ in results] == list(regression.SCENARIOS)


def test_runs_under_policy_all_and_restores_the_shipped_default(client, monkeypatch):
    """The shipped default approves everything by itself (ADR-134); the driver switches to `all` for the run
    and puts back what was there: a saved value stays saved, a .env value goes back to the .env default."""
    assert client.patch(f"{API}/settings", json={"approval_policy": "none"}).status_code == 200
    seen = []
    d = _driver(client)
    real_document = regression.SCENARIOS["document"]

    def document(drv, pid):
        seen.append(drv.get("/settings")["editable"])
        return real_document(drv, pid)

    monkeypatch.setitem(regression.SCENARIOS, "document", document)
    results = regression.run_all(d, ["document"])
    assert [ok for _, ok, _ in results] == [True], results
    assert seen[0]["approval_policy"]["value"] == "all"
    assert seen[0]["approval_delegate_agent"]["value"] == ""
    assert seen[0]["proof_gate_merge"]["value"] is False  # no local CI agent where the regression runs (ADR-162)
    after = client.get(f"{API}/settings").json()["editable"]
    assert after["approval_policy"]["value"] == "none" and after["approval_policy"]["source"] == "saved"
    assert after["approval_delegate_agent"]["source"] == "env"
    assert after["proof_gate_merge"]["source"] == "env"


def test_a_task_that_completes_without_an_approval_fails_at_once(client):
    """With approvals automatic, waiting for awaiting_approval must not sit out the whole timeout."""
    assert client.patch(f"{API}/settings", json={"approval_policy": "none"}).status_code == 200
    d = _driver(client, timeout=3600)
    pid = int(d.post("/projects", {"name": "auto"})["id"])
    started = time.monotonic()
    with pytest.raises(regression.RegressionFailure, match="approval_policy = none"):
        regression.document(d, pid)
    assert time.monotonic() - started < 120
