import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import type { IncubatedProject, Incubator as Data } from "../api/types";
import Incubator from "../pages/Incubator";

/** ADR-148: the incubator page. */

const item = (over: Partial<IncubatedProject>): IncubatedProject => ({
  project_id: 1, name: "预演台", description: "", stage: "evaluating", since: "2026-12-06T00:00:00Z",
  enrolled_at: "2026-12-06T00:00:00Z", days_in_stage: 2, history: [{ to: "trial", at: "2026-12-06T00:00:00Z", by: "admin", reason: "v1 done" }],
  evaluations: [{ at: "2026-12-06T00:00:00Z", score: 82, by: "admin", notes: "" }, { at: "2026-12-07T00:00:00Z", score: 88, by: "admin", notes: "" }],
  latest_score: 88, suggestion: "graduating", idea: { problem: "工作疏忽预警" }, tokens_used: 2_500_000,
  token_budget: 2_000_000, over_budget: true, tasks: { total: 3, done: 2, open: 1, failed: 0 },
  next_stages: ["iterating", "graduating", "frozen", "archived"], loop: { round: 2 },
  launch: { start_file: "启动.cmd", start_path: "C:\\p\\code\\启动.cmd", code_path: "C:\\p\\code", usage_file: "README.md" }, ...over,
});

const data: Data = {
  projects: [item({}), item({ project_id: 2, name: "旧点子", stage: "frozen", launch: { start_file: "", start_path: "", code_path: "", usage_file: "" }, suggestion: "", latest_score: null, evaluations: [],
                              over_budget: false, tokens_used: 0, next_stages: ["building", "trial", "iterating", "archived"] })],
  counts: { founded: 0, building: 0, trial: 0, evaluating: 1, iterating: 0, frozen: 1, archived: 0, graduating: 0, graduated: 0 },
  active: 1, max_active: 3, graduate_score: 80, freeze_days: 30, others: [{ id: 3, name: "another runner tool" }],
};

function setup() {
  const calls: { url: string; method: string; body: unknown }[] = [];
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    calls.push({ url, method, body: init.body ? JSON.parse(String(init.body)) : undefined });
    const body = String(url).endsWith("/auth/me") ? { role: "admin" } : method === "GET" ? data : item({});
    return new Response(JSON.stringify(body), { status: 200 });
  }) as typeof fetch;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AntApp><MemoryRouter><Incubator /></MemoryRouter></AntApp>
    </QueryClientProvider>,
  );
  return calls;
}

describe("incubator page", () => {
  it("each card says how to start the project and shows its usage doc (ADR-177)", async () => {
    setup();
    await screen.findByTestId("inc-1");
    fireEvent.click(screen.getByTestId("inc-start-1"));
    expect((await screen.findByTestId("inc-start-path")).textContent).toContain("C:\\p\\code\\启动.cmd");
    expect(screen.getByTestId("inc-usage-2").tagName).not.toBe("A");   // no usage doc: shown greyed, with the reason
  });

  it("is off by default, says so, and the switch turns it on (ADR-176)", async () => {
    const calls = setup();
    await screen.findByTestId("inc-off");
    const sw = screen.getByTestId("inc-switch");
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/settings")
      && (c.body as Record<string, unknown>).incubator_enabled === true)).toBe(true));
  });

  it("shows each project's stage, budget, suggestion and the active count", async () => {
    setup();
    await screen.findByTestId("inc-1");
    expect(screen.getByTestId("inc-active").textContent).toBe("在孵 1 / 上限 3");
    expect(screen.getByTestId("inc-1").textContent).toContain("评估");
    expect(screen.getByTestId("inc-1").textContent).toContain("Token 2.5M / 2M");
    expect(screen.getByTestId("inc-suggest").textContent).toBe("建议：毕业候选");
    expect(screen.getByTestId("inc-2").textContent).toContain("冻结");
    expect(screen.getByTestId("inc-1").textContent).toContain("已试用 2 轮");
  });

  it("filters by stage", async () => {
    setup();
    await screen.findByTestId("inc-2");
    fireEvent.click(screen.getByTestId("inc-filter-frozen"));
    await waitFor(() => expect(screen.queryByTestId("inc-1")).toBeNull());
    expect(screen.getByTestId("inc-2")).toBeTruthy();
  });

  it("records a score", async () => {
    const calls = setup();
    await screen.findByTestId("inc-1");
    fireEvent.click(screen.getAllByTestId("inc-score")[0]);
    fireEvent.change(await screen.findByTestId("score-input"), { target: { value: "75" } });
    fireEvent.click(screen.getByRole("button", { name: /OK|确\s*定/ }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/incubator/projects/1/evaluations") && c.method === "POST")).toBe(true));
    expect(calls.find((c) => c.url.endsWith("/evaluations"))?.body).toEqual({ score: 75, notes: "" });
  });
});

