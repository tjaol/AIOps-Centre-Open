import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import AnswersPage from "../pages/Answers";
import { arrange, dayGroup, parseSlash, slashMatches, stepSummary, taskProgress } from "../components/Chat";
import { describe as describeEvent, tabCount, type WorkbenchData } from "../components/Workbench";
import { zh } from "../locales/zh";

/** ADR-222: 「指令与回答」 as a chat window, with the workbench beside it. */

const t = ((k: keyof typeof zh) => zh[k] ?? k) as Parameters<typeof stepSummary>[1];
const now = new Date().toISOString();
const msg = (over: Record<string, unknown>) => ({ id: 1, author: "agent", agent_id: "claude-01", agent_name: "Claude A", role: "chat",
  kind: "answer", text: "", data: {}, task_id: null, status: "done", created_at: now, updated_at: now, ...over });

describe("chat helpers", () => {
  it("reads / commands and offers the matching ones", () => {
    expect(parseSlash("/并行 a\nb")).toEqual({ cmd: "并行", rest: "a\nb" });
    expect(parseSlash("/审核")).toEqual({ cmd: "审核", rest: "" });
    expect(parseSlash("/不存在 x")).toBeNull();
    expect(parseSlash("普通的话")).toBeNull();
    expect(slashMatches("/")).toHaveLength(9);
    expect(slashMatches("/审")).toEqual(["审核"]);
    expect(slashMatches("/审核 x")).toEqual([]);
  });
  it("shows progress, day groups and step counts", () => {
    expect(taskProgress("completed")).toBe(100);
    expect(taskProgress("running")).toBeLessThan(taskProgress("reviewing"));
    const today = new Date(2026, 11, 20, 15);
    expect(dayGroup(new Date(2026, 11, 20, 9).toISOString(), today)).toBe("today");
    expect(dayGroup(new Date(2026, 11, 19, 23).toISOString(), today)).toBe("yesterday");
    expect(dayGroup(new Date(2026, 11, 1).toISOString(), today)).toBe("earlier");
    expect(stepSummary([{ tool: "Read" }, { tool: "Read" }, { tool: "Grep" }, { tool: "Bash" }], t)).toBe("读了 2 个文件 · 搜索 1 次 · 其它 1 步");
  });
  it("folds platform notes together and turns task notes into one card per task", () => {
    const items = arrange([
      msg({ id: 1, author: "owner", role: "", kind: "ask", text: "做 x" }) as never,
      msg({ id: 2, author: "platform", role: "", kind: "progress", text: "▶ 开始" }) as never,
      msg({ id: 3, author: "platform", role: "", kind: "progress", text: "✓ 好了" }) as never,
      msg({ id: 4, text: "好的" }) as never,
    ]);
    expect(items.map((x) => x.kind)).toEqual(["msg", "notes", "msg"]);
  });
});

describe("workbench helpers", () => {
  const wb: WorkbenchData = {
    conversation_id: 7, active: true,
    timeline: [{ at: now, task_id: 42, type: "task.state_changed", detail: { from: "queued", to: "running", reason: "" } },
               { at: now, task_id: 42, type: "run.tool_call", detail: { tool: "Bash", arg: "npm test" } }],
    tasks: [{ id: 42, title: "加记住我", state: "running", reason: "", agents: { developer: "claude-01" }, updated_at: now, explain: null, machines: [] }],
    terminals: [], changes: [{ task_id: 42, title: "加记住我", commit: "abc", files: [{ path: "a.ts", added: 3, removed: 1 }, { path: "b.ts" }] }],
    sources: { topics: ["machines"], read: ["Read: README.md"], videos: [] },
  };
  it("counts each tab and says each line in words", () => {
    expect(tabCount(wb, "progress")).toBe(2);
    expect(tabCount(wb, "changes")).toBe(2);
    expect(tabCount(wb, "terminals")).toBe(0);
    expect(tabCount(wb, "sources")).toBe(2);
    expect(describeEvent(wb.timeline[0], t)).toContain("→");
    expect(describeEvent(wb.timeline[1], t)).toBe("Bash npm test");
  });
});

