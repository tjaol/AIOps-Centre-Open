import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { agentMode } from "../components/AgentModeBanner";
import { ApprovalCard } from "../components/ApprovalCard";
import { DiffView, parseDiff } from "../components/DiffView";
import { EditableSettings, type Editable } from "../components/EditableSettings";
import { fit, layout } from "../components/TaskDag";
import type { Approval, Review, Run, Task } from "../api/types";
import { goalSteps } from "../components/OutcomeCard";
import { ReviewCard } from "../components/ReviewCard";
import { UsageTrendChart } from "../components/UsageTrend";
import { post } from "../api/client";
import { availableActions, COLUMNS, dropAction } from "../features/taskActions";
import { pct, secs } from "../pages/Agents";
import { fill } from "../components/Attention";
import { isMarkdown, MarkdownView, safeUrl } from "../components/Deliverables";
import { withBudget } from "../components/EditTaskModal";
import { budgetText } from "../pages/TaskDetail";
import { en } from "../locales/en";
import { zh } from "../locales/zh";

describe("diff parsing", () => {
  it("classifies lines", () => {
    const kinds = parseDiff("diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n same").map((l) => l.kind);
    expect(kinds).toEqual(["file", "hunk", "del", "add", "ctx"]);
  });
  it("renders additions", () => {
    render(<DiffView diff={"+added line"} />);
    expect(screen.getByTestId("diff")).toHaveTextContent("added line");
  });
});

describe("board", () => {
  it("every task state lands in exactly one column", () => {
    const states = ["draft", "ready", "queued", "running", "awaiting_tool_approval", "reviewing", "rework", "awaiting_approval",
      "completed", "paused", "blocked", "failed", "cancelled"];
    for (const s of states) expect(COLUMNS.filter((c) => c.states.includes(s as never))).toHaveLength(1);
  });
  it("maps drag-and-drop to legal actions only", () => {
    expect(dropAction("ready", "col.active")).toBe("start");
    expect(dropAction("paused", "col.problem")).toBe("cancel");
    expect(dropAction("failed", "col.active")).toBe("retry");
    expect(dropAction("running", "col.problem")).toBe("cancel");
    expect(dropAction("reviewing", "col.done")).toBeNull();          // never skip review or approval
    expect(dropAction("awaiting_approval", "col.done")).toBeNull();  // approval goes through the inbox
    expect(dropAction("completed", "col.problem")).toBeNull();       // terminal
    expect(dropAction("queued", "col.active")).toBeNull();           // same column
    expect(dropAction("running", "col.draft")).toBeNull();
  });
  it("offers only legal actions", () => {
    expect(availableActions("completed")).toEqual([]);
    expect(availableActions("failed")).toContain("retry");
    expect(availableActions("running")).toEqual(["pause", "cancel"]);
  });
});

describe("i18n", () => {
  it("has the same keys in zh and en", () => {
    expect(Object.keys(en).sort()).toEqual(Object.keys(zh).sort());
  });
});

describe("agent mode banner", () => {
  const a = (adapter: string, health = "healthy", enabled = true) => ({ adapter, health, enabled });
  it("never hides mock or fallback", () => {
    expect(agentMode([a("mock"), a("mock")])).toBe("all_mock");
    expect(agentMode([a("claude_code"), a("mock")])).toBe("mixed");
    expect(agentMode([a("claude_code", "degraded"), a("codex")])).toBe("degraded");
    expect(agentMode([a("claude_code"), a("codex"), a("mock", "healthy", false)])).toBe("real");
  });
});

describe("tool approval card", () => {
  it("shows the exact command and tool wording", () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}><MemoryRouter><AntApp>
        <ApprovalCard approval={{
          id: 7, task_id: 1, run_id: 3, category: "tool", target_hash: "a".repeat(64), status: "pending",
          snapshot: { tool: "Bash", input: { command: "pip install requests" }, cwd: "/w", reason: "outside allowlist",
                      risk: "high", agent_id: "claude-01", role: "developer", run_id: 3 },
          decided_by: null, decision_reason: "", created_at: "2026-10-30T00:00:00Z", decided_at: null, task_title: "t",
        }} />
      </AntApp></MemoryRouter></QueryClientProvider>,
    );
    expect(screen.getByTestId("tool-input")).toHaveTextContent("pip install requests");
    expect(screen.getByText(zh["approval.allowTool"])).toBeInTheDocument();
  });
});

