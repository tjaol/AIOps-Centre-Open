import { act, fireEvent, render, screen } from "@testing-library/react";
import { App as AntApp } from "antd";
import { useNotifier } from "../features/notifier";
import { savedLevel } from "../features/popup";
import { useWaitingNotice } from "../features/useWaitingNotice";
import type { WaitingItem } from "../features/useWaiting";
import { NotifyBanner } from "../components/NotifyBanner";
import { NotifyGuide } from "../components/NotifyGuide";
import { browserKind, siteSettingsUrl } from "../features/browserKind";
import type { TaskEvent } from "../api/types";
import { zh } from "../locales/zh";

/** ADR-232: a note that needs the owner is always seen: on the page, and as a system pop-up when they are in
 * another program, also when the platform's window is still "visible" next to it. */

const t = (k: keyof typeof zh) => zh[k];
const ev = (event_type: string, payload: Record<string, unknown>): TaskEvent => ({
  event_id: 1, project_id: 1, task_id: 7, run_id: null, seq: 1, provider: null, actor_role: null, event_type, timestamp: null, payload });
const popped: { title: string; options: NotificationOptions & { renotify?: boolean } }[] = [];
let focused = true;
let changed = () => undefined as void;
let feed: (e: TaskEvent) => void = () => undefined;
let choose: (l: "off" | "attention" | "all") => Promise<void> = async () => undefined;
const nav = vi.fn();

class FakeNotification {
  static permission: NotificationPermission = "granted";
  static requestPermission = vi.fn(async () => (FakeNotification.permission = "granted"));
  onclick: (() => void) | null = null;
  constructor(title: string, options: NotificationOptions) { popped.push({ title, options }); }
  close() { /* nothing */ }
}
function Bell() {
  const n = useNotifier(t, () => "登录页", nav); feed = n.handle; choose = n.setLevel;
  return <NotifyGuide open={n.guide} onClose={() => n.setGuide(false)} permission={n.permission} ask={() => void n.setLevel(n.level)} test={() => void n.test()} />;
}
const asked = (id: number, category = "final") => ev("approval.requested", { approval_id: id, category });
const later = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

beforeEach(() => {
  vi.useFakeTimers(); localStorage.clear(); popped.length = 0; focused = true; nav.mockClear();
  FakeNotification.permission = "granted";
  vi.stubGlobal("Notification", FakeNotification);
  FakeNotification.requestPermission.mockClear();
  Object.defineProperty(navigator, "permissions", { configurable: true, value: { query: async () => ({ addEventListener: (_: string, f: () => void) => { changed = f; }, removeEventListener: () => undefined }) } });
  vi.spyOn(document, "hasFocus").mockImplementation(() => focused);
});
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.useRealTimers(); });