describe("graduation, revive, quota, costs, rehearsal (ADR-190/182/183)", () => {
  const grad = item({ project_id: 5, name: "预演台", stage: "graduating", module: "rehearsal", graduation: {
    criteria: [{ key: "stable", label: "稳定", ok: true, detail: "最近两次评分 82, 88" },
      { key: "useful", label: "有用", ok: false, detail: "影子模式提前预测到 1/3 个" },
      { key: "fits", label: "合得进去", ok: true, detail: "开关 rehearsal_mode，默认关" },
      { key: "affordable", label: "划算", ok: true, detail: "多用 0.0%" }],
    ready: false, missing: ["有用：影子模式提前预测到 1/3 个"], proposal_task: 40, merge_task: null, merge_state: "",
    owner_wants: false, module: "rehearsal", module_name: "开工前预演" } });
  const archived = item({ project_id: 6, name: "旧项目", stage: "archived", graduation: null, next_stages: ["building", "trial", "frozen"] });
  const withOps = { ...data, projects: [grad, archived],
    quota: { used_24h: 1_200_000, cap: 3_000_000, share: 30, platform_quota: 10_000_000, platform_source: "provider", how: "share" as const, over: false } };

  function setupOps(extra: Record<string, unknown> = {}) {
    const calls: { url: string; method: string; body: unknown }[] = [];
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      const u = String(url);
      calls.push({ url: u, method, body: init.body ? JSON.parse(String(init.body)) : undefined });
      const key = Object.keys(extra).find((k) => u.includes(k));
      const body = u.endsWith("/auth/me") ? { role: "admin" } : key ? extra[key] : method === "GET" ? withOps : { task_id: 77, ...grad };
      return new Response(JSON.stringify(body), { status: 200 });
    }) as typeof fetch;
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AntApp><MemoryRouter><Incubator /></MemoryRouter></AntApp>
      </QueryClientProvider>,
    );
    return calls;
  }

  it("shows the graduation conditions and the owner approves the merge", async () => {
    const calls = setupOps();
    const panel = await screen.findByTestId("grad-5");
    expect(panel.textContent).toContain("还没达标");
    expect(panel.textContent).toContain("并入为：开工前预演");
    expect(screen.getByTestId("grad-useful").textContent).toContain("✗");
    expect(screen.getByTestId("grad-stable").textContent).toContain("✓");
    expect(screen.getByTestId("grad-proposal-task").textContent).toContain("#40");
    expect(screen.getByTestId("inc-quota").textContent).toContain("1.2M / 3M");
    fireEvent.click(screen.getByTestId("grad-approve"));
    fireEvent.click(await screen.findByRole("button", { name: "仍然批准" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/incubator/projects/5/graduation/approve") && c.method === "POST")).toBe(true));
    expect(calls.find((c) => c.url.endsWith("/graduation/approve"))?.body).toEqual({ reason: "", force: true });
  });

  it("revives an archived project with a new budget", async () => {
    const calls = setupOps();
    fireEvent.click(await screen.findByTestId("inc-revive-6"));
    fireEvent.click(await screen.findByTestId("inc-revive-ok"));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/incubator/projects/6/revive") && c.method === "POST")).toBe(true));
    expect(calls.find((c) => c.url.endsWith("/revive"))?.body).toEqual({ stage: "trial", reason: "" });
    expect(screen.queryByTestId("inc-revive-5")).toBeNull();   // only frozen / archived ones
  });

  it("shows the cost board and the rehearsal tab", async () => {
    const calls = setupOps({
      "/incubator/costs": { projects: [{ project_id: 5, name: "预演台", stage: "graduating", tokens: 1_500_000, tokens_30d: 400_000,
        cost_usd: 12.5, token_budget: 2_000_000, latest_score: 88, rounds: 3, tokens_per_point: 17045 }],
        quota: withOps.quota, total_tokens: 1_500_000, total_tokens_30d: 400_000, total_cost_usd: 12.5 },
      "/incubator/rehearsal": { mode: "off", days: 60, rehearsed: 4, problem_tasks: 2, predicted: 1, hit_rate: 0.5, clean_tasks: 2,
        flagged_clean: 1, extra_cost_pct: 0, min_samples: 5, recent: [{ task_id: 9, title: "改导出", size: "medium", outcome: "problem", hit: true,
          at: "", risks: [{ kind: "premise", text: "谁用这个结果没写" }, { kind: "execution", text: "守卫：先合入 main" }] }] },
    });
    fireEvent.click(await screen.findByTestId("tab-costs"));
    expect((await screen.findByTestId("cost-5")).textContent).toContain("1.5M / 2M");
    expect(screen.getByTestId("cost-5").textContent).toContain("17k");
    fireEvent.click(screen.getByTestId("tab-rehearsal"));
    expect((await screen.findByTestId("reh-rate")).textContent).toBe("50%");
    expect(screen.getByTestId("inc-rehearsal").textContent).toContain("◇ 谁用这个结果没写");
    expect(screen.getByTestId("inc-rehearsal").textContent).toContain("出了问题·预测到了");
    fireEvent.click(screen.getByText("影子模式"));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && (c.body as Record<string, unknown>)?.rehearsal_mode === "shadow")).toBe(true));
  });
});

