// ADR-265 先对齐再开工, ADR-266 中途能看能改, ADR-267 接力: the cards in the chat.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import type { Agent, ConversationMessage } from "../api/types";
import { arrange } from "../components/Chat";
import { ChatCard, relayPlans, sealed, type Card } from "../components/ChatCards";
import { WaitingCard } from "../components/WaitingCard";
import { openNotes } from "../features/missed";
import type { WaitingItem } from "../features/useWaiting";
import { zh } from "../locales/zh";
import { en } from "../locales/en";

const agent = (id: string, provider_id: string, capabilities = ["develop", "review"]) =>
  ({ id, provider_id, display_name: id, enabled: true, capabilities }) as unknown as Agent;
const AGENTS = [agent("claude-01", "claude_code"), agent("claude-02", "claude_code"), agent("codex-01", "codex")];
const msg = (card: Card, id = 9) => ({ id, author: "platform", kind: "card", role: "", text: "t", status: "done", data: { card } }) as unknown as ConversationMessage;

const posts: { path: string; body: unknown }[] = [];
const original = globalThis.fetch;
beforeEach(() => {
  posts.length = 0;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts.push({ path: String(url), body: JSON.parse(String(init.body)) }); return new Response(JSON.stringify({ id: 7, messages: [] }), { headers: { "Content-Type": "application/json" } }); }
    return new Response("<h1>草图</h1><script>alert(1)</script>");
  }) as typeof fetch;
});
afterEach(() => { globalThis.fetch = original; });
const show = (card: Card) => render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><ChatCard m={msg(card)} conv={{ id: 7 }} agents={AGENTS} /></AntApp></MemoryRouter></QueryClientProvider>);
const ALIGN: Card = { type: "align", state: "open", understanding: "一页看总数", not_doing: ["导出"], until: "2026-12-24T10:00:00Z",
  view: { type: "html", token: "a".repeat(32), name: "sketch.html" },
  questions: [{ q: "按什么分？", options: ["按项目", "按模型"], recommended: 0 }, { q: "多久？", options: ["周", "月"], recommended: 1 }] };