describe("chat window (ADR-222)", () => {
  const narrow = window.matchMedia;
  afterEach(() => { window.matchMedia = narrow; });
  it("shows the conversation, sends with Enter, offers / commands and shows the workbench", async () => {
    window.matchMedia = ((q: string) => ({ ...narrow(q), matches: q.includes("min-width") })) as typeof window.matchMedia;   // a wide screen
    const original = globalThis.fetch;
    localStorage.clear();
    const conv = { id: 7, project_id: 1, title: "加记住我", kind: "task", developer_agent_id: "claude-01", reviewer_agent_id: null,
      developer_name: "Claude A", reviewer_name: "", created_at: now, updated_at: now, thinking: true, last: "好的",
      tasks: [{ id: 42, title: "加记住我", state: "running" }],
      messages: [msg({ id: 1, author: "owner", agent_id: null, role: "", kind: "ask", text: "加记住我" }),
                 msg({ id: 2, author: "platform", agent_id: null, role: "", kind: "progress", text: "▶ #42 开始开发", task_id: 42, data: { task_ids: [42] } }),
                 msg({ id: 3, text: "我先看看登录页", data: { steps: [{ tool: "Read", detail: "Login.tsx" }] } }),
                 msg({ id: 4, status: "running", data: { live: { text: "正在写的**半句**" } } })] };
    const wb: WorkbenchData = {
      conversation_id: 7, active: true,
      timeline: [{ at: now, task_id: 42, type: "note", detail: { text: "▶ #42 开始开发" } },
                 { at: now, task_id: 42, type: "run.tool_call", detail: { tool: "Bash", arg: "npm test" } }],
      tasks: [{ id: 42, title: "加记住我", state: "blocked", reason: "x", agents: { developer: "claude-01" }, updated_at: now,
                explain: { headline: "测试没过", cause: "缺依赖", fix: "装上再跑" }, machines: [] }],
      terminals: [{ id: 5, task_id: 42, machine_name: "3090", status: "open", controller: "agent", updated_at: now, screen: "$ nvidia-smi\nok" }],
      changes: [{ task_id: 42, title: "加记住我", commit: "abc1234", files: [{ path: "src/Login.tsx", added: 12, removed: 2 }] }],
      sources: { topics: ["machines"], read: ["Read: Login.tsx"], videos: [] },
    };
    const posts: { path: string; body: unknown }[] = [];
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      if (init?.method === "POST") posts.push({ path, body: init.body ? JSON.parse(String(init.body)) : null });
      const body = path === "/conversations" ? [conv] : path.startsWith("/conversations/7/workbench") ? wb
        : path.startsWith("/conversations/7") ? conv
        : path === "/projects" ? [{ id: 1, name: "Demo" }]
        : path === "/agents" ? [{ id: "claude-01", display_name: "Claude A", enabled: true, capabilities: ["develop"] }] : [];
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><AnswersPage /></AntApp></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("chat-owner")).toHaveTextContent("加记住我");
      expect(screen.getByTestId("chat-title")).toHaveTextContent("加记住我");
      expect(screen.getByTestId("chat-live")).toHaveTextContent("正在写的半句");
      expect(screen.getByTestId("chat-steps")).toBeInTheDocument();
      // while it writes, the send button is a stop button
      fireEvent.click(screen.getByTestId("chat-stop"));
      await waitFor(() => expect(posts.some((p) => p.path === "/conversations/7/stop")).toBe(true));

      // "/" opens the command menu; Enter on a partial command completes it
      const input = screen.getByTestId("chat-input");
      fireEvent.change(input, { target: { value: "/审" } });
      expect(within(screen.getByTestId("chat-slash")).getByText("/审核")).toBeInTheDocument();
      fireEvent.keyDown(input, { key: "Enter" });
      expect(input).toHaveValue("/审核 ");
      fireEvent.change(input, { target: { value: "/审核" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(posts.some((p) => p.path === "/conversations/7/review")).toBe(true));

      // plain words with Enter: a follow-up in the same conversation; Shift+Enter does not send
      fireEvent.change(input, { target: { value: "多久能好？" } });
      fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
      expect(posts.some((p) => p.path === "/conversations/7/messages")).toBe(false);
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(posts.find((p) => p.path === "/conversations/7/messages")?.body).toEqual({ text: "多久能好？", attachments: [] }));

      // the workbench: progress (commands folded), tasks with why it stopped, terminals, changes, sources
      const bench = await screen.findByTestId("workbench");
      expect(await within(bench).findByTestId("wb-progress")).toHaveTextContent("开始开发");
      expect(within(bench).getByTestId("wb-progress")).not.toHaveTextContent("npm test");
      fireEvent.click(within(bench).getByTestId("wb-tools"));
      expect(within(bench).getByTestId("wb-progress")).toHaveTextContent("Bash npm test");
      fireEvent.click(within(bench).getByTestId("wb-tab-tasks"));
      expect(within(bench).getByTestId("wb-tasks")).toHaveTextContent("缺依赖");
      fireEvent.click(within(bench).getByTestId("wb-tab-terminals"));
      expect(within(bench).getByTestId("wb-terminals")).toHaveTextContent("nvidia-smi");
      fireEvent.click(within(bench).getByTestId("wb-tab-changes"));
      expect(within(bench).getByTestId("wb-changes")).toHaveTextContent("src/Login.tsx+12−2");
      fireEvent.click(within(bench).getByTestId("wb-tab-sources"));
      expect(within(bench).getByTestId("wb-sources")).toHaveTextContent("Login.tsx");
      // closed, it stays closed and a button brings it back
      fireEvent.click(within(bench).getByTestId("wb-close"));
      expect(screen.queryByTestId("workbench")).toBeNull();
      expect(localStorage.getItem("aiops.chat.workbench")).toBe("0");
      fireEvent.click(screen.getByTestId("chat-wb-btn"));
      expect(screen.getByTestId("workbench")).toBeInTheDocument();
    } finally {
      globalThis.fetch = original;
    }
  });
  it("on a phone the workbench is a drawer opened from the header", async () => {
    const original = globalThis.fetch;
    localStorage.clear();
    const conv = { id: 8, project_id: 1, title: "问问", kind: "question", developer_agent_id: "claude-01", reviewer_agent_id: null,
      developer_name: "Claude A", reviewer_name: "", created_at: now, updated_at: now, thinking: false, last: "", tasks: [],
      messages: [msg({ id: 1, author: "owner", agent_id: null, role: "", kind: "ask", text: "几个任务？" })] };
    globalThis.fetch = (async (url: string) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      const body = path === "/conversations" ? [conv] : path === "/conversations/8/workbench"
        ? { conversation_id: 8, active: false, timeline: [], tasks: [], terminals: [], changes: [], sources: { topics: [], read: [], videos: [] } }
        : path.startsWith("/conversations/8") ? conv : [];
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><AnswersPage /></AntApp></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("chat-owner")).toHaveTextContent("几个任务？");
      expect(screen.queryByTestId("workbench")).toBeNull();
      fireEvent.click(screen.getByTestId("chat-wb-btn"));
      expect(screen.getByTestId("workbench")).toHaveClass("wb-m");
      expect(await screen.findByText(zh["wb.empty.progress"])).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("wb-close"));
      expect(screen.queryByTestId("workbench")).toBeNull();
    } finally {
      globalThis.fetch = original;
    }
  });
});

