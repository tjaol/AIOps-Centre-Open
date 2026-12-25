import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { DrainBanner, SafeRebuildCard, type DrainView } from "../components/SafeRebuild";

/** ADR-206: the banner while the platform waits to rebuild, and the safe rebuild card on the settings page. */

const off: DrainView = { active: false, since: null, until: null, stage: null, reason: null, waiting: [], queued_jobs: 0, history: [] };
const waiting: DrainView = {
  ...off, active: true, stage: "waiting", since: "2026-12-14T01:00:00Z", queued_jobs: 2,
  waiting: [{ kind: "job", id: 1, text: "任务 #7「修登录页」正在开发" }, { kind: "terminal", id: 3, text: "终端「gpu-server」里 Agent 在做" }],
};

function serve(view: DrainView, calls: string[] = []) {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    calls.push(`${init?.method ?? "GET"} ${String(url)}`);
    return new Response(JSON.stringify(String(url).endsWith("/stop") ? off : view), { status: 200 });
  }) as typeof fetch;
  return () => { globalThis.fetch = original; };
}
const wrap = (el: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AntApp>{el}</AntApp>
  </QueryClientProvider>,
);

describe("safe rebuild", () => {
  it("no banner when nothing is waiting", async () => {
    const calls: string[] = [];
    const restore = serve(off, calls);
    wrap(<DrainBanner admin />);
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    expect(screen.queryByTestId("drain-banner")).toBeNull();
    restore();
  });

  it("says what it waits on, that new work queues, and the owner can cancel", async () => {
    const calls: string[] = [];
    const restore = serve(waiting, calls);
    wrap(<DrainBanner admin />);
    expect(await screen.findByTestId("drain-waiting")).toHaveTextContent("修登录页");
    expect(screen.getByTestId("drain-banner")).toHaveTextContent("排队中 2 个");
    fireEvent.click(screen.getByTestId("drain-cancel"));
    await waitFor(() => expect(calls).toContain("POST /api/v1/system/drain/stop"));
    await waitFor(() => expect(screen.queryByTestId("drain-banner")).toBeNull());
    restore();
  });

  it("only an admin gets the cancel button; the switching stage says the page may drop", async () => {
    const restore = serve({ ...waiting, stage: "switching" });
    wrap(<DrainBanner admin={false} />);
    expect(await screen.findByTestId("drain-banner")).toHaveTextContent("切换中");
    expect(screen.queryByTestId("drain-cancel")).toBeNull();
    restore();
  });

  it("the settings card explains 安全重建.cmd and lists past rebuilds", async () => {
    const restore = serve({ ...off, history: [
      { at: "2026-12-14T02:00:00Z", ok: true, stage: "done", message: "", rolled_back: false, db_restored: false, waited_s: 300, downtime_s: 38, duration_s: 500, log: "" },
      { at: "2026-12-14T01:00:00Z", ok: false, stage: "check", message: "新版本自查没通过：还没有 worker 报到", rolled_back: true, db_restored: true, waited_s: 0, downtime_s: 40, duration_s: 400, log: "x" },
    ] });
    wrap(<SafeRebuildCard />);
    expect(await screen.findByTestId("safe-rebuild")).toHaveTextContent("安全重建.cmd");
    const rows = screen.getAllByTestId("safe-rebuild-entry");
    expect(rows[0]).toHaveTextContent("停机 38 秒");
    expect(rows[1]).toHaveTextContent("已退回上一版");
    expect(rows[1]).toHaveTextContent("数据库已恢复");
    restore();
  });
});
