import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import DashboardPage, { taskSteps } from "../pages/Dashboard";
import type { Run, Task } from "../api/types";
import { zh } from "../locales/zh";
import { CommandBar, findDuplicates, looksLikeQuestion, parseCommand, startAtFor } from "../components/CommandBar";
import { PanelSizeProvider } from "../features/panelSize";
import { followUpBody } from "../components/FollowUpButton";
import { bulkTargets } from "../features/taskActions";
import { matchesQuery } from "../pages/Board";
import { filterEvents } from "../components/EventList";
import { gettingStartedSteps } from "../components/GettingStarted";

const DASH = {
  projects: 2, task_states: { running: 2, queued: 1, reviewing: 1, awaiting_approval: 1, completed: 4, failed: 1 },
  pending_approvals: 1, running_runs: 2, failed_runs: 1, queued_jobs: 1,
  agents: [
    { id: "claude-01", display_name: "Claude Code #1", provider_id: "claude_code", adapter: "claude_code", enabled: true, health: "healthy", active_runs: 1, max_concurrency: 2 },
    { id: "codex-01", display_name: "Codex #1", provider_id: "codex", adapter: "mock", enabled: true, health: "unhealthy", active_runs: 1, max_concurrency: 2 },
    { id: "local-01", display_name: "Local model #1", provider_id: "local", adapter: "mock", enabled: false, health: "unknown", active_runs: 0, max_concurrency: 1 },
  ],
  usage: [], limits_24h: [{ provider: "claude_code", tokens_24h: 900, cost_24h: 0.5, token_limit: 1000, cost_limit: 0 }],
};
const ROUTES: Record<string, unknown> = {
  "/selfcheck": { level: "warn", checked_at: new Date().toISOString(), checks: [
    { key: "db", level: "ok", values: { ms: 3, rev: "0005" } },
    { key: "workers", level: "bad", values: { n: 0, want: 3 } },
    { key: "agent_mock", level: "warn", values: { id: "codex-01", name: "Codex #1", login: "codex", real: "codex" } }] },
  "/preflight": { level: "bad", checks: [{ key: "hold", level: "bad", values: {} },
    { key: "work", level: "ok", values: { under_way: 2, scheduled: 1, chained: 0 } }] },
  "/reports/digest": { hours: 24, since: "", until: "", created: 3, auto_started: 0, auto_retried: 1, findings: 2, pending_approvals: 1,
    review_verdicts: {}, delivered: [{ task_id: 9, title: "Merged thing", at: "2026-12-04T01:00:00Z", merge_commit_sha: "abc", pull_request_url: null }],
    stuck: [{ task_id: 8, title: "Broken thing", state: "failed", reason: "crash" }], agents: [] },
  "/dashboard": DASH,
  "/attention": { items: [{ kind: "task_failed", severity: "error", task_id: 7, title: "Broken" }] },
  "/stats/agents": { agents: [{ agent_id: "claude-01", runs: 4, success_rate: 0.75 }] },
  "/runs": [{ id: 11, task_id: 3, agent_instance_id: "claude-01", role: "developer", cycle: 1, adapter: "claude_code",
              degraded_reason: "", started_at: new Date().toISOString(), last_heartbeat_at: new Date().toISOString() }],
  "/tasks": [{ id: 3, title: "Add login page" }],
  "/approvals": [{ id: 5, task_id: 9, category: "final", task_title: "Ship docs", created_at: new Date().toISOString(), status: "pending",
                   target_hash: "h", snapshot: { commit_sha: "abc", challenge: { agent_id: "claude-02", gaps: [
                     { severity: "major", file: "a.py", summary: "No input check", status: "closed", cycle: 2 }] } } }],
  "/events/cursor": { latest_id: 2 },
  "/events": [{ event_id: 2, task_id: 3, event_type: "task.state_changed", timestamp: new Date().toISOString(), payload: { from: "queued", to: "running" } }],
  "/usage/daily": { days: 14, providers: [], rows: [] },
  "/projects": [{ id: 1, name: "Demo" }],
  "/agents": [
    { id: "claude-01", display_name: "Claude A (Ultra)", provider_id: "claude_code", adapter: "claude_code", enabled: true, capabilities: ["develop", "review"] },
    { id: "claude-02", display_name: "Claude B (Pro)", provider_id: "claude_code", adapter: "claude_code", enabled: true, capabilities: ["develop", "review"] },
    { id: "codex-01", display_name: "Codex #1", provider_id: "codex", adapter: "codex", enabled: true, capabilities: ["develop", "review"] },
  ],
};

