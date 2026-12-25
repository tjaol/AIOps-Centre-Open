import { useState } from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import AnswersPage from "../pages/Answers";
import Approvals from "../pages/Approvals";
import Board, { DONE_SHOWN } from "../pages/Board";
import DashboardPage from "../pages/Dashboard";
import { chatPath, chatRoute } from "../components/Chat";
import { matchPlaces, QuickFind, recentFinds, useFindKey } from "../components/QuickFind";
import { day, dayTime, hhmm, hhmmss } from "../features/time";
import { zh } from "../locales/zh";

/** ADR-225 / 227 / 228: one place for what waits for the owner, a link for every conversation, the chat's box on
 * the overview, a board that shows recent work, 24-hour times. */

const WB = { conversation_id: 0, active: false, timeline: [], tasks: [], terminals: [], changes: [], sources: { topics: [], read: [], videos: [] } };
const now = new Date().toISOString();
const later = new Date(Date.now() + 600_000).toISOString();
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const conv = (id: number, title: string) => ({ id, project_id: 1, title, kind: "chat", mode: "accept_edits", developer_agent_id: "claude-01", reviewer_agent_id: null,
  developer_name: "Claude A", reviewer_name: "", created_at: now, updated_at: now, thinking: false, archived: false, last: "", tasks: [],
  messages: [{ id: id * 10, author: "owner", agent_id: null, agent_name: "", role: "", kind: "ask", text: `说的是${title}`, data: {}, task_id: null, status: "done", created_at: now, updated_at: now }] });
const ASK = { key: "chat-71", kind: "chat", title: "改登录页", url: "/answers/7", message_id: 71, conversation_id: 7, terminal_id: null, agent_id: "claude-01",
  since: now, until: later, command: null, reason: null, ask: { request_id: "r1", tool: "Bash", input: { command: "npm install left-pad" }, until: later } };
const TERM = { key: "terminal-9", kind: "terminal", title: "3090", url: "/terminals/4", message_id: 9, conversation_id: null, terminal_id: 4, agent_id: "claude-01",
  since: now, until: null, command: "rm -rf build", reason: "会删除文件", ask: null };
const APPROVAL = { id: 5, task_id: 9, category: "final", task_title: "Ship docs", created_at: now, status: "pending", target_hash: "h", snapshot: {} };
const DASH = { projects: 1, task_states: { completed: 1 }, running_runs: 0, queued_jobs: 0, pending_approvals: 1, failed_runs: 0, failed_runs_7d: 0, agents: [], usage: [], limits_24h: [] };

type Route = (path: string, query: string, init?: RequestInit) => Response | unknown;
function serve(route: Route) {
  const original = globalThis.fetch;
  const posts: { path: string; body: Record<string, unknown> }[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const [path, query = ""] = String(url).replace("/api/v1", "").split("?");
    if (init?.method === "POST") posts.push({ path, body: init.body ? JSON.parse(String(init.body)) : {} });
    const out = route(path, query, init);
    return out instanceof Response ? out : json(out ?? []);
  }) as typeof fetch;
  return { posts, restore: () => { globalThis.fetch = original; } };
}
function Where() { const l = useLocation(); return <output data-testid="where">{l.pathname + l.search}</output>; }
const open = (at: string, el: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[at]}><AntApp>
    <Where /><Routes>
      <Route path="/answers/:id?" element={<AnswersPage />} />
      <Route path="*" element={el} />
    </Routes></AntApp></MemoryRouter></QueryClientProvider>);

const narrow = window.matchMedia;
beforeEach(() => { localStorage.clear(); window.matchMedia = ((q: string) => ({ ...narrow(q), matches: q.includes("min-width") })) as typeof window.matchMedia; });
afterEach(() => { window.matchMedia = narrow; });

