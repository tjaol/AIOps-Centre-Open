import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import type { Agent, Task } from "../api/types";
import { EditAgentButton } from "../components/AgentManage";
import { MainDevSwitch } from "../components/MainDeveloper";
import { EditableSettings, type Editable } from "../components/EditableSettings";
import { EditTaskModal } from "../components/EditTaskModal";
import { bulkCleanup, canDelete } from "../features/taskActions";
import { zh } from "../locales/zh";

/** ADR-129: delete, rename, add, bulk and the settings that moved out of .env. */

function withFetch(handler: (url: string, init: RequestInit) => unknown) {
  const calls: { url: string; method: string; body: unknown }[] = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    calls.push({ url, method, body: init.body ? JSON.parse(String(init.body)) : undefined });
    return new Response(JSON.stringify(handler(url, init) ?? {}), { status: 200 });
  }) as typeof fetch;
  return { calls, restore: () => { globalThis.fetch = original; } };
}

const wrap = (ui: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AntApp><MemoryRouter>{ui}</MemoryRouter></AntApp>
  </QueryClientProvider>,
);

describe("board clean-up actions", () => {
  it("deletes only tasks nothing works on", () => {
    for (const s of ["draft", "ready", "blocked", "failed", "completed", "cancelled"] as const) expect(canDelete(s)).toBe(true);
    for (const s of ["queued", "running", "reviewing", "rework", "paused", "awaiting_approval", "awaiting_tool_approval"] as const) {
      expect(canDelete(s)).toBe(false);
    }
  });
  it("offers cancel on waiting / working columns and delete on finished ones, from two tasks", () => {
    expect(bulkCleanup("col.draft", [{ id: 1, state: "ready" }, { id: 2, state: "draft" }])).toEqual([{ action: "cancel", ids: [1, 2] }]);
    expect(bulkCleanup("col.active", [{ id: 1, state: "running" }, { id: 2, state: "paused" }])).toEqual([{ action: "cancel", ids: [1, 2] }]);
    expect(bulkCleanup("col.problem", [{ id: 1, state: "failed" }, { id: 2, state: "cancelled" }, { id: 3, state: "blocked" }]))
      .toEqual([{ action: "delete", ids: [1, 2, 3] }]);
    expect(bulkCleanup("col.done", [{ id: 1, state: "completed" }])).toEqual([]);   // one task: use the card
    expect(bulkCleanup("col.review", [{ id: 1, state: "reviewing" }, { id: 2, state: "reviewing" }])).toEqual([]);
  });
});

describe("editing a paused task", () => {
  const task = {
    id: 7, project_id: 1, title: "old", description: "d", acceptance_criteria: ["a"], priority: 3, max_review_cycles: 3,
    depends_on: [], metadata_json: {}, state: "paused", version: 4,
  } as unknown as Task;
  it("only shows and sends the words", async () => {
    const f = withFetch((url) => (url.includes("/tasks?") ? [] : task));
    try {
      wrap(<EditTaskModal task={task} open onClose={() => {}} />);
      expect(screen.getByTestId("paused-edit-hint")).toHaveTextContent(zh["task.pausedEditHint"]);
      expect(screen.queryByTestId("edit-token-budget")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: /OK|确\s*定/ }));
      await waitFor(() => expect(f.calls.some((c) => c.method === "PATCH")).toBe(true));
      const sent = f.calls.find((c) => c.method === "PATCH")!;
      expect(sent.url).toContain("/tasks/7");
      expect(Object.keys(sent.body as object).sort()).toEqual(["acceptance_criteria", "description", "expected_version", "title"]);
    } finally { f.restore(); }
  });
});

