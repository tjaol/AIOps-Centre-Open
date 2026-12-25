import { readFileSync } from "node:fs";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { PageLinks } from "../components/PageLinks";
import BrowserExtension from "../pages/BrowserExtension";

/** ADR-231: the platform's side of the browser extension. */

const original = globalThis.fetch;
afterEach(() => { globalThis.fetch = original; });

function open(path: string, waiting: { code: string; name: string }[]) {
  const calls: string[] = [];
  let left = waiting;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    calls.push(`${init?.method ?? "GET"} ${String(url)} ${String(init?.body ?? "")}`);
    if (String(url).endsWith("/approve")) { left = []; return new Response(JSON.stringify({ name: "Chrome" }), { status: 200 }); }
    return new Response(JSON.stringify({ folder: "C:\\AIOpsCentre\\browser-extension", waiting: left,
      browsers: [{ id: "b1", name: "Edge · Windows", created_at: "2026-12-22T10:00:00Z", last_used_at: "2026-12-22T10:00:00Z" }] }), { status: 200 });
  }) as typeof fetch;
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AntApp><MemoryRouter initialEntries={[path]}><BrowserExtension /></MemoryRouter></AntApp></QueryClientProvider>);
  return calls;
}

describe("browser extension page", () => {
  it("opened by the extension: shows only that request, and allows it with one click", async () => {
    const calls = open("/browser-extension?code=ABC234", [{ code: "ABC234", name: "Chrome · Windows" }, { code: "ZZZ999", name: "someone else" }]);
    expect(await screen.findByTestId("ext-waiting")).toHaveTextContent("Chrome · Windows");
    expect(screen.queryByText("ZZZ999")).toBeNull();
    expect(screen.getByTestId("ext-folder")).toHaveTextContent("C:\\AIOpsCentre\\browser-extension");
    fireEvent.click(screen.getByTestId("ext-allow"));
    await screen.findByTestId("ext-allowed");
    expect(calls.some((c) => c.startsWith("POST") && c.includes('"code":"ABC234"'))).toBe(true);
    await waitFor(() => expect(screen.queryByTestId("ext-waiting")).toBeNull());
    expect(screen.getByTestId("ext-allowed")).toBeInTheDocument();
  });

  it("says when the code is no longer good, and lists the connected browsers", async () => {
    open("/browser-extension?code=OLD234", []);
    expect(await screen.findByText(/OLD234/)).toBeInTheDocument();
    expect(screen.getByTestId("ext-browser")).toHaveTextContent("Edge · Windows");
  });
});

it("a message shows the pages that came with it", () => {
  render(<PageLinks m={{ data: { pages: [{ url: "https://e.com/a", title: "一篇文章", selection: "选中的话" }, { url: "", title: "讨论前的问答" }] } }} />);
  expect(screen.getByRole("link")).toHaveAttribute("href", "https://e.com/a");
  expect(screen.getByTestId("page-links")).toHaveTextContent("选中：选中的话");
});

it("a message shows the pictures that came with a page", () => {
  const images = [{ token: "a".repeat(32), name: "web-picture.jpg", type: "image/jpeg", size: 9, alt: "价格表" }];
  render(<PageLinks m={{ data: { pages: [{ url: "https://e.com/a", title: "一篇文章", images }] } }} />);
  expect(screen.getByTestId("chat-file")).toHaveTextContent("价格表");
});

describe("the extension's own files", () => {
  const dir = "../browser-extension/";
  const load = async <M,>(file: string) => (await import(/* @vite-ignore */ `data:text/javascript;base64,${Buffer.from(readFileSync(dir + file, "utf8").replace('import { t } from "./i18n.js";', "const t = (words) => words;")).toString("base64")}`)) as M;

  it("draws an agent's Markdown without ever making markup of it", async () => {
    const { markdown } = await load<{ markdown: (s: string) => DocumentFragment }>("markdown.js");
    const box = document.createElement("div");
    box.append(markdown("**结论** 可以 <img src=x onerror=alert(1)>\n- 一 `code`\n- 二 [看](https://e.com) [坏](javascript:alert(1))\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```\n<b>x</b>\n```"));
    expect(box.querySelector("strong")).toHaveTextContent("结论");
    expect(box.querySelectorAll("li")).toHaveLength(2);
    expect(box.querySelectorAll("td")).toHaveLength(2);
    expect(box.querySelector("img, b, script")).toBeNull();
    expect([...box.querySelectorAll("a")].map((a) => a.getAttribute("href"))).toEqual(["https://e.com"]);
    expect(box.querySelector("pre")).toHaveTextContent("<b>x</b>");
  });

  it("draws labels, italics and ==highlights== like the platform (ADR-247)", async () => {
    const { markdown } = await load<{ markdown: (s: string) => DocumentFragment }>("markdown.js");
    const box = document.createElement("div");
    box.append(markdown("**结论：**先不换，**很重要。**后面 *顺带一提* 和 ==先备份==，2 * 3 * 4，a==b\n- **风险**：有"));
    expect([...box.querySelectorAll("strong.label")].map((x) => x.textContent)).toEqual(["结论：", "风险"]);
    expect(box.querySelector("strong:not(.label)")).toHaveTextContent("很重要。");
    expect(box.querySelector("em")).toHaveTextContent("顺带一提");
    expect(box.querySelector("mark")).toHaveTextContent("先备份");
    expect(box.textContent).toContain("2 * 3 * 4，a==b");
  });

  it("understands the addresses people type", async () => {
    const { origin } = await load<{ origin: (s: string) => string | null }>("api.js");
    expect(origin("127.0.0.1:8080/answers")).toBe("http://127.0.0.1:8080");
    expect(origin("localhost:8081")).toBe("http://localhost:8081");
    expect(origin("my-pc.tail1.ts.net")).toBe("https://my-pc.tail1.ts.net");
    expect(origin("  ")).toBeNull();
  });

  it("every file the manifest and the pages name exists", () => {
    const manifest = JSON.parse(readFileSync(dir + "manifest.json", "utf8")) as { icons: Record<string, string>; background: { service_worker: string }; side_panel: { default_path: string } };
    for (const f of [...Object.values(manifest.icons), manifest.background.service_worker, manifest.side_panel.default_path]) expect(readFileSync(dir + f).length, f).toBeGreaterThan(0);
    const html = readFileSync(dir + "panel.html", "utf8");
    const js = readFileSync(dir + "panel.js", "utf8");
    for (const [, id] of js.matchAll(/\$\("([\w-]+)"\)/g)) expect(html, id).toContain(`id="${id}"`);
    for (const f of ["panel.js", "api.js", "voice.js", "mic.js", "i18n.js", "background.js"]) {
      for (const [, name] of readFileSync(dir + f, "utf8").matchAll(/(?:from "\.\/|url: ")([\w.]+\.(?:js|html))"/g)) expect(readFileSync(dir + name).length, name).toBeGreaterThan(0);
    }
  });
});