describe("command centre (overview)", () => {
  it("shows live numbers, agents, runs, alerts, approvals and events from the API", async () => {
    const original = globalThis.fetch;
    globalThis.fetch = (async (url: string) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      return new Response(JSON.stringify(ROUTES[path] ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter><AntApp><DashboardPage online /></AntApp></MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByTestId("command-center")).toBeInTheDocument();
      expect(within(screen.getByTestId("cc-stage-running")).getByText("2")).toBeInTheDocument();
      expect(within(screen.getByTestId("cc-stage-completed")).getByText("4")).toBeInTheDocument();
      expect(screen.getByTestId("cc-status")).toHaveTextContent("1");          // one error → red status
      expect(await screen.findByText("75%")).toBeInTheDocument();               // 7-day success rate
      expect(screen.getByText(zh["hl.unhealthy"])).toBeInTheDocument();      // health is a word, not colour only (ADR-227: a Chinese one)
      // Disabled agents are not shown on the overview, only counted (the owner, 6 Dec).
      expect(within(screen.getByTestId("cc-fleet")).queryByText("Local model #1")).toBeNull();
      expect(screen.getByTestId("cc-fleet-off")).toHaveTextContent("另有 1 个已停用");
      expect(await within(screen.getByTestId("cc-runs")).findByText(/Add login page/)).toBeInTheDocument(); // running run + title
      expect(screen.getByTestId("cc-doing-claude-01")).toHaveTextContent("#3 Add login page");             // what agent A is doing
      expect(await screen.findByText(/Ship docs/)).toBeInTheDocument();         // pending approval
      const events = screen.getByTestId("cc-events");                          // ADR-227: words, the code only in the tooltip
      expect(await within(events).findByTitle("task.state_changed")).toHaveTextContent(zh["ev.task.state_changed"]);
      expect(screen.getByTestId("limit-claude_code")).toHaveTextContent("900");
      expect(screen.getByTestId("cc-retry-failed")).toHaveTextContent("1");    // ADR-088: one failed task
      fireEvent.click(screen.getByTestId("cc-selfcheck"));                     // ADR-128
      expect(await screen.findByTestId("sc-db")).toHaveTextContent("数据库正常（3 ms");
      expect(screen.getByTestId("sc-level")).toHaveTextContent("先处理红色项");  // worst item wins
      expect(screen.getByTestId("sc-workers")).toHaveTextContent("docker compose up -d worker");
      expect(screen.getByTestId("sc-agent_mock-codex-01")).toHaveTextContent("./scripts/agent-login.sh codex");
      expect(screen.getByTestId("sc-realtime")).toHaveTextContent("实时推送已连上");  // checked in the browser
      fireEvent.click(screen.getByTestId("sc-tab-overnight"));                 // ADR-099
      expect(await screen.findByTestId("pf-hold")).toHaveTextContent("全部暂停");
      expect(screen.getByTestId("pf-work")).toHaveTextContent("进行中 2 · 定时 1");
      fireEvent.click(screen.getByTestId("pf-check-agents"));                  // ADR-109: agent logins live in the health tab
      expect(await screen.findByTestId("sc-db")).toBeInTheDocument();
      // ADR-128: first-use steps; the overview has projects and tasks, but Codex is still Mock.
      const gs = screen.getByTestId("getting-started");
      expect(within(gs).getByTestId("gs-agent-chips")).toHaveTextContent("codex-01 · MOCK");
      expect(within(gs).getByTestId("gs-project")).toHaveTextContent("完成");
      // Folded for now: only the title line with the next step stays, remembered in this browser.
      fireEvent.click(within(gs).getByTestId("gs-fold"));
      expect(within(gs).queryByTestId("gs-project")).toBeNull();
      expect(within(gs).getByTestId("gs-next")).toHaveTextContent("下一步：接上 Claude 和 Codex");
      expect(localStorage.getItem("aiops.gettingStarted.folded")).toBe("1");
      fireEvent.click(within(gs).getByTestId("gs-next"));
      expect(within(gs).getByTestId("gs-project")).toBeInTheDocument();
      expect(localStorage.getItem("aiops.gettingStarted.folded")).toBe("0");
      // ADR-073: what happened while you were away.
      const digest = screen.getByTestId("cc-digest");
      expect(await within(digest).findByText(/Merged thing/)).toBeInTheDocument();
      expect(within(digest).getByText(/Broken thing/)).toBeInTheDocument();
      // ADR-065: an approval opens in a drawer on the overview, with the gap checklist.
      fireEvent.click(screen.getByTestId("cc-approval-5"));
      expect(await screen.findByTestId("approval-5")).toBeInTheDocument();
      expect(screen.getByTestId("gap-checklist")).toHaveTextContent("No input check");
    } finally {
      globalThis.fetch = original;
    }
  });
});

describe("getting started (ADR-128)", () => {
  it("marks each step from what the overview knows", () => {
    const agent = (provider_id: string, adapter: string, health: string) =>
      ({ id: provider_id, display_name: "", provider_id, adapter, enabled: true, health, active_runs: 0, max_concurrency: 1 });
    const empty = { agents: [agent("claude_code", "mock", "healthy"), agent("codex", "mock", "healthy")], projects: 0, task_states: {} };
    expect(gettingStartedSteps(empty, false).map((s) => s.done)).toEqual([false, false, false, false]);
    const half = { ...empty, agents: [agent("claude_code", "claude_code", "healthy"), agent("codex", "codex", "unhealthy")] };
    expect(gettingStartedSteps(half, false)[0].done).toBe(false);          // both providers must really work
    const ready = { agents: [agent("claude_code", "claude_code", "healthy"), agent("codex", "codex", "healthy")],
                    projects: 1, task_states: { completed: 1 } };
    expect(gettingStartedSteps(ready, true).every((s) => s.done)).toBe(true);
  });
});

describe("command input (ADR-061)", () => {
  it("parses one task per line in parallel mode, a title plus criteria otherwise", () => {
    expect(parseCommand("  \n1. Add login\n- Translate README\n\n", "parallel").map((s) => s.title)).toEqual(["Add login", "Translate README"]);
    const [one] = parseCommand("Add login page\n- remembers the user\n- tests pass", "single");
    expect(one.title).toBe("Add login page");
    expect(one.acceptance_criteria).toEqual(["remembers the user", "tests pass"]);
    expect(parseCommand("Build a blog", "goal")).toHaveLength(1);
    expect(parseCommand("x".repeat(400), "parallel")[0].title.length).toBeLessThanOrEqual(120);
    expect(parseCommand("   ", "single")).toEqual([]);
  });

  it("creates and starts one task per line from the overview", async () => {
    localStorage.setItem("aiops.cmd.history", JSON.stringify([{ text: "nightly docs", mode: "parallel", at: 1, pinned: true }]));
    localStorage.removeItem("aiops.cmd.draft.top");
    localStorage.setItem("aiops.cc.batch", "1");                            // ADR-228: the order form is behind 批量、定时下达
    const original = globalThis.fetch;
    const posts: { path: string; body: Record<string, unknown> }[] = [];
    let next = 100;
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      if (init?.method === "POST") {
        posts.push({ path, body: init.body ? JSON.parse(String(init.body)) : {} });
        const body = path === "/tasks/batch" ? (JSON.parse(String(init.body)).tasks as unknown[]).map(() => ({ id: next++, title: "t" }))
          : path === "/conversations" ? { id: 55, title: "x", messages: [], tasks: [] } : {};
        return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify(ROUTES[path] ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter><AntApp><Routes>
            <Route path="/" element={<DashboardPage online />} />
            <Route path="/answers/55" element={<div data-testid="answers-route" />} />
          </Routes></AntApp></MemoryRouter>
        </QueryClientProvider>,
      );
      // ADR-142/143: the order box on its own at the top; the answers have their own page.
      const top = await screen.findByTestId("cc-order");
      expect(screen.queryByTestId("cc-command")).toBeNull();
      expect(within(top).queryByTestId("cc-target-new")).toBeNull();
      const q = within(top);
      const input = q.getByTestId("cc-order-input");
      expect(input).toHaveAttribute("rows", "5");                          // ADR-142: roomy by default
      await q.findByText("Demo");
      expect(within(await q.findByTestId("cc-pinned")).getByText("nightly docs")).toBeInTheDocument();   // ADR-115
      fireEvent.click(within(q.getByTestId("cc-pinned")).getByText("nightly docs"));
      expect(input).toHaveValue("nightly docs");
      fireEvent.change(input, { target: { value: "" } });
      fireEvent.keyDown(document.body, { key: "/" });                      // ADR-095: "/" jumps to the box (the chat's, ADR-228)
      expect(document.activeElement).toBe(screen.getByTestId("chat-input"));
      fireEvent.change(input, { target: { value: "!! @zz Fix it\nDocs" } });            // ADR-106: per-line reading
      expect(q.getByTestId("cc-order-lines")).toHaveTextContent("加急");
      expect(q.getByTestId("cc-order-lines")).toHaveTextContent("@zz?");
      fireEvent.change(input, { target: { value: "Add login page\nTranslate README" } });
      expect(q.queryByTestId("cc-order-lines")).toBeNull();
      expect(localStorage.getItem("aiops.cmd.draft.top")).toBe("Add login page\nTranslate README");   // ADR-097
      expect(q.getByTestId("cc-order-preview")).toHaveTextContent("2");
      fireEvent.click(q.getByTestId("cc-order-submit"));
      await waitFor(() => expect(posts).toHaveLength(2));
      expect(posts[0].path).toBe("/tasks/batch");
      // ADR-138: the agents are also asked to answer the order in words, with the tasks it created.
      expect(posts[1]).toMatchObject({ path: "/conversations", body: { project_id: 1, text: "Add login page\nTranslate README", task_ids: [100, 101] } });
      expect(posts[0].body.start).toBe(true);
      expect(posts[0].body.chain).toBe(false);
      const created = posts[0].body.tasks as Record<string, unknown>[];
      expect(created.map((b) => b.title)).toEqual(["Add login page", "Translate README"]);
      expect(created[0]).toMatchObject({ project_id: 1, developer_agent_id: null, reviewer_agent_id: null,
                                         metadata_json: { source: "command" } });
      expect(await screen.findAllByText(/#10[01]/)).toHaveLength(2);
      expect(localStorage.getItem("aiops.cmd.draft.top")).toBe("");                                 // sent: draft cleared
      const toAnswers = q.getByTestId("cc-order-answers");                    // ADR-143: a link to the answers page
      // ADR-138: a question is only answered: no task, one conversation.
      fireEvent.change(input, { target: { value: "登录现在是怎么实现的？" } });
      expect(q.getByTestId("cc-order-ask")).toHaveTextContent("只让 Agent 回答");
      expect(q.getByTestId("cc-order-submit")).toHaveTextContent("提问");
      fireEvent.click(q.getByTestId("cc-order-submit"));
      await waitFor(() => expect(posts).toHaveLength(3));
      expect(posts[2]).toMatchObject({ path: "/conversations", body: { text: "登录现在是怎么实现的？" } });
      expect(posts[2].body.task_ids).toBeUndefined();
      // The owner can still turn it into a task.
      fireEvent.change(input, { target: { value: "为什么不加个记住我" } });
      fireEvent.click(q.getByTestId("cc-order-ask-toggle"));
      expect(q.getByTestId("cc-order-submit")).toHaveTextContent("下达");
      fireEvent.click(toAnswers);
      expect(await screen.findByTestId("answers-route")).toBeInTheDocument();
    } finally {
      localStorage.removeItem("aiops.cc.batch");
      globalThis.fetch = original;
    }
  });
});

describe("questions vs orders (ADR-138)", () => {
  it("reads short questions as questions and orders as orders", () => {
    for (const q of ["登录现在是怎么实现的？", "为什么第 6 个任务失败了", "能不能先看看 README", "这个 bug 修好了吗", "How does login work?", "what is left",
                     "两台机器这几天用得怎么样", "3090 的使用情况"]) {
      expect(looksLikeQuestion(q), q).toBe(true);
    }
    for (const o of ["给登录页加记住我", "修复怎么也登录不了的问题", "把 README 翻译成英文", "@A 为什么不行？", "!! 怎么还没好？",
                     "第一行\n第二行\n第三行\n第四行？", ""]) {
      expect(looksLikeQuestion(o), o).toBe(false);
    }
    expect(parseCommand("问一下？", "ask")).toEqual([]);
  });
});

describe("orders and answers in one panel (ADR-138, ADR-141)", () => {
  it("shows the conversation: the owner, both agents, progress, thinking and the plan", async () => {
    const original = globalThis.fetch;
    const now = new Date().toISOString();
    const msg = (over: Record<string, unknown>) => ({ id: 1, author: "agent", agent_id: "claude-01", agent_name: "Claude A", role: "developer",
      kind: "answer", text: "", data: {}, task_id: null, status: "done", created_at: now, updated_at: now, ...over });
    const conv = { id: 7, project_id: 1, title: "加记住我", kind: "task", developer_agent_id: "claude-01", reviewer_agent_id: "codex-01",
      developer_name: "Claude A", reviewer_name: "Codex", created_at: now, updated_at: now, thinking: true, last: "",
      tasks: [{ id: 42, title: "加记住我", state: "running" }],
      messages: [msg({ id: 1, author: "owner", agent_id: null, role: "", kind: "ask", text: "加记住我" }),
                 msg({ id: 2, author: "platform", agent_id: null, role: "", kind: "progress", text: "▶ #42 开始开发", task_id: 42 }),
                 msg({ id: 3, text: "我理解你要 **记住我**", data: { plan: ["加复选框", "存 token"], platform_topics: ["machines", "usage"] } }),
                 msg({ id: 4, role: "reviewer", agent_id: "codex-01", agent_name: "Codex", kind: "review", status: "pending" }),
                 // ADR-222: an answer still being written shows what is there so far
                 msg({ id: 5, role: "summarizer", status: "running", data: { live: { text: "正在写的**半句**" } } })] };
    const posts: { path: string; body: Record<string, unknown> }[] = [];
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      if (init?.method === "POST") posts.push({ path, body: JSON.parse(String(init.body)) });
      const body = path === "/conversations" ? [conv] : path === "/conversations/7" || path === "/conversations/7/messages" ? conv
        : path === "/projects" ? [{ id: 1, name: "Demo" }] : path === "/agents" || path === "/tasks" ? [] : {};
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      // ADR-143: the full-height panel (the 「指令与回答」 page itself is the chat window since ADR-222, see chat.test).
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><PanelSizeProvider><CommandBar fill /></PanelSizeProvider></AntApp></MemoryRouter></QueryClientProvider>);
      expect(screen.getByTestId("cc-command")).toHaveClass("cc-fill");
      expect(screen.queryByTestId("cc-rz-cc-command")).toBeNull();
      expect(await screen.findByTestId("ans-owner")).toHaveTextContent("加记住我");
      expect(screen.getByTestId("ans-note")).toHaveTextContent("开始开发");
      expect(screen.getByTestId("ans-developer")).toHaveTextContent("记住我");
      expect(screen.getByTestId("ans-plan")).toHaveTextContent("存 token");
      // ADR-205: which platform data the answer was given
      expect(screen.getByTestId("ans-sources")).toHaveTextContent("参考了平台数据：算力、用量与成本");
      expect(within(screen.getByTestId("ans-reviewer")).getByTestId("ans-thinking")).toBeInTheDocument();
      expect(within(screen.getByTestId("ans-summarizer")).getByTestId("ans-live")).toHaveTextContent("正在写的半句");
      expect(screen.getByTestId("ans-pair")).toHaveTextContent("Codex");
      expect(screen.getByTestId("ans-tasks")).toHaveTextContent("#42");
      // The same box gives new orders or, switched to "follow up", asks the shown conversation (Enter sends).
      expect(screen.getByTestId("cc-command-mode")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("cc-target-follow"));
      expect(screen.queryByTestId("cc-command-mode")).toBeNull();
      fireEvent.change(screen.getByTestId("cc-command-input"), { target: { value: "多久能好？" } });
      fireEvent.keyDown(screen.getByTestId("cc-command-input"), { key: "Enter" });
      await waitFor(() => expect(posts).toHaveLength(1));
      expect(posts[0]).toMatchObject({ path: "/conversations/7/messages", body: { text: "多久能好？" } });
    } finally {
      globalThis.fetch = original;
    }
  });
});

describe("task flow (ADR-063)", () => {
  const task = (over: Partial<Task>) => ({ id: 1, state: "reviewing", developer_agent_id: "claude-01", reviewer_agent_id: "codex-01",
    challenger_agent_id: "claude-02", metadata_json: { challenge: true }, ...over }) as Task;
  const run = (id: number, role: string, status: string, cycle = 1) => ({ id, task_id: 1, role, status, cycle }) as Run;
  it("shows each step with its agent and state", () => {
    const steps = taskSteps(task({}), [run(1, "developer", "succeeded"), run(2, "reviewer", "succeeded"), run(3, "challenger", "running")]);
    expect(steps.map((s) => [s.key, s.agent, s.status])).toEqual([
      ["developer", "claude-01", "done"], ["reviewer", "codex-01", "done"], ["challenger", "claude-02", "active"], ["approval", null, "todo"]]);
  });
  it("only counts the latest cycle and has no con step when it is off", () => {
    const steps = taskSteps(task({ state: "rework", metadata_json: {} }), [run(1, "developer", "succeeded"), run(2, "reviewer", "succeeded"),
      run(3, "challenger", "succeeded"), run(4, "developer", "running", 2)]);
    expect(steps.map((s) => s.key)).toEqual(["developer", "reviewer", "approval"]);
    expect(steps[0].status).toBe("active");
    expect(steps[1].status).toBe("todo");
  });
});

describe("follow-up instruction (ADR-066)", () => {
  const base = { id: 7, project_id: 1, title: "Login page", description: "Build login", priority: 2,
    acceptance_criteria: ["has form"], developer_agent_id: "codex-01", reviewer_agent_id: "claude-01" } as unknown as Task;
  it("carries the original over and waits on it only when it completed", () => {
    const done = followUpBody({ ...base, state: "completed" } as Task, "add remember-me\nand tests", true);
    expect(done.depends_on).toEqual([7]);
    expect(done.title).toBe("add remember-me (#7)");
    expect(done.description).toContain("Build login");
    expect(done.acceptance_criteria).toEqual(["has form"]);
    expect(done.developer_agent_id).toBe("codex-01");
    expect(done.metadata_json).toEqual({ source: "follow_up", follow_up_of: 7, challenge: true });
    const failed = followUpBody({ ...base, state: "failed" } as Task, "fix it", false);
    expect(failed.depends_on).toEqual([]);
    expect(failed.metadata_json).toEqual({ source: "follow_up", follow_up_of: 7 });
  });
});

describe("command history", () => {
  it("keeps the newest first, each text once, at most the cap", async () => {
    const { pushHistory } = await import("../components/CommandBar");
    let h = pushHistory([], { text: "a", mode: "parallel", at: 1 });
    h = pushHistory(h, { text: "b", mode: "single", at: 2 });
    h = pushHistory(h, { text: " a ", mode: "goal", at: 3 });
    expect(h.map((x) => [x.text, x.mode])).toEqual([[" a ", "goal"], ["b", "single"]]);
    for (let i = 0; i < 30; i++) h = pushHistory(h, { text: `t${i}`, mode: "parallel", at: i });
    expect(h).toHaveLength(20);
    expect(h[0].text).toBe("t29");
  });
  it("ignores broken saved history", async () => {
    const { loadHistory } = await import("../components/CommandBar");
    localStorage.setItem("aiops.cmd.history", "{not json");
    expect(loadHistory()).toEqual([]);
    localStorage.setItem("aiops.cmd.history", JSON.stringify([{ text: "x", mode: "single", at: 1 }, { nope: 1 }, { text: "  " }]));
    expect(loadHistory().map((h) => h.text)).toEqual(["x"]);
    localStorage.removeItem("aiops.cmd.history");
  });
});

describe("in-order mode (ADR-071)", () => {
  it("splits lines like parallel mode", () => {
    expect(parseCommand("1. users table\n2. sign-up API", "sequential").map((s) => s.title)).toEqual(["users table", "sign-up API"]);
  });
});

describe("task-flow row actions (ADR-074)", () => {
  it("retries a failed task right from the overview and asks before cancelling", async () => {
    const original = globalThis.fetch;
    const posts: string[] = [];
    const tasks = [{ id: 4, title: "Broken", state: "failed", review_cycle: 0, metadata_json: {} },
                   { id: 5, title: "Busy", state: "running", review_cycle: 1, metadata_json: {} }];
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      if (init?.method === "POST") { posts.push(path); return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } }); }
      const body = path === "/tasks" ? tasks : ROUTES[path] ?? {};
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter><AntApp><DashboardPage online /></AntApp></MemoryRouter>
        </QueryClientProvider>,
      );
      fireEvent.click(await screen.findByTestId("cc-flow-retry-4"));
      await waitFor(() => expect(posts).toEqual(["/tasks/4/retry"]));
      expect(screen.getByTestId("cc-flow-pause-5")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("cc-flow-cancel-5"));
      expect(posts).toEqual(["/tasks/4/retry"]);                       // nothing yet: a confirm pops up first
      fireEvent.click(await screen.findByRole("button", { name: /OK|确定|确 定/ }));
      await waitFor(() => expect(posts).toEqual(["/tasks/4/retry", "/tasks/5/cancel"]));
    } finally {
      globalThis.fetch = original;
    }
  });
});