describe("review centre", () => {
  it("shows the task link, verdict and finding evidence", () => {
    render(<MemoryRouter><ReviewCard showTask review={{
      id: 5, task_id: 9, run_id: 2, developer_run_id: 1, reviewer_agent_id: "codex-01", developer_agent_id: "claude-01",
      cycle: 1, verdict: "changes_requested", summary: "Missing None check", reviewed_commit_sha: "abcdef1234567",
      tests_passed: true, created_at: "2026-10-30T01:00:00Z", task_title: "Add sub()", project_id: 1,
      findings: [{ id: 1, severity: "major", file: "calc.py", line: 3, summary: "no type check",
                   evidence: "def sub(a, b): return a - b", suggestion: "raise TypeError" }],
    }} /></MemoryRouter>);
    const card = screen.getByTestId("review-5");
    expect(card).toHaveTextContent("#9 Add sub()");
    expect(card).toHaveTextContent("要求修改");                                  // ADR-213: the word, the code in the tooltip
    expect(card.querySelector("[data-verdict=changes_requested]")).toHaveAttribute("title", "changes_requested");
    // ADR-140: the conclusion shows first; the findings open on a click.
    expect(card).not.toHaveTextContent("calc.py:3");
    expect(card).toHaveTextContent("1 条重要以上");
    fireEvent.click(screen.getByTestId("review-findings-5"));
    expect(card).toHaveTextContent("calc.py:3");
    expect(card).toHaveTextContent("def sub(a, b): return a - b");
  });
});

describe("review round changes", () => {
  it("loads the diff since the previous round when asked", async () => {
    const urls: string[] = [];
    const original = globalThis.fetch;
    globalThis.fetch = (async (url: string) => {
      urls.push(url);
      return new Response(JSON.stringify({ review_id: 6, previous_review_id: 5, from_sha: "aaaaaaa111", to_sha: "bbbbbbb222",
        diff: "diff --git a/m.py b/m.py\n+    raise ValueError", truncated: false }), { status: 200 });
    }) as typeof fetch;
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><ReviewCard review={{
        id: 6, task_id: 9, run_id: 4, developer_run_id: 3, reviewer_agent_id: "codex-01", developer_agent_id: "claude-01",
        cycle: 2, verdict: "pass", summary: "ok", reviewed_commit_sha: "bbbbbbb222", tests_passed: true,
        created_at: "2026-10-30T01:00:00Z", findings: [],
      }} /></MemoryRouter></QueryClientProvider>);
      fireEvent.click(screen.getByTestId("review-changes-6"));
      expect(await screen.findByTestId("diff")).toHaveTextContent("raise ValueError");
      expect(urls[0]).toContain("/reviews/6/changes");
      expect(screen.getByTestId("review-6")).toHaveTextContent("#5");
    } finally {
      globalThis.fetch = original;
    }
  });
});

describe("usage trend", () => {
  it("draws one bar per non-zero provider-day and says so when empty", () => {
    const rows = [
      { date: "2026-10-29", provider: "claude_code", tokens: 1000, cost: 0.1, records: 1 },
      { date: "2026-10-29", provider: "codex", tokens: 0, cost: null, records: 0 },
      { date: "2026-10-30", provider: "claude_code", tokens: 500, cost: null, records: 1 },
      { date: "2026-10-30", provider: "codex", tokens: 2500, cost: null, records: 2 },
    ];
    const { container } = render(<UsageTrendChart data={{ days: 2, providers: ["claude_code", "codex"], rows }} />);
    expect(container.querySelectorAll("path")).toHaveLength(3);
    render(<UsageTrendChart data={{ days: 2, providers: ["claude_code", "codex"], rows: rows.map((r) => ({ ...r, tokens: 0 })) }} />);
    expect(screen.getByTestId("usage-trend-empty")).toBeInTheDocument();
  });
});

