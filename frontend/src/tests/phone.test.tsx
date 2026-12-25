import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { setToken } from "../api/client";
import Phone, { AndroidAppCard, PushCard } from "../pages/Phone";

/** ADR-145: the phone access wizard. */

const wide = window.matchMedia;
beforeAll(() => {
  // A desktop window: every min-width breakpoint matches.
  window.matchMedia = ((q: string) => ({ ...wide(q), matches: q.includes("min-width") })) as typeof window.matchMedia;
});
afterAll(() => { window.matchMedia = wide; });

function serve(body: object) {
  const original = globalThis.fetch;
  const push = { public_key: "BAAA", devices: [], webhook: { set: false, source: null, host: null } };
  globalThis.fetch = (async (url: string) =>
    new Response(JSON.stringify(String(url).includes("/push") ? push : body), { status: 200 })) as typeof fetch;
  return () => { globalThis.fetch = original; };
}
const wrap = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AntApp><MemoryRouter><Phone /></MemoryRouter></AntApp>
  </QueryClientProvider>,
);

describe("phone access page", () => {
  it("before the script ran: off, tells what to double-click, warns about a weak token, no QR yet", async () => {
    const restore = serve({ url: null, updated_at: null, token: "default", multi_user: false });
    wrap();
    expect(await screen.findByTestId("phone-state")).toHaveTextContent("未开启");
    expect(screen.getByText("电脑上：双击「手机访问-开启.cmd」")).toBeInTheDocument();
    expect(screen.getByTestId("phone-weak")).toBeInTheDocument();
    expect(screen.queryByTestId("phone-qr")).toBeNull();
    restore();
  });

  it("after: shows the address and a QR code; the login code carries the token and hides itself", async () => {
    setToken("tok-abc-1234567890");
    const restore = serve({ url: "https://my-pc.tail1.ts.net", updated_at: "2026-12-06T07:00:00Z", token: "ok", multi_user: false });
    wrap();
    expect(await screen.findByTestId("phone-state")).toHaveTextContent("已开启");
    expect(screen.queryByTestId("phone-weak")).toBeNull();
    expect(screen.getByTestId("phone-url")).toHaveTextContent("https://my-pc.tail1.ts.net");
    expect(screen.getByTestId("phone-qr").getAttribute("src")).toMatch(/^data:image\/gif;base64,/);
    expect(screen.getByTestId("phone-qr").getAttribute("alt")).toBe("https://my-pc.tail1.ts.net/phone");
    fireEvent.click(screen.getByTestId("phone-show-login"));
    expect(screen.getByTestId("phone-qr-login")).toBeInTheDocument();
    expect(screen.getByText("登录码 · 60 秒后隐藏")).toBeInTheDocument();
    fireEvent.click(screen.getByText("现在隐藏"));
    expect(screen.getByTestId("phone-qr")).toBeInTheDocument();
    restore();
  });
});

describe("android app card", () => {
  const show = (body: BodyInit, type: string, status = 200) => {
    const original = globalThis.fetch;
    globalThis.fetch = (async () => new Response(body, { status, headers: { "content-type": type } })) as typeof fetch;
    render(<QueryClientProvider client={new QueryClient()}><AntApp><AndroidAppCard base="https://my-pc.tail1.ts.net" /></AntApp></QueryClientProvider>);
    return () => { globalThis.fetch = original; };
  };
  it("offers the app this platform serves as a QR code", async () => {
    const restore = show('{"version_code":1,"version_name":"1.0","sha256":"x"}', "application/json");
    expect(await screen.findByTestId("android-app")).toHaveTextContent("1.0");
    expect(screen.getByTestId("android-app-qr").getAttribute("alt")).toBe("https://my-pc.tail1.ts.net/app/aiops.apk");
    restore();
  });
  it("stays away when there is no app to offer", async () => {
    const restore = show("<!doctype html>", "text/html");
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByTestId("android-app")).toBeNull();
    restore();
  });
});

describe("push card", () => {
  it("lists devices, says why this browser cannot subscribe, and saves a pasted Bark key without .env", async () => {
    const calls: { url: string; method: string; body?: string }[] = [];
    const original = globalThis.fetch;
    const view = (set: boolean) => ({ public_key: "BAAA", devices: [{ endpoint: "https://fcm.googleapis.com/x", label: "iPhone · Safari", created_at: null, service: "fcm.googleapis.com" }],
                                      webhook: { set, source: set ? "saved" : null, host: set ? "api.day.app" : null } });
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      calls.push({ url, method: init.method ?? "GET", body: init.body as string | undefined });
      if (url.endsWith("/push/test")) return new Response(JSON.stringify({ channels: { webhook: true } }), { status: 200 });
      return new Response(JSON.stringify(view(url.endsWith("/push/webhook"))), { status: 200 });
    }) as typeof fetch;
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AntApp><MemoryRouter><PushCard /></MemoryRouter></AntApp>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("push-devices")).toHaveTextContent("iPhone · Safari");
    expect(screen.getByText(/这个浏览器不支持推送/)).toBeInTheDocument();   // jsdom has no PushManager
    fireEvent.click(screen.getByText("改用 Bark（可选）"));
    fireEvent.change(await screen.findByTestId("push-bark"), { target: { value: "AbCdEf1234567890" } });
    fireEvent.click(screen.getByText("保 存"));
    await screen.findByText(/已设置：api.day.app/);
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.url).toBe("/api/v1/push/webhook");
    expect(JSON.parse(put.body!)).toEqual({ url: "AbCdEf1234567890" });
    expect(calls.some((c) => c.url.endsWith("/push/test"))).toBe(true);
    globalThis.fetch = original;
  });
});
