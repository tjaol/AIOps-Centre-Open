import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { forwardRef, useImperativeHandle } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import MachinesPage from "../pages/Machines";
import TerminalPage from "../pages/Terminal";
import type { Machine, TerminalDetail } from "../api/types";

/** ADR-201: 算力 (the owner's machines) and the shared terminal page. xterm itself needs a real browser, so a stand-in
 * records what the page writes and offers a selection. */
const written: string[] = [];
let readOnlyNow = false;
let colorizeNow: boolean | undefined;
vi.mock("../components/XTerm", () => ({
  XTerm: forwardRef(function FakeXTerm(props: { readOnly: boolean; colorize?: boolean; onSelection?: (s: string) => void }, ref) {
    readOnlyNow = props.readOnly;
    colorizeNow = props.colorize;
    useImperativeHandle(ref, () => ({
      write: (s: string) => written.push(s), reset: () => undefined, focus: () => undefined,
      selection: () => "bash: nvcc: command not found", size: () => ({ cols: 100, rows: 30 }),
    }));
    return <button type="button" data-testid="xterm" onClick={() => props.onSelection?.("bash: nvcc: command not found")} />;
  }),
}));

class FakeSocket {
  static last: FakeSocket | null = null;
  static OPEN = 1;
  readyState = 1;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(public url: string) { FakeSocket.last = this; setTimeout(() => this.onopen?.(), 0); }
  send(s: string) { this.sent.push(s); }
  close() { /* test */ }
}

const now = "2026-12-13T15:00:00Z";
const mac: Machine = {
  id: 2, name: "家里的 Mac", os: "macos", connection: "agent", addresses: [], port: 0, username: "", host_key_pinned: false,
  info: { gpu: "Apple M2 Pro", memory: "32 GB", hostname: "my-mac" }, notes: "", online: true, last_ok_at: now, last_error: "",
  open_terminals: 1, created_at: now,
};
const gpu: Machine = {
  id: 1, name: "3090", os: "linux", connection: "ssh", addresses: ["100.101.102.103"], port: 22, username: "alex", host_key_pinned: true,
  info: { gpu: "NVIDIA GeForce RTX 3090, 24576 MiB" }, notes: "", online: null, last_ok_at: now, last_error: "", open_terminals: 0, created_at: now,
};
const msg = (id: number, over: Record<string, unknown>) => ({ id, author: "agent", agent_id: "claude-01", agent_name: "Claude", role: "operator",
  kind: "step", text: "", data: {}, task_id: null, status: "done", created_at: now, updated_at: now, ...over });
const term = (over: Partial<TerminalDetail>): TerminalDetail => ({
  id: 7, machine_id: 1, machine_name: "3090", status: "open", closed_reason: "", controller: "agent", live: true,
  agent: { state: "running", goal: "装好 CUDA 驱动", agent_id: "claude-01", agent_name: "Claude", steps: 2, max_steps: 30, confirm_danger: true },
  created_at: now, updated_at: now, closed_at: null, machine_os: "linux", connection: "ssh", cols: 120, rows: 32, output_chars: 100,
  waiting_confirm: 12,
  messages: [
    msg(10, { author: "owner", agent_id: null, agent_name: "", role: "", kind: "ask", text: "装好 CUDA 驱动", data: { goal: true } }),
    msg(11, { text: "先看看显卡", data: { step: 1, command: "nvidia-smi", sent_at: 1 } }),
    msg(12, { text: "要装驱动", data: { step: 2, command: "sudo apt install nvidia-driver-550", confirm: "pending", danger: "用管理员权限运行" } }),
  ],
  ...over,
});

function mount(ui: React.ReactNode, path: string, responses: (m: string, url: string) => unknown, calls: string[]) {
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    calls.push(`${method} ${url} ${init.body ?? ""}`);
    return new Response(JSON.stringify(responses(method, String(url))), { status: 200 });
  }) as typeof fetch;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AntApp><MemoryRouter initialEntries={[path]}><Routes>
        <Route path="/machines" element={ui} /><Route path="/terminals/:id" element={ui} />
      </Routes></MemoryRouter></AntApp>
    </QueryClientProvider>,
  );
}

