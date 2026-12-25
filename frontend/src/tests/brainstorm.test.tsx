import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import BrainstormPage from "../pages/Brainstorm";
import type { Brainstorm } from "../api/types";

/** ADR-198: 头脑风暴, a light discussion between agents. */
const setup = {
  agents: [{ id: "claude-01", name: "Claude", provider_id: "claude_code", adapter: "claude_code" },
           { id: "codex-01", name: "Codex", provider_id: "codex", adapter: "codex" }],
  default_agent_ids: ["claude-01", "codex-01"], max_participants: 4, max_rounds: 3, default_rounds: 2,
};
const now = "2026-12-13T10:00:00Z";
const msg = (id: number, over: Record<string, unknown>) => ({ id, author: "agent", agent_id: "claude-01", agent_name: "Claude", role: "participant",
  kind: "opinion", text: "", data: {}, task_id: null, status: "done", created_at: now, updated_at: now, ...over });
const debate: Brainstorm = {
  id: 5, project_id: null, title: "该不该换显示器", kind: "brainstorm", developer_agent_id: "claude-01", reviewer_agent_id: "codex-01",
  developer_name: "Claude", reviewer_name: "Codex", created_at: now, updated_at: now, tasks: [], thinking: false, last: "",
  options: { participants: ["claude-01", "codex-01"], mode: "debate", rounds: 1, sides: { "claude-01": "pro", "codex-01": "con" },
             summarizer: "claude-01", names: { "claude-01": "Claude", "codex-01": "Codex" } },
  turns_done: 3, turns_total: 3, tokens: 12_000, summary: "结论",
  messages: [
    msg(1, { author: "owner", agent_id: null, agent_name: "", role: "", kind: "ask", text: "该不该换显示器" }),
    msg(2, { text: "换：眼睛舒服", data: { round: 1, side: "pro" } }),
    msg(3, { agent_id: "codex-01", agent_name: "Codex", text: "不换：省钱", data: { round: 1, side: "con" } }),
    msg(4, { role: "summarizer", kind: "summary", text: "**结论** 先不换", data: { suggested_task: "" } }),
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

describe("brainstorm page", () => {
  beforeEach(() => localStorage.clear());

  it("starts a pro / con discussion with the default agents", async () => {
    const calls: string[] = [];
    let started = false;
    mount((method, url) => {
      if (url.endsWith("/brainstorms/setup")) return setup;
      if (method === "POST" && url.endsWith("/brainstorms")) { started = true; return debate; }
      if (url.includes("/brainstorms?")) return started ? [debate] : [];
      if (url.endsWith("/brainstorms/5")) return debate;
      return {};
    }, calls);
    fireEvent.change(await screen.findByTestId("bs-topic"), { target: { value: "该不该换显示器" } });
    await screen.findByTestId("bs-agent-codex-01");
    fireEvent.click(within(screen.getByTestId("bs-mode")).getByText("正反方"));
    expect(screen.getByTestId("bs-agent-claude-01").textContent).toContain("正方");
    expect(screen.getByTestId("bs-agent-codex-01").textContent).toContain("反方");
    fireEvent.click(screen.getByTestId("bs-start"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/brainstorms ")
      && c.includes('"mode":"debate"') && c.includes('"agent_ids":["claude-01","codex-01"]') && c.includes('"rounds":2'))).toBe(true));
    // the discussion opens: sides, the summary, cost
    expect(await screen.findByTestId("bs-summary")).toBeTruthy();
    expect(screen.getByTestId("bs-progress").textContent).toContain("3/3");
    expect(screen.getByTestId("bs-progress").textContent).toContain("1.2 万");
    const turns = screen.getAllByTestId("bs-turn");
    expect(turns[0].textContent).toContain("正方");
    expect(turns[1].textContent).toContain("反方");
    expect(screen.getByTestId("bs-to-idea")).toBeTruthy();
  });

  it("debate needs two agents; a follow-up goes to the discussion", async () => {
    const calls: string[] = [];
    localStorage.setItem("aiops.bs.active", "5");
    mount((_m, url) => {
      if (url.endsWith("/brainstorms/setup")) return setup;
      if (url.includes("/brainstorms?")) return [debate];
      return debate;
    }, calls);
    fireEvent.change(await screen.findByTestId("bs-follow"), { target: { value: "预算 2000 以内呢？" } });
    fireEvent.click(screen.getByTestId("bs-send"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/brainstorms/5/messages") && c.includes("预算 2000"))).toBe(true));
    fireEvent.click(screen.getByTestId("bs-new-btn"));
    fireEvent.change(await screen.findByTestId("bs-topic"), { target: { value: "x" } });
    fireEvent.click(await screen.findByTestId("bs-agent-codex-01"));   // unpick one
    fireEvent.click(within(screen.getByTestId("bs-mode")).getByText("正反方"));
    expect(screen.getByText("正反方至少要两个 Agent")).toBeTruthy();
    expect((screen.getByTestId("bs-start") as HTMLButtonElement).disabled).toBe(true);
  });
});
