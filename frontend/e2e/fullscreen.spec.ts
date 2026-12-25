import { expect, test } from "@playwright/test";

// Big screen (ADR-063): the command centre fills the screen and the header keeps its full height.
const TOKEN = process.env.E2E_TOKEN ?? "";
const ENTER = /进\s*入/;

for (const [width, height] of [[1920, 1080], [1366, 768]]) {
  test(`big screen at ${width}x${height} shows the whole header`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.goto("/");
    await page.locator("input[type=password]").fill(TOKEN);
    await page.getByRole("button", { name: ENTER }).click();
    await expect(page.getByTestId("command-center")).toBeVisible();
    await page.getByTestId("cc-fullscreen").click();
    await expect.poll(() => page.evaluate(() => !!document.fullscreenElement)).toBe(true);
    const fits = await page.evaluate(() => {
      const h = document.querySelector(".cc-head") as HTMLElement;
      return h.clientHeight >= h.scrollHeight;
    });
    expect(fits).toBe(true);
    await expect(page.locator(".cc-title")).toBeInViewport({ ratio: 1 });
  });
}
