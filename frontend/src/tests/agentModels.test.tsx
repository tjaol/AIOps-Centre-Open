import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { QuotaBadge } from "../components/QuotaBadge";
import { AgentModels, type AgentModelsView } from "../components/AgentModels";

/** ADR-200: model and thinking effort per agent on the settings page. */

const view: AgentModelsView = {
  catalog: {
    claude_code: { models: [{ value: "opus", label: "opus" }, { value: "sonnet", label: "sonnet" }],
      efforts: ["low", "medium", "high", "xhigh", "max"], default_model: "账号默认", default_effort: "" },
    codex: { models: [{ value: "gpt-6.2-sol", label: "gpt-6.2-sol" }], efforts: ["low", "medium", "high", "xhigh", "max"],
      default_model: "Codex 配置里的默认", default_effort: "" },
  },
  main_developer: { agent: "claude-01", model: "opus" },
  limit_failover: "any",
  limit_failover_agents: [],
  agents: [
    { id: "claude-01", display_name: "Claude A", provider_id: "claude_code", adapter: "claude_code", enabled: true, model: "", effort: "",
      quota: { left_pct: 8, window: "five_hour", resets_at: null, source: "real",
        windows: { five_hour: { used_pct: 92, resets_at: null, source: "run" } } } },
    { id: "codex-01", display_name: "Codex #1", provider_id: "codex", adapter: "codex", enabled: true, model: "gpt-6.2-sol", effort: "high",
      quota: { left_pct: 57, window: "seven_day", resets_at: "2099-12-27T10:00:00Z", source: "real",
        windows: { seven_day: { used_pct: 43, resets_at: "2099-12-27T10:00:00Z", source: "probe" },
          "30d": { used_pct: 5, resets_at: null, source: "probe" } } } },
    { id: "claude-02", display_name: "Claude B", provider_id: "claude_code", adapter: "mock", enabled: false, model: "", effort: "" },
  ],
};

function serve(calls: { url: string; method: string; body: unknown }[]) {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null });
    const u = String(url);
    return new Response(JSON.stringify(u.endsWith("/model") ? { model: "", effort: "" } : u.endsWith("/settings") ? { editable: {} } : view), { status: 200 });
  }) as typeof fetch;
  return () => { globalThis.fetch = original; };
}
const wrap = (readOnly = false) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AntApp><AgentModels readOnly={readOnly} /></AntApp>
  </QueryClientProvider>,
);