describe("per-line agent (ADR-076)", () => {
  it("reads @name at the start or end of a line", async () => {
    const { parseCommand, resolveAgent } = await import("../components/CommandBar");
    const specs = parseCommand("@B add tests\nfix the docs @codex\nplain line\n1. @A numbered", "parallel");
    expect(specs.map((s) => [s.title, s.agent])).toEqual([["add tests", "B"], ["fix the docs", "codex"], ["plain line", undefined], ["numbered", "A"]]);
    const agents = [{ id: "claude-01", display_name: "Claude A (Ultra)" }, { id: "codex-01", display_name: "Codex #1" }];
    expect(resolveAgent("A", agents)).toBe("claude-01");
    expect(resolveAgent("codex", agents)).toBe("codex-01");
    expect(resolveAgent("codex-01", agents)).toBe("codex-01");
    expect(resolveAgent("B", agents)).toBeNull();   // claude-02 not enabled / not listed
    expect(parseCommand("email me@example.com today", "parallel")[0].agent).toBeUndefined();
  });
});

describe("pinned orders (ADR-080)", () => {
  it("stay on top and are never pushed out", async () => {
    const { pushHistory, togglePin } = await import("../components/CommandBar");
    let h = pushHistory([], { text: "run all tests and fix failures", mode: "single", at: 1 });
    h = togglePin(h, 0);
    for (let i = 0; i < 30; i++) h = pushHistory(h, { text: `t${i}`, mode: "parallel", at: i });
    expect(h).toHaveLength(20);
    expect(h[0]).toMatchObject({ text: "run all tests and fix failures", pinned: true });
    expect(h[1].text).toBe("t29");
    h = pushHistory(h, { text: "run all tests and fix failures", mode: "single", at: 99 });   // re-sent: still pinned
    expect(h.filter((x) => x.pinned)).toHaveLength(1);
    expect(togglePin(h, 0).some((x) => x.pinned)).toBe(false);
  });
});

