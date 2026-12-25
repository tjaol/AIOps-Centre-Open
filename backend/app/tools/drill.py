"""Failure drills against the running platform (ADR-059): does work survive what a home Mac does to it?

The shell script scripts/drill.sh breaks things (kills workers, restarts the database, restarts the
whole stack as a reboot would); this module sets up work before each break and checks afterwards
that the work finished correctly. Only Mock agents are used, so it costs nothing.

    python -m app.tools.drill --token T settings                 -> sets the drill settings, prints what to put back
    python -m app.tools.drill --token T prepare worker_kill      -> prints the task id
    python -m app.tools.drill --token T verify  worker_kill 42   -> exit 0 if the task recovered
    python -m app.tools.drill --token T restore --saved JSON     -> puts back what `settings` printed

The drills need people's approvals to wait, as the Mock regression does: `settings` switches to the
regression's RUN_SETTINGS (approval_policy = all, no delegate agent, no local CI merge gate). Under the
shipped default (approval_policy = none, ADR-134) a tool request is approved by itself, so worker_kill
would never find its developer run waiting. They are saved settings, so they survive the restarts in
between; scripts/drill.sh puts the old values back when it ends (ADR-169).

Drills:
  worker_kill  a developer run is waiting on a tool approval (so a worker is busy with it) when every
               worker is killed with SIGKILL. After the workers come back, the lease expires, the old run
               is marked failed (worker_lost), a new run starts from the last good commit and asks again;
               the drill allows it and the task is merged.
  db_restart   a task is running when Postgres restarts. Afterwards the platform answers again and the
               task, and a new one started after the restart, are both merged.
  reboot       a task waits for its final human approval when the whole stack is stopped and started
               (docker compose down / up, volumes kept), as after a Mac restart. The approval is still
               there, still valid, and approving it merges the task.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from app.tools.regression import Driver, RegressionFailure, apply_run_settings, http_request

DRILLS = ("worker_kill", "db_restart", "reboot")


def _project(d: Driver, name: str) -> int:
    return int(d.post("/projects", {"name": f"drill {name} {int(time.time())}"})["id"])


def _run_ids(d: Driver, tid: int) -> list[dict[str, Any]]:
    return list(d.get(f"/runs?task_id={tid}"))


def prepare(d: Driver, drill: str) -> int:
    pid = _project(d, drill)
    if drill == "worker_kill":
        tid = d.new_task(pid, "drill: worker killed mid-run", metadata_json={"mock_scenario": "tool_approval"})
        d.post(f"/tasks/{tid}/start")
        d.pending(tid, "tool")  # the developer run now sits in a worker, waiting for this approval
    elif drill == "db_restart":
        tid = d.new_task(pid, "drill: database restarted", metadata_json={"mock_scenario": "reject_once"})
        d.post(f"/tasks/{tid}/start")
    elif drill == "reboot":
        tid = d.new_task(pid, "drill: stack restarted")
        d.post(f"/tasks/{tid}/start")
        d.wait_state(tid, "awaiting_approval")
    else:  # pragma: no cover - argparse restricts the choices
        raise RegressionFailure(f"unknown drill {drill}")
    return tid


def _allow_tools_until(d: Driver, tid: int, *states: str) -> dict[str, Any]:
    """Wait for one of `states`, allowing every tool request that comes up on the way."""
    def check() -> dict[str, Any] | None:
        for appr in d.get(f"/approvals?status=pending&task_id={tid}"):
            if appr["category"] == "tool":
                d.call("POST", f"/approvals/{appr['id']}/approve",
                       {"target_hash": appr["target_hash"], "reason": "drill"}, expect=(200, 201, 409))
        t = d.task(tid)
        if t["state"] in states:
            return t
        if t["state"] in ("failed", "cancelled", "blocked"):
            raise RegressionFailure(f"task {tid} ended {t['state']}: {t.get('state_reason')}")
        return None
    return dict(d.wait(f"task {tid} to reach {'/'.join(states)}", check))


def verify(d: Driver, drill: str, tid: int) -> str:
    if drill == "worker_kill":
        _allow_tools_until(d, tid, "awaiting_approval")
        runs = _run_ids(d, tid)
        lost = [r for r in runs if (r.get("error") or "").startswith("worker_lost")]
        d.check(bool(lost), f"no run of task {tid} was marked worker_lost: {[(r['id'], r['status']) for r in runs]}")
        stale = d.get(f"/approvals?status=pending&task_id={tid}")
        d.check(all(a["category"] == "final" for a in stale), f"stale approvals left pending: {stale}")
        d.approve(tid)
        d.wait_state(tid, "completed")
        return f"task {tid}: run {lost[0]['id']} lost with the worker, a new run finished it, merged"
    if drill == "db_restart":
        d.run_to_completion(tid, start=False)
        pid = int(d.task(tid)["project_id"])
        tid2 = d.new_task(pid, "drill: started after the database restart")
        d.run_to_completion(tid2)
        return f"tasks {tid} (running during the restart) and {tid2} (started after) merged"
    if drill == "reboot":
        appr = d.pending(tid, "final")
        d.post(f"/approvals/{appr['id']}/approve", {"target_hash": appr["target_hash"], "reason": "drill"})
        d.wait_state(tid, "completed")
        return f"task {tid}: final approval survived the restart, merged"
    raise RegressionFailure(f"unknown drill {drill}")  # pragma: no cover


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--token", required=True)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--saved", help="restore: the JSON that `settings` printed")
    ap.add_argument("step", choices=("settings", "prepare", "verify", "restore"))
    ap.add_argument("drill", nargs="?", choices=DRILLS)
    ap.add_argument("task_id", nargs="?", type=int)
    args = ap.parse_args(argv)
    # Polls every half second, as the Mock regression does (ADR-172; was 2 s: up to 2 s lost on every wait).
    d = Driver(request=http_request(args.base_url, args.token), settle=lambda: time.sleep(0.5), timeout=args.timeout)
    try:
        if args.step == "settings":
            print(json.dumps(apply_run_settings(d)))
            return 0
        if args.step == "restore":
            if args.saved is None:
                ap.error("restore needs --saved, the JSON that `settings` printed")
            d.call("PATCH", "/settings", json.loads(args.saved))
            return 0
        if args.drill is None:
            ap.error(f"{args.step} needs a drill: {', '.join(DRILLS)}")
        if args.step == "prepare":
            print(prepare(d, args.drill))
            return 0
        if args.task_id is None:
            ap.error("verify needs the task id printed by prepare")
        print(f"PASS  {args.drill:<12} {verify(d, args.drill, args.task_id)}")
        return 0
    except RegressionFailure as exc:
        print(f"FAIL  {args.drill:<12} {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