describe("task events", () => {
  it("shows an approval on the page without any setting, and a click opens it", async () => {
    FakeNotification.permission = "denied";
    render(<AntApp><Bell /></AntApp>);
    act(() => feed(asked(5)));
    await later(3100);
    fireEvent.click(screen.getByTestId("event-note"));
    expect(nav).toHaveBeenCalledWith("/approvals?focus=5");
    expect(popped).toHaveLength(0);
  });
  it("pops up when another program has the focus, each approval on its own", async () => {
    focused = false;
    render(<AntApp><Bell /></AntApp>);
    act(() => { feed(asked(5, "tool")); feed(asked(6, "tool")); });
    await later(3100);
    expect(popped.map((p) => p.options.tag)).toEqual(["approval.requested:/approvals?focus=5", "approval.requested:/approvals?focus=6"]);
    expect(popped.every((p) => p.options.renotify)).toBe(true);
  });
  it("stays quiet when the platform or an agent decides, and asks when the agent leaves it", async () => {
    focused = false;
    render(<AntApp><Bell /></AntApp>);
    act(() => { feed(asked(5)); feed(ev("approval.auto_approved", { approval_id: 5 })); feed(asked(6)); feed(ev("approval.delegated", { approval_id: 6 })); });
    await later(3100);
    expect(popped).toHaveLength(0);
    act(() => feed(ev("approval.delegate_skipped", { approval_id: 6, category: "final" })));
    await later(3100);
    expect(popped.map((p) => p.title)).toEqual([zh["notify.approval.final"]]);
  });
  it("off means off", async () => {
    localStorage.setItem("aiops.notify", "off"); focused = false;
    render(<AntApp><Bell /></AntApp>);
    act(() => feed(asked(5)));
    await later(3100);
    expect(popped).toHaveLength(0);
    expect(screen.queryByTestId("event-note")).toBeNull();
  });
  it("asks the browser and sends a test when it is switched on", async () => {
    FakeNotification.permission = "default";
    render(<AntApp><Bell /></AntApp>);
    await act(async () => { await choose("attention"); });
    expect(popped.map((p) => p.title)).toEqual([zh["notify.testTitle"]]);
    expect(screen.getByText(zh["notify.testSent"])).toBeInTheDocument();
  });
  it("leads through the browser's block, notices when it is lifted, and goes on to the system", async () => {
    FakeNotification.permission = "denied";
    render(<AntApp><Bell /></AntApp>);
    await act(async () => { await choose("all"); });
    expect(popped).toHaveLength(0);
    expect(screen.getByTestId("guide-denied")).toHaveTextContent(zh["ng.bar"]);
    expect(screen.getByTestId("guide-url")).toHaveTextContent(siteSettingsUrl("chrome"));
    FakeNotification.permission = "granted";
    await act(async () => { changed(); });                                       // the browser reports its switch
    expect(popped.map((p) => p.title)).toEqual([zh["notify.testTitle"]]);        // one test, by itself
    fireEvent.click(screen.getByTestId("guide-missing"));
    expect(screen.getByTestId("guide-system")).toHaveTextContent("Google Chrome");
    fireEvent.click(screen.getByTestId("guide-again"));
    await later(10);
    expect(popped).toHaveLength(2);
  });
  it("asks again after the permission was reset", async () => {
    FakeNotification.permission = "denied";
    render(<AntApp><Bell /></AntApp>);
    await act(async () => { await choose("all"); });
    FakeNotification.permission = "default";
    await act(async () => { changed(); });
    await act(async () => { fireEvent.click(screen.getByTestId("guide-allow")); });
    expect(FakeNotification.requestPermission).toHaveBeenCalled();
    expect(popped).toHaveLength(1);
    expect(screen.getByTestId("guide-test")).toBeInTheDocument();
  });
  it("knows which browser it is talking about", () => {
    const base = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36";
    expect([base, `${base} Edg/146.0.0.0`, "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) CriOS/146 Safari/604.1"].map((ua) => browserKind(ua))).toEqual(["chrome", "edge", "ios"]);
    expect(siteSettingsUrl("edge", "http://localhost:8080")).toBe("edge://settings/content/siteDetails?site=http%3A%2F%2Flocalhost%3A8080");
  });
});

describe("an agent waiting in a chat or terminal", () => {
  const item = (key: string, ageMs: number) => ({ key, kind: "chat", title: "改登录页", url: "/answers/7", since: new Date(Date.now() - ageMs).toISOString() }) as WaitingItem;
  function Wait({ items, path }: { items: WaitingItem[]; path: string }) { useWaitingNotice(items, path, nav, t); return null; }
  it("shows on the overview too when it is new, not for what was waiting already", async () => {
    const { rerender } = render(<AntApp><Wait items={[item("chat-1", 600_000)]} path="/" /></AntApp>);
    await later(100);
    expect(screen.queryByTestId("waiting-note")).toBeNull();
    rerender(<AntApp><Wait items={[item("chat-1", 600_000), item("chat-2", 1000)]} path="/" /></AntApp>);
    await later(100);
    expect(screen.getAllByTestId("waiting-note")).toHaveLength(1);
    expect(popped).toHaveLength(0);
  });
  it("pops up in a visible window that does not have the focus", async () => {
    focused = false;
    render(<AntApp><Wait items={[item("chat-3", 1000)]} path="/answers/7" /></AntApp>);
    await later(100);
    expect(popped.map((p) => p.options.tag)).toEqual(["wait-chat-3"]);
  });
});

describe("the banner", () => {
  it("opens the guide when the browser blocks", () => {
    const guide = vi.fn();
    render(<NotifyBanner level="all" permission="denied" enable={vi.fn()} guide={guide} />);
    fireEvent.click(screen.getByTestId("notify-guide-open"));
    expect(guide).toHaveBeenCalled();
  });
  it("offers to turn pop-ups on, once", () => {
    expect(savedLevel()).toBe("attention");
    const enable = vi.fn();
    const { unmount, rerender } = render(<NotifyBanner level="attention" permission="default" enable={enable} guide={vi.fn()} />);
    fireEvent.click(screen.getByTestId("notify-enable"));
    expect(enable).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /close/i }));
    rerender(<NotifyBanner level="attention" permission="granted" enable={enable} guide={vi.fn()} />);
    expect(screen.queryByTestId("notify-banner")).toBeNull();
    unmount();
    render(<NotifyBanner level="attention" permission="default" enable={enable} guide={vi.fn()} />);
    expect(screen.queryByTestId("notify-enable")).toBeNull();
  });
});
