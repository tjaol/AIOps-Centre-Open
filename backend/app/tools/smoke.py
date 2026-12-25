"""Real-agent smoke test: two small tasks in both directions with the real adapters, then a report.

    docker compose exec api python -m app.tools.smoke            (scripts/smoke-real-agents.sh)

Task A: claude-01 develops, codex-01 reviews.  Task B: codex-01 develops, claude-01 reviews.
Each runs in a fresh demo project, so your own projects are not touched. Tool approvals are never
answered by this script: if an agent asks, go to the approval inbox and decide. Final approvals
are left for you too unless --approve is given (then the script approves and checks the merge).

PASS means: both tasks reached final approval (or merged), every run used the real adapter
(no Mock fallback), and each task was reviewed by the other provider.
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

from app.tools._api import ApiError, call

REAL = {"claude-01": "claude_code", "codex-01": "codex"}
DONE_STATES = {"awaiting_approval", "completed", "failed", "blocked", "cancelled"}

TASKS: list[dict[str, Any]] = [
    {
        "title": "Smoke A: add sub()",
        "description": "Add a function sub(a, b) to calc.py that returns a - b. It must raise TypeError "
                       "when either argument is not an int or float. Add tests for both behaviours in "
                       "tests/test_calc.py. Keep the existing add() unchanged.",
        "acceptance_criteria": ["sub(3, 1) == 2", "sub('a', 1) raises TypeError",
                                "tests cover both cases and pass"],
        "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
    },
    {
        "title": "Smoke B: add mul()",
        "description": "Add a function mul(a, b) to calc.py that returns a * b. It must raise TypeError "
                       "when either argument is not an int or float. Add tests for both behaviours in "
                       "tests/test_mul.py. Keep the existing add() unchanged.",
        "acceptance_criteria": ["mul(3, 4) == 12", "mul(None, 1) raises TypeError",
                                "tests cover both cases and pass"],
        "developer_agent_id": "codex-01", "reviewer_agent_id": "claude-01",
    },
]


def say(msg: str) -> None:
    print(msg, flush=True)


def prepare_agents(providers: set[str]) -> bool:
    ok = True
    before = {a["id"]: a["adapter"] for a in call("GET", "/agents")}
    for agent_id, adapter in REAL.items():
        if adapter not in providers:
            say(f"  - {agent_id}: 保持当前适配器（--providers 未包含 {adapter}）")
            continue
        call("PATCH", f"/agents/{agent_id}", {"adapter": adapter, "enabled": True})
        health = call("GET", f"/agents/{agent_id}/health", timeout=90)
        if health.get("status") == "healthy":
            say(f"  OK   {agent_id} → {adapter}: {health.get('detail', '')}")
        else:
            ok = False
            say(f"  FAIL {agent_id} → {adapter} 不可用: {health.get('detail', '')}")
            if before.get(agent_id) and before[agent_id] != adapter:
                call("PATCH", f"/agents/{agent_id}", {"adapter": before[agent_id]})
                say(f"       已把 {agent_id} 改回原来的适配器 {before[agent_id]}")
    return ok


def wait(task_ids: list[int], timeout: float) -> dict[int, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[int, str] = {}
    announced: set[int] = set()
    while True:
        tasks = {tid: call("GET", f"/tasks/{tid}") for tid in task_ids}
        for tid, task in tasks.items():
            if last.get(tid) != task["state"]:
                last[tid] = task["state"]
                say(f"  [{time.strftime('%H:%M:%S')}] task #{tid} {task['state']}  {task['state_reason'][:120]}")
        pending = call("GET", "/approvals?status=pending")
        for appr in pending:
            if appr["category"] == "tool" and appr["id"] not in announced and appr["task_id"] in task_ids:
                announced.add(appr["id"])
                snap = appr["snapshot"]
                say(f"  !! 工具审批 #{appr['id']}（task #{appr['task_id']}，{snap.get('agent_id')}）："
                    f"{snap.get('tool')} {snap.get('input')} — 请到网页审批箱处理")
        if all(t["state"] in DONE_STATES for t in tasks.values()):
            return tasks
        if time.monotonic() > deadline:
            say("  超时，未全部结束")
            return tasks
        time.sleep(5)


def report(tasks: dict[int, dict[str, Any]], providers: set[str]) -> bool:
    passed = True
    say("\n结果")
    for tid, task in tasks.items():
        runs = call("GET", f"/tasks/{tid}/runs")
        reviews = call("GET", f"/reviews?task_id={tid}")
        say(f"\n  task #{tid} {task['title']}: {task['state']}（审核轮次 {task['review_cycle']}）")
        if task["state"] not in ("awaiting_approval", "completed"):
            passed = False
            say(f"    FAIL 没有走到最终审批: {task['state_reason'][:300]}")
        for run in runs:
            expected = REAL.get(run["agent_instance_id"])
            real_expected = expected in providers
            mark = "OK  "
            if run["degraded_reason"] or (real_expected and run["adapter"] != expected):
                mark, passed = "FAIL", False
            say(f"    {mark} run #{run['id']} {run['role']:<9} {run['agent_instance_id']:<9} "
                f"adapter={run['adapter']:<11} model={run['model'] or 'unknown':<20} {run['status']}"
                + (f"  降级原因: {run['degraded_reason'][:160]}" if run["degraded_reason"] else "")
                + (f"  error: {run['error'][:200]}" if run["error"] else ""))
        for rv in reviews:
            say(f"    review cycle {rv['cycle']} by {rv['reviewer_agent_id']}: {rv['verdict']} — {rv['summary'][:200]}")
            for f in rv["findings"][:5]:
                say(f"      - [{f['severity']}] {f['file']}:{f['line']} {f['summary'][:160]}")
        if not reviews:
            passed = False
            say("    FAIL 没有审核记录")
    usage = call("GET", "/dashboard").get("usage", [])
    say("\n  用量（全部项目累计）: " + "; ".join(
        f"{u['provider']}: in={u['input_tokens']} out={u['output_tokens']}" for u in usage))
    return passed


def approve_all(task_ids: list[int], timeout: float) -> bool:
    for appr in call("GET", "/approvals?status=pending"):
        if appr["category"] == "final" and appr["task_id"] in task_ids:
            call("POST", f"/approvals/{appr['id']}/approve", {"target_hash": appr["target_hash"],
                                                              "reason": "smoke test"})
            say(f"  已批准 approval #{appr['id']}（task #{appr['task_id']}）")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        states = [call("GET", f"/tasks/{t}")["state"] for t in task_ids]
        if all(s in ("completed", "blocked", "failed") for s in states):
            say(f"  合并结果: {states}")
            return all(s == "completed" for s in states)
        time.sleep(3)
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--providers", default="claude_code,codex",
                    help="which real adapters to switch on (default: both)")
    ap.add_argument("--timeout", type=float, default=1800, help="seconds to wait for both tasks")
    ap.add_argument("--approve", action="store_true", help="approve the final approvals and check the merge")
    args = ap.parse_args(argv)
    providers = {p.strip() for p in args.providers.split(",") if p.strip()}

    try:
        say("1/4 切换并检查 Agent")
        if not prepare_agents(providers):
            say("\n先按上面的提示登录（./scripts/agent-login.sh），再重跑。")
            return 2
        say("\n2/4 新建冒烟项目和两个任务")
        project = call("POST", "/projects", {"name": f"smoke-{time.strftime('%Y%m%d-%H%M%S')}",
                                             "description": "real-agent smoke test"})
        ids = []
        for spec in TASKS:
            if REAL[spec["developer_agent_id"]] not in providers:
                say(f"  跳过 {spec['title']}：开发者 {spec['developer_agent_id']} 不是真实适配器")
                continue
            task = call("POST", "/tasks", {**spec, "project_id": project["id"], "submit": True,
                                           "metadata_json": {"mock_scenario": "pass"}})
            call("POST", f"/tasks/{task['id']}/start")
            ids.append(task["id"])
            say(f"  task #{task['id']} {spec['title']}: {spec['developer_agent_id']} 开发 → "
                f"{spec['reviewer_agent_id']} 审核")
        if not ids:
            say("  没有可跑的任务：--providers 至少要包含一个真实适配器")
            return 2
        say(f"\n3/4 等待（最多 {int(args.timeout)} 秒；真实 Agent 一般每个 Run 1–5 分钟）")
        tasks = wait(ids, args.timeout)
        say("\n4/4 报告")
        passed = report(tasks, providers)
        if passed and args.approve:
            say("\n批准并合并")
            passed = approve_all(ids, 300)
    except (ApiError, OSError) as exc:
        say(f"API 错误（平台在运行吗？./scripts/doctor.sh）: {exc}")
        return 1
    both = {"claude_code", "codex"} <= providers
    partial = ", ".join(sorted(providers))
    ok_text = "PASS：两个方向的真实 Agent 都跑通了。" if both else f"PASS：{partial} 跑通了（只测了部分方向）。"
    say("\n" + (ok_text if passed else "FAIL：见上面标 FAIL 的行。")
        + (f"  网页查看: 项目 #{project['id']}" if "project" in locals() else ""))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