describe("feels like Claude Code desktop (ADR-223)", () => {
  const narrow = window.matchMedia;
  afterEach(() => { window.matchMedia = narrow; });

  it("tool rows, Ctrl+O, files, @, model, queue, rename and archive", async () => {
    window.matchMedia = ((q: string) => ({ ...narrow(q), matches: q.includes("min-width") })) as typeof window.matchMedia;
    const original = globalThis.fetch;
    localStorage.clear();
    const steps = Array.from({ length: 8 }, (_, i) => ({ tool: i === 0 ? "Grep" : "Read", detail: `f${i}.ts`, id: `t${i}`, out: i === 0 ? "a.ts:1\nb.ts:2" : "line1\nline2\nline3" }));
    const conv = { id: 9, project_id: 1, title: "看代码", kind: "question", developer_agent_id: "claude-01", reviewer_agent_id: null,
      developer_name: "Claude A", reviewer_name: "", created_at: now, updated_at: now, thinking: true, last: "", tasks: [],
      model: "", effort: "", archived: false,
      messages: [msg({ id: 1, author: "owner", agent_id: null, role: "", kind: "ask", text: "（见附件）",
                       data: { attachments: [{ token: "a".repeat(32), name: "log.txt", size: 2048, type: "text/plain" }] } }),
                 msg({ id: 2, text: "看完了", data: { steps, model: "claude-opus-5-5" } }),
                 msg({ id: 3, status: "running", data: { live: { text: "在写", steps: [{ tool: "Read", detail: "x.ts", id: "r1" }] } } }),
                 msg({ id: 4, status: "pending" })] };
    const calls: { method: string; path: string; body: unknown }[] = [];
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const full = String(url).replace("/api/v1", "");
      const path = full.split("?")[0];
      const method = init?.method ?? "GET";
      const body = init?.body instanceof FormData ? "form" : init?.body ? JSON.parse(String(init.body)) : null;
      calls.push({ method, path: full, body });
      const out = path === "/conversations/uploads" ? { token: "b".repeat(32), name: "shot.png", size: 10, type: "image/png" }
        : path === "/conversations/files" ? ["src/login/Login.tsx", "docs/login.md"]
        : path === "/conversations" ? [conv] : path.startsWith("/conversations/9/workbench") ? { conversation_id: 9, active: false, timeline: [], tasks: [], terminals: [], changes: [], sources: { topics: [], read: [], videos: [] } }
        : path.startsWith("/conversations/9") ? (method === "PATCH" ? { ...conv, ...(body as object) } : conv)
        : path === "/agents/models" ? { catalog: { claude_code: { efforts: ["low", "high"] } }, agents: [{ id: "claude-01", provider_id: "claude_code", model: "", effort: "",
            account: { models: [{ value: "claude-opus-5-5", name: "Opus 5.5", description: "", efforts: ["low", "high", "max"], legacy: false }] } }] }
        : path === "/projects" ? [{ id: 1, name: "Demo" }]
        : path === "/agents" ? [{ id: "claude-01", display_name: "Claude A", enabled: true, capabilities: ["develop"] }] : [];
      return new Response(JSON.stringify(out), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><AnswersPage /></AntApp></MemoryRouter></QueryClientProvider>);
      // the owner's file, and the model that answered
      expect(await within(await screen.findByTestId("chat-owner")).findByText(/log\.txt/)).toBeInTheDocument();
      expect(screen.getByTestId("chat-answer-model")).toHaveTextContent("claude-opus-5-5");
      // a row per tool with its result; 8 rows fold in the middle; the running one has no result yet
      const done = within(screen.getByTestId("chat-agent-2"));
      expect(done.getAllByTestId("chat-tool")).toHaveLength(5);
      expect(done.getAllByTestId("chat-tool")[0]).toHaveTextContent("Search(f0.ts)⎿ 找到 2 处");
      expect(done.getAllByTestId("chat-tool")[1]).toHaveTextContent("读了 3 行");
      fireEvent.click(done.getByTestId("chat-tools-more"));
      expect(done.getAllByTestId("chat-tool")).toHaveLength(8);
      expect(within(screen.getByTestId("chat-agent-3")).getByTestId("chat-tool")).toHaveClass("run");
      expect(within(screen.getByTestId("chat-agent-4")).getByTestId("chat-queued")).toBeInTheDocument();
      // Ctrl+O: every output open, remembered
      expect(done.queryByTestId("chat-tool-out")).toBeNull();
      fireEvent.keyDown(window, { key: "o", ctrlKey: true });
      expect(done.getAllByTestId("chat-tool-out")).toHaveLength(8);
      expect(localStorage.getItem("aiops.chat.view")).toBe("verbose");

      // a file picked with ＋ uploads at once and goes with the next message, also while the agent is busy
      const input = screen.getByTestId("chat-input");
      fireEvent.change(screen.getByTestId("chat-attach-input"), { target: { files: [new File(["x"], "shot.png", { type: "image/png" })] } });
      await waitFor(() => expect(calls.some((c) => c.path === "/conversations/uploads" && c.body === "form")).toBe(true));
      await waitFor(() => expect(within(screen.getByTestId("chat-files")).getByTestId("chat-file")).not.toHaveClass("busy"));
      // "@" offers the project's files; Enter puts the path in
      fireEvent.change(input, { target: { value: "看看 @log", selectionStart: 7 } });
      expect(await within(await screen.findByTestId("chat-at")).findByText("src/login/Login.tsx")).toBeInTheDocument();
      fireEvent.keyDown(input, { key: "Enter" });
      expect(input).toHaveValue("看看 @src/login/Login.tsx ");
      expect(screen.getByTestId("chat-send")).toHaveTextContent("排队发送");
      fireEvent.click(screen.getByTestId("chat-send"));
      await waitFor(() => expect(calls.find((c) => c.method === "POST" && c.path === "/conversations/9/messages")?.body)
        .toEqual({ text: "看看 @src/login/Login.tsx", attachments: ["b".repeat(32)] }));
      await waitFor(() => expect(screen.queryByTestId("chat-files")).toBeNull());

      // the model under the input box is this chat's
      expect(await screen.findByTestId("chat-model")).toHaveTextContent("模型：默认");

      // double-click the title to rename; the list's ⋯ archives
      fireEvent.doubleClick(screen.getByTestId("chat-title"));
      fireEvent.change(screen.getByTestId("chat-title-edit"), { target: { value: "看登录代码" } });
      fireEvent.keyDown(screen.getByTestId("chat-title-edit"), { key: "Enter" });
      await waitFor(() => expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ title: "看登录代码" }));
      fireEvent.click(screen.getByTestId("chat-conv-more-9"));
      fireEvent.click(await screen.findByText("归档"));
      await waitFor(() => expect(calls.filter((c) => c.method === "PATCH").pop()?.body).toEqual({ archived: true }));
      fireEvent.click(screen.getByTestId("chat-show-archived"));
      await waitFor(() => expect(calls.some((c) => c.path.startsWith("/conversations?limit=60&archived=true"))).toBe(true));
    } finally {
      globalThis.fetch = original;
    }
  });
});

