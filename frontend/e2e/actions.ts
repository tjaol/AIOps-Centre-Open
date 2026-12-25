import { expect, type Page } from "@playwright/test";

// Buttons that change something, pressed so that a busy machine cannot lose the press (lessons 10m).

/** Start a task from its card on the board. All cards share one mutation: until the previous start and every
 *  refetch after it are done, the buttons show a spinner and antd ignores clicks on them. */
export async function startTask(page: Page, testId: string) {
  const start = page.getByTestId(testId).getByRole("button", { name: /开\s*始/ });
  await expect(start).not.toHaveClass(/ant-btn-loading/);
  await start.click();
  await expect(start).toHaveCount(0); // the card leaves the draft column once the start went through
}

/** Approve a task's pending approval in 审批箱 and wait for the server's answer. In run 50474341908 an approval had
 *  no effect and the test only noticed 90 s later, without a reason; now it fails at once and says what happened. */
export async function approveTask(page: Page, taskId: string) {
  const card = page.locator("[data-testid^=approval-]").filter({ has: page.locator(`a[href="/tasks/${taskId}"]`) })
    .filter({ has: page.locator('[data-status="pending"]') });
  await expect(card).toBeVisible();
  const answered = page.waitForResponse((r) => r.request().method() === "POST"
    && /\/approvals\/\d+\/approve$/.test(new URL(r.url()).pathname));
  await card.getByRole("button", { name: /批\s*准/ }).click();
  const res = await answered;
  expect(res.ok(), `approve task ${taskId}: ${res.status()} ${res.ok() ? "" : await res.text()}`).toBeTruthy();
}
