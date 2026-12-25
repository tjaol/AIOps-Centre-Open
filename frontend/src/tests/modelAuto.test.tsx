import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { ModelAuto, MODEL_AUTO_TEXT, whyText, type ModelAutoView } from "../components/ModelAuto";
import { AgentModelField, accountNote, accountOptions, planNote, type AccountModel, type AccountModels } from "../components/ModelPicker";

/** ADR-215: the model list read from the account, "auto", and the automatic choice's numbers and feedback. */

const m = (value: string, level: number, description: string, extra: Partial<AccountModel> = {}): AccountModel => ({
  value, name: value, description, resolved: `claude-${value}-5-5`, efforts: [], is_default: false, legacy: false,
  level, level_guess: level, level_set: false, price_in: 4, price_out: 20, ...extra });
const account: AccountModels = {
  agent_id: "claude-01", provider_id: "claude_code", source: "account", fetched_at: "2026-12-16T18:03:00+00:00", error: "",
  models: [m("default", 0, "Use the default model", { is_default: true }), m("opus", 3, "Opus 5.5 · Best for complex tasks"),
    m("sonnet", 2, "Sonnet 5.5 · Efficient"), m("haiku", 1, "Haiku 5.5 · Fastest"),
    m("opus-next", 3, "Opus 6", { trial: "trying" })],
};
const view: ModelAutoView = {
  days: 30,
  config: { profile: "balanced", role_levels: { planner: 3, developer: 3, reviewer: 2, tester: 2, fixer: 2, answerer: 2 },
    role_levels_own: {}, model_levels: { "claude_code:fable": 0 }, threshold: 80, min_samples: 5, explore_pct: 10, learn: true,
    difficulty: false, quota_pct: 80, try_new: false, weekly_report: false },
  profiles: { saver: { planner: 2, developer: 2, reviewer: 2, tester: 1, fixer: 2, answerer: 1 },
    balanced: { planner: 3, developer: 3, reviewer: 2, tester: 2, fixer: 2, answerer: 2 },
    quality: { planner: 3, developer: 3, reviewer: 3, tester: 2, fixer: 3, answerer: 2 } },
  roles: ["planner", "developer", "reviewer", "tester", "fixer", "answerer"],
  agents: [{ id: "claude-01", display_name: "Claude A", provider_id: "claude_code", enabled: true, auto: true, effort_auto: false, quota_pct: 85 },
    { id: "codex-01", display_name: "Codex #1", provider_id: "codex", enabled: true, auto: false }],
  models: { claude_code: account.models },
  metrics: [{ provider_id: "claude_code", model: "sonnet", role: "developer", runs: 7, judged: 6, right: 6, rate: 1, avg_tokens: 260429,
    cost: 0, auto_runs: 7, good: 1, too_weak: 0, too_strong: 0, enough: true },
  { provider_id: "claude_code", model: "haiku", role: "tester", runs: 2, judged: 2, right: 1, rate: 0.5, avg_tokens: 62000,
    cost: 0, auto_runs: 2, good: 0, too_weak: 1, too_strong: 0, enough: false }],
  reflection: { auto_runs: 25, judged: 24, right: 21, rate: 0.875, explored: 11, explored_right: 9, explored_judged: 11,
    feedback: { good: 1, too_weak: 1, too_strong: 0 },
    saving: { runs: 25, spent_usd: 22.14, at_default_usd: 26.36, saved_usd: 4.22, saved_pct: 16 },
    conclusions: [{ provider_id: "claude_code", role: "developer", base_model: "opus", model: "sonnet", kind: "down",
      why: "proven_cheaper", rate: 1, judged: 6 }] },
  recent: [{ run_id: 25, task_id: 9, task_title: "首页加载慢", agent_id: "claude-01", provider_id: "claude_code", role: "developer",
    model: "sonnet", source: "agent", auto: true, level: 2, status: "succeeded", right: true, tokens: 1000, feedback: "good",
    feedback_note: "", at: "2026-12-16T18:03:00+00:00", effort: "high",
    reason: { base: 3, steps: [{ why: "proven_cheaper", to: 2, model: "sonnet", rate: 1, judged: 6 }], effort: "high", effort_auto: { why: ["difficulty_hard"] } } },
  { run_id: 24, task_id: 8, task_title: "支付回调", agent_id: "claude-01", provider_id: "claude_code", role: "developer",
    model: "opus", source: "task", auto: false, level: 3, status: "failed", right: false, tokens: 1000, feedback: "",
    feedback_note: "", at: "2026-12-16T18:00:00+00:00", reason: {} }],
};

