import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { IdleSleepCard } from "../components/IdleSleep";
import { isAsleep, isQuiet, setAsleep, setRest, TELL_EVERY_MS, usePresence, useQuietPolling } from "../features/idle";
import { useLiveEvents } from "../features/useLiveEvents";
import { useWaiting } from "../features/useWaiting";

/** ADR-254: an open page rests while the platform sleeps, and the first movement wakes both. */

function serve(calls: string[], status = 200) {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    calls.push(`${init?.method ?? "GET"} ${String(url)} ${init?.body ?? ""}`.trim());
    return new Response("{}", { status });
  }) as typeof fetch;
  return () => { globalThis.fetch = original; };
}
const wrap = (el: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><AntApp>{el}</AntApp></QueryClientProvider>);
const value = (v: string) => ({ value: v, default: "standard", source: "env" as const, updated_at: null, updated_by: null });

describe("sleep when idle", () => {
  afterEach(() => { act(() => setAsleep(false)); vi.useRealTimers(); });

  it("stops the page's polling while asleep and starts it again", async () => {
    vi.useFakeTimers();
    let reads = 0;
    function Poller() { useQuery({ queryKey: ["x"], queryFn: () => ++reads, refetchInterval: 1000 }); return null; }
    wrap(<Poller />);
    await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });
    expect(reads).toBeGreaterThanOrEqual(3);
    act(() => setAsleep(true));
    const before = reads;
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(reads).toBe(before);
    await act(async () => { setAsleep(false); await vi.advanceTimersByTimeAsync(1_100); });
    expect(reads).toBeGreaterThan(before);
  });

  it("says that a person is here at most once a minute, and at once when asleep", async () => {
    vi.useFakeTimers();
    const calls: string[] = [];
    const restore = serve(calls);
    function Page() { usePresence(); return null; }
    try {
      wrap(<Page />);
      expect(calls).toEqual(["POST /api/v1/system/presence"]);
      fireEvent.pointerMove(window);
      fireEvent.keyDown(window);
      expect(calls).toHaveLength(1);
      act(() => setAsleep(true));
      act(() => { fireEvent.pointerMove(window); });
      expect(isAsleep()).toBe(false);
      expect(calls).toHaveLength(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(TELL_EVERY_MS); });
      expect(calls).toHaveLength(2);   // nobody moved: nothing is sent
      fireEvent.pointerMove(window);
      expect(calls).toHaveLength(3);
    } finally { restore(); }
  });

  it("polls slowly while nothing runs and nobody is there, and at full speed again on the first movement", async () => {
    vi.useFakeTimers();
    const calls: string[] = [];
    const restore = serve(calls);
    const reads = { slow: 0, waited: 0, once: 0 };
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Page() {
      usePresence(); useQuietPolling();
      useQuery({ queryKey: ["slow"], queryFn: () => ++reads.slow, refetchInterval: 15_000 });
      useQuery({ queryKey: ["waited"], queryFn: () => ++reads.waited, refetchInterval: () => 3_000 });
      useQuery({ queryKey: ["once"], queryFn: () => ++reads.once });
      return null;
    }
    const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    try {
      render(<QueryClientProvider client={client}><Page /></QueryClientProvider>);
      await pass(100);
      act(() => setRest(false, true));
      expect(isAsleep()).toBe(false);   // the header still says "live"
      Object.assign(reads, { slow: 0, waited: 0, once: 0 });
      await pass(121_000);
      expect(reads.slow).toBe(2);
      expect(reads.waited).toBeGreaterThanOrEqual(30);
      expect(reads.once).toBe(0);
      await act(async () => { void client.invalidateQueries({ queryKey: ["once"] }); await vi.advanceTimersByTimeAsync(10); });
      expect(reads.once).toBe(1);   // what the server announces is read at once
      const hidden = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
      const before = { ...reads };
      await pass(121_000);
      expect(reads).toEqual(before);
      hidden.mockRestore();
      fireEvent.pointerMove(window);   // told under a minute ago or not: the platform hears of it
      act(() => setRest(false, true));
      calls.length = 0;
      await act(async () => { fireEvent.pointerMove(window); await vi.advanceTimersByTimeAsync(10); });
      expect(isQuiet()).toBe(false);
      expect(calls).toEqual(["POST /api/v1/system/presence"]);
      expect(reads.slow).toBeGreaterThan(before.slow);   // what is old is re-read
      const awake = reads.slow;
      await pass(31_000);
      expect(reads.slow).toBe(awake + 2);
    } finally { restore(); }
  });

  it("does not ask a broken address more often in quiet", async () => {
    vi.useFakeTimers();
    let reads = 0;
    function Page() {
      useQuietPolling();
      useQuery({ queryKey: ["broken"], retry: 1, refetchInterval: 15_000, queryFn: () => { if (++reads > 1) throw new Error("500"); return 1; } });
      return null;
    }
    wrap(<Page />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    act(() => setRest(false, true));
    await act(async () => { await vi.advanceTimersByTimeAsync(185_000); });
    expect(reads).toBe(4);
  });

  it("goes by what the socket says: quiet, an older server without it, and a closed socket", async () => {
    vi.useFakeTimers();
    const restore = serve([]);
    const Real = globalThis.WebSocket;
    const socks: Fake[] = [];
    class Fake { onopen?: () => void; onmessage?: (m: { data: string }) => void; onclose?: () => void; send() {} close() {} constructor() { socks.push(this); } }
    globalThis.WebSocket = Fake as unknown as typeof WebSocket;
    function Page() { useLiveEvents(); return null; }
    try {
      wrap(<Page />);
      await act(async () => { await vi.advanceTimersByTimeAsync(10); socks[0].onopen?.(); });
      const say = (m: object) => act(() => socks[0].onmessage?.({ data: JSON.stringify({ event_id: 1, event_type: "idle", ...m }) }));
      say({ asleep: false, quiet: true });
      expect([isAsleep(), isQuiet()]).toEqual([false, true]);
      say({ asleep: true });
      expect([isAsleep(), isQuiet()]).toEqual([true, false]);
      say({ asleep: false, quiet: true });
      act(() => socks[0].onclose?.());
      expect([isAsleep(), isQuiet()]).toEqual([false, false]);
    } finally { restore(); globalThis.WebSocket = Real; }
  });

  it("reads what waits for the owner often only while something waits", async () => {
    vi.useFakeTimers();
    let items: object[] = [];
    let reads = 0;
    const original = globalThis.fetch;
    globalThis.fetch = (async (url: string) => {
      if (String(url).endsWith("/waiting")) { reads++; return new Response(JSON.stringify(items)); }
      return new Response("[]");
    }) as typeof fetch;
    function Page() { return <>{useWaiting().count}</>; }
    try {
      wrap(<Page />);
      await act(async () => { await vi.advanceTimersByTimeAsync(55_000); });
      expect(reads).toBe(1);
      items = [{ key: "chat-1" }];
      await act(async () => { await vi.advanceTimersByTimeAsync(6_000); });
      expect(reads).toBe(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
      expect(reads).toBe(5);
    } finally { globalThis.fetch = original; }
  });

  it("the settings card explains the level and saves another one", async () => {
    const calls: string[] = [];
    const restore = serve(calls);
    try {
      wrap(<IdleSleepCard value={value("standard")} readOnly={false} />);
      expect(screen.getByTestId("idle-what")).toHaveTextContent("闲置 10 分钟后");
      expect(screen.getByTestId("idle-state")).toHaveTextContent("清醒");
      fireEvent.click(screen.getByTestId("idle-deep"));
      await waitFor(() => expect(calls).toContain('PATCH /api/v1/settings {"idle_sleep":"deep"}'));
    } finally { restore(); }
  });

  it("shows nothing with a server that does not know it", () => {
    wrap(<IdleSleepCard readOnly={false} />);
    expect(screen.queryByTestId("idle-sleep")).toBeNull();
  });
});
