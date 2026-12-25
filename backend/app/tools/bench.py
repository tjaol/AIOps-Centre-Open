"""Speed check against the running platform (ADR-055). Mock agents only: costs nothing.

Measures what you feel when you use the web UI:

  api        how long the pages' main API calls take (median and 95th percentile of N calls each)
  pickup     click "Start" -> a worker is running the task (the queue's scheduling delay)
  mock task  click "Start" -> the task waits for your approval (develop, test, review, all Mock)

    python -m app.tools.bench --base-url http://127.0.0.1:8000 --token "$ADMIN_TOKEN"
    (or ./scripts/bench.sh, which runs this inside the api container)

Keeps under the API's rate limit (RATE_LIMIT_PER_MINUTE, 600 by default): wait a minute between two runs.
It creates one "bench <time>" project with a few Mock tasks and leaves them there (cancel or ignore them).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from typing import Any

from app.tools.regression import Driver, http_request

ENDPOINTS = [
    "/health", "/dashboard", "/attention", "/projects", "/tasks", "/approvals?status=pending", "/agents",
    "/runs", "/reviews", "/usage", "/events?limit=100",
]


def pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))]


def api_latency(d: Driver, calls: int) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for path in ENDPOINTS:
        d.get(path)  # warm-up
        times = []
        for _ in range(calls):
            t0 = time.perf_counter()
            d.get(path)
            times.append((time.perf_counter() - t0) * 1000)
        out[path] = {"p50_ms": round(statistics.median(times), 1), "p95_ms": round(pct(times, 0.95), 1)}
    return out


def task_timings(d: Driver, pid: int, rounds: int, idle: float) -> list[dict[str, float]]:
    results = []
    for i in range(rounds):
        time.sleep(idle)  # let every worker go idle, as when you click Start on a quiet platform
        tid = d.new_task(pid, f"bench task {i + 1}")
        t0 = time.perf_counter()
        d.post(f"/tasks/{tid}/start")
        pickup = None
        while pickup is None and time.perf_counter() - t0 < 30:
            if d.get(f"/tasks/{tid}/runs"):
                pickup = time.perf_counter() - t0
            else:
                time.sleep(0.025)
        while True:
            state = d.task(tid)["state"]
            if state == "awaiting_approval":
                break
            if state in ("failed", "blocked", "cancelled"):
                raise SystemExit(f"bench task {tid} ended {state}")
            if time.perf_counter() - t0 > 180:
                raise SystemExit(f"bench task {tid} did not reach awaiting_approval in 3 minutes")
            time.sleep(0.1)
        total = time.perf_counter() - t0
        results.append({"pickup_ms": round((pickup or total) * 1000), "mock_task_s": round(total, 2)})
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--token", required=True)
    ap.add_argument("--calls", type=int, default=20, help="calls per API endpoint")
    ap.add_argument("--rounds", type=int, default=3, help="Mock tasks to time")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)
    d = Driver(request=http_request(args.base_url, args.token), settle=lambda: time.sleep(0.05))
    api = api_latency(d, args.calls)
    pid = int(d.post("/projects", {"name": f"bench {int(time.time())}"})["id"])
    tasks = task_timings(d, pid, args.rounds, idle=2.5)
    summary: dict[str, Any] = {
        "api": api,
        "tasks": tasks,
        "pickup_ms_median": statistics.median(t["pickup_ms"] for t in tasks),
        "mock_task_s_median": statistics.median(t["mock_task_s"] for t in tasks),
    }
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"{'API':<28}{'p50 ms':>9}{'p95 ms':>9}")
    for path, v in api.items():
        print(f"  {path:<26}{v['p50_ms']:>9}{v['p95_ms']:>9}")
    print(f"\nStart -> worker running (median of {len(tasks)}): {summary['pickup_ms_median']} ms")
    print(f"Start -> awaiting approval, Mock task (median): {summary['mock_task_s_median']} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