describe("agent model and effort card", () => {
  it("lists enabled agents, shows the main developer's model wins, hides disabled until asked", async () => {
    const restore = serve([]);
    wrap();
    expect(await screen.findByTestId("am-claude-01")).toBeInTheDocument();
    expect(screen.getByTestId("am-codex-01")).toHaveTextContent("思考强度：高 high");
    expect(screen.getByTestId("am-main-claude-01")).toHaveTextContent("opus");
    expect(screen.queryByTestId("am-claude-02")).toBeNull();
    fireEvent.click(screen.getByTestId("am-show-off"));
    expect(screen.getByTestId("am-claude-02")).toHaveTextContent("已停用");
    restore();
  });

  it("saves the picked effort for that agent", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    const restore = serve(calls);
    wrap();
    const row = await screen.findByTestId("am-claude-01");
    fireEvent.mouseDown(within(row).getByTestId("am-effort-claude-01").querySelector(".ant-select-selector")!);
    fireEvent.click(await screen.findByTitle("思考强度：很高 xhigh"));
    fireEvent.click(screen.getByTestId("am-save-claude-01"));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && c.url.includes("/agents/claude-01/model")
      && JSON.stringify(c.body) === JSON.stringify({ model: "", effort: "xhigh" }))).toBe(true));
    restore();
  });

  it("ADR-263: the owner says which plan a Claude account is on; Codex reports its own", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    const account = { source: "account" as const, fetched_at: null, error: "", models: [], plan: "", plan_set: "" };
    const before = view.agents;
    view.agents = before.map((a) => ({ ...a, account: { ...account, agent_id: a.id, provider_id: a.provider_id,
      ...(a.provider_id === "codex" ? { plan: "Plus" } : {}) } }));
    const restore = serve(calls);
    wrap();
    const row = await screen.findByTestId("am-claude-01");
    expect(screen.queryByTestId("am-plan-set-codex-01")).toBeNull();
    expect(screen.getByTestId("am-plan-codex-01")).toHaveTextContent("套餐 Plus");
    fireEvent.mouseDown(within(row).getByTestId("am-plan-set-claude-01").querySelector(".ant-select-selector")!);
    fireEvent.click(await screen.findByTitle("套餐：Pro"));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && c.url.endsWith("/agents/claude-01/plan")
      && JSON.stringify(c.body) === JSON.stringify({ plan: "pro" }))).toBe(true));
    restore();
    view.agents = before;
  });

  it("read-only observers cannot change anything", async () => {
    const restore = serve([]);
    wrap(true);
    await screen.findByTestId("am-claude-01");
    expect(screen.queryByTestId("am-save-claude-01")).toBeNull();
    restore();
  });

  it("ADR-210: picks who takes over when an agent hits its limit", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    const restore = serve(calls);
    wrap();
    const box = await screen.findByTestId("am-failover");
    expect(box).toHaveTextContent("自动换任何有额度的 Agent");
    fireEvent.mouseDown(within(box).getByTestId("am-failover-select").querySelector(".ant-select-selector")!);
    fireEvent.click(await screen.findByTitle("只换同一家的另一个账号"));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/settings")
      && JSON.stringify(c.body) === JSON.stringify({ limit_failover: "same_provider" }))).toBe(true));
    restore();
  });

  it("ADR-210: picks the agents that take over, in order", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    const restore = serve(calls);
    wrap();
    const box = await screen.findByTestId("am-failover");
    fireEvent.mouseDown(within(box).getByTestId("am-pick-select").querySelector(".ant-select-selector")!);
    fireEvent.click(await screen.findByTitle("Codex #1 · codex-01"));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/settings")
      && JSON.stringify(c.body) === JSON.stringify({ limit_failover_agents: ["codex-01"] }))).toBe(true));
    expect(screen.queryByTitle("Claude B · claude-02")).toBeNull();   // disabled agents are not offered
    restore();
  });

  it("ADR-220: shows each account's quota and turns dispatch by quota on and off", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    const restore = serve(calls);
    wrap();
    const badge = await screen.findByTestId("am-quota-claude-01");
    expect(badge).toHaveTextContent("额度剩 8%");
    expect(badge.className).toContain("low");
    const codex = screen.getByTestId("am-quota-codex-01");   // ADR-235: Codex too
    expect(codex).toHaveTextContent(/额度剩 57% · .+ 重置/);
    fireEvent.mouseEnter(codex);
    expect(await screen.findByText(/^30 天：已用 5%/)).toBeInTheDocument();
    expect(screen.getByTestId("am-reserve")).toBeInTheDocument();   // on by default
    fireEvent.click(screen.getByTestId("am-smart"));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/settings")
      && JSON.stringify(c.body) === JSON.stringify({ quota_dispatch: false }))).toBe(true));
    restore();
  });

  it("ADR-246: ↻ reads one account's quota now, and does not follow a link around it", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    const restore = serve(calls);
    const q = { ...view.agents[0].quota!, left_pct: 64 };
    const inner = globalThis.fetch;
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const r = await inner(url, init);
      return String(url).endsWith("/quota/refresh") ? new Response(JSON.stringify(q), { status: 200 }) : r;
    }) as typeof fetch;
    const followed = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}><AntApp>
        <div onClick={followed}><QuotaBadge q={view.agents[0].quota} agentId="claude-01" /></div>
      </AntApp></QueryClientProvider>);
    fireEvent.click(screen.getByTestId("quota-refresh-claude-01"));
    expect(await screen.findByText("已读到最新额度：剩 64%")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST" && c.url.includes("/agents/claude-01/quota/refresh"))).toBe(true);
    expect(followed).not.toHaveBeenCalled();
    restore();
  });
});