describe("priority marks (ADR-084)", () => {
  it("!! is urgent, ! is high, with or without @agent", () => {
    const specs = parseCommand("!! fix login\n! @B add tests\n@codex !! docs\nplain\n！中文感叹号", "parallel");
    expect(specs.map((s) => [s.title, s.priority, s.agent])).toEqual([
      ["fix login", 1, undefined], ["add tests", 2, "B"], ["docs", 1, "codex"], ["plain", undefined, undefined], ["中文感叹号", 2, undefined]]);
  });
});

describe("startAtFor (ADR-087)", () => {
  const now = new Date(2026, 11, 4, 18, 30);
  it("maps each choice to a time", () => {
    expect(startAtFor("now", now)).toBeNull();
    expect(startAtFor("h1", now)!.getHours()).toBe(19);
    expect(startAtFor("tonight", now)!.getDate()).toBe(4);
    expect(startAtFor("tonight", now)!.getHours()).toBe(23);
    const m = startAtFor("morning", now)!;
    expect([m.getDate(), m.getHours()]).toEqual([5, 8]);
  });
  it("tonight after 23:00 means tomorrow", () => {
    expect(startAtFor("tonight", new Date(2026, 11, 4, 23, 30))!.getDate()).toBe(5);
  });
});

describe("findDuplicates (ADR-090)", () => {
  const tasks = [{ id: 7, title: "Fix  Login", state: "running", project_id: 1 }, { id: 8, title: "Docs", state: "completed", project_id: 1 },
                 { id: 9, title: "Other", state: "ready", project_id: 2 }] as const;
  it("flags only open tasks in the same project", () => {
    expect(findDuplicates([{ title: "fix login" }, { title: "docs" }, { title: "other" }], [...tasks], 1)).toEqual([{ title: "fix login", id: 7 }]);
  });
});

