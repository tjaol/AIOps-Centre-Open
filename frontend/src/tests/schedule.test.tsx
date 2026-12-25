import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import MachineSchedulePage, { SharedSchedulePage } from "../pages/Schedule";
import type { Booking, Schedule } from "../api/types";

/** ADR-202: the machine timetable, for the owner and for someone with a share link. */
const at = (h: number) => {
  const d = new Date();
  d.setMinutes(0, 0, 0);
  return new Date(d.getTime() + h * 3_600_000).toISOString();
};
const booking = (over: Partial<Booking>): Booking => ({
  id: 1, who: "Alex", purpose: "训练", start_at: at(1), end_at: at(3), source: "owner", mine: true, can_cancel: true,
  on_now: false, ...over,
});
const sched = (over: Partial<Schedule> = {}): Schedule => ({
  machine: { id: 1, name: "gpu-server", os: "linux", gpu_model: "RTX 3090" },
  bookings: [booking({}), booking({ id: 2, who: "老王", purpose: "跑 LoRA", start_at: at(4), end_at: at(6), source: "share", mine: false, can_cancel: false })],
  status: {
    state: "busy", now: null, next: { id: 1, who: "Alex", purpose: "训练", start_at: at(1), end_at: at(3), source: "owner" },
    gpu: { ok: true, at: at(0), error: "", gpus: [{ index: "0", name: "RTX 3090", util: 87, mem_used: 18000, mem_total: 24576, temp: 71 }],
           processes: [{ pid: 4242, mem: 17000, name: "python3", user: "alex", elapsed: "01:02:03", args: "python3 train.py" }] },
    gpu_busy: true, agent_working: false, open_terminals: 0, at: at(0),
    warnings: [{ kind: "unbooked", level: "info", text: "现在没有人预约，但 GPU 在用：alex 的 python3" }],
  },
  share_label: "", timezone: "Europe/London", ...over,
});

function mount(ui: React.ReactNode, path: string, responses: (m: string, url: string, body: string) => unknown, calls: string[]) {
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    calls.push(`${method} ${url} ${init.body ?? ""}`);
    const out = responses(method, String(url), String(init.body ?? ""));
    if (out instanceof Response) return out;
    return new Response(JSON.stringify(out), { status: 200 });
  }) as typeof fetch;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AntApp><MemoryRouter initialEntries={[path]}><Routes>
        <Route path="/machines/:id/schedule" element={ui} /><Route path="/share/m/:token" element={ui} />
      </Routes></MemoryRouter></AntApp>
    </QueryClientProvider>,
  );
}

describe("machine timetable", () => {
  it("shows who is on the GPU, the bookings, books a slot and makes a share link", async () => {
    const calls: string[] = [];
    mount(<MachineSchedulePage />, "/machines/1/schedule", (method, url) => {
      if (url.includes("/schedule")) return sched();
      if (url.endsWith("/phone-access")) return { url: "https://my-gamer-pc.tail1234.ts.net" };
      if (method === "POST" && url.endsWith("/bookings")) return booking({ id: 3 });
      if (method === "POST" && url.endsWith("/shares")) return { id: 5, machine_id: 1, label: "老王", machine_user: "lao", token: "tok_abcdefghijklmnopqrstuvwxyz", created_at: at(0), last_used_at: null, revoked: false };
      if (url.endsWith("/shares")) return [{ id: 5, machine_id: 1, label: "老王", machine_user: "lao", token: "tok_abcdefghijklmnopqrstuvwxyz", created_at: at(0), last_used_at: null, revoked: false }];
      return {};
    }, calls);
    const status = await screen.findByTestId("sc-status");
    expect(status.textContent).toContain("在用");
    expect(status.textContent).toContain("GPU 87%");
    expect(status.textContent).toContain("alex");
    expect(screen.getByTestId("sc-warning").textContent).toContain("现在没有人预约");
    expect(screen.getByTestId("sc-item-2").textContent).toContain("链接预约");
    expect(screen.queryByTestId("sc-cancel-2")).toBeNull();
    expect(screen.getByTestId("sc-cancel-1")).toBeTruthy();
    expect(await screen.findByTestId("sc-link-5")).toBeTruthy();
    expect(screen.getByTestId("sc-link-5").textContent).toContain("https://my-gamer-pc.tail1234.ts.net/share/m/tok_abcdefghijklmnopqrstuvwxyz");
    fireEvent.click(screen.getByTestId("sc-book"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByTestId("sc-who"), { target: { value: "Alex" } });
    fireEvent.change(within(dialog).getByTestId("sc-purpose"), { target: { value: "微调" } });
    fireEvent.click(within(dialog).getByTestId("sc-submit"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/machines/1/bookings") && c.includes('"who":"Alex"')
      && c.includes('"purpose":"微调"') && c.includes('"start_at":"'))).toBe(true));
    fireEvent.change(screen.getByTestId("sc-share-label").querySelector("input") ?? screen.getByTestId("sc-share-label"), { target: { value: "老王" } });
    fireEvent.click(screen.getByTestId("sc-make-link"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/machines/1/shares") && c.includes("老王"))).toBe(true));
  });

  it("works from a share link without a login token and books through the link", async () => {
    const calls: string[] = [];
    mount(<SharedSchedulePage token="tok_abcdefghijklmnopqrstuvwxyz" />, "/share/m/tok_abcdefghijklmnopqrstuvwxyz", (method) => {
      if (method === "GET") return sched({ share_label: "老王" });
      return booking({ id: 9, source: "share" });
    }, calls);
    expect((await screen.findByTestId("sc-status")).textContent).toContain("GPU 87%");
    expect(screen.getByTestId("shared-schedule").textContent).toContain("分享给：老王");
    expect(screen.queryByTestId("sc-share")).toBeNull();
    fireEvent.click(screen.getByTestId("sc-book"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByTestId("sc-who"), { target: { value: "老王" } });
    fireEvent.click(within(dialog).getByTestId("sc-submit"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/shared-machines/tok_abcdefghijklmnopqrstuvwxyz/bookings"))).toBe(true));
    expect(calls.every((c) => c.includes("/shared-machines/"))).toBe(true);
  });

  it("says plainly when the link no longer works", async () => {
    mount(<SharedSchedulePage token="tok_abcdefghijklmnopqrstuvwxyz" />, "/share/m/x", () =>
      new Response(JSON.stringify({ detail: "这个链接无效或已停用" }), { status: 404 }), []);
    expect(await screen.findByText("这个链接无效或已停用：问机器的主人要新链接。")).toBeTruthy();
  });
});
