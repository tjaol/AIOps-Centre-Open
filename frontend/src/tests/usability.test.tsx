// ADR-213: usability pass. The pages speak the reader's language for stored codes, a task shows the way back,
// and the long settings form keeps its save button in view and asks before throwing saved values away.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { StateTag } from "../components/common";
import { EditableSettings, type Editable } from "../components/EditableSettings";
import { reasonText, stateLabel, verdictLabel } from "../features/labels";
import { en } from "../locales/en";
import { zh } from "../locales/zh";
import TaskDetail from "../pages/TaskDetail";

const t = (k: keyof typeof zh) => zh[k] ?? k;

describe("words for stored codes", () => {
  it("every task state has a word in both languages", () => {
    for (const s of ["draft", "ready", "queued", "running", "awaiting_tool_approval", "reviewing", "rework", "awaiting_approval",
                     "completed", "paused", "blocked", "failed", "cancelled"]) {
      expect(zh[`st.${s}` as keyof typeof zh], s).toBeTruthy();
      expect(en[`st.${s}` as keyof typeof en], s).toBeTruthy();
    }
    expect(stateLabel(t, "awaiting_approval")).toBe("待审批");
    expect(verdictLabel(t, "changes_requested")).toBe("要求修改");
  });
  it("a code without a word is shown as it is, never hidden", () => {
    expect(stateLabel(t, "brand_new_state")).toBe("brand_new_state");
    expect(stateLabel(t, null)).toBe("—");
  });
  it("the tag shows the word and keeps the code for hover and tests", () => {
    render(<StateTag state="completed" />);
    const tag = screen.getByText("已完成");
    expect(tag).toHaveAttribute("title", "completed");
    expect(tag).toHaveAttribute("data-state", "completed");
  });
  it("the everyday English reasons read in Chinese; unknown and Chinese ones are untouched; English stays English", () => {
    expect(reasonText("merged into main", "zh")).toBe("已合并进 main");
    expect(reasonText("broken down into 3 tasks", "zh")).toBe("已拆成 3 个任务");
    expect(reasonText("codex-01 requested changes (cycle 2)", "zh")).toBe("codex-01 要求修改（第 2 轮）");
    expect(reasonText("review passed; waiting for human final approval", "zh")).toBe("评审已通过，等最终批准");
    expect(reasonText("provider_limit: claude-01 reported a limit; x", "zh")).toBe("provider_limit: claude-01 reported a limit; x");
    expect(reasonText("CI 已变绿（abc），不用修了", "zh")).toBe("CI 已变绿（abc），不用修了");
    expect(reasonText("merged into main", "en")).toBe("merged into main");
    expect(reasonText(null, "zh")).toBe("");
  });
});