describe("bulkTargets (ADR-092)", () => {
  it("offers a column action once two tasks can take it", () => {
    expect(bulkTargets([{ id: 1, state: "ready" }, { id: 2, state: "draft" }, { id: 3, state: "failed" }]))
      .toEqual([{ action: "start", ids: [1, 2] }]);
    expect(bulkTargets([{ id: 1, state: "failed" }, { id: 2, state: "blocked" }])).toEqual([{ action: "retry", ids: [1, 2] }]);
    expect(bulkTargets([{ id: 1, state: "running" }])).toEqual([]);
    expect(bulkTargets([{ id: 1, state: "running" }, { id: 2, state: "reviewing" }])).toEqual([{ action: "pause", ids: [1, 2] }]);
  });
});

describe("board search (ADR-098)", () => {
  const task = { id: 12, title: "Fix login page", developer_agent_id: "claude-01", reviewer_agent_id: "codex-01", state_reason: "", state: "running" } as const;
  it("matches every word against title, id, agents and state", () => {
    expect(matchesQuery(task, "")).toBe(true);
    expect(matchesQuery(task, "LOGIN #12")).toBe(true);
    expect(matchesQuery(task, "codex running")).toBe(true);
    expect(matchesQuery(task, "login docs")).toBe(false);
    expect(matchesQuery({ ...task, priority: 1, metadata_json: { start_at: "2026-12-05T00:00:00Z" } }, "定时 加急")).toBe(true);   // ADR-121
    expect(matchesQuery({ ...task, priority: 3, metadata_json: {} }, "定时")).toBe(false);
  });
});