describe("plan approval card", () => {
  it("shows the plan and never invents a cost", () => {
    const qc = new QueryClient();
    render(<QueryClientProvider client={qc}><AntApp><MemoryRouter><ApprovalCard approval={{
      id: 11, task_id: 4, run_id: null, category: "plan", target_hash: "b".repeat(64), status: "pending",
      snapshot: { title: "Add sub()", acceptance_criteria: ["sub(3,1)==2"], max_review_cycles: 3, depends_on: [2],
                  developer: { agent_id: "claude-01", provider: "claude_code", adapter: "claude_code" },
                  reviewer: { agent_id: "codex-01", provider: "codex", adapter: "mock" }, estimated_cost: null },
      decided_by: null, decided_at: null, decision_reason: "", created_at: "2026-10-30T02:00:00Z", expires_at: null, task_title: "Add sub()",
    } as never} /></MemoryRouter></AntApp></QueryClientProvider>);
    const d = screen.getByTestId("plan-details");
    expect(d).toHaveTextContent("sub(3,1)==2");
    expect(d).toHaveTextContent("codex-01 · codex · MOCK");
    expect(d).toHaveTextContent(zh.unknown);
    expect(screen.getByText(zh["approval.plan"])).toBeInTheDocument();
  });
});

describe("editable settings", () => {
  const data: Editable = {
    log_retention_days: { value: 30, default: 30, source: "env", updated_at: null, updated_by: null },
    agent_network_allowlist: { value: ["github.com", "api.openai.com"], default: [], source: "saved",
                               updated_at: "2026-10-30T03:00:00Z", updated_by: "admin" },
    project_max_active_runs: { value: 2, default: 2, source: "env", updated_at: null, updated_by: null },
    global_max_active_runs: { value: 4, default: 4, source: "env", updated_at: null, updated_by: null },
    task_token_budget: { value: 0, default: 0, source: "env", updated_at: null, updated_by: null },
    task_cost_budget_usd: { value: 0, default: 0, source: "env", updated_at: null, updated_by: null },
    task_auto_retries: { value: 1, default: 1, source: "env", updated_at: null, updated_by: null },
  };
  const wrap = (readOnly: boolean) => render(
    <QueryClientProvider client={new QueryClient()}><AntApp><EditableSettings data={data} readOnly={readOnly} /></AntApp></QueryClientProvider>,
  );
  it("shows the current values and where they come from", () => {
    wrap(false);
    const card = screen.getByTestId("editable-settings");
    expect(card).toHaveTextContent("github.com");
    expect(card).toHaveTextContent("api.openai.com");
    expect(card).toHaveTextContent(zh["settings.sourceEnv"]);
    expect(screen.getAllByRole("spinbutton").map((e) => (e as HTMLInputElement).value)).toEqual(["30", "2", "4", "0", "0", "1"]);
  });
  it("is disabled for a read-only observer", () => {
    wrap(true);
    for (const input of screen.getAllByRole("spinbutton")) expect(input).toBeDisabled();
    expect(screen.getByTestId("cleanup-preview-btn")).toBeDisabled();
  });
  it("shows the approval rules when the server has them (ADR-130, ADR-131)", () => {
    const v = <T,>(value: T) => ({ value, default: value, source: "env" as const, updated_at: null, updated_by: null });
    render(<QueryClientProvider client={new QueryClient()}><AntApp><EditableSettings readOnly={false} data={{
      ...data, approval_policy: v("none"), major_breakdown: v(true), major_changed_files: v(30),
      major_changed_lines: v(1500), major_deleted_files: v(5), approval_delegate_agent: v(""),
    }} /></AntApp></QueryClientProvider>);
    const rules = screen.getByTestId("approval-rules");
    expect(rules).toHaveTextContent(zh["settings.policyNone"]);
    expect(rules).toHaveTextContent(zh["settings.delegateMe"]);
  });
});