describe("settings moved out of .env", () => {
  const v = <T,>(value: T) => ({ value, default: value, source: "env" as const, updated_at: null, updated_by: null });
  const data: Editable = {
    log_retention_days: v(30), agent_network_allowlist: v<string[]>([]), project_max_active_runs: v(2), global_max_active_runs: v(4),
    task_token_budget: v(0), task_cost_budget_usd: v(0), task_auto_retries: v(1),
    require_plan_approval: v(false), run_timeout_seconds: v(1800), tool_approval_timeout_seconds: v(900),
    daily_token_limit_claude_code: v(0), daily_token_limit_codex: v(0), daily_cost_limit_usd: v(0),
  };
  it("shows them and saves a change", async () => {
    const f = withFetch(() => ({ editable: data }));
    try {
      wrap(<EditableSettings data={data} readOnly={false} />);
      const timeout = screen.getByTestId("run-timeout").querySelector("input") ?? screen.getByTestId("run-timeout");
      expect((timeout as HTMLInputElement).value).toBe("1800");
      fireEvent.click(screen.getByTestId("plan-approval"));
      fireEvent.click(screen.getByRole("button", { name: /保\s*存/ }));
      await waitFor(() => expect(f.calls.some((c) => c.method === "PATCH")).toBe(true));
      const body = f.calls.find((c) => c.method === "PATCH")!.body as Record<string, unknown>;
      expect(body.require_plan_approval).toBe(true);
      expect(body.run_timeout_seconds).toBe(1800);
    } finally { f.restore(); }
  });
});

describe("agent dialog", () => {
  const agent = { id: "claude-03", provider_id: "claude_code", display_name: "Claude C", adapter: "mock", version: "",
    capabilities: ["develop", "review"], enabled: false, health: "unknown", health_detail: "", max_concurrency: 1,
    allowed_projects: null, active_runs: 0, config_json: {} } as Agent;
  it("renames an agent", async () => {
    const f = withFetch(() => agent);
    try {
      wrap(<EditAgentButton agent={agent} />);
      fireEvent.click(screen.getByTestId("edit-agent-claude-03"));
      fireEvent.change(await screen.findByTestId("edit-agent-name"), { target: { value: "  Claude C (Max) " } });
      fireEvent.click(screen.getByTestId("save-agent"));
      await waitFor(() => expect(f.calls.some((c) => c.method === "PATCH")).toBe(true));
      expect(f.calls.find((c) => c.method === "PATCH")!.body).toEqual({ display_name: "Claude C (Max)", capabilities: ["develop", "review"] });
      expect(f.calls.some((c) => c.url.includes("/settings"))).toBe(false);   // main developer untouched
    } finally { f.restore(); }
  });
  const main = (id: string) => ({ agent: id, model: "opus", share: 80, source: id ? "platform" : "", available: true, why: "" });
  it("makes it the main developer, keeping the share (ADR-212)", async () => {
    const f = withFetch((url) => (url.includes("/main-developer") ? main("claude-02") : agent));
    try {
      wrap(<EditAgentButton agent={agent} />);
      fireEvent.click(screen.getByTestId("edit-agent-claude-03"));
      await waitFor(() => expect(f.calls.some((c) => c.url.includes("/main-developer"))).toBe(true));
      fireEvent.click(await screen.findByTestId("edit-agent-main"));
      expect(await screen.findByTestId("edit-agent-main-hint")).toHaveTextContent("claude-02");
      fireEvent.click(screen.getByTestId("save-agent"));
      await waitFor(() => expect(f.calls.some((c) => c.url.includes("/settings"))).toBe(true));
      const body = f.calls.find((c) => c.url.includes("/settings"))!.body;
      // claude-02's provider is unknown here, so its model is not carried over to another account.
      expect(body).toEqual({ preferred_developer: "claude-03", preferred_developer_model: "", preferred_developer_share: 80 });
    } finally { f.restore(); }
  });
  it("switching it off goes back to automatic; without develop the switch is off", async () => {
    const f = withFetch((url) => (url.includes("/main-developer") ? main("claude-03") : agent));
    try {
      wrap(<EditAgentButton agent={agent} />);
      fireEvent.click(screen.getByTestId("edit-agent-claude-03"));
      const sw = await screen.findByTestId("edit-agent-main");
      await waitFor(() => expect(sw).toHaveAttribute("aria-checked", "true"));
      fireEvent.click(screen.getByRole("checkbox", { name: "develop" }));
      await waitFor(() => expect(screen.getByTestId("edit-agent-main")).toBeDisabled());
      expect(screen.getByTestId("edit-agent-main-hint")).toHaveTextContent(zh["agent.mainNoDevelopWas"]);
      fireEvent.click(screen.getByTestId("save-agent"));
      await waitFor(() => expect(f.calls.some((c) => c.url.includes("/settings"))).toBe(true));
      expect(f.calls.find((c) => c.url.includes("/settings"))!.body)
        .toEqual({ preferred_developer: "", preferred_developer_model: "", preferred_developer_share: 100 });
    } finally { f.restore(); }
  });
});