describe("timeline filter (ADR-103)", () => {
  const evs = ["agent.message", "task.state_changed", "task.auto_retried", "task.note", "run.finished", "approval.requested"].map((event_type) => ({ event_type }));
  it("keeps key steps, automatic actions or notes", () => {
    expect(filterEvents(evs, "all")).toHaveLength(6);
    expect(filterEvents(evs, "key").map((e) => e.event_type)).toEqual(["task.state_changed", "task.auto_retried", "task.note", "run.finished", "approval.requested"]);
    expect(filterEvents(evs, "auto").map((e) => e.event_type)).toEqual(["task.auto_retried"]);
    expect(filterEvents(evs, "notes").map((e) => e.event_type)).toEqual(["task.note"]);
  });
});

describe("resizable panels (ADR-127)", () => {
  it("the command box always has a handle; the button adds one to every panel; saved sizes apply and reset", async () => {
    const original = globalThis.fetch;
    globalThis.fetch = (async (url: string) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      return new Response(JSON.stringify(ROUTES[path] ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    localStorage.setItem("aiops.cc.sizes", JSON.stringify({ "cc-fleet": { w: 500, h: 300 } }));
    localStorage.setItem("aiops.cc.batch", "1");
    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter><AntApp><DashboardPage online /></AntApp></MemoryRouter>
        </QueryClientProvider>,
      );
      await screen.findByTestId("command-center");
      expect(screen.getByTestId("cc-rz-cc-order")).toBeInTheDocument();
      expect(screen.queryByTestId("cc-rz-cc-fleet")).toBeNull();
      const fleet = screen.getByTestId("cc-fleet");
      expect(fleet).toHaveClass("cc-sized-w", "cc-sized-h");
      expect(fleet.style.getPropertyValue("--cc-h")).toBe("300px");
      fireEvent.click(screen.getByTestId("cc-resize-mode"));
      for (const id of ["cc-fleet", "cc-pipeline", "attention", "cc-approvals", "cc-digest", "cc-events", "cc-kpis"]) {
        expect(screen.getByTestId(`cc-rz-${id}`)).toBeInTheDocument();
      }
      fireEvent.doubleClick(screen.getByTestId("cc-rz-cc-fleet"));   // double-click: this panel back to default
      expect(screen.getByTestId("cc-fleet")).not.toHaveClass("cc-sized-h");
      expect(localStorage.getItem("aiops.cc.sizes")).toBeNull();
    } finally {
      globalThis.fetch = original;
      localStorage.removeItem("aiops.cc.sizes");
      localStorage.removeItem("aiops.cc.batch");
    }
  });
});