describe("cards in the chat", () => {
  it("开工前: recommended answers are picked, one click sends them", async () => {
    show(ALIGN);
    const frame = await screen.findByTestId("card-frame");
    expect(frame).toHaveAttribute("sandbox", "");   // nothing of the agent's page runs
    expect(screen.getByTestId("card-opt-1-1")).toHaveAttribute("aria-checked", "true");
    fireEvent.click(screen.getByTestId("card-opt-0-1"));
    fireEvent.click(screen.getByTestId("card-go"));
    await waitFor(() => expect(posts[0]).toEqual({ path: "/api/v1/conversations/7/cards/9", body: { action: "go", answers: ["按模型", "月"] } }));
  });
  it("改一下 asks for a sentence first", async () => {
    show(ALIGN);
    fireEvent.click(screen.getByTestId("card-change"));
    expect(screen.getByTestId("card-change-send")).toBeDisabled();
    fireEvent.change(screen.getByTestId("card-change-text"), { target: { value: "不要柱子" } });
    fireEvent.keyDown(screen.getByTestId("card-change-text"), { key: "Enter" });
    await waitFor(() => expect(posts[0].body).toEqual({ action: "change", text: "不要柱子" }));
  });
  it("shows what the platform chose when nobody answered", () => {
    show({ ...ALIGN, state: "auto", answers: [{ q: "按什么分？", a: "按项目", by: "platform" }] });
    expect(screen.getByTestId("card-align")).toHaveTextContent("平台替你选的");
    expect(screen.queryByTestId("card-go")).toBeNull();
  });
  it("第一版: stop, then a sentence goes on", async () => {
    const { unmount } = show({ type: "preview", state: "open", ready: ["总数"], doing: ["手机"], differs: ["多了一栏"] });
    fireEvent.click(screen.getByTestId("card-stop"));
    await waitFor(() => expect(posts[0].body).toEqual({ action: "stop" }));
    unmount();
    show({ type: "preview", state: "stopped" });
    expect(screen.getByTestId("card-fix")).toBeInTheDocument();
  });
  it("words: says who has them and where they are", () => {
    show({ type: "words", state: "sent", items: [{ task_id: 1, title: "t", agent_name: "Claude A", state: "sent" }] });
    expect(screen.getByTestId("card-words")).toHaveTextContent("Claude A 看到了，正在改");
    expect(screen.queryByTestId("card-separate")).toBeNull();
  });
  it("接力: steps, findings and the next step", async () => {
    show({ type: "relay", state: "running", round: 2, max: 3, maker: "claude-01", checker: "codex-01",
      steps: [{ kind: "make", agent_name: "Claude A", state: "done", note: "" }, { kind: "check", agent_name: "Codex", state: "done", note: "找到 1 处要改" },
        { kind: "make", agent_name: "Claude A", state: "done", note: "" }, { kind: "check", agent_name: "Codex", state: "running", note: "" }],
      findings: [{ severity: "major", file: "a.py", summary: "周日算错", state: "fixed", round: 1 }] });
    const c = screen.getByTestId("card-relay");
    expect(c).toHaveTextContent("Codex 在做第 2 次检查");
    expect(c).toHaveTextContent("Claude A 改");
    expect(c).toHaveTextContent("周日算错已改");
    fireEvent.click(screen.getByTestId("card-show"));
    await waitFor(() => expect(posts[0].body).toEqual({ action: "show" }));
  });
  it("做好了: accept or say what is missing", async () => {
    show({ type: "result", state: "open", lines: ["改了 2 个文件"], delivered: false });
    fireEvent.click(screen.getByTestId("card-accept"));
    await waitFor(() => expect(posts[0].body).toEqual({ action: "accept" }));
  });
  it("cards are not folded into the progress notes", () => {
    const note = { id: 1, author: "platform", kind: "note", text: "x", data: {} } as unknown as ConversationMessage;
    expect(arrange([note, msg(ALIGN), { ...note, id: 10 }]).map((x) => x.kind)).toEqual(["notes", "msg", "notes"]);
  });
  it("a page is sealed: no scripts, nothing loaded", () => {
    expect(sealed("<p>x</p>")).toMatch(/default-src 'none'.*<p>x<\/p>$/);
  });
  it("relay pairs are always two makers", () => {
    expect(relayPlans(AGENTS).map((p) => p.key)).toEqual(["claude-01>codex-01", "codex-01>claude-01", "claude-01>codex-01!", "codex-01>claude-01!"]);
    expect(relayPlans(AGENTS.slice(0, 2))).toEqual([]);
  });
  it("every state a card can have has a word, in both languages", () => {
    const states = { align: "confirmed skipped auto redraft replaced closed", preview: "ok stopped fixing closed", words: "waiting sent done withdrawn closed",
      relay: "finished stopped need_owner step.running step.done step.stopped step.failed f.open f.fixed f.minor", result: "accepted fixing rejected replaced" };
    for (const [k, v] of Object.entries(states)) for (const s of v.split(" ")) {
      expect((zh as Record<string, string>)[`card.${k}.${s}`], `${k}.${s}`).toBeTruthy();
      expect((en as Record<string, string>)[`card.${k}.${s}`], `${k}.${s}`).toBeTruthy();
    }
  });
  it("the inbox and the missed notes name them", () => {
    const item = { key: "card-9", kind: "align", title: "花费页", url: "/answers/7", since: "2026-12-24T09:30:00Z", until: "2026-12-24T10:00:00Z", reason: "", message_id: 9, conversation_id: 7 } as unknown as WaitingItem;
    render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><WaitingCard item={item} /></AntApp></MemoryRouter></QueryClientProvider>);
    expect(screen.getByTestId("waiting-look")).toHaveAttribute("href", "/answers/7");
    expect(screen.getByTestId("waiting-card-9")).toHaveTextContent("没回就按推荐的先做");
    expect(openNotes({ approvals: [], waiting: [item], attention: [] }, (k) => zh[k])[0].title).toBe("开工前先看一眼");
  });
});