describe("machines page", () => {
  it("lists the machines and makes a one-line join command; Windows joins over SSH only", async () => {
    const calls: string[] = [];
    mount(<MachinesPage />, "/machines", (method, url) => {
      if (url.endsWith("/machines")) return [gpu, mac];
      if (url.endsWith("/phone-access")) return { url: "https://my-gamer-pc.tail1234.ts.net" };
      if (url.includes("/terminals")) return [];
      if (method === "POST" && url.endsWith("/machines/enroll-codes")) {
        return { code: "abc23xyz", expires_at: now, base_url: "https://my-gamer-pc.tail1234.ts.net", os: "macos", connection: "agent",
                 command: "curl -fsSL https://my-gamer-pc.tail1234.ts.net/api/m/abc23xyz | bash" };
      }
      return {};
    }, calls);
    const card = await screen.findByTestId("mc-machine-1");
    expect(card.textContent).toContain("RTX 3090");
    expect(card.textContent).toContain("alex@100.101.102.103");
    expect(screen.getByTestId("mc-machine-2").textContent).toContain("在线");
    fireEvent.click(screen.getByTestId("mc-add"));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect((within(dialog).getByTestId("mc-base").querySelector("input") ?? within(dialog).getByTestId("mc-base") as HTMLInputElement).value)
      .toBe("https://my-gamer-pc.tail1234.ts.net"));
    fireEvent.click(within(within(dialog).getByTestId("mc-os")).getByText("Windows"));
    const agentOption = within(within(dialog).getByTestId("mc-conn")).getByText("小代理").closest("label");
    expect(agentOption?.className).toContain("disabled");
    fireEvent.click(within(within(dialog).getByTestId("mc-os")).getByText("macOS"));
    fireEvent.click(within(within(dialog).getByTestId("mc-conn")).getByText("小代理"));
    fireEvent.change(within(dialog).getByTestId("mc-name"), { target: { value: "家里的 Mac" } });
    fireEvent.click(within(dialog).getByTestId("mc-make"));
    expect((await within(dialog).findByTestId("mc-command")).textContent).toContain("/api/m/abc23xyz");
    expect(calls.some((c) => c.startsWith("POST /api/v1/machines/enroll-codes") && c.includes('"os":"macos"')
      && c.includes('"connection":"agent"') && c.includes('"base_url":"https://my-gamer-pc.tail1234.ts.net"'))).toBe(true);
  });
});