describe("every conversation has a link (ADR-225)", () => {
  const all = new Map([[7, conv(7, "登录页")], [8, conv(8, "导出")], [3, conv(3, "很久以前的")]]);
  const chats: Route = (path) => {
    const one = path.match(/^\/conversations\/(\d+)$/);
    if (one) return all.get(Number(one[1])) ?? json({ detail: "not found" }, 404);
    if (path.endsWith("/diff")) return { files: [] };
    if (path.endsWith("/workbench")) return WB;
    return path === "/conversations" ? [all.get(8), all.get(7)] : path === "/projects" ? [{ id: 1, name: "Demo" }] : [];
  };
  it("reads the id from the address", () => {
    expect(chatPath(12)).toBe("/answers/12");
    expect([chatRoute("/answers/12"), chatRoute("/answers/new"), chatRoute("/answers"), chatRoute("/answers/x"), chatRoute("/")]).toEqual([12, "new", null, null, null]);
  });
  it("opens the linked one, also when it is too old for the list, and the address follows the clicks", async () => {
    const f = serve(chats);
    try {
      open("/answers/3", null);
      expect(await screen.findByTestId("chat-title")).toHaveTextContent("很久以前的");
      fireEvent.click(await screen.findByTestId("chat-conv-7"));
      await waitFor(() => expect(screen.getByTestId("chat-title")).toHaveTextContent("登录页"));
      expect(screen.getByTestId("where")).toHaveTextContent("/answers/7");
      fireEvent.click(screen.getByTestId("chat-new"));
      expect(screen.getByTestId("where")).toHaveTextContent("/answers/new");
      expect(screen.getByTestId("chat-hello")).toBeInTheDocument();
    } finally { f.restore(); }
  });
  it("opens the last one at /answers, and says so when a link is dead", async () => {
    localStorage.setItem("aiops.ask.active", "7");
    const f = serve(chats);
    try {
      const { unmount } = open("/answers", null);
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/answers/7"));
      unmount();
      open("/answers/404", null);
      expect(await screen.findByText(/对话 #404 已经不在了/)).toBeInTheDocument();
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/answers/8"));   // the newest one
    } finally { f.restore(); }
  });
});

describe("the overview (ADR-225 / 228)", () => {
  const overview = (waiting: unknown[], approvals: unknown[]): Route => (path, _q, init) =>
    path === "/dashboard" ? DASH : path === "/waiting" ? waiting : path === "/approvals" ? approvals
      : path === "/attention" ? { items: [] } : path === "/events/cursor" ? { latest_id: 0 } : path === "/projects" ? [{ id: 1, name: "Demo" }]
      : path === "/agents" ? [{ id: "claude-01", display_name: "Claude A", enabled: true, capabilities: ["develop"] }]
      : path === "/conversations" && init?.method === "POST" ? conv(55, "新的") : path === "/conversations/55" ? conv(55, "新的")
      : path.endsWith("/workbench") ? WB : path.endsWith("/diff") ? { files: [] }
      : path === "/usage/daily" ? { days: 14, providers: [], rows: [] } : path.startsWith("/reports") || path.startsWith("/learning") || path.startsWith("/stats") ? {} : [];
  it("sends with Enter from the chat's box and opens the conversation", async () => {
    const f = serve(overview([], []));
    try {
      open("/", <DashboardPage online />);
      const box = within(await screen.findByTestId("chat-box"));
      expect(screen.queryByTestId("cc-order")).toBeNull();                       // the order form waits behind its button
      fireEvent.click(box.getByTestId("cc-batch"));
      expect(screen.getByTestId("cc-order")).toBeInTheDocument();
      fireEvent.click(box.getByTestId("cc-batch"));
      expect(screen.queryByTestId("cc-order")).toBeNull();
      const input = box.getByTestId("chat-input");
      fireEvent.change(input, { target: { value: "/" } });
      expect(within(box.getByTestId("chat-slash")).queryByText("/审核")).toBeNull();   // needs a conversation
      expect(within(box.getByTestId("chat-slash")).getByText("/并行")).toBeInTheDocument();
      await waitFor(() => expect(box.getByTestId("chat-project")).toHaveTextContent("Demo"));
      fireEvent.change(input, { target: { value: "登录页加记住我" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/answers/55"));
      expect(f.posts.find((p) => p.path === "/conversations")?.body).toMatchObject({ project_id: 1, text: "登录页加记住我" });
      expect(localStorage.getItem("aiops.chat.draft.top")).toBe("");
    } finally { f.restore(); }
  });
  it("puts chat steps, commands and approvals in one list with one number, answered in place", async () => {
    const f = serve(overview([ASK, TERM], [APPROVAL]));
    try {
      open("/", <DashboardPage online />);
      const panel = within(await screen.findByTestId("cc-approvals"));
      expect(await panel.findByTestId("waiting-chat-71")).toHaveTextContent("npm install left-pad");
      expect(panel.getByTestId("cc-approval-5")).toHaveTextContent("最终交付");
      const tile = screen.getAllByTestId("cc-kpi").find((x) => x.getAttribute("href") === "/approvals")!;
      expect(tile).toHaveTextContent("3");
      fireEvent.click(within(panel.getByTestId("waiting-terminal-9")).getByTestId("waiting-deny"));
      await waitFor(() => expect(f.posts.some((p) => p.path === "/terminals/4/steps/9/deny")).toBe(true));
    } finally { f.restore(); }
  });
  it("folds the panels that have nothing to show", async () => {
    const f = serve(overview([], []));
    try {
      open("/", <DashboardPage online />);
      await waitFor(() => expect(screen.getByTestId("cc-approvals")).toHaveClass("cc-quiet"));
      expect(screen.getByTestId("cc-approvals")).toHaveTextContent(zh["wait.none"]);
      for (const id of ["cc-flow", "cc-runs", "attention"]) await waitFor(() => expect(screen.getByTestId(id)).toHaveClass("cc-quiet"));
    } finally { f.restore(); }
  });
});

describe("approvals inbox (ADR-225)", () => {
  it("lists the chat steps on top and says when a pushed one is already decided", async () => {
    const f = serve((path) => path === "/waiting" ? [ASK] : path === "/approvals" ? [] : path === "/me" ? { role: "admin", user: null } : []);
    try {
      open("/approvals?focus=5", <Approvals />);
      expect(await screen.findByTestId("waiting-chat-71")).toBeInTheDocument();
      expect(await screen.findByTestId("approval-gone")).toHaveTextContent("已经处理过了");
    } finally { f.restore(); }
  });
});

describe("board (ADR-227)", () => {
  const task = (id: number, state: string) => ({ id, project_id: 1, state, title: `task ${id}`, priority: 3, review_cycle: 0, max_review_cycles: 3, depends_on: [],
    metadata_json: {}, developer_agent_id: null, reviewer_agent_id: null, state_reason: "", updated_at: new Date(2026, 11, 1, 0, id).toISOString() });
  const TASKS = [...Array.from({ length: 12 }, (_, i) => task(i + 1, "completed")), task(20, "running")];
  const route: Route = (path) => path === "/projects" ? [{ id: 1, name: "Demo" }] : path === "/tasks" ? TASKS : [];
  it("shows the newest finished tasks and the older ones on request", async () => {
    const f = serve(route);
    try {
      open("/board", <Board />);
      const done = within(await screen.findByTestId("column-col.done"));
      expect(await done.findByTestId("task-12")).toBeInTheDocument();
      expect(done.getByTestId("count-col.done")).toHaveTextContent("12");        // the number still counts them all
      expect(done.getAllByTestId(/^task-\d+$/)).toHaveLength(DONE_SHOWN);
      expect(done.queryByTestId("task-1")).toBeNull();
      fireEvent.click(done.getByTestId("board-more-done"));
      expect(done.getByTestId("task-1")).toBeInTheDocument();
    } finally { f.restore(); }
  });
  it("finds an old one by searching, and shows one column at a time on a phone (ADR-230)", async () => {
    window.matchMedia = narrow;
    const f = serve(route);
    try {
      open("/board?q=%231", <Board />);
      expect(await screen.findByTestId("task-1")).toBeInTheDocument();
      expect(screen.getByTestId("tab-col.done")).toHaveAttribute("aria-selected", "true");   // the search's hit is in view
      expect(screen.getByTestId("column-col.done")).not.toHaveClass("aiops-col-off");
      expect(screen.getByTestId("tab-col.problem")).toHaveTextContent("0");
      expect(screen.getByTestId("column-col.problem")).toHaveClass("aiops-col-off");
      fireEvent.click(screen.getByTestId("tab-col.problem"));                                // nothing found there: stays on the hit
      expect(screen.getByTestId("column-col.done")).not.toHaveClass("aiops-col-off");
    } finally { f.restore(); }
  });
});

describe("Ctrl+K finds everything (ADR-226)", () => {
  const PLACES = [{ url: "/board", label: "任务看板" }, { url: "/machines", label: "算力", words: "3090 mac" }, { url: "/settings", label: "设置" }];
  const HITS = [{ kind: "chat", id: 7, title: "日志怎么看", detail: "先看 worker 的输出", url: "/answers/7", state: "" },
                { kind: "task", id: 12, title: "#12 登录页", detail: "Demo", url: "/tasks/12", state: "running" }];
  function Host() {
    const [on, setOn] = useState(false);
    useFindKey(() => setOn(true));
    return <><div className="xterm"><button type="button">shell</button></div><QuickFind open={on} onClose={() => setOn(false)} places={PLACES} /></>;
  }
  it("matches pages by every word", () => {
    expect(matchPlaces(PLACES, "3090").map((p) => p.url)).toEqual(["/machines"]);
    expect(matchPlaces(PLACES, "")).toHaveLength(3);
    expect(matchPlaces(PLACES, "任务 设置")).toEqual([]);
  });
  it("opens with the keys, leaves the terminal its own Ctrl+K, moves with the arrows and remembers what was opened", async () => {
    const f = serve((path, query) => path === "/search" ? (decodeURIComponent(query) === "q=登录" ? HITS : []) : []);
    try {
      open("/", <Host />);
      fireEvent.keyDown(screen.getByText("shell"), { key: "k", ctrlKey: true });
      expect(screen.queryByTestId("find")).toBeNull();
      fireEvent.keyDown(document.body, { key: "k", ctrlKey: true });
      const input = await screen.findByTestId("find-input");
      expect(screen.getByTestId("find-page-/board")).toHaveAttribute("aria-selected", "true");     // pages while nothing is typed
      fireEvent.change(input, { target: { value: "登录" } });
      expect(await screen.findByTestId("find-task-/tasks/12")).toHaveTextContent("执行中");           // a word, not the code
      expect(screen.getByTestId("find-task-/tasks/12")).toHaveAttribute("aria-selected", "true");  // tasks first
      fireEvent.keyDown(input, { key: "ArrowDown" });
      expect(screen.getByTestId("find-chat-/answers/7")).toHaveAttribute("aria-selected", "true");
      fireEvent.keyDown(input, { key: "ArrowUp" });
      fireEvent.keyDown(input, { key: "Enter" });
      expect(screen.getByTestId("where")).toHaveTextContent("/tasks/12");
      expect(recentFinds().map((r) => r.url)).toEqual(["/tasks/12"]);
    } finally { f.restore(); }
  });
  it("opens the first hit when Enter came before the answer, and says when there is nothing", async () => {
    const f = serve((path, query) => path === "/search" ? (decodeURIComponent(query) === "q=登录" ? HITS : []) : []);
    try {
      open("/", <Host />);
      fireEvent.keyDown(document.body, { key: "k", metaKey: true });
      const input = await screen.findByTestId("find-input");
      fireEvent.change(input, { target: { value: "没有的" } });
      await waitFor(() => expect(screen.getByTestId("find-none")).toHaveTextContent("没有找到“没有的”"));
      fireEvent.change(input, { target: { value: "登录" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/tasks/12"));
    } finally { f.restore(); }
  });
});

describe("times are 24-hour (ADR-227)", () => {
  it("in every form", () => {
    const at = new Date(new Date().getFullYear(), 11, 21, 20, 4, 5);
    expect([hhmm(at), hhmmss(at), day(at), dayTime(at)]).toEqual(["20:04", "20:04:05", "12-21", "12-21 20:04"]);
    expect(dayTime(new Date(2024, 0, 2, 9, 5))).toBe("2024-01-02 09:05");
  });
});
