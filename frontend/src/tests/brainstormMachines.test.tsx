import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import BrainstormPage from "../pages/Brainstorm";
import type { Brainstorm } from "../api/types";

/** ADR-203: a brainstorm's agents connect to the owner's machines; the page shows what they did there. */
const setup = {
  agents: [{ id: "claude-01", name: "Claude", provider_id: "claude_code", adapter: "claude_code" },
           { id: "codex-01", name: "Codex", provider_id: "codex", adapter: "codex" }],
  default_agent_ids: ["claude-01", "codex-01"], max_participants: 4, max_rounds: 3, default_rounds: 2,
  machines: [{ id: 1, name: "gpu-server", os: "linux", connection: "ssh", status: "online", gpu: "RTX 3090" },
             { id: 2, name: "mac", os: "macos", connection: "agent", status: "offline" }],
};
const now = "2026-12-13T10:00:00Z";
const msg = (id: number, over: Record<string, unknown>) => ({ id, author: "agent", agent_id: "claude-01", agent_name: "Claude", role: "participant",
  kind: "opinion", text: "", data: {}, task_id: null, status: "done", created_at: now, updated_at: now, ...over });
const disc: Brainstorm = {
  id: 7, project_id: null, title: "3090 能跑 9B 吗", kind: "brainstorm", developer_agent_id: "claude-01", reviewer_agent_id: "codex-01",
  developer_name: "Claude", reviewer_name: "Codex", created_at: now, updated_at: now, tasks: [], thinking: true, last: "",
  options: { participants: ["claude-01", "codex-01"], mode: "free", rounds: 1, names: { "claude-01": "Claude", "codex-01": "Codex" },
             machines: [1], allow_changes: false, machine_names: { 1: "gpu-server" } },
  turns_done: 1, turns_total: 3, tokens: 0, summary: "",
  messages: [
    msg(1, { author: "owner", agent_id: null, agent_name: "", role: "", kind: "ask", text: "3090 能跑 9B 吗" }),
    msg(2, { text: "24GB 显存够用", data: { round: 1, machine_work: [{ machine_id: 1, machine: "gpu-server", goal: "看显卡", state: "done", sid: 9,
      steps: [{ say: "RTX 3090，24GB", command: "nvidia-smi" }], summary: "RTX 3090，24GB" }] } }),
    msg(3, { agent_id: "codex-01", agent_name: "Codex", status: "machine", data: { round: 1, machine_intro: "我去看看磁盘",
      machine_work: [{ machine_id: 1, machine: "gpu-server", goal: "看磁盘", state: "running", sid: 9, steps_done: 2,
        last_command: "pip install x", confirm: 33, danger: "pip install 会改动机器" }] } }),
  ],
};

function mount(responses: (method: string, url: string, body: unknown) => unknown, calls: string[]) {
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    const body = init.body ? JSON.parse(String(init.body)) : undefined;
    calls.push(`${method} ${url} ${init.body ?? ""}`);
    return new Response(JSON.stringify(responses(method, String(url), body)), { status: method === "POST" ? 201 : 200 });
  }) as typeof fetch;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AntApp><MemoryRouter><BrainstormPage /></MemoryRouter></AntApp>
    </QueryClientProvider>,
  );
}

describe("brainstorm + machines", () => {
  beforeEach(() => localStorage.clear());

  it("picks the reachable machines by default and sends them with the topic", async () => {
    const calls: string[] = [];
    mount((method, url) => {
      if (url.endsWith("/brainstorms/setup")) return setup;
      if (method === "POST" && url.endsWith("/brainstorms")) return disc;
      if (url.includes("/brainstorms?")) return [];
      return disc;
    }, calls);
    fireEvent.change(await screen.findByTestId("bs-topic"), { target: { value: "3090 能跑 9B 吗" } });
    const server = await screen.findByTestId("bs-machine-1");
    expect(server.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByTestId("bs-machine-2").getAttribute("aria-pressed")).toBe("false");   // unreachable: not ticked
    fireEvent.click(screen.getByTestId("bs-start"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/brainstorms "))).toBe(true));
    const sent = JSON.parse(calls.find((c) => c.startsWith("POST /api/v1/brainstorms "))!.split(" ").slice(2).join(" "));
    expect(sent.machine_ids).toEqual([1]);
    expect(sent.allow_changes).toBe(false);
  });

  it("shows what an agent does on a machine, links the terminal and lets you allow a change", async () => {
    localStorage.setItem("aiops.bs.active", "7");
    const calls: string[] = [];
    mount((_method, url) => {
      if (url.endsWith("/brainstorms/setup")) return setup;
      if (url.includes("/brainstorms?")) return [disc];
      if (url.endsWith("/brainstorms/7")) return disc;
      return {};
    }, calls);
    expect((await screen.findByTestId("bs-machines-chip")).textContent).toContain("gpu-server");
    expect(screen.getByTestId("bs-machines-chip").textContent).toContain("只看不改");
    const jobs = await screen.findAllByTestId("bs-mjob");
    expect(jobs[0].textContent).toContain("在 gpu-server 上做了什么（1 条命令）");
    expect(jobs[0].textContent).toContain("$ nvidia-smi");
    expect(jobs[1].textContent).toContain("等你确认：pip install 会改动机器");
    expect(screen.getByText("我去看看磁盘")).toBeTruthy();
    expect(screen.getAllByTestId("bs-mterm")[0].getAttribute("href")).toBe("/terminals/9");
    fireEvent.click(screen.getByText(/^允\s*许$/));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/terminals/9/steps/33/allow"))).toBe(true));
  });
});