describe("api client", () => {
  it("retries a change once after a dropped connection with the same Idempotency-Key", async () => {
    const keys: string[] = [];
    let calls = 0;
    const original = globalThis.fetch;
    globalThis.fetch = (async (_url: string, init: RequestInit) => {
      keys.push((init.headers as Record<string, string>)["Idempotency-Key"]);
      calls += 1;
      if (calls === 1) throw new TypeError("network down");
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }) as typeof fetch;
    try {
      vi.useFakeTimers();
      const p = post<{ ok: boolean }>("/tasks/1/start");
      await vi.advanceTimersByTimeAsync(1100);
      expect(await p).toEqual({ ok: true });
      expect(calls).toBe(2);
      expect(keys[0]).toBeTruthy();
      expect(keys[1]).toBe(keys[0]);
    } finally {
      vi.useRealTimers();
      globalThis.fetch = original;
    }
  });
});

describe("task dependency graph", () => {
  it("puts each task one column after its deepest dependency", () => {
    const pos = layout([{ id: 1, depends_on: [] }, { id: 2, depends_on: [1] }, { id: 3, depends_on: [1, 2] }, { id: 4, depends_on: [] }]);
    expect(pos.get(1)).toEqual({ col: 0, row: 0 });
    expect(pos.get(4)).toEqual({ col: 0, row: 1 });
    expect(pos.get(2)!.col).toBe(1);
    expect(pos.get(3)!.col).toBe(2);
  });
  it("shortens long titles, counting CJK characters as double width", () => {
    expect(fit("short", 30)).toBe("short");
    expect(fit("#639 在 calc.py 中实现减、乘、除运算", 30)).toBe("#639 在 calc.py 中实现减、乘…");
  });
  it("never loops on a cycle", () => {
    const pos = layout([{ id: 1, depends_on: [2] }, { id: 2, depends_on: [1] }]);
    expect(pos.size).toBe(2);
  });
});

describe("breakdown approval", () => {
  it("lists the proposed tasks with their order and offers create / replan / drop", () => {
    const approval = {
      id: 9, task_id: 5, task_title: "Calculator", run_id: 1, category: "breakdown", target_hash: "h".repeat(64),
      status: "pending", decided_by: null, decision_reason: "", created_at: "2026-10-30T08:00:00Z", decided_at: null,
      snapshot: { summary: "three steps", planner: { agent_id: "claude-01", provider: "claude_code", adapter: "claude_code" },
        subtasks: [
          { title: "design", description: "d", acceptance_criteria: ["a"], depends_on: [] },
          { title: "build", description: "", acceptance_criteria: [], depends_on: [0] },
        ] },
    } as unknown as Approval;
    render(<QueryClientProvider client={new QueryClient()}><AntApp><MemoryRouter><ApprovalCard approval={approval} /></MemoryRouter></AntApp></QueryClientProvider>);
    const box = screen.getByTestId("breakdown-details");
    expect(box).toHaveTextContent("design");
    expect(box).toHaveTextContent(`${zh["goal.after"]} 1`);
    expect(screen.getByText(`${zh["approval.createTasks"]} (2)`)).toBeInTheDocument();
    expect(screen.queryByTestId("simulated-warning")).toBeNull();
  });
});

describe("agent stats formatting", () => {
  it("shows rates and durations, dash when unknown", () => {
    expect(pct(null)).toBe("—");
    expect(pct(0.667)).toBe("67%");
    expect(secs(42.4)).toBe("42s");
    expect(secs(600)).toBe("10m");
    expect(secs(null)).toBe("—");
  });
});

describe("deliverable markdown", () => {
  it("renders headings and tables, never raw HTML or script links", () => {
    const { container } = render(<MarkdownView text={"# Title\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n<script>alert(1)</script><b>raw</b>\n\n[bad](javascript:alert(1)) [ok](https://example.com)"} />);
    expect(container.querySelector("h1")).toHaveTextContent("Title");
    expect(container.querySelectorAll("td")).toHaveLength(2);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    const links = Array.from(container.querySelectorAll("a"));
    // The javascript: link is shown as plain text; only the https link stays a link.
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["https://example.com"]);
    expect(links[0].getAttribute("rel")).toContain("noopener");
    expect(container).toHaveTextContent("bad");
  });
  it("only keeps http(s), mailto and in-page links", () => {
    expect(safeUrl("https://x.org")).toBe("https://x.org");
    expect(safeUrl(" JavaScript:alert(1)")).toBe("");
    expect(safeUrl("data:text/html,x")).toBe("");
    expect(isMarkdown("deliverables/task-1/REPORT.MD")).toBe(true);
    expect(isMarkdown("deliverables/task-1/data.csv")).toBe(false);
  });
});

