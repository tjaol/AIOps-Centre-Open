import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import type { Task, TaskExplain } from "../api/types";
import { isEnglish, StopExplain } from "../components/StopExplain";

const task = { id: 21, project_id: 1, title: "修复 CI", state: "blocked", version: 3, metadata_json: {} } as unknown as Task;
const ex: TaskExplain = {
  state: "blocked", kind: "reviewer_blocked", headline: "评审认为按现在的要求做不下去",
  cause: "评审 Agent 判定“做不下去”。它的理由：这一轮没有任何代码改动", fix: "点“加条件继续做”，写明可以怎么验收",
  actions: ["continue", "retry", "cancel"], original: "The supplied diff is empty and I could not verify the CI acceptance criterion.",
  original_is_english: true, arbiter: null, conditions: [],
};

/** ADR-179: a stopped task says why and what to do in Chinese, with the buttons; "加条件继续做" posts the conditions. */
describe("stop explanation", () => {
  it("shows cause, fix, the English original folded, and continues with conditions", async () => {
    const calls: { url: string; body: string }[] = [];
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      calls.push({ url: `${init.method ?? "GET"} ${url}`, body: String(init.body ?? "") });
      return new Response(JSON.stringify(String(url).endsWith("/auth/me") ? { role: "admin" } : { ...task, state: "queued" }), { status: 200 });
    }) as typeof fetch;
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AntApp><MemoryRouter><StopExplain task={task} ex={ex} /></MemoryRouter></AntApp>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("stop-cause").textContent).toContain("没有任何代码改动");
    expect(screen.getByTestId("stop-fix").textContent).toContain("加条件继续做");
    expect(screen.getByTestId("stop-original").textContent).toContain("原文（英文）");
    expect(screen.getByTestId("stop-retry")).toBeTruthy();
    fireEvent.click(screen.getByTestId("stop-continue"));
    fireEvent.change(await screen.findByTestId("continue-text"), { target: { value: "unittest 和 smoke 通过就算完成" } });
    fireEvent.click(screen.getByTestId("continue-send"));
    await waitFor(() => expect(calls.some((c) => c.url === "POST /api/v1/tasks/21/continue" && c.body.includes("unittest"))).toBe(true));
  });

  it("raises the incubated project's budget and retries in one step (加预算重试)", async () => {
    const calls: { url: string; body: string }[] = [];
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      calls.push({ url: `${init.method ?? "GET"} ${url}`, body: String(init.body ?? "") });
      const body = String(url).endsWith("/auth/me") ? { role: "admin" }
        : { task_id: 37, project_id: 5, old_budget: 2_000_000, budget: 3_100_000, used: 2_004_934, held_by_total: false };
      return new Response(JSON.stringify(body), { status: 200 });
    }) as typeof fetch;
    const t37 = { ...task, id: 37 } as Task;
    const budgetEx: TaskExplain = {
      ...ex, kind: "usage_limit", headline: "孵化项目的预算用完了", original_is_english: false, original: "",
      actions: ["incubator", "retry", "cancel", "raise_budget"],
      budget: { project_id: 5, project_name: "文件名冲突合并助手", used: 2_004_934, budget: 2_000_000, suggested: 3_100_000,
                total_over: true, total_used_24h: 900_000, total_cap: 900_000, total_share: 30 },
    };
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AntApp><MemoryRouter><StopExplain task={t37} ex={budgetEx} /></MemoryRouter></AntApp>
      </QueryClientProvider>,
    );
    const buttons = screen.getByTestId("stop-actions").querySelectorAll("button");
    expect(buttons[buttons.length - 1].textContent).toContain("加预算重试");
    fireEvent.click(screen.getByTestId("stop-raise-budget"));
    expect((await screen.findByTestId("raise-budget-now")).textContent).toContain("2,004,934");
    expect(screen.getByTestId("raise-budget-total").textContent).toContain("30%");
    fireEvent.click(screen.getByTestId("raise-budget-send"));
    await waitFor(() => expect(calls.some((c) => c.url === "POST /api/v1/tasks/37/raise-budget" && c.body === '{"token_budget":3100000}')).toBe(true));
  });

  it("tells English from Chinese", () => {
    expect(isEnglish(ex.original)).toBe(true);
    expect(isEnglish("评审认为 diff 为空，没法验证 CI")).toBe(false);
  });
});