describe("terminal page", () => {
  beforeEach(() => {
    written.length = 0;
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = FakeSocket;
  });

  it("shows the agent's steps, waits for my OK on a dangerous command and lets me take over", async () => {
    const calls: string[] = [];
    let current = term({});
    mount(<TerminalPage />, "/terminals/7", (method, url) => {
      if (url.endsWith("/brainstorms/setup")) return { agents: [{ id: "claude-01", name: "Claude", provider_id: "claude_code", adapter: "claude_code" }] };
      if (method === "POST" && url.endsWith("/takeover")) {
        current = term({ controller: "owner", agent: { ...current.agent, state: "paused" }, waiting_confirm: null });
        return current;
      }
      if (method === "POST") return current;
      return current;
    }, calls);
    const confirm = await screen.findByTestId("tm-confirm");
    expect(confirm.textContent).toContain("sudo apt install nvidia-driver-550");
    expect(screen.getAllByTestId("tm-step")[0].textContent).toContain("$ nvidia-smi");
    expect(screen.getByTestId("tm-locked")).toBeTruthy();
    expect(readOnlyNow).toBe(true);
    // ADR-208: the machine name is in the accent colour; terminal colours are on by default and can be turned off
    expect(screen.getByTestId("tm-name").querySelector(".aiops-machine-name")).toBeTruthy();
    expect(colorizeNow).toBe(true);
    fireEvent.click(screen.getByTestId("tm-colors"));
    expect(colorizeNow).toBe(false);
    expect(localStorage.getItem("aiops.termColors")).toBe("off");
    fireEvent.click(screen.getByTestId("tm-colors"));
    expect(colorizeNow).toBe(true);
    // the screen arrives over the socket; the token goes as the first message, never in the URL
    await waitFor(() => expect(FakeSocket.last?.sent[0]).toContain("token"));
    expect(FakeSocket.last?.url).not.toContain("token");
    act(() => FakeSocket.last?.onmessage?.({ data: JSON.stringify({ t: "o", d: "alex@gpu:~$ " }) }));
    expect(written.join("")).toContain("alex@gpu:~$");
    fireEvent.click(screen.getByTestId("tm-allow"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/terminals/7/steps/12/allow"))).toBe(true));
    fireEvent.click(screen.getByTestId("tm-takeover"));
    await waitFor(() => expect(screen.queryByTestId("tm-locked")).toBeNull());
    expect(readOnlyNow).toBe(false);
    expect(screen.getByTestId("tm-handback")).toBeTruthy();
  });

  it("quotes the selected output and asks about it", async () => {
    const calls: string[] = [];
    const idle = term({ controller: "owner", agent: { state: "idle", confirm_danger: true }, waiting_confirm: null, messages: [] });
    mount(<TerminalPage />, "/terminals/7", (_m, url) => (url.endsWith("/brainstorms/setup") ? { agents: [] } : idle), calls);
    await screen.findByTestId("tm-input");
    expect(readOnlyNow).toBe(false);
    expect(screen.queryByTestId("tm-quote")).toBeNull();
    fireEvent.click(screen.getByTestId("xterm"));   // the owner selects some output
    fireEvent.click(await screen.findByTestId("tm-quote"));
    expect(screen.getByTestId("tm-quoted").textContent).toContain("nvcc: command not found");
    fireEvent.change(screen.getByTestId("tm-input"), { target: { value: "这是什么意思？" } });
    // with a quote, "let the agent do it" is off: this is a question
    expect((screen.getByTestId("tm-do") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByTestId("tm-ask"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/terminals/7/ask") && c.includes("这是什么意思")
      && c.includes('"quote":"bash: nvcc: command not found"'))).toBe(true));
  });
});

describe("HF 中转 (ADR-211)", () => {
  it("switches the relay on for an SSH Linux machine and shows how to use it; the Mac has no switch", async () => {
    const calls: string[] = [];
    let relay: Machine["hf_relay"] = null;
    mount(<MachinesPage />, "/machines", (m, url) => {
      if (m === "POST" && url.endsWith("/machines/1/hf-relay")) {
        relay = { enabled: true, state: "on", detail: "经 100.101.102.103", port: 18899, connections: 2, refused: 1,
          bytes_down: 3_200_000_000, last_refused: "evil.com" };
        return { ...gpu, hf_relay: relay };
      }
      if (url.includes("/machines")) return [{ ...gpu, hf_relay: relay }, mac];
      return [];
    }, calls);
    const row = await screen.findByTestId("mc-hf-1");
    expect(screen.queryByTestId("mc-hf-2")).toBeNull();
    fireEvent.click(within(row).getByRole("switch"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/machines/1/hf-relay") && c.includes('"enabled":true'))).toBe(true));
    await waitFor(() => expect(screen.getByTestId("mc-hf-1").textContent).toContain("已打通"));
    const text = screen.getByTestId("mc-hf-1").textContent ?? "";
    expect(text).toContain("hf-via-pc hf download");
    expect(text).toContain("3.2 GB");
    expect(text).toContain("evil.com");
  });

  it("shows why it is not connected", async () => {
    mount(<MachinesPage />, "/machines", (_m, url) => url.includes("/machines")
      ? [{ ...gpu, hf_relay: { enabled: true, state: "retrying", detail: "端口被占用；20 秒后重连", port: 18899 } }] : [], []);
    const row = await screen.findByTestId("mc-hf-1");
    expect(row.textContent).toContain("没连上，自动重试");
    expect(row.textContent).toContain("端口被占用");
  });
});