describe("idea pool", () => {
  it("puts ideas awaiting the owner first and founds one only when he approves", async () => {
    const calls: { url: string; method: string }[] = [];
    const pool = { ideas: [
      { id: 2, title: "会议纪要助手", problem: "会后待办没人跟", who: "", mvp: "", platform_fit: "", acceptance: [], source: "agents",
        category: "work", status: "proposed", created_at: "2026-12-06T23:05:00Z", scores: { a: 82, b: 76 }, score: 79, round: 5, project_id: null, notes: ["风险：隐私"] },
      { id: 1, title: "我的点子", problem: "", who: "", mvp: "", platform_fit: "", acceptance: [], source: "owner", category: "platform",
        status: "founded", created_at: "2026-12-06T22:00:00Z", scores: {}, score: 85, round: null, project_id: 9, notes: [] },
    ], min_score: 70, daily_new: 1, ideas_at: "23:00", last_round: "2026-12-06" };
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      calls.push({ url: String(url), method });
      const body = String(url).endsWith("/auth/me") ? { role: "admin" } : String(url).endsWith("/incubator/ideas") ? pool
        : String(url).endsWith("/incubator/brief") ? { brief: "每周写周报", recent_orders: ["改周报模板"] }
        : method === "GET" ? data : { idea_id: 2, project_id: 10, goal_task_id: 30 };
      return new Response(JSON.stringify(body), { status: 200 });
    }) as typeof fetch;
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AntApp><MemoryRouter><Incubator /></MemoryRouter></AntApp>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByTestId("tab-ideas"));
    const row = await screen.findByTestId("idea-2");
    expect(row.textContent).toContain("79");
    expect(row.textContent).toContain("风险：隐私");
    expect(row.textContent).toContain("待你拍板");
    expect(row.textContent).toContain("日常工作");
    expect(screen.getByTestId("idea-waiting").textContent).toBe("1 个点子等你拍板");
    expect(screen.getByTestId("idea-1").textContent).toContain("已立项");
    expect(screen.queryByTestId("idea-found-1")).toBeNull();
    fireEvent.click(screen.getByTestId("idea-found-2"));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/incubator/ideas/2/found") && c.method === "POST")).toBe(true));
  });
});
