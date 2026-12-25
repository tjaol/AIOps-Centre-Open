import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { ApiError } from "../api/client";
import { CrashGuard } from "../components/CrashGuard";
import { SelfRepair } from "../components/SelfRepair";
import { reportError } from "../features/errors";

/** ADR-253: a page that breaks says so and reports it; the list shows how far each error is. */

const item = { signature: "abc", where: "TypeError at panel.js:setPage", source: "extension", error: "TypeError: x", count: 2, first_seen: "2026-12-23T01:00:00Z",
  last_seen: "2026-12-23T01:24:00Z", status: "watching", fix_task_id: null, pull_request_url: null };
const view = { on: true, project_id: 1, made_today: 1, daily_max: 3, release: { version: "v", at: "2026-12-23T01:20:00Z", checked: 90, failed: [] }, items: [item] };

let calls: { url: string; body: Record<string, unknown> }[] = [];
let original: typeof fetch;
let answer: unknown = view;
let home = "";
beforeEach(() => {
  calls = []; answer = view; home = "";
  original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") calls.push({ url: String(url), body: JSON.parse(String(init.body)) as Record<string, unknown> });
    return new Response(url === "/" ? home : JSON.stringify(answer), { status: 200 });
  }) as typeof fetch;
  localStorage.setItem("aiops.token", "t");
});
afterEach(() => { globalThis.fetch = original; localStorage.clear(); document.head.querySelectorAll("script").forEach((s) => s.remove()); });

const wrap = (el: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AntApp>{el}</AntApp></MemoryRouter></QueryClientProvider>);

function Boom(): never { throw new TypeError("page.links is undefined"); }

describe("errors of the platform itself", () => {
  it("a broken page says so, is reported with its component, and another page works", async () => {
    const quiet = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const at = (path: string, page: React.ReactNode) => <QueryClientProvider client={client}><CrashGuard at={path}>{page}</CrashGuard></QueryClientProvider>;
    const client = new QueryClient();
    const { rerender } = render(at("/a", <Boom />));
    expect(screen.getByTestId("crashed")).toHaveTextContent("这一页出错了");
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].url).toBe("/api/v1/client-errors");
    expect(calls[0].body).toMatchObject({ stale: false, errors: [{ message: "TypeError: page.links is undefined" }] });
    expect(JSON.stringify(calls[0].body)).toContain("Boom");
    rerender(at("/b", <p>fine</p>));
    expect(await screen.findByText("fine")).toBeInTheDocument();
    quiet.mockRestore();
  });

  it("sends the same error twice at most, and not what the api answered", async () => {
    for (let i = 0; i < 5; i++) await reportError(new RangeError("again and again"));
    await reportError(new ApiError(500, "server"));
    await reportError("a string");
    expect(calls).toHaveLength(2);
  });

  it("a page from before an update says that it is old", async () => {
    const script = document.createElement("script");
    script.type = "module"; script.src = "/assets/index-OLD12345.js";
    document.head.append(script);
    home = '<script type="module" src="/assets/index-NEW12345.js"></script>';
    await reportError(new Error("old page"));
    expect(calls[0].body).toMatchObject({ version: "index-OLD12345", stale: true });
  });

  it("says when the api was busy last and what ran, and nothing for a server that does not tell", async () => {
    const { unmount } = wrap(<SelfRepair />);
    await screen.findByTestId("release-check");
    expect(screen.queryByTestId("cpu-spike")).toBeNull();
    unmount();
    answer = { ...view, cpu: [{ at: "2026-12-23T10:38:00Z", percent: 163, seconds: 45, processes: [{ name: "node", percent: 90 }, { name: "git", percent: 9 }], answering: [], busiest: [] }] };
    wrap(<SelfRepair />);
    expect(await screen.findByTestId("cpu-spike")).toHaveTextContent("一个核的 163%，当时在跑 node / git");
  });

  it("lists each error with its state, and the owner can have it fixed now", async () => {
    wrap(<SelfRepair />);
    expect(await screen.findByText("观察中")).toBeInTheDocument();
    expect(screen.getByTestId("release-check")).toHaveTextContent("90 个只读接口都正常");
    fireEvent.click(screen.getByText("现在就修"));
    await waitFor(() => expect(calls.map((c) => c.url)).toContain("/api/v1/self-repair/abc/fix"));
  });

  it("says when there is nowhere to fix it", async () => {
    answer = { ...view, project_id: null, items: [{ ...item, status: "no_project" }], release: { ...view.release, failed: [{ path: "/tasks", status: 500 }] } };
    wrap(<SelfRepair />);
    expect(await screen.findByText(/只记录，不会去修/)).toBeInTheDocument();
    expect(screen.queryByText("现在就修")).toBeNull();
    expect(screen.getByTestId("release-check")).toHaveTextContent("1 个出错");
  });
});