describe("attention text", () => {
  it("fills placeholders from the item and leaves missing ones empty", () => {
    expect(fill("task #{task_id} waited {hours} h{nope}", { kind: "old_approval", severity: "warning", task_id: 4, hours: 13 }))
      .toBe("task #4 waited 13 h");
  });
  it("has wording for every kind the server sends, in both languages", () => {
    for (const kind of ["stale_run", "task_failed", "task_blocked", "old_approval", "job_failed", "agent_unhealthy", "degraded_runs", "usage_limit", "parallel_capped", "account_ready", "chain_stuck", "overdue", "waiting_for_limit", "auto_start_failed"]) {
      expect(zh).toHaveProperty(`attn.${kind}`);
      expect(en).toHaveProperty(`attn.${kind}`);
    }
  });
});

describe("task budget (ADR-050)", () => {
  const tr = (k: string) => (en as Record<string, string>)[k] ?? k;
  it("shows usage against the budget and where the budget comes from", () => {
    expect(budgetText({ tokens: 1200, cost_usd: 0.4, simulated_tokens: 99, token_budget: 5000, token_budget_source: "task",
      cost_budget_usd: 0, cost_budget_usd_source: "default" }, tr)).toBe("1,200 / 5,000 tokens · $0.40 / no budget");
    expect(budgetText({ tokens: 0, cost_usd: 0, simulated_tokens: 0, token_budget: 0, token_budget_source: "default",
      cost_budget_usd: 3, cost_budget_usd_source: "default" }, tr)).toBe("0 / no budget tokens · $0.00 / $3.00 (default)");
  });
  it("an empty field removes the task's own budget and keeps other metadata", () => {
    expect(withBudget({ mock_scenario: "pass", token_budget: 5, cost_budget_usd: 1 }, undefined, null))
      .toEqual({ mock_scenario: "pass" });
    expect(withBudget({ kind: "document" }, 1000, 0)).toEqual({ kind: "document", token_budget: 1000, cost_budget_usd: 0 });
  });
});

describe("goal progress (ADR-140)", () => {
  const task = (state: string, challenge = false) => ({ id: 1, project_id: 1, title: "t", description: "", priority: 3, state, state_reason: "",
    version: 1, acceptance_criteria: [], max_review_cycles: 3, review_cycle: 1, metadata_json: challenge ? { challenge: true } : {},
    due_at: null, created_at: "", updated_at: "", developer_agent_id: null, reviewer_agent_id: null, depends_on: [] }) as unknown as Task;
  const run = { role: "developer", status: "succeeded" } as unknown as Run;
  const rev = (stance: string, verdict: string) => ({ stance, verdict, findings: [] }) as unknown as Review;
  it("marks each step done, active or waiting", () => {
    expect(goalSteps(task("running"), [], []).map((s) => s.status)).toEqual(["process", "wait", "wait", "wait"]);
    expect(goalSteps(task("reviewing", true), [run], [rev("pro", "pass")]).map((s) => `${s.key}:${s.status}`))
      .toEqual(["develop:finish", "review:finish", "challenge:process", "approval:wait", "done:wait"]);
    expect(goalSteps(task("completed"), [run], [rev("pro", "pass")]).every((s) => s.status === "finish")).toBe(true);
  });
});

describe("main developer models (ADR-164)", () => {
  it("suggests Claude aliases and leaves other providers free text", async () => {
    const { modelOptions } = await import("../components/MainDeveloper");
    expect(modelOptions("claude_code").map((o) => o.value)).toContain("opus");
    expect(modelOptions("codex")).toEqual([]);
    const catalog = { codex: { models: [{ value: "gpt-6.2-sol", label: "x" }], efforts: [], default_model: "", default_effort: "" } };
    expect(modelOptions("codex", catalog)).toEqual([{ value: "gpt-6.2-sol" }]);
  });
});
