"""Mock end-to-end regression over the public API (ADR-040).

Drives every main flow the platform has, with the Mock agents, and checks the outcome of each:

  goal        a goal is broken down by a planner, the breakdown approved, and the subtasks run in
              dependency order through develop -> test -> review -> approval -> merge
  rework      the reviewer asks for changes once; the second round passes
  merge_queue two tasks finish review together; the second one is merged on top of the first after the
              platform re-tests the merged result
  document    a document task produces files under deliverables/task-<id>/
  tester      a tester adds tests after development
  cancel      a running task is cancelled

The same scenarios run in two places:
  * pytest (tests/test_phase14_regression.py): in-process, the test drains the job queue between polls
  * the CI `stack` job and on the Mac, against the running containers:
        python -m app.tools.regression --base-url http://127.0.0.1:8080 --token "$ADMIN_TOKEN"
    (or ./scripts/regression.sh, which runs this inside the api container; step 4 of ./scripts/first-run.sh)

The scenarios walk through every approval by hand, so for the length of the run the driver sets the
runtime settings in RUN_SETTINGS (approval_policy = all, no delegate agent) through PATCH /settings and
puts back what was there afterwards. The shipped default (approval_policy = none, ADR-134) would approve
everything by itself, and a task would finish before the driver ever saw it wait for an approval.

Exit status 0 = every scenario passed. Only Mock agents are used, so it costs nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

API = "/api/v1"
DONE = {"completed", "failed", "cancelled"}
STUCK = {"failed", "blocked", "cancelled"}
# Runtime settings the scenarios need while they run; the values in place before are restored afterwards.
#   approval_policy          every plan / breakdown / final approval waits (ADR-130), so the driver can approve it
#   approval_delegate_agent  "" = the person (here: the driver) decides, not an agent (ADR-131/132)
#   proof_gate_merge         off: an approved task merges at once instead of waiting for the platform's local
#                            CI agent to pass its commit (ADR-162); no agent runs where the regression runs
#   align_first              off: tasks start at once instead of asking a person first (ADR-265)
RUN_SETTINGS: dict[str, Any] = {"approval_policy": "all", "approval_delegate_agent": "", "proof_gate_merge": False,
                                "align_first": False}

Request = Callable[[str, str, Any], tuple[int, Any]]


class RegressionFailure(AssertionError):
    pass


@dataclass
class Driver:
    request: Request                     # (method, path, json body) -> (status, parsed body)
    settle: Callable[[], None]           # let the worker make progress (drain the queue, or sleep)
    timeout: float = 180.0
    log: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ http helpers
    def call(self, method: str, path: str, body: Any = None, expect: int | tuple[int, ...] = (200, 201)) -> Any:
        status, data = self.request(method, API + path, body)
        ok = (expect,) if isinstance(expect, int) else expect
        if status not in ok:
            raise RegressionFailure(f"{method} {path} -> {status}: {data}")
        return data

    def get(self, path: str) -> Any:
        return self.call("GET", path)

    def post(self, path: str, body: Any = None) -> Any:
        return self.call("POST", path, body if body is not None else {})

    # ------------------------------------------------------------------ waiting
    def wait(self, what: str, check: Callable[[], Any]) -> Any:
        deadline = time.monotonic() + self.timeout
        while True:
            value = check()
            if value:
                return value
            if time.monotonic() > deadline:
                raise RegressionFailure(f"timed out waiting for {what}")
            self.settle()

    def task(self, tid: int) -> dict[str, Any]:
        return dict(self.get(f"/tasks/{tid}"))

    def wait_state(self, tid: int, *states: str) -> dict[str, Any]:
        def check() -> dict[str, Any] | None:
            t = self.task(tid)
            if t["state"] in states:
                return t
            if t["state"] in STUCK - set(states):
                raise RegressionFailure(f"task {tid} ended {t['state']}: {t.get('state_reason')}")
            if t["state"] == "completed" and "awaiting_approval" in states:
                policy = self.get("/settings")["editable"]["approval_policy"]["value"]
                raise RegressionFailure(
                    f"task {tid} completed without waiting for an approval (approval_policy = {policy}); "
                    "the regression needs approval_policy = all")
            return None
        return dict(self.wait(f"task {tid} to reach {'/'.join(states)}", check))

    def pending(self, tid: int, category: str) -> dict[str, Any]:
        def check() -> dict[str, Any] | None:
            items = self.get(f"/approvals?status=pending&task_id={tid}")
            return next((a for a in items if a["category"] == category), None)
        return dict(self.wait(f"a {category} approval on task {tid}", check))

    def approve(self, tid: int, category: str = "final") -> None:
        appr = self.pending(tid, category)
        self.post(f"/approvals/{appr['id']}/approve", {"target_hash": appr["target_hash"], "reason": "regression"})

    # ------------------------------------------------------------------ building blocks
    def new_task(self, project_id: int, title: str, **extra: Any) -> int:
        meta = {"mock_scenario": "pass", **extra.pop("metadata_json", {})}
        body = {"project_id": project_id, "title": title, "acceptance_criteria": [f"{title} works"],
                "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
                "metadata_json": meta, **extra}
        return int(self.post("/tasks", body)["id"])

    def run_to_completion(self, tid: int, start: bool = True) -> dict[str, Any]:
        if start:
            self.post(f"/tasks/{tid}/start")
        self.wait_state(tid, "awaiting_approval")
        self.approve(tid)
        return self.wait_state(tid, "completed")

    def events(self, tid: int) -> list[str]:
        return [e["event_type"] for e in self.get(f"/tasks/{tid}/events")]

    def check(self, condition: bool, message: str) -> None:
        if not condition:
            raise RegressionFailure(message)


# ---------------------------------------------------------------------- scenarios
def goal(d: Driver, pid: int) -> str:
    gid = d.new_task(pid, "regression goal", developer_agent_id=None, reviewer_agent_id=None,
                     metadata_json={"kind": "goal"})
    d.post(f"/tasks/{gid}/start")
    d.wait_state(gid, "awaiting_approval")
    d.approve(gid, "breakdown")
    g = d.wait_state(gid, "completed")
    subs = list(g["metadata_json"].get("subtask_ids") or [])
    d.check(len(subs) >= 2, f"goal produced {len(subs)} subtasks")
    for sid in subs:  # in dependency order: each one waits for the previous to be merged
        d.run_to_completion(sid)
    return f"{len(subs)} subtasks merged in order"


def rework(d: Driver, pid: int) -> str:
    tid = d.new_task(pid, "regression rework", metadata_json={"mock_scenario": "reject_once"})
    d.run_to_completion(tid)
    verdicts = [r["verdict"] for r in d.get(f"/reviews?task_id={tid}")]
    d.check(sorted(verdicts) == ["changes_requested", "pass"], f"review verdicts {verdicts}")
    return "changes requested, then passed"


def merge_queue(d: Driver, pid: int) -> str:
    a = d.new_task(pid, "regression queue a")
    b = d.new_task(pid, "regression queue b")
    d.post(f"/tasks/{a}/start")
    d.post(f"/tasks/{b}/start")
    d.wait_state(a, "awaiting_approval")
    d.wait_state(b, "awaiting_approval")
    d.approve(a)
    d.wait_state(a, "completed")
    d.approve(b)
    d.wait_state(b, "completed")
    types = d.events(b)
    d.check("task.merge_retest_started" in types and "task.merge_retest_finished" in types,
            "second task was not re-tested on top of the first")
    return "second task re-tested on the moved main branch, then merged"


def document(d: Driver, pid: int) -> str:
    tid = d.new_task(pid, "regression document", metadata_json={"kind": "document"})
    d.run_to_completion(tid)
    files = d.get(f"/tasks/{tid}/deliverables")["files"]
    d.check(bool(files) and all(f["content"].strip() for f in files), f"deliverables {files}")
    return f"{len(files)} deliverable file(s)"


def tester(d: Driver, pid: int) -> str:
    tid = d.new_task(pid, "regression tester", metadata_json={"tester": True})
    d.run_to_completion(tid)
    roles = [r["role"] for r in d.get(f"/tasks/{tid}/runs")]
    d.check("tester" in roles, f"runs {roles}")
    return "tester run added tests"


def cancel(d: Driver, pid: int) -> str:
    tid = d.new_task(pid, "regression cancel", metadata_json={"mock_scenario": "dev_timeout"})
    d.post(f"/tasks/{tid}/start")
    d.post(f"/tasks/{tid}/cancel")
    d.wait_state(tid, "cancelled")
    return "cancelled"


SCENARIOS: dict[str, Callable[[Driver, int], str]] = {
    "goal": goal, "rework": rework, "merge_queue": merge_queue, "document": document, "tester": tester,
    "cancel": cancel,
}


def apply_run_settings(d: Driver) -> dict[str, Any]:
    """Set RUN_SETTINGS; returns the PATCH body that puts back what was there (None = the .env default)."""
    editable = d.get("/settings")["editable"]
    restore = {key: editable[key]["value"] if editable[key]["source"] == "saved" else None
               for key in RUN_SETTINGS}
    d.call("PATCH", "/settings", RUN_SETTINGS)
    return restore


def run_all(d: Driver, names: list[str] | None = None) -> list[tuple[str, bool, str]]:
    restore = apply_run_settings(d)
    try:
        pid = int(d.post("/projects", {"name": f"regression {int(time.time())}"})["id"])
        results = []
        for name in names or list(SCENARIOS):
            started = time.monotonic()
            try:
                detail = SCENARIOS[name](d, pid)
                ok = True
            except RegressionFailure as exc:
                detail, ok = str(exc), False
            results.append((name, ok, f"{detail} ({time.monotonic() - started:.0f}s)"))
        return results
    finally:
        d.call("PATCH", "/settings", restore)


# ---------------------------------------------------------------------- CLI
def http_request(base_url: str, token: str) -> Request:
    def request(method: str, path: str, body: Any) -> tuple[int, Any]:
        req = urllib.request.Request(base_url.rstrip("/") + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - URL given on the command line
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw.decode(errors="replace")
    return request


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--token", required=True)
    ap.add_argument("--only", nargs="*", choices=list(SCENARIOS))
    ap.add_argument("--timeout", type=float, default=300)
    args = ap.parse_args(argv)
    d = Driver(request=http_request(args.base_url, args.token), settle=lambda: time.sleep(0.5), timeout=args.timeout)
    results = run_all(d, args.only)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<12} {detail}")
    failed = [n for n, ok, _ in results if not ok]
    print("ALL PASSED" if not failed else f"FAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