describe("the agent works in the chat (ADR-224)", () => {
  const narrow = window.matchMedia;
  afterEach(() => { window.matchMedia = narrow; });

  it("helpers: modes cycle, the step in words, the rule's label", async () => {
    const { nextMode, askWhat, keyLabel, isWork } = await import("../components/ChatWork");
    expect(nextMode("ask")).toBe("plan");
    expect(nextMode("auto")).toBe("ask");
    expect(nextMode("weird")).toBe("plan");
    expect(isWork("accept_edits") && isWork("manual") && !isWork("plan")).toBe(true);
    expect(askWhat({ request_id: "r", tool: "Bash", input: { command: "rm -rf build" }, reason: "", risk: "high", person_only: "", key: "" })).toBe("rm -rf build");
    expect(keyLabel("Bash:npm test")).toBe("npm test");
    expect(keyLabel("Write")).toBe("Write");
  });

  it("mode picker with Shift+Tab, the 允许 card, changes, diff with undo and 交付", async () => {
    window.matchMedia = ((q: string) => ({ ...narrow(q), matches: q.includes("min-width") })) as typeof window.matchMedia;
    const original = globalThis.fetch;
    localStorage.clear();
    const ask = { request_id: "req1", tool: "Bash", input: { command: "rm -rf build" }, reason: "shell command outside the allowlist", risk: "high", person_only: "", key: "Bash:rm -rf" };
    const conv = { id: 9, project_id: 1, title: "改登录", kind: "question", developer_agent_id: "claude-01", reviewer_agent_id: null,
      developer_name: "Claude A", reviewer_name: "", created_at: now, updated_at: now, thinking: true, last: "", tasks: [],
      model: "", effort: "", archived: false, mode: "accept_edits", allow: [], delivered: [],
      messages: [msg({ id: 1, author: "owner", agent_id: null, role: "", kind: "ask", text: "改一下" }),
                 msg({ id: 2, text: "改好了", data: { chat_mode: "accept_edits", steps: [{ tool: "Write", detail: "a.py", id: "w" }],
                   changes: { files: [{ path: "a.py", added: 3, removed: 1 }], added: 3, removed: 1 } } }),
                 msg({ id: 3, status: "running", data: { live: { text: "", steps: [{ tool: "Bash", detail: "rm -rf build", id: "b" }], ask } } })] };
    const diff = { base: "abc", branch: "chat/conv-9", added: 3, removed: 1, delivered: [],
      files: [{ path: "a.py", status: "modified", added: 3, removed: 1, cut: false, patch: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n-old\n+new\n" }] };
    const calls: { method: string; path: string; body: unknown }[] = [];
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      const path = String(url).replace("/api/v1", "").split("?")[0];
      const method = init?.method ?? "GET";
      const body = init?.body ? JSON.parse(String(init.body)) : null;
      calls.push({ method, path, body });
      const out = path === "/conversations" ? [conv]
        : path === "/conversations/9/workbench" ? { conversation_id: 9, active: true, timeline: [], tasks: [], terminals: [], changes: [], sources: { topics: [], read: [], videos: [] } }
        : path === "/conversations/9/diff" || path === "/conversations/9/revert" ? diff
        : path === "/conversations/9/permission" ? { ...conv, allow: ["Bash:rm -rf"] }
        : path === "/conversations/9/deliver" ? { ...conv, thinking: false, delivered: [{ task_id: 77, commit: "def" }] }
        : path.startsWith("/conversations/9") ? (method === "PATCH" ? { ...conv, ...(body as object) } : conv)
        : path === "/projects" ? [{ id: 1, name: "Demo" }]
        : path === "/agents" ? [{ id: "claude-01", display_name: "Claude A", enabled: true, capabilities: ["develop"] }] : [];
      return new Response(JSON.stringify(out), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><AnswersPage /></AntApp></MemoryRouter></QueryClientProvider>);
      // the mode under the input box; Shift+Tab goes to the next one
      await screen.findByTestId("chat-perm");
      expect(screen.getByTestId("chat-mode")).toHaveAttribute("data-mode", "accept_edits");
      fireEvent.keyDown(screen.getByTestId("chat-input"), { key: "Tab", shiftKey: true });
      await waitFor(() => expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ mode: "auto" }));
      expect(localStorage.getItem("aiops.chat.mode")).toBe("auto");
      // the step waiting for the owner
      const card = await screen.findByTestId("chat-perm");
      expect(within(card).getByTestId("chat-perm-what")).toHaveTextContent("$ rm -rf build");
      expect(within(card).getByTestId("chat-perm-always")).toHaveTextContent("本对话总是允许 rm -rf");
      fireEvent.click(within(card).getByTestId("chat-perm-always"));
      await waitFor(() => expect(calls.find((c) => c.path === "/conversations/9/permission")?.body)
        .toEqual({ msg_id: 3, request_id: "req1", allow: true, always: true }));
      // what the finished answer changed; the card opens the 改动 tab with the diff
      const changed = screen.getByTestId("chat-changes");
      expect(changed).toHaveTextContent("改了 1 个文件");
      fireEvent.click(changed);
      const cw = await screen.findByTestId("cw-changes");
      expect(within(cw).getByText("chat/conv-9")).toBeInTheDocument();
      fireEvent.click(within(cw).getByText("a.py"));
      const lines = within(cw).getByTestId("cw-diff");
      expect(lines).toHaveTextContent("+new");
      expect(lines).not.toHaveTextContent("diff --git");
      // while the agent is still working, nothing can be undone or delivered
      expect(within(cw).getByTestId("cw-revert")).toBeDisabled();
      expect(within(cw).getByTestId("cw-deliver")).toBeDisabled();
    } finally {
      globalThis.fetch = original;
    }
  });
});
