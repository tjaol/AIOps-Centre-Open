import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { TaskMachines, type TaskMachinesView } from "../components/TaskMachines";
import type { Task } from "../api/types";

/** ADR-204: a task's machines, what to run there, and how the machine stage is going. */
const now = "2026-12-13T20:00:00Z";
const task = { id: 5, project_id: 1, title: "跑推理", description: "", priority: 3, state: "running", state_reason: "",
  version: 3, acceptance_criteria: [], max_review_cycles: 3, review_cycle: 1, metadata_json: {}, due_at: null,
  created_at: now, updated_at: now, depends_on: [] } as unknown as Task;
const machines = [{ id: 1, name: "gpu-server", os: "linux", connection: "ssh", info: { gpu: "RTX 3090" } },
                  { id: 2, name: "mac", os: "macos", connection: "agent", info: {} }];

function mount(view: TaskMachinesView, calls: string[], tk: Task = task) {
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    calls.push(`${method} ${url} ${init.body ?? ""}`);
    if (String(url).endsWith("/machines")) return new Response(JSON.stringify(machines));
    return new Response(JSON.stringify(view));
  }) as typeof fetch;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AntApp><MemoryRouter><TaskMachines task={tk} /></MemoryRouter></AntApp>
    </QueryClientProvider>,
  );
}

describe("task on machines", () => {
  beforeEach(() => localStorage.clear());

  it("shows each machine's progress, the terminal and a command waiting for the owner", async () => {
    mount({ machine_ids: [1, 2], goal: "跑一次推理，记下 tokens/s", enabled: true, stage: { active: true, cycle: 1, commit_sha: "abc", jobs: [
      { machine_id: 1, machine: "gpu-server", os: "linux", state: "running", sid: 12, steps_done: 4, last_command: "tmux new -d -s aiops-task-5",
        last_say: "放进 tmux 跑", dir: "~/aiops/p1-demo", reconnects: 1 },
      { machine_id: 2, machine: "mac", os: "macos", state: "running", sid: 13, confirm: 99, danger: "用管理员权限运行" },
    ] } }, []);
    expect(await screen.findByTestId("task-machines")).toBeInTheDocument();
    expect(screen.getByText("跑一次推理，记下 tokens/s")).toBeInTheDocument();
    const first = screen.getByTestId("tm-job-1");
    expect(first.textContent).toContain("第 4 步");
    expect(first.textContent).toContain("$ tmux new -d -s aiops-task-5");
    expect(first.textContent).toContain("重连 1 次");
    expect(first.textContent).toContain("~/aiops/p1-demo");
    expect(screen.getAllByTestId("tm-terminal")[0].getAttribute("href")).toBe("/terminals/12");
    expect(screen.getByTestId("tm-confirm").textContent).toContain("用管理员权限运行");
    expect(screen.queryByTestId("tm-edit")).toBeNull();   // no changes while it runs
  });

  it("picks machines and what to run, and saves them", async () => {
    const calls: string[] = [];
    mount({ machine_ids: [], goal: "", enabled: true, stage: null }, calls, { ...task, state: "ready" } as Task);
    fireEvent.click(await screen.findByTestId("tm-edit"));
    fireEvent.change(screen.getByTestId("tm-goal"), { target: { value: "装依赖，跑基准" } });
    fireEvent.mouseDown(screen.getByTestId("tm-pick").querySelector(".ant-select-selector")!);
    fireEvent.click(await screen.findByText("gpu-server · RTX 3090"));
    fireEvent.click(screen.getByTestId("tm-save"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("PUT /api/v1/machines/for-task/5"))).toBe(true));
    const put = calls.find((c) => c.startsWith("PUT"))!;
    expect(JSON.parse(put.slice(put.indexOf("{")))).toEqual({ machine_ids: [1], goal: "装依赖，跑基准", enabled: true });
  });

  it("shows how long the agent has not moved and nudges it with a note (ADR-221)", async () => {
    const calls: string[] = [];
    const tenMinAgo = Date.now() / 1000 - 10 * 60 - 30;   // not on the minute: the page reads the clock again
    mount({ machine_ids: [2], goal: "", enabled: true, stage: { active: true, cycle: 1, commit_sha: "abc", jobs: [
      { machine_id: 2, machine: "mac", os: "macos", state: "running", sid: 13, steps_done: 28, agent_state: "running",
        last_say: "推理请求还在运行，我再等它输出结果。", last_step_at: tenMinAgo, thinking: false },
    ] } }, calls);
    const job = await screen.findByTestId("tm-job-2");
    expect(job.textContent).toContain("10 分钟没新动作");
    fireEvent.click(screen.getByTestId("nudge"));
    fireEvent.change(await screen.findByTestId("nudge-note"), { target: { value: "curl 已经返回了" } });
    fireEvent.click(screen.getByTestId("nudge-send"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/terminals/13/nudge"))).toBe(true));
    const sent = calls.find((c) => c.startsWith("POST /api/v1/terminals/13/nudge"))!;
    expect(JSON.parse(sent.slice(sent.indexOf("{")))).toEqual({ text: "curl 已经返回了" });
  });

  it("does not offer a nudge while a command waits for the owner's OK or the agent is thinking", async () => {
    mount({ machine_ids: [2], goal: "", enabled: true, stage: { active: true, cycle: 1, commit_sha: "abc", jobs: [
      { machine_id: 1, machine: "gpu-server", os: "linux", state: "running", sid: 12, agent_state: "running", confirm: 9, danger: "sudo" },
      { machine_id: 2, machine: "mac", os: "macos", state: "running", sid: 13, agent_state: "running",
        last_step_at: Date.now() / 1000 - 600, thinking: true },
    ] } }, []);
    await screen.findByTestId("tm-job-2");
    expect(screen.getAllByTestId("nudge")).toHaveLength(1);   // only the mac; the confirm comes first on gpu-server
    expect(screen.queryByTestId("nudge-idle")).toBeNull();     // reading the screen right now is not idle
  });
});