type Call = { url: string; method: string; body: unknown };
function serve(calls: Call[]) {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const u = String(url);
    calls.push({ url: u, method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null });
    const body = u.endsWith("/agents/model-auto") ? view
      : u.endsWith("/agents/models") ? { catalog: {}, main_developer: { agent: "", model: "" },
        agents: [{ id: "claude-01", display_name: "Claude A", provider_id: "claude_code", adapter: "claude_code", enabled: true, model: "auto", effort: "high", account }] }
        : u.endsWith("/models/refresh") ? account
          : u.includes("/model-auto/report") ? { days: 7, from: "2026-12-09T00:00:00+00:00", to: "2026-12-16T00:00:00+00:00", rows: [], best: {},
            markdown: "# 模型对比（2026-12-09 到 2026-12-16）\n\n- claude_code 最划算的是 **sonnet**：正确率 100%，每次做对 $4.000。" } : {};
    return new Response(JSON.stringify(body), { status: 200 });
  }) as typeof fetch;
  return () => { globalThis.fetch = original; };
}
const wrap = (node: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><AntApp>{node}</AntApp></MemoryRouter>
  </QueryClientProvider>);
const sent = (calls: Call[], method: string, part: string) => calls.filter((c) => c.method === method && c.url.includes(part)).map((c) => c.body);

/** The entry of the list that is open now (a closed Select shows its value with the same title). */
const option = (title: string) => waitFor(() => {
  const found = Array.from(document.querySelectorAll<HTMLElement>(`.ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option[title="${title}"]`));
  if (!found.length) throw new Error(`no open option ${title}`);
  return found.at(-1)!;
});

describe("model field on an agent's card", () => {
  it("lists the account's models with auto first, even when a model is already chosen, and saves the pick", async () => {
    const restore = serve([]);
    const saved: string[] = [];
    wrap(<AgentModelField agentId="claude-01" value="opus" real account={account} placeholder="默认模型" onSave={(v) => saved.push(v)} />);
    expect(screen.getByTestId("model-note-claude-01")).toHaveTextContent("账号的模型");
    fireEvent.mouseDown(screen.getByTestId("model-claude-01").querySelector("input")!);
    expect(await screen.findByTestId("opt-auto")).toHaveTextContent("自动选择");
    const shown = Array.from(document.querySelectorAll("[data-model]")).map((e) => e.getAttribute("data-model"));
    expect(shown).toEqual(["default", "opus", "sonnet", "haiku", "opus-next"]);   // not narrowed to "opus"
    fireEvent.click(screen.getByTestId("opt-auto"));
    expect(saved).toEqual(["auto"]);
    restore();
  });

  it("an emptied box changes nothing on blur; a typed name is saved", async () => {
    const restore = serve([]);
    const saved: string[] = [];
    wrap(<AgentModelField agentId="claude-01" value="opus" real account={account} placeholder="默认模型" onSave={(v) => saved.push(v)} />);
    const input = screen.getByTestId("model-claude-01").querySelector("input")!;
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.blur(input);
    expect(saved).toEqual([]);
    fireEvent.change(input, { target: { value: "claude-opus-6" } });
    fireEvent.blur(input);
    expect(saved).toEqual(["claude-opus-6"]);
    restore();
  });

  it("asks the account again, and says where the list came from", async () => {
    const calls: Call[] = [];
    const restore = serve(calls);
    wrap(<AgentModelField agentId="claude-01" value="" real account={{ ...account, source: "builtin", fetched_at: null }}
      placeholder="默认模型" onSave={() => undefined} />);
    expect(screen.getByTestId("model-note-claude-01")).toHaveTextContent("还没读过这个账号的模型");
    fireEvent.click(screen.getByTestId("model-read-claude-01"));
    await waitFor(() => expect(sent(calls, "POST", "/agents/claude-01/models/refresh").length).toBe(1));
    expect(accountNote({ ...account, error: "not logged in" }, "zh")).toContain("没读到：not logged in");
    restore();
  });

  it("on the Mock there is no account to ask", () => {
    const restore = serve([]);
    wrap(<AgentModelField agentId="claude-01" value="" real={false} account={undefined} placeholder="默认模型" onSave={() => undefined} />);
    expect(screen.getByTestId("model-read-claude-01")).toBeDisabled();
    restore();
  });
});

