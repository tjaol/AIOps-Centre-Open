import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { MissedBanner } from "../components/MissedBanner";
import { MISSED_KEY, looked, openNotes, placeOf, keepDone, SHOWN_MS, useLooked } from "../features/missed";
import { useNotifier } from "../features/notifier";
import type { Approval, TaskEvent } from "../api/types";
import { zh } from "../locales/zh";

/** ADR-259: a pop-up nobody looked at stays at the top of the overview until it is opened, put away or dealt with. */

const t = (k: keyof typeof zh) => zh[k];
const ago = (ms: number) => new Date(Date.now() - ms).toISOString();
const approval = (id: number, at: string, more = {}) => ({ id, task_id: id + 100, category: "final", task_title: `任务${id}`, created_at: at, status: "pending", target_hash: "h", snapshot: {}, ...more }) as unknown as Approval;
let approvals: Approval[] = [], waiting: unknown[] = [], attention: unknown[] = [];
let feed: (e: TaskEvent) => void = () => undefined;
const original = globalThis.fetch;

function Page() {
  const l = useLocation(), nav = useNavigate();
  useLooked(l.pathname, l.search);
  feed = useNotifier(t, () => "登录页", nav).handle;
  return <><output data-testid="where">{l.pathname + l.search}</output><button onClick={() => nav("/")}>home</button>
    <Routes><Route path="/" element={<MissedBanner />} /><Route path="*" element={null} /></Routes></>;
}
const tick = (ms = 50) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
async function open(at = "/") {
  const view = render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[at]}><AntApp><Page /></AntApp></MemoryRouter></QueryClientProvider>);
  await tick(); await tick();
  return view;
}
const rows = () => screen.queryAllByTestId("missed-item").map((r) => r.textContent ?? "");

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse("2026-12-23T12:00:00Z") });
  localStorage.clear(); approvals = []; waiting = []; attention = [];
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
  globalThis.fetch = (async (url: string) => {
    const body = String(url).includes("/approvals") ? approvals : String(url).includes("/waiting") ? waiting : { items: attention };
    return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
});
afterEach(() => { globalThis.fetch = original; vi.restoreAllMocks(); vi.useRealTimers(); });

it("keeps what was missed at the top, newest first, also what came while no page was open", async () => {
  approvals = [approval(5, ago(3_600_000))];
  waiting = [{ key: "chat-1-r", kind: "chat", title: "改登录页", url: "/answers/7", since: ago(60_000) }];
  attention = [{ kind: "task_failed", severity: "error", task_id: 9, title: "导出", headline: "测试没过", stopped_at: ago(120_000) },
    { kind: "task_failed", severity: "error", task_id: 10, title: "很久以前", stopped_at: ago(3 * 86_400_000) }, { kind: "overdue", severity: "warning", task_id: 11, since: ago(90_000) }];
  await open();
  expect(screen.getByTestId("missed-banner")).toHaveTextContent("你有 3 条提醒还没看");
  expect(rows()).toEqual([expect.stringContaining("改登录页"), expect.stringContaining("#9 导出 — 测试没过"), expect.stringContaining("#105 任务5")]);
});

it("opens the very thing on a click and is then seen; the others stay", async () => {
  approvals = [approval(5, ago(60_000)), approval(6, ago(50_000))];
  await open();
  fireEvent.click(within(screen.getAllByTestId("missed-item")[0]).getByRole("link"));
  expect(screen.getByTestId("where")).toHaveTextContent("/approvals?focus=6");
  await tick();
  fireEvent.click(screen.getByText("home"));
  await tick();
  expect(rows()).toEqual([expect.stringContaining("#105")]);
});

it("the whole inbox shows every approval and step, so opening it is seeing them", async () => {
  approvals = [approval(5, ago(60_000)), approval(6, ago(50_000))];
  await open("/approvals");
  fireEvent.click(screen.getByText("home"));
  await tick();
  expect(screen.queryByTestId("missed-banner")).toBeNull();
});

it("can be put away one by one or all at once, folds after three, and a new failure of the same task counts again", async () => {
  approvals = [1, 2, 3, 4].map((i) => approval(i, ago(60_000 + i)));
  attention = [{ kind: "task_blocked", severity: "warning", task_id: 9, title: "导出", stopped_at: ago(30_000) }];
  const { unmount } = await open();
  expect(rows()).toHaveLength(3);
  fireEvent.click(screen.getByTestId("missed-more"));
  expect(rows()).toHaveLength(5);
  fireEvent.click(screen.getAllByTestId("missed-close")[0]);
  expect(rows()).toHaveLength(4);
  fireEvent.click(screen.getByTestId("missed-close-all"));
  expect(screen.queryByTestId("missed-banner")).toBeNull();
  unmount();
  attention = [{ kind: "task_failed", severity: "error", task_id: 9, title: "导出", stopped_at: new Date(Date.now() + 1000).toISOString() }];
  await tick(SHOWN_MS + 2000);
  await open();
  expect(rows()).toEqual([expect.stringContaining("#9 导出")]);
});

it("waits until the pop-up is gone, and a task merged is kept when everything pops up", async () => {
  localStorage.setItem("aiops.notify", "all");
  await open();
  act(() => feed({ event_id: 1, project_id: 1, task_id: 7, run_id: null, seq: 1, provider: null, actor_role: null, event_type: "task.state_changed", timestamp: null, payload: { to: "completed" } }));
  await tick();
  expect(screen.getByTestId("event-note")).toBeInTheDocument();
  expect(screen.queryByTestId("missed-banner")).toBeNull();
  await tick(SHOWN_MS + 100);
  expect(rows()).toEqual([expect.stringContaining("#7 登录页")]);
});

it("a click anywhere on the pop-up opens it, and it does not come back as missed", async () => {
  await open();
  act(() => feed({ event_id: 1, project_id: 1, task_id: 105, run_id: null, seq: 1, provider: null, actor_role: null, event_type: "approval.requested", timestamp: null, payload: { approval_id: 5, category: "final" } }));
  await tick(3100);
  fireEvent.click(document.querySelector(".note-toast .ant-message-notice-content")!);
  expect(screen.getByTestId("where")).toHaveTextContent("/approvals?focus=5");
});

it("off means no banner; settings and broken storage do no harm", async () => {
  approvals = [approval(5, ago(60_000))];
  localStorage.setItem("aiops.notify", "off");
  const { unmount } = await open();
  expect(screen.queryByTestId("missed-banner")).toBeNull();
  unmount();
  localStorage.setItem("aiops.notify", "attention"); localStorage.setItem(MISSED_KEY, "{oops");
  await open();
  expect(rows()).toHaveLength(1);
});

it("leaves out what an agent decides, and names a task blocked by its own approval once", () => {
  const notes = openNotes({ approvals: [approval(5, ago(1), { delegated: true }), approval(6, ago(1), { category: "escalation" })], waiting: [],
    attention: [{ kind: "task_blocked", severity: "warning", task_id: 106, title: "x", stopped_at: ago(1) }] }, t);
  expect(notes.map((n) => n.key)).toEqual(["approval:6"]);
  expect(placeOf("/approvals", "?focus=6&x=1")).toBe("/approvals?focus=6");
  expect(placeOf("/tasks/9", "?tab=log")).toBe("/tasks/9");
});

it("forgets a done note once its page was opened", () => {
  keepDone({ kind: "done", title: "回答写好了", body: "x", url: "/answers/3" });
  expect(localStorage.getItem(MISSED_KEY)).toContain("/answers/3\",\"at");
  looked(["/answers/3"]);
  expect(JSON.parse(localStorage.getItem(MISSED_KEY)!).done).toEqual([]);
});
