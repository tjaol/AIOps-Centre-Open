"""Print each agent's adapter and live health. Used by scripts/doctor.sh and agent-login.sh status."""

from app.tools._api import ApiError, call


def main() -> int:
    try:
        agents = call("GET", "/agents")
    except (ApiError, OSError) as exc:
        print(f"  FAIL 无法访问 API: {exc}")
        return 1
    bad = 0
    for agent in agents:
        health = call("GET", f"/agents/{agent['id']}/health", timeout=90)
        status = health.get("status")
        if agent["adapter"] == "mock":
            print(f"  WARN {agent['id']}: 适配器是 MOCK（模拟）。登录后在 Agent 中心切到真实适配器")
            continue
        if status == "healthy":
            print(f"  OK   {agent['id']}: {agent['adapter']} 可用 — {health.get('detail', '')}")
        else:
            bad += 1
            fallback = "，Run 会降级为 MOCK" if health.get("fallback") == "mock" else ""
            print(f"  WARN {agent['id']}: {agent['adapter']} 不可用{fallback} — {health.get('detail', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