describe("what an account's plan lacks (ADR-263)", () => {
  const row = (value: string, blocked: AccountModel["blocked"]): AccountModel => ({ value, name: value, description: "", resolved: "",
    efforts: [], is_default: false, legacy: false, level: blocked ? 0 : 3, level_guess: 3, level_set: false, price_in: null, price_out: null, blocked });
  const pro: AccountModels = { agent_id: "claude-02", provider_id: "claude_code", source: "account", fetched_at: null, error: "",
    plan: "Pro", models: [row("opus", ""), row("fable", "credits")] };

  it("names the plan and the model it cannot use, and does not offer it", () => {
    expect(planNote(pro, "zh")).toBe("套餐 Pro · 这个账号用不了 fable，平台不会派给它");
    expect(accountOptions(pro, "zh").filter((o) => o.disabled).map((o) => o.value)).toEqual(["fable"]);
  });

  it("says nothing for an older server that sends neither", () => {
    const old = { ...pro, plan: undefined, models: [row("opus", undefined)] };
    expect(planNote(old, "zh")).toBe("");
    expect(accountOptions(old, "en").some((o) => o.disabled)).toBe(false);
  });
});

describe("automatic model choice panel", () => {
  it("shows correctness, what the platform concluded, the saving and why each model was picked", async () => {
    const restore = serve([]);
    wrap(<ModelAuto readOnly={false} />);
    expect(await screen.findByTestId("ma-rate-sonnet-developer")).toHaveTextContent("100% 6/6");
    expect(screen.getByTestId("ma-rate-haiku-tester")).toHaveTextContent("样本还不够");
    const ref = screen.getByTestId("ma-reflect");
    expect(ref).toHaveTextContent("自动选了 25 次，其中能判断的 24 次里 21 次一次做对（88%）");
    expect(ref).toHaveTextContent("试用更省的模型 11 次");
    expect(screen.getByTestId("ma-saving")).toHaveTextContent("省了约 $4.22（16%）");
    expect(screen.getByTestId("ma-conclusion-claude_code-developer")).toHaveTextContent("开发：降到更省的 sonnet（方案里是 opus）");
    expect(screen.getByTestId("ma-why-25")).toHaveTextContent("按方案从第 3 档开始；sonnet 做这类工作正确率 100%（6 次），够用且更省");
    expect(screen.getByTestId("ma-why-24")).toHaveTextContent("固定：任务指定");
    restore();
  });

  it("every reason the server can give has words, in both languages", () => {
    const whys = ["rework", "earlier_failed", "owner_too_weak", "owner_too_strong", "low_rate", "proven_cheaper", "owner_says_strong", "explore",
      "difficulty_hard", "difficulty_easy", "quota", "trial_new"];
    for (const lang of ["zh", "en"] as const) {
      for (const why of whys) {
        const text = whyText(MODEL_AUTO_TEXT[lang], { auto: true, source: "agent", reason: { base: 2, steps: [{ why, model: "sonnet", rate: 0.5, judged: 4, cycle: 2, votes: 3 }] } });
        expect(MODEL_AUTO_TEXT[lang].whys[why]).toBeTruthy();
        expect(text).not.toMatch(/[{}]/);
      }
    }
  });

  it("feedback is one click, and a second click takes it back", async () => {
    const calls: Call[] = [];
    const restore = serve(calls);
    wrap(<ModelAuto readOnly={false} />);
    fireEvent.click(await screen.findByTestId("ma-fb-24-too_weak"));
    await waitFor(() => expect(sent(calls, "POST", "/feedback/24")).toEqual([{ feedback: "too_weak" }]));
    expect(screen.getByTestId("ma-fb-25-good")).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByTestId("ma-fb-25-good"));
    await waitFor(() => expect(sent(calls, "POST", "/feedback/25")).toEqual([{ feedback: "" }]));
    restore();
  });

  it("the rules are the owner's: profile, a role's level, a model's level, and who uses auto", async () => {
    const calls: Call[] = [];
    const restore = serve(calls);
    wrap(<ModelAuto readOnly={false} />);
    const rules = await screen.findByTestId("ma-rules");
    fireEvent.mouseDown(within(rules).getByTestId("ma-role-reviewer").querySelector(".ant-select-selector")!);
    fireEvent.click(await option("3 强"));
    await waitFor(() => expect(sent(calls, "PATCH", "/settings")).toContainEqual({ model_auto_role_levels: { reviewer: 3 } }));
    fireEvent.mouseDown(within(rules).getByTestId("ma-level-claude_code-haiku").querySelector(".ant-select-selector")!);
    fireEvent.click(await option("不自动使用"));
    await waitFor(() => expect(sent(calls, "PATCH", "/settings")).toContainEqual(
      { model_auto_model_levels: { "claude_code:fable": 0, "claude_code:haiku": 0 } }));
    fireEvent.click(within(rules).getByTestId("ma-learn"));
    await waitFor(() => expect(sent(calls, "PATCH", "/settings")).toContainEqual({ model_auto_learn: false }));
    // turning auto off for an agent keeps its thinking effort
    fireEvent.click(screen.getByTestId("ma-auto-claude-01"));
    await waitFor(() => expect(sent(calls, "PUT", "/agents/claude-01/model")).toEqual([{ model: "", effort: "high" }]));
    restore();
  });

  it("ADR-216: difficulty, quota, new-model trial and the weekly report are switches; effort can be automatic too", async () => {
    const calls: Call[] = [];
    const restore = serve(calls);
    wrap(<ModelAuto readOnly={false} />);
    const more = await screen.findByTestId("ma-more");
    for (const key of ["model_auto_difficulty", "model_auto_try_new", "model_auto_weekly_report"]) {
      fireEvent.click(within(more).getByTestId(`ma-${key}`));
      await waitFor(() => expect(sent(calls, "PATCH", "/settings")).toContainEqual({ [key]: true }));
    }
    const quota = within(more).getByTestId("ma-model_auto_quota_pct");
    fireEvent.change(quota, { target: { value: "70" } });
    fireEvent.blur(quota);
    await waitFor(() => expect(sent(calls, "PATCH", "/settings")).toContainEqual({ model_auto_quota_pct: 70 }));
    expect(screen.getByTestId("ma-quota-claude-01")).toHaveTextContent("额度已用 85%");
    expect(screen.getByTestId("ma-trial-opus-next")).toHaveTextContent("试用中");
    expect(screen.getByTestId("ma-effort-of-25")).toHaveTextContent("high (自动)");
    // the effort switch keeps the agent's model
    fireEvent.click(screen.getByTestId("ma-effort-claude-01"));
    await waitFor(() => expect(sent(calls, "PUT", "/agents/claude-01/model")).toEqual([{ model: "auto", effort: "auto" }]));
    restore();
  });

  it("ADR-216: a comparison can be made on the spot and read on the page", async () => {
    const restore = serve([]);
    wrap(<ModelAuto readOnly={false} />);
    expect(await screen.findByTestId("ma-report")).toHaveTextContent("还没有周报");
    fireEvent.click(screen.getByTestId("ma-report-now"));
    expect(await screen.findByTestId("ma-report-body")).toHaveTextContent("claude_code 最划算的是 sonnet");
    expect(screen.getByTestId("ma-report-download")).toBeInTheDocument();
    restore();
  });

  it("observers can read everything and change nothing", async () => {
    const restore = serve([]);
    wrap(<ModelAuto readOnly />);
    expect(await screen.findByTestId("ma-fb-24-good")).toBeDisabled();
    expect(screen.getByTestId("ma-auto-claude-01")).toBeDisabled();
    restore();
  });
});
