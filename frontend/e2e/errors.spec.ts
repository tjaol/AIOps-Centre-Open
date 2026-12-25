import { type BrowserContext, chromium, expect, test } from "@playwright/test";
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

// ADR-253: what breaks in a built page or in the real extension arrives on the platform's list with the place in our code.
const TOKEN = process.env.E2E_TOKEN ?? "";
const auth = { Authorization: `Bearer ${TOKEN}` };
type Item = { source: string; where: string; error: string; count: number };

test("a page that breaks keeps the menu, says so, and is on the list with the component that broke", async ({ page, request }) => {
  await page.goto("/");
  await page.evaluate((t) => localStorage.setItem("aiops.token", t), TOKEN);
  await page.route("**/api/v1/learning/overview*", (r) => r.fulfill({ json: { summary: null, recent: 5, simulated_tasks: 0, lessons: {} } }));
  await page.goto("/insights");
  await expect(page.getByTestId("crashed")).toBeVisible();
  await expect(page.getByRole("link", { name: "任务看板" })).toBeVisible();
  const mine = async () => ((await (await request.get("/api/v1/self-repair", { headers: auth })).json()) as { items: Item[] }).items.find((i) => i.source === "web");
  await expect.poll(async () => (await mine())?.where ?? "").toMatch(/^TypeError at Insights/);
  await page.unroute("**/api/v1/learning/overview*");
  await page.getByRole("button", { name: "再试一次" }).click();
  await expect(page.getByTestId("self-repair")).toContainText("TypeError at Insights");
  if (process.env.E2E_SHOTS) await page.getByTestId("self-repair").screenshot({ path: join(process.env.E2E_SHOTS, "self-repair.png") });
});

test("an error in the extension reaches the platform by itself, also one from before it was connected", async ({ request, baseURL }) => {
  const dir = mkdtempSync(join(tmpdir(), "aiops-ext-err-"));
  const ext = join(dir, "extension");
  cpSync(resolve("../browser-extension"), ext, { recursive: true });
  // the error of Dec 23, 2026, in a file of the extension
  writeFileSync(join(ext, "dom.js"), `${readFileSync(join(ext, "dom.js"), "utf8")}\nfunction setLinks(page) { return page.links.length; }\nsetTimeout(() => setLinks({ secret: 1 }), 300);\n`);
  let ctx: BrowserContext | undefined;
  try {
    ctx = await chromium.launchPersistentContext(join(dir, "browser"), { channel: "chromium", headless: true,
      args: [`--disable-extensions-except=${ext}`, `--load-extension=${ext}`] });
    const worker = ctx.serviceWorkers()[0] ?? await ctx.waitForEvent("serviceworker");
    const panel = await ctx.newPage();
    const url = worker.url().replace("background.js", "panel.html");
    await panel.goto(url);
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const kept = () => worker.evaluate(async () => ((await (globalThis as any).chrome.storage.local.get("errors")).errors ?? []).length as number);
    await expect.poll(kept).toBe(1);
    const pair = await (await request.post("/api/v1/ext/pair", { data: { name: "报错测试" } })).json();
    await request.post("/api/v1/browser-extension/approve", { data: { code: pair.code }, headers: auth });
    const { token } = await (await request.post("/api/v1/ext/pair/poll", { data: { device_code: pair.device_code } })).json();
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    await worker.evaluate((set) => (globalThis as any).chrome.storage.local.set(set), { base: baseURL, token });
    await panel.goto(url);
    await expect.poll(async () => {
      const { items } = (await (await request.get("/api/v1/self-repair", { headers: auth })).json()) as { items: Item[] };
      const it = items.find((i) => i.source === "extension");
      return it && it.count >= 2 ? `${it.where} ${it.error}` : "";
    }).toBe("TypeError at dom.js:setLinks TypeError: Cannot read properties of undefined (reading 'length')");
    await expect.poll(kept).toBe(0);
  } finally {
    await ctx?.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
