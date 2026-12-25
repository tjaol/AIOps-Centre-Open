import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { ConversationList } from "../components/AnswerPanel";

/** ADR-177: 生产点子 beside 新指令 starts an idea round now. */
describe("make ideas button", () => {
  it("posts a round and opens it", async () => {
    const calls: string[] = [];
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      calls.push(`${init.method ?? "GET"} ${url}`);
      const body = String(url).endsWith("/auth/me") ? { role: "admin" } : { conversation_id: 7 };
      return new Response(JSON.stringify(body), { status: String(url).includes("/round") ? 201 : 200 });
    }) as typeof fetch;
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AntApp><MemoryRouter><ConversationList list={[]} current={null} onPick={() => {}} onNew={() => {}} /></MemoryRouter></AntApp>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByTestId("ans-make-ideas"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST") && c.endsWith("/incubator/ideas/round"))).toBe(true));
    await waitFor(() => expect(localStorage.getItem("aiops.ask.active")).toBe("7"));
  });
});
