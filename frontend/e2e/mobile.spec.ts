import { devices, expect, test } from "@playwright/test";

// Phone layout (ADR-126): bottom tab bar, "More" drawer, no page wider than the screen.
const TOKEN = process.env.E2E_TOKEN ?? "";
const ENTER = /进\s*入/;
const { defaultBrowserType: _ignored, ...iPhone } = devices["iPhone 13"];
test.use({ ...iPhone });

test("on a phone every page fits the screen and the tab bar and More drawer navigate", async ({ page }) => {
  await page.goto("/");
  await page.locator("input[type=password]").fill(TOKEN);
  await page.getByRole("button", { name: ENTER }).click();
  const bar = page.getByTestId("mobile-tabbar");
  await expect(bar).toBeVisible();
  await expect(page.getByTestId("command-center")).toBeVisible();
  // Compact header (the owner, 6 Dec): the status pills sit in at most two left-aligned rows, never one per row at the right.
  const pills = await page.locator(".cc-head .cc-status").evaluateAll((els) => els.filter((e) => e.getBoundingClientRect().width > 0)
    .map((e) => ({ top: Math.round(e.getBoundingClientRect().top), left: Math.round(e.getBoundingClientRect().left) })));
  expect(new Set(pills.map((p) => p.top)).size).toBeLessThanOrEqual(2);
  expect(Math.min(...pills.filter((p) => p.top === Math.max(...pills.map((q) => q.top))).map((p) => p.left))).toBeLessThan(40);

  for (const [tab, path] of [["tab-board", "/board"], ["tab-approvals", "/approvals"], ["tab-home", "/"]]) {
    await page.getByTestId(tab).click();
    await expect(page).toHaveURL(new RegExp(`${path}(\\?.*)?$`));
    await page.waitForTimeout(500);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
  }

  // ADR-230: the board shows one column at a time; the header names the page.
  await page.getByTestId("tab-board").click();
  await expect(page.getByTestId("mobile-title")).toHaveText("任务看板");
  await page.getByTestId("tab-col.done").click();
  await expect(page.getByTestId("tab-col.done")).toHaveAttribute("aria-selected", "true");
  await expect(page.locator(".aiops-board > .ant-col:visible")).toHaveCount(1);

  await page.getByTestId("tab-more").click();
  await page.getByTestId("more-settings").click();
  await expect(page).toHaveURL(/\/settings$/);
  await expect(page.locator(".aiops-more")).toBeHidden();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
});