describe("main developer on the agent card (ADR-218)", () => {
  const mk = (id: string, provider = "claude_code", caps = ["develop", "review"]) => ({ id, provider_id: provider, display_name: id, adapter: "claude_code",
    version: "", capabilities: caps, enabled: true, health: "healthy", health_detail: "", max_concurrency: 1, allowed_projects: null,
    active_runs: 0, config_json: {} }) as Agent;
  const a = mk("claude-01"), b = mk("claude-02"), codex = mk("codex-01", "codex");
  const main = { agent: "claude-02", model: "opus", share: 80, source: "platform", available: true, why: "" };
  const settingsBody = (f: ReturnType<typeof withFetch>) => f.calls.find((c) => c.url.includes("/settings"))!.body;
  it("hands it from B to A in one click, keeping share and model of the same kind of account", async () => {
    const f = withFetch((url) => (url.includes("/main-developer") ? main : {}));
    try {
      wrap(<MainDevSwitch agent={a} agents={[a, b, codex]} admin />);
      fireEvent.click(await screen.findByTestId("make-main-claude-01"));
      expect(await screen.findByText(zh["main.handConfirm"].replace("{old}", "claude-02").replace("{agent}", "claude-01"))).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("main-confirm-claude-01"));
      await waitFor(() => expect(f.calls.some((c) => c.url.includes("/settings"))).toBe(true));
      expect(settingsBody(f)).toEqual({ preferred_developer: "claude-01", preferred_developer_model: "opus", preferred_developer_share: 80 });
    } finally { f.restore(); }
  });
  it("does not carry a Claude model over to Codex", async () => {
    const f = withFetch((url) => (url.includes("/main-developer") ? main : {}));
    try {
      wrap(<MainDevSwitch agent={codex} agents={[a, b, codex]} admin />);
      fireEvent.click(await screen.findByTestId("make-main-codex-01"));
      fireEvent.click(await screen.findByTestId("main-confirm-codex-01"));
      await waitFor(() => expect(f.calls.some((c) => c.url.includes("/settings"))).toBe(true));
      expect(settingsBody(f)).toEqual({ preferred_developer: "codex-01", preferred_developer_model: "", preferred_developer_share: 80 });
    } finally { f.restore(); }
  });
  it("clicking the gold tag clears it; observers only see the tag; no button without develop", async () => {
    const f = withFetch((url) => (url.includes("/main-developer") ? main : {}));
    try {
      const { unmount } = wrap(<MainDevSwitch agent={b} agents={[a, b]} admin />);
      fireEvent.click(await screen.findByTestId("main-tag-claude-02"));
      fireEvent.click(await screen.findByTestId("main-confirm-claude-02"));
      await waitFor(() => expect(f.calls.some((c) => c.url.includes("/settings"))).toBe(true));
      expect(settingsBody(f)).toEqual({ preferred_developer: "", preferred_developer_model: "", preferred_developer_share: 100 });
      unmount();
      wrap(<><MainDevSwitch agent={b} agents={[a, b]} admin={false} /><MainDevSwitch agent={a} agents={[a, b]} admin={false} />
        <MainDevSwitch agent={mk("rev-01", "codex", ["review"])} agents={[a, b]} admin /></>);
      expect(await screen.findByTestId("main-tag-claude-02")).toBeInTheDocument();
      expect(screen.queryByTestId("make-main-claude-01")).toBeNull();
      expect(screen.queryByTestId("make-main-rev-01")).toBeNull();
    } finally { f.restore(); }
  });
});
