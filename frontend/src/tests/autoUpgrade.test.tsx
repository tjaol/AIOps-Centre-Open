import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { AutoUpgrade, type UpgradeView } from "../components/AutoUpgrade";

/** ADR-186: the automatic upgrade card on the settings page. */

const base: UpgradeView = {
  enabled: false, installed: false, online: false, last_seen: null, host: null, head: null, target: null,
  behind: 0, dirty: false, last_answer: null, in_progress: null, history: [], failed_targets: [], busy: 0,
};

function serve(view: UpgradeView, calls: { url: string; body: unknown }[] = []) {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : null });
    return new Response(JSON.stringify(view), { status: 200 });
  }) as typeof fetch;
  return () => { globalThis.fetch = original; };
}
const wrap = (readOnly = false) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AntApp><AutoUpgrade readOnly={readOnly} /></AntApp>
  </QueryClientProvider>,
);

describe("automatic upgrade card", () => {
  it("off by default; says what to double-click; the switch saves the setting", async () => {
    const calls: { url: string; body: unknown }[] = [];
    const restore = serve(base, calls);
    wrap();
    expect(await screen.findByTestId("auto-upgrade-install")).toHaveTextContent("自动升级.cmd");
    const sw = screen.getByTestId("auto-upgrade-switch");
    expect(sw).not.toBeChecked();
    fireEvent.click(sw);
    await waitFor(() => expect(calls.some((c) => c.url.includes("/settings")
      && (c.body as Record<string, unknown>).auto_upgrade_enabled === true)).toBe(true));
    restore();
  });

  it("shows the PC's version, why it waits, and a failed upgrade that was rolled back", async () => {
    const restore = serve({
      ...base, enabled: true, installed: true, online: true, host: "MY-PC", last_seen: "2026-12-11T19:00:00Z",
      head: "aaaaaaaa1", target: "bbbbbbbb2", behind: 2, last_answer: { go: false, reason: "有 1 个 Agent 任务在运行，等它们做完再升级", at: "" },
      history: [{ at: "2026-12-11T18:00:00Z", ok: false, from: "aaaaaaaa1", to: "cccccccc3", stage: "rebuild",
        message: "新版本重建或自检没通过（exit 1）", rolled_back: true, duration_s: 120, log: "boom" }],
    });
    wrap(true);
    expect(await screen.findByText("升级程序在运行")).toBeInTheDocument();
    expect(screen.getByText("落后 2 个提交")).toBeInTheDocument();
    expect(screen.getByText(/等它们做完再升级/)).toBeInTheDocument();
    expect(screen.getByTestId("auto-upgrade-history")).toHaveTextContent("已退回");
    expect(screen.getByTestId("auto-upgrade-switch")).toBeDisabled();
    restore();
  });
});
