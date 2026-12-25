// ADR-193: the overview's 失败 / 阻塞 matches the board, and pages re-read on changes that write no task event.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import Board from "../pages/Board";
import DashboardPage from "../pages/Dashboard";

const task = (id: number, project_id: number, state: string) => ({
  id, project_id, state, title: `task ${id}`, priority: 3, review_cycle: 0, max_review_cycles: 3, depends_on: [],
  metadata_json: {}, developer_agent_id: null, reviewer_agent_id: null, state_reason: "",
});
const TASKS = [task(12, 1, "completed"), task(20, 1, "cancelled"), task(37, 6, "blocked"), task(28, 5, "blocked")];
const PROJECTS = [{ id: 1, name: "工作疏忽预警工具设计" }, { id: 5, name: "CI 失败自动诊断卡" }, { id: 6, name: "文件名冲突合并助手" }];

function mockFetch(routes: (path: string, query: string) => unknown) {
  const original = globalThis.fetch;
  const calls: string[] = [];
  globalThis.fetch = (async (url: string) => {
    const [path, query = ""] = String(url).replace("/api/v1", "").split("?");
    calls.push(`${path}?${query}`);
    return new Response(JSON.stringify(routes(path, query) ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return { calls, restore: () => { globalThis.fetch = original; } };
}

describe("board opens on 全部项目 (ADR-193)", () => {
  it("shows the problem tasks of every project and counts 需处理 like the overview", async () => {
    const f = mockFetch((path, query) => path === "/projects" ? PROJECTS
      : path === "/tasks" ? (query.includes("project_id=1") ? TASKS.filter((x) => x.project_id === 1) : TASKS) : []);
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={["/board"]}><AntApp><Board /></AntApp></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("task-37")).toBeInTheDocument();
      const problems = screen.getByTestId("column-col.problem");
      expect(within(problems).getByTestId("count-col.problem")).toHaveTextContent("2");      // blocked #37 + #28, as on the overview
      expect(within(problems).getByTestId("count-cancelled")).toHaveTextContent("已取消 1");  // listed, counted apart
      expect(screen.getByTestId("project-of-37")).toHaveTextContent("文件名冲突合并助手");
      // ADR-213: under 全部项目 the button is not greyed out any more: it asks which project, then opens the form.
      expect(screen.getByTestId("board-new-task")).toBeEnabled();
      fireEvent.click(screen.getByTestId("board-new-task"));
      fireEvent.click(await screen.findByTestId("new-task-in-6"));
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
      expect(f.calls).toContain("/tasks?project_id=6");                                       // the form reads that project's tasks
      expect(f.calls).toContain("/tasks?");
    } finally { f.restore(); }
  });
  it("a chosen project still shows only that project", async () => {
    const f = mockFetch((path, query) => path === "/projects" ? PROJECTS
      : path === "/tasks" ? (query.includes("project_id=1") ? TASKS.filter((x) => x.project_id === 1) : TASKS) : []);
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={["/board?project=1"]}><AntApp><Board /></AntApp></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("task-12")).toBeInTheDocument();
      expect(screen.queryByTestId("task-37")).toBeNull();
      expect(screen.getByTestId("count-col.problem")).toHaveTextContent("0");
      expect(screen.queryByTestId("project-of-12")).toBeNull();
    } finally { f.restore(); }
  });
});

describe("overview 失败 / 阻塞 tile (ADR-193)", () => {
  const DASH = { projects: 5, task_states: { blocked: 2, completed: 23 }, pending_approvals: 0, running_runs: 0, failed_runs: 30,
    failed_runs_7d: 22, queued_jobs: 0, agents: [], usage: [], limits_24h: [],
    problem_projects: [{ project_id: 5, name: "CI 失败自动诊断卡", failed: 0, blocked: 1 }, { project_id: 6, name: "文件名冲突合并助手", failed: 0, blocked: 1 }] };
  it("names the projects the problems are in", async () => {
    const f = mockFetch((path) => path === "/dashboard" ? DASH : path === "/tasks" || path === "/runs" || path === "/projects" ? [] : undefined);
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><DashboardPage online /></AntApp></MemoryRouter></QueryClientProvider>);
      await act(async () => { await new Promise((r) => setTimeout(r, 150)); });   // every panel has its answer, as on a slow machine
      const tile = (await screen.findAllByTestId("cc-kpi")).find((el) => el.textContent?.includes("失败 / 阻塞"))!;
      expect(tile).toHaveTextContent("2");
      expect(tile).toHaveTextContent("在 CI 失败自动诊断卡 1、文件名冲突合并助手 1");
      expect(tile).not.toHaveTextContent("近 7 天失败 Run");
      expect(tile.getAttribute("href")).toBe("/board");
    } finally { f.restore(); }
  });
  it("opens the board on the one project when there is only one", async () => {
    const one = { ...DASH, task_states: { blocked: 1 }, problem_projects: [DASH.problem_projects[1]] };
    const f = mockFetch((path) => path === "/dashboard" ? one : path === "/tasks" || path === "/runs" || path === "/projects" ? [] : undefined);
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><DashboardPage online /></AntApp></MemoryRouter></QueryClientProvider>);
      await act(async () => { await new Promise((r) => setTimeout(r, 150)); });   // every panel has its answer, as on a slow machine
      const tile = (await screen.findAllByTestId("cc-kpi")).find((el) => el.textContent?.includes("失败 / 阻塞"))!;
      expect(tile.getAttribute("href")).toBe("/board?project=6");
    } finally { f.restore(); }
  });
});

describe("live refresh (ADR-193)", () => {
  it("re-reads pages on data.changed and polls while the socket is down", async () => {
    vi.useFakeTimers();
    const sockets: { onmessage?: (m: { data: string }) => void; onclose?: () => void; onopen?: () => void; send: () => void; close: () => void }[] = [];
    const OriginalWS = globalThis.WebSocket;
    globalThis.WebSocket = class { onmessage?: (m: { data: string }) => void; onclose?: () => void; onopen?: () => void;
      constructor() { sockets.push(this); } send() {} close() {} } as unknown as typeof WebSocket;
    const f = mockFetch((path) => path === "/events/cursor" ? { latest_id: 5 } : {});
    const { useLiveEvents } = await import("../features/useLiveEvents");
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    function Probe() { useLiveEvents(); return null; }
    try {
      render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(10); });
      expect(sockets).toHaveLength(1);
      act(() => sockets[0].onopen?.());
      spy.mockClear();
      act(() => sockets[0].onmessage?.({ data: JSON.stringify({ event_id: 5, event_type: "data.changed" }) }));
      await act(async () => { await vi.advanceTimersByTimeAsync(400); });
      expect(spy).toHaveBeenCalledTimes(2);                    // ADR-229: the page, and the slow sums on their own
      spy.mockClear();
      act(() => sockets[0].onclose?.());                       // offline: re-read every 15 s until it is back
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(spy).toHaveBeenCalled();
    } finally { f.restore(); globalThis.WebSocket = OriginalWS; vi.useRealTimers(); }
  });
});
