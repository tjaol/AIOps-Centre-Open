import { QueryClient } from "@tanstack/react-query";
import { liveRefresher, scopesOf, touches, WAIT_MS } from "../features/liveKeys";

/** ADR-229: a live event re-reads what it changed, not the whole page. */

describe("what an event makes stale", () => {
  it("tells an agent's chatter from a change of a task, and reads the server's parts", () => {
    expect(scopesOf({ event_type: "run.tool_call" })).toEqual(["chatter"]);
    expect(scopesOf({ event_type: "task.state_changed" })).toEqual(["work"]);
    expect(scopesOf({ event_type: "something.new" })).toEqual(["work"]);
    expect(scopesOf({ event_type: "data.changed" })).toEqual(["all"]);                       // an older server
    expect(scopesOf({ event_type: "data.changed", parts: ["talk", "work", "setup", "later"] })).toEqual(["talk", "work", "all", "all"]);
  });
  it("maps each to the queries that show it", () => {
    expect(touches("chatter", ["run-events", 3])).toBe(true);
    expect(touches("chatter", ["dashboard"])).toBe(false);
    for (const key of [["dashboard"], ["tasks", 1], ["approvals", "pending"], ["chat-list", false], ["a-new-page"]]) expect(touches("work", key), key.join()).toBe(true);
    for (const key of [["settings"], ["videos"], ["machines"], ["terminal-4"]]) expect(touches("work", key), key.join()).toBe(false);
    for (const key of [["terminal-4"], ["waiting"], ["conversation", 7]]) expect(touches("talk", key), key.join()).toBe(true);
    expect(touches("talk", ["tasks", "recent"])).toBe(false);
    expect(touches("all", ["settings"])).toBe(true);
  });
});

describe("grouping a burst", () => {
  it("re-reads soon after the first event, then at most every 1.5 s, slow sums every 10 s, and never loses the last one", () => {
    vi.useFakeTimers();
    try {
      const qc = new QueryClient();
      const count = { tasks: 0, digest: 0, settings: 0 };
      for (const k of Object.keys(count)) qc.setQueryData([k], 1);
      vi.spyOn(qc, "invalidateQueries").mockImplementation(async (f) => {
        for (const q of qc.getQueryCache().getAll()) if (f!.predicate!(q)) count[String(q.queryKey[0]) as keyof typeof count] += 1;
      });
      const live = liveRefresher(qc);
      live.push(["work"]);
      vi.advanceTimersByTime(WAIT_MS.first);
      expect(count).toEqual({ tasks: 1, digest: 1, settings: 0 });
      for (let i = 0; i < 30; i++) { live.push(["work"]); vi.advanceTimersByTime(100); }      // 3 s of events
      expect(count.tasks).toBe(3);
      expect(count.digest).toBe(1);
      live.push(["work"]);
      vi.advanceTimersByTime(WAIT_MS.slow);
      expect(count).toEqual({ tasks: 4, digest: 2, settings: 0 });                             // the last ones are in
      live.push(["chatter"]);
      vi.advanceTimersByTime(WAIT_MS.slow);
      expect(count.tasks).toBe(4);
      live.stop();
    } finally { vi.useRealTimers(); }
  });
});
