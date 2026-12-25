import { badgeTitle, describeEvent, wanted } from "../features/notifier";
import { autoSummary } from "../features/autoEvents";
import { failureHint } from "../features/failureHint";
import type { TaskEvent } from "../api/types";
import { zh } from "../locales/zh";
import { en } from "../locales/en";

const t = (k: keyof typeof zh) => zh[k];
const ev = (event_type: string, payload: Record<string, unknown>): TaskEvent => ({
  event_id: 1, project_id: 1, task_id: 7, run_id: null, seq: 1, provider: null, actor_role: null,
  event_type, timestamp: null, payload,
});

describe("desktop notifications (ADR-068)", () => {
  it("pops up for approvals and links to the approval box", () => {
    const n = describeEvent(ev("approval.requested", { category: "final" }), t, "登录页")!;
    expect(n.kind).toBe("approval");
    expect(n.title).toBe(zh["notify.approval.final"]);
    expect(n.body).toContain("#7 登录页");
    expect(n.url).toBe("/approvals");
  });
  it("pops up for failed and blocked tasks with the reason", () => {
    const n = describeEvent(ev("task.state_changed", { from: "running", to: "failed", reason: "tests failed" }), t)!;
    expect([n.kind, n.title, n.url]).toEqual(["problem", zh["notify.failed"], "/tasks/7"]);
    expect(n.body).toBe("#7\ntests failed");
    expect(describeEvent(ev("task.state_changed", { to: "blocked" }), t)?.kind).toBe("problem");
  });
  it("ignores chatter", () => {
    for (const e of [ev("run.started", {}), ev("task.state_changed", { to: "running" }), ev("review.verdict", {})])
      expect(describeEvent(e, t)).toBeNull();
  });
  it("merged tasks only pop up at 'everything'", () => {
    const done = describeEvent(ev("task.state_changed", { to: "completed" }), t)!;
    expect(wanted("attention", done)).toBe(false);
    expect(wanted("all", done)).toBe(true);
    expect(wanted("off", describeEvent(ev("approval.requested", { category: "tool" }), t)!)).toBe(false);
  });
  it("counts unread in the tab title", () => {
    expect(badgeTitle("AI Ops", 0)).toBe("AI Ops");
    expect(badgeTitle("AI Ops", 3)).toBe("(3) AI Ops");
    expect(badgeTitle("AI Ops", 150)).toBe("(99+) AI Ops");
  });
  it("has every key in both languages", () => {
    for (const k of Object.keys(zh).filter((x) => x.startsWith("notify."))) expect(en).toHaveProperty(k);
  });
});

describe("automatic actions read as sentences (ADR-082)", async () => {
  const { autoText, isAuto } = await import("../features/autoEvents");
  it("describes failover and retries", () => {
    expect(autoText({ event_type: "task.failover", payload: { role: "developer", from: "claude-01", to: "claude-02" } }, t))
      .toBe("⚙ claude-01 到上限，developer 改由 claude-02 接手");
    expect(autoText({ event_type: "task.failover", payload: { role: "developer", from: "claude-01", to: "codex-01",
      model: "gpt-6.2-sol", reviewer: "local-01" } }, t))
      .toBe("⚙ claude-01 到上限，developer 改由 codex-01 · gpt-6.2-sol 接手，评审改由 local-01（不能同一家评审）");
    expect(autoText({ event_type: "task.auto_retried", payload: { attempt: 1, of: 2 } }, t)).toContain("1/2");
    expect(autoText({ event_type: "run.started", payload: {} }, t)).toBeNull();
    expect(isAuto({ event_type: "task.rebalanced" })).toBe(true);
    for (const k of Object.keys(zh).filter((x) => x.startsWith("auto."))) expect(en).toHaveProperty(k);
  });
});

describe("task auto status (ADR-086)", async () => {
  const { autoStatus } = await import("../pages/TaskDetail");
  it("explains waits, retries and the global pause", () => {
    expect(autoStatus({ state: "blocked", depends_on: [], metadata_json: { limit_wait: { until: "2026-12-04T12:00:00Z", tries: 2 } } } as never, t)[0])
      .toContain("第 2 次");
    expect(autoStatus({ state: "ready", depends_on: [3], metadata_json: { auto_start: true } } as never, t)).toEqual([zh["auto.status.waiting"].replace("{deps}", "#3")]);
    expect(autoStatus({ state: "ready", depends_on: [3], metadata_json: {} } as never, t)).toEqual([]);
    expect(autoStatus({ state: "paused", depends_on: [], metadata_json: { paused_by_all: true, auto_retries: 1 } } as never, t)).toHaveLength(2);
  });
});

describe("self-handled blocks (ADR-093)", () => {
  it("stays quiet while the platform waits for a limit", () => {
    expect(describeEvent(ev("task.state_changed", { to: "blocked", reason: "provider_limit: claude-01 reported a limit" }), t)).toBeNull();
    expect(describeEvent(ev("task.state_changed", { to: "blocked", reason: "usage_limit: task #3 used 900 tokens" }), t)).not.toBeNull();
  });
});

describe("auto summary for approvers (ADR-119)", () => {
  it("counts retries, hand-overs and limit waits", () => {
    expect(autoSummary([{ event_type: "task.created" }])).toBeNull();
    expect(autoSummary(["task.auto_retried", "task.failover", "task.rebalanced", "task.provider_limit"].map((event_type) => ({ event_type }))))
      .toEqual({ retried: 1, moved: 2, waited: 1 });
  });
});

describe("failure hints (ADR-124)", () => {
  it("turns a reason into advice", () => {
    expect(failureHint("provider_limit: claude-01 reported a limit")).toBe("hint.limitWait");
    expect(failureHint("usage_limit: task #3 used 900 tokens")).toBe("hint.budget");
    expect(failureHint("usage_limit: claude_code used 1000 tokens")).toBe("hint.limitWait");
    expect(failureHint("developer run 4 failed: no credentials (set CLAUDE_CODE_OAUTH_TOKEN)")).toBe("hint.login");
    expect(failureHint("merge conflict in app.py")).toBe("hint.conflict");
    expect(failureHint("escalated to human: max_review_cycles reached")).toBe("hint.escalated");
    expect(failureHint("something odd")).toBeNull();
    for (const k of ["hint.tests", "hint.timeout", "hint.platform", "hint.cli", "hint.delivery", "hint.noAgent"]) expect(zh).toHaveProperty(k);
  });
});