function mockFetch(routes: (path: string, init?: RequestInit) => unknown) {
  const original = globalThis.fetch;
  const calls: { path: string; method: string; body: string }[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const path = String(url).replace("/api/v1", "").split("?")[0];
    calls.push({ path, method: init?.method ?? "GET", body: String(init?.body ?? "") });
    const body = routes(path, init);
    return new Response(JSON.stringify(body ?? { detail: "not found" }), { status: body === undefined ? 404 : 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return { calls, restore: () => { globalThis.fetch = original; } };
}

describe("task page", () => {
  it("shows the way back (board > project > goal) and the project's name, state and reason in Chinese", async () => {
    const task = { id: 9, project_id: 6, state: "completed", title: "写测试", description: "", priority: 3, review_cycle: 1, max_review_cycles: 3,
      depends_on: [], acceptance_criteria: [], metadata_json: { parent_goal_id: 4 }, developer_agent_id: "claude-01", reviewer_agent_id: "codex-01",
      state_reason: "merged into main", version: 1, updated_at: "2026-12-15T10:00:00Z", waiting_on: null };
    const f = mockFetch((path) => path === "/tasks/9" ? task : path === "/projects" ? [{ id: 6, name: "文件名冲突合并助手" }]
      : path === "/tasks/9/chain" ? { depends_on: [], dependents: [] } : path === "/tasks/9/usage" ? { tokens: 0, token_budget: 0, token_budget_source: "default", cost_usd: 0, cost_budget_usd: 0, cost_budget_usd_source: "default" }
      : /^\/tasks\/9\/(runs|events)$|^\/reviews$|^\/approvals$|^\/agents$/.test(path) ? [] : undefined);
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={["/tasks/9"]}><AntApp>
        <Routes><Route path="/tasks/:id" element={<TaskDetail />} /></Routes></AntApp></MemoryRouter></QueryClientProvider>);
      const crumbs = await screen.findByTestId("task-crumbs");
      await waitFor(() => expect(crumbs).toHaveTextContent("文件名冲突合并助手"));
      expect(crumbs).toHaveTextContent("任务看板");
      expect(crumbs.querySelector('a[href="/board?project=6"]')).not.toBeNull();
      expect(crumbs.querySelector('a[href="/tasks/4"]')).not.toBeNull();
      expect(screen.getByTestId("task-project")).toHaveTextContent("文件名冲突合并助手");   // was "#6"
      expect(screen.getByText("已合并进 main")).toHaveAttribute("title", "merged into main");
      expect(document.querySelector("[data-state=completed]")).toHaveTextContent("已完成");
    } finally { f.restore(); }
  });
});

describe("settings form", () => {
  const v = <T,>(value: T) => ({ value, default: value, source: "saved" as const, updated_at: null, updated_by: null });
  const data = { log_retention_days: v(30), agent_network_allowlist: v(["github.com"]), project_max_active_runs: v(4),
    global_max_active_runs: v(6), task_token_budget: v(0), task_cost_budget_usd: v(300), task_auto_retries: v(3) } as unknown as Editable;
  const show = () => render(<QueryClientProvider client={new QueryClient()}><AntApp><EditableSettings data={data} readOnly={false} /></AntApp></QueryClientProvider>);

  it("marks unsaved changes, keeps the save row in view, and can put the fields back", async () => {
    const f = mockFetch(() => ({}));
    try {
      show();
      const bar = screen.getByTestId("settings-savebar");
      expect(bar.className).not.toContain("dirty");
      expect(screen.queryByTestId("settings-unsaved")).toBeNull();
      const days = screen.getByDisplayValue("30");
      fireEvent.change(days, { target: { value: "45" } });
      await waitFor(() => expect(screen.getByTestId("settings-unsaved")).toBeInTheDocument());
      expect(bar.className).toContain("dirty");                        // navbar.css keeps .aiops-savebar.dirty sticky
      fireEvent.click(screen.getByTestId("settings-discard"));
      await waitFor(() => expect(screen.queryByTestId("settings-unsaved")).toBeNull());
      expect(screen.getByDisplayValue("30")).toBeInTheDocument();
      expect(f.calls.filter((c) => c.method === "PATCH")).toHaveLength(0);
    } finally { f.restore(); }
  });
  it("asks before putting every setting back to its default", async () => {
    const f = mockFetch(() => ({}));
    try {
      show();
      fireEvent.click(screen.getByTestId("settings-reset"));
      expect(f.calls.filter((c) => c.method === "PATCH")).toHaveLength(0);   // one click no longer wipes the saved values
      expect(await screen.findByText(zh["ux.resetConfirm"])).toBeInTheDocument();
      fireEvent.click(document.querySelector(".ant-popconfirm .ant-btn-primary, .ant-popover .ant-btn-primary") as HTMLElement);
      await waitFor(() => expect(f.calls.filter((c) => c.method === "PATCH")).toHaveLength(1));
      expect(JSON.parse(f.calls.find((c) => c.method === "PATCH")!.body).log_retention_days).toBeNull();
    } finally { f.restore(); }
  });
});
