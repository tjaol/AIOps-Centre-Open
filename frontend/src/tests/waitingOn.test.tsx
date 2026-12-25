// ADR-197: an approved task that only waits for the local CI agent does not look like it waits for the owner.
import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import type { Task } from "../api/types";
import { attnDetail, fill } from "../components/Attention";
import { goalSteps } from "../components/OutcomeCard";
import { columnOf, dropAction } from "../features/taskActions";
import Board from "../pages/Board";
import DashboardPage, { taskSteps } from "../pages/Dashboard";
import { zh } from "../locales/zh";

const task = (id: number, state: string, waiting_on: Task["waiting_on"] = null) => ({
  id, project_id: 5, state, title: `task ${id}`, priority: 3, review_cycle: 0, max_review_cycles: 3, depends_on: [],
  metadata_json: {}, developer_agent_id: null, reviewer_agent_id: null, state_reason: "", waiting_on,
}) as unknown as Task;
// Dec 12: #28 and #37 approved by the platform, waiting for the local CI agent; #40 really waits for the owner.
const TASKS = [task(28, "awaiting_approval", "local_ci"), task(37, "awaiting_approval", "local_ci"), task(40, "awaiting_approval", "approval")];

const asked: string[] = [];
function mockFetch(routes: (path: string) => unknown) {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string) => {
    const path = String(url).replace("/api/v1", "").split("?")[0];
    asked.push(path);
    return new Response(JSON.stringify(routes(path) ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return () => { globalThis.fetch = original; };
}

describe("waiting_on (ADR-197)", () => {
  it("puts approved tasks under 审核 / CI, the rest of 待审批 stays", () => {
    expect(columnOf(TASKS[0])).toBe("col.review");
    expect(columnOf({ state: "awaiting_approval", waiting_on: "merge" })).toBe("col.review");
    expect(columnOf(TASKS[2])).toBe("col.approval");
    expect(columnOf({ state: "awaiting_approval" })).toBe("col.approval");      // an older server without the field
    expect(columnOf({ state: "awaiting_tool_approval", waiting_on: "approval" })).toBe("col.approval");
    expect(dropAction("awaiting_approval", "col.review", "local_ci")).toBeNull();  // same column, no warning
  });

  it("shows the approval done and local CI as the live step", () => {
    expect(goalSteps(TASKS[0], [], []).map((s) => `${s.key}:${s.status}`).slice(-3))
      .toEqual(["approval:finish", "ci:process", "done:wait"]);
    expect(goalSteps(TASKS[2], [], []).map((s) => `${s.key}:${s.status}`).slice(-2)).toEqual(["approval:process", "done:wait"]);
    const steps = taskSteps(TASKS[0], []);
    expect(steps.slice(-2).map((s) => `${s.key}:${s.status}`)).toEqual(["approval:done", "ci:active"]);
  });

  it("board: only #40 counts as 待审批; #28 and #37 carry 等本机 CI", async () => {
    const restore = mockFetch((path) => path === "/projects" ? [{ id: 5, name: "CI 失败自动诊断卡" }] : path === "/tasks" ? TASKS : []);
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={["/board"]}><AntApp><Board /></AntApp></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("task-28")).toBeInTheDocument();
      expect(within(screen.getByTestId("column-col.approval")).getByTestId("count-col.approval")).toHaveTextContent("1");
      expect(within(screen.getByTestId("column-col.review")).getByTestId("count-col.review")).toHaveTextContent("2");
      expect(within(screen.getByTestId("column-col.review")).getByTestId("task-37")).toBeInTheDocument();
      expect(screen.getByTestId("waiting-28")).toHaveTextContent("等本机 CI");
      expect(screen.getByTestId("waiting-40")).toHaveTextContent("等审批");
    } finally { restore(); }
  });

  it("overview pipeline counts them the same way as the board", async () => {
    const dash = { projects: 1, task_states: { awaiting_approval: 3 }, delivering: 2, pending_approvals: 1, running_runs: 0, failed_runs: 0,
      queued_jobs: 0, agents: [], usage: [], limits_24h: [] };
    // every other endpoint the overview reads is a list (/agents, /approvals …): "{}" there crashed the page
    // whenever that answer came in before the checks below (PR 145's CI run)
    const empty: Record<string, unknown> = { "/dashboard": dash, "/attention": { items: [] }, "/stats/agents": { agents: [] },
      "/events/cursor": { latest_id: 0 }, "/usage/daily": { days: 14, providers: [], rows: [] } };
    const lists = ["/tasks", "/runs", "/projects", "/agents", "/approvals", "/conversations", "/events"];
    const restore = mockFetch((path) => empty[path] ?? (lists.includes(path) ? [] : undefined));
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><DashboardPage online /></AntApp></MemoryRouter></QueryClientProvider>);
      const waiting = await screen.findByTestId("cc-stage-awaiting_approval");
      expect(within(waiting).getByText("1")).toBeInTheDocument();
      expect(within(screen.getByTestId("cc-stage-reviewing")).getByText("2")).toBeInTheDocument();
      // and the page still stands once those answers are in
      await waitFor(() => expect(asked).toContain("/agents"));
      await new Promise((r) => setTimeout(r, 50));
      expect(screen.getByTestId("cc-stage-awaiting_approval")).toBeInTheDocument();
    } finally { restore(); }
  });

  it("the offline alert names the waiting tasks and shows the fix", () => {
    const item = { kind: "ci_agent_offline", severity: "error" as const, runner: "pc-wsl", minutes: 160, queued: 9, queued_minutes: 163,
      tasks: "#28、#37", fix: "在安装目录双击「本机CI.cmd」：它在后台运行（不开窗口），并设成开机自启" };
    expect(fill(zh["attn.ci_agent_offline"], item)).toContain("在等它才能合并的任务：#28、#37");
    expect(attnDetail(item, "zh", (k) => zh[k]).hint).toContain("本机CI.cmd");
  });
});
