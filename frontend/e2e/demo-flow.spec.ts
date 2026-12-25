import { type APIRequestContext, expect, type Page, test } from "@playwright/test";
import { approveTask, startTask } from "./actions";

// The main flow in a real browser, with Mock agents (costs nothing): create a task in the UI, start two
// tasks in opposite directions (Claude develops / Codex reviews, and the reverse), the reviewer asks for
// changes once, the developer reworks, the re-review passes, a human approves both, both are merged.
// Each run uses its own new project, so it works on a platform that already has data.
const TOKEN = process.env.E2E_TOKEN ?? "";
const ENTER = /进\s*入/; // antd puts a space between two CJK characters on buttons
const auth = { Authorization: `Bearer ${TOKEN}` };

type Agent = { id: string; provider_id: string; enabled: boolean };

async function login(page: Page) {
  await page.goto("/");
  await page.locator("input[type=password]").fill(TOKEN);
  await page.getByRole("button", { name: ENTER }).click();
  await expect(page.getByRole("link", { name: "任务看板" })).toBeVisible();
}

async function apiPost<T>(request: APIRequestContext, path: string, data?: unknown): Promise<T> {
  const res = await request.post(`/api/v1${path}`, { headers: auth, data: data ?? {} });
  expect(res.ok(), `${path}: ${res.status()} ${await res.text()}`).toBeTruthy();
  return (await res.json()) as T;
}

async function pickAgents(request: APIRequestContext) {
  const res = await request.get("/api/v1/agents", { headers: auth });
  const agents = (await res.json()) as Agent[];
  const claude = agents.find((a) => a.enabled && a.provider_id === "claude_code");
  const codex = agents.find((a) => a.enabled && a.provider_id === "codex");
  expect(claude && codex, "needs one enabled Claude Code agent and one enabled Codex agent").toBeTruthy();
  return { claude: claude!.id, codex: codex!.id };
}

async function chooseOption(page: Page, label: string, option: string) {
  const item = page.locator(".ant-modal:visible .ant-form-item")
    .filter({ has: page.locator("label", { hasText: new RegExp(`^${label}$`) }) });
  await item.locator(".ant-select-selector").click();
  const open = page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden)");
  await open.locator(`.ant-select-item-option[title^="${option}"]`).first().click();
  await expect(open).toHaveCount(0);
}

// Runtime settings these flows need, as in the Mock regression (backend/app/tools/regression.py): the
// shipped default approval_policy = none (ADR-134) approves every plan and final approval by itself, so a
// task would be merged before the "human approval" steps below could see it; and proof_gate_merge (ADR-162)
// would hold an approved task until the platform's local CI agent passed its commit, which no agent does
// here; align_first (ADR-265) would first ask a person about a task whose criteria are as loose as the ones
// below ("Works"). Restored afterwards (null = back to the .env default).
const RUN_SETTINGS = { approval_policy: "all", approval_delegate_agent: "", proof_gate_merge: false, align_first: false };
type Editable = Record<string, { value: unknown; source: string }>;
let restore: Record<string, unknown> | null = null;

test.beforeAll(async ({ playwright }, testInfo) => {
  if (!TOKEN) return;  // beforeEach reports the missing token
  const api = await playwright.request.newContext({ baseURL: testInfo.project.use.baseURL, extraHTTPHeaders: auth });
  const res = await api.get("/api/v1/settings");
  expect(res.ok(), `GET /settings: ${res.status()}`).toBeTruthy();
  const editable = ((await res.json()) as { editable: Editable }).editable;
  const before: Record<string, unknown> = {};
  for (const key of Object.keys(RUN_SETTINGS)) {
    before[key] = editable[key].source === "saved" ? editable[key].value : null;
  }
  const set = await api.patch("/api/v1/settings", { data: RUN_SETTINGS });
  expect(set.ok(), `PATCH /settings: ${set.status()} ${await set.text()}`).toBeTruthy();
  restore = before;
  await api.dispose();
});

test.afterAll(async ({ playwright }, testInfo) => {
  if (!restore) return;
  const api = await playwright.request.newContext({ baseURL: testInfo.project.use.baseURL, extraHTTPHeaders: auth });
  await api.patch("/api/v1/settings", { data: restore });
  await api.dispose();
});

test.beforeEach(async ({ page }) => {
  expect(TOKEN, "set E2E_TOKEN to the platform's ADMIN_TOKEN").not.toBe("");
  await page.addInitScript(() => { try { localStorage.setItem("aiops.lang", "zh"); } catch { /* ignore */ } });
});

test("wrong token is refused, right token logs in, logout returns to login", async ({ page }) => {
  await page.goto("/");
  const box = page.locator("input[type=password]");
  await box.fill("definitely-not-the-token");
  await page.getByRole("button", { name: ENTER }).click();
  await expect(page.getByText(/401/)).toBeVisible();
  await login(page);
  await page.getByRole("button", { name: /退\s*出/ }).click();
  await expect(page.locator("input[type=password]")).toBeVisible();
});

test("two tasks in opposite directions: cross review with rework, human approval, merged", async ({ page, request }) => {
  const { claude, codex } = await pickAgents(request);
  const project = await apiPost<{ id: number }>(request, "/projects", { name: `e2e ${Date.now()}` });
  // Task 2 (Codex develops, Claude reviews) comes from the API; task 1 is created in the UI below.
  const viaApi = await apiPost<{ id: number }>(request, "/tasks", {
    project_id: project.id, title: "e2e: codex develops", description: "Add input validation.",
    acceptance_criteria: ["Invalid input is rejected"], developer_agent_id: codex, reviewer_agent_id: claude,
    metadata_json: { mock_scenario: "reject_once" },
  });

  await login(page);
  await page.goto(`/board?project=${project.id}`);
  await page.getByRole("button", { name: "新建任务" }).click();
  const modal = page.locator(".ant-modal:visible");
  await modal.getByLabel("标题").fill("e2e: claude develops");
  await modal.getByLabel("验收标准（每行一条）").fill("Handler returns the payload\nCovered by tests");
  await chooseOption(page, "开发者", claude);
  await chooseOption(page, "审核者", codex);
  await chooseOption(page, "Mock 场景", "reject_once");
  await modal.getByRole("button", { name: /确\s*定|OK/ }).click();
  await expect(modal).toHaveCount(0);

  const draft = page.getByTestId("column-col.draft");
  await expect(draft.locator("[data-testid^=task-]")).toHaveCount(2);
  const ids = await draft.locator("[data-testid^=task-]").evaluateAll((els) => els.map((e) => e.getAttribute("data-testid")!));
  expect(ids).toContain(`task-${viaApi.id}`);
  for (const id of ids) await startTask(page, id);

  const waiting = page.getByTestId("column-col.approval");
  for (const id of ids) await expect(waiting.getByTestId(id)).toBeVisible({ timeout: 120_000 });

  // Each task had a review that asked for changes before the one that passed.
  for (const id of ids) {
    const tid = id.replace("task-", "");
    const res = await request.get(`/api/v1/reviews?task_id=${tid}`, { headers: auth });
    const reviews = (await res.json()) as { verdict: string }[];
    expect(reviews.map((r) => r.verdict)).toEqual(expect.arrayContaining(["changes_requested", "pass"]));
  }

  await page.getByRole("link", { name: "审批箱", exact: true }).click();
  for (const id of ids) await approveTask(page, id.replace("task-", ""));

  await page.goto(`/board?project=${project.id}`);
  const done = page.getByTestId("column-col.done");
  for (const id of ids) await expect(done.getByTestId(id)).toBeVisible({ timeout: 90_000 });
});

test("tool approval: the agent asks to run a command, a human denies it with a reason, the task carries on", async ({ page, request }) => {
  const { claude, codex } = await pickAgents(request);
  const project = await apiPost<{ id: number }>(request, "/projects", { name: `e2e tools ${Date.now()}` });
  const task = await apiPost<{ id: number }>(request, "/tasks", {
    project_id: project.id, title: "e2e: needs a tool", acceptance_criteria: ["Works"],
    developer_agent_id: claude, reviewer_agent_id: codex, metadata_json: { mock_scenario: "tool_approval" },
  });
  await apiPost(request, `/tasks/${task.id}/start`);

  await login(page);
  await page.getByRole("link", { name: "审批箱", exact: true }).click();
  const card = page.locator("[data-testid^=approval-]").filter({ has: page.locator(`a[href="/tasks/${task.id}"]`) })
    .filter({ hasText: "工具审批" });
  await expect(card).toBeVisible({ timeout: 60_000 });
  await card.getByPlaceholder("理由").fill("no network installs in e2e");
  await card.getByRole("button", { name: /拒绝（告诉 Agent）/ }).click();

  // The agent gets the reason and continues; the task ends up waiting for the final human approval.
  await expect.poll(async () => {
    const res = await request.get(`/api/v1/tasks/${task.id}`, { headers: auth });
    return ((await res.json()) as { state: string }).state;
  }, { timeout: 90_000 }).toBe("awaiting_approval");
  const ev = await request.get(`/api/v1/tasks/${task.id}/events`, { headers: auth });
  expect(await ev.text()).toContain("no network installs in e2e");
});

test("every page opens without browser errors, and the overview shows the command centre, live events keep the token out of the URL", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => { if (m.type() === "error") errors.push(`console: ${m.text()}`); });
  const sockets: string[] = [];
  page.on("websocket", (ws) => sockets.push(ws.url()));
  await login(page);
  await expect(page.getByTestId("command-center")).toBeVisible();
  await expect(page.getByTestId("cc-status")).toBeVisible();
  for (const path of ["/projects", "/board", "/reviews", "/approvals", "/agents", "/settings", "/"]) {
    await page.goto(path);
    await expect(page.getByRole("link", { name: "任务看板" })).toBeVisible();
    await page.waitForLoadState("networkidle");
  }
  expect(errors).toEqual([]);
  // Live events are connected, and the login token is not in their URL (it would end up in access logs).
  expect(sockets.length).toBeGreaterThan(0);
  for (const url of sockets) expect(url).not.toContain("token=");
});

test("an order for tonight waits as scheduled, shows on the overview and in the before-you-leave check", async ({ page, request }) => {
  const project = await apiPost<{ id: number }>(request, "/projects", { name: `e2e tonight ${Date.now()}` });
  await page.addInitScript((id) => { try { localStorage.setItem("aiops.cmd.project", String(id)); } catch { /* ignore */ } }, project.id);
  await login(page);
  await expect(page.getByTestId("chat-input")).toBeVisible();
  await page.keyboard.press("/");                                         // ADR-095: jumps to the box (the chat's, ADR-228)
  await expect(page.getByTestId("chat-input")).toBeFocused();
  await page.getByTestId("cc-batch").click();                             // ADR-228: times and batches are in the order form
  const input = page.getByTestId("cc-order-input");
  await input.fill("!! e2e: translate the README tonight");
  await page.getByTestId("cc-order-when").click();                       // ADR-087
  await page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option", { hasText: "明早 08:00" }).click();
  await expect(page.getByTestId("cc-order-preview")).toContainText("开始");
  await page.getByTestId("cc-order-submit").click();
  const chip = page.locator(".cc-cmd-last .cc-chip").first();
  await expect(chip).toContainText("e2e: translate the README tonight");
  await expect(page.getByTestId("cc-scheduled")).toBeVisible();            // ADR-089
  await page.getByTestId("cc-selfcheck").click();                          // ADR-128: one entry for both checks
  await expect(page.getByTestId("sc-db")).toContainText("数据库正常");
  await expect(page.getByTestId("sc-workers")).toBeVisible();
  await page.getByTestId("sc-tab-overnight").click();                      // ADR-099
  await expect(page.getByTestId("pf-work")).toContainText("定时");
  await page.locator(".ant-modal-close").click();
  await expect(page.getByTestId("preflight")).toBeHidden();
  // The task waits in Ready with its time; cancelling the schedule keeps it there.
  await chip.click();
  await expect(page.getByTestId("auto-status")).toContainText("定时任务");
  await page.getByTestId("unschedule").click();
  await expect(page.getByTestId("auto-status")).toHaveCount(0);
  await apiPost(request, `/tasks/${page.url().split("/").pop()}/cancel`);
});

test("a sentence on the overview opens a conversation with its own link", async ({ page, request }) => {   // ADR-225 / 228
  const project = await apiPost<{ id: number }>(request, "/projects", { name: `e2e link ${Date.now()}` });
  await page.addInitScript((id) => { try { localStorage.setItem("aiops.cmd.project", String(id)); } catch { /* ignore */ } }, project.id);
  await login(page);
  const text = `e2e 总览里说一句 ${Date.now()}`;
  await page.getByTestId("chat-input").fill(text);
  await page.getByTestId("chat-input").press("Enter");
  await expect(page).toHaveURL(/\/answers\/\d+$/);
  await expect(page.getByTestId("chat-owner").first()).toContainText(text);
  const link = page.url();
  await page.getByTestId("chat-new").click();
  await expect(page).toHaveURL(/\/answers\/new$/);
  await expect(page.getByTestId("chat-hello")).toBeVisible();
  await page.goto(link);                                                  // the link alone opens it again
  await expect(page.getByTestId("chat-owner").first()).toContainText(text);
  await page.goBack();
  await expect(page).toHaveURL(/\/answers\/new$/);
});

test("Ctrl+K finds a task from any page and opens it", async ({ page, request }) => {   // ADR-226
  const project = await apiPost<{ id: number }>(request, "/projects", { name: `e2e find ${Date.now()}` });
  const word = `needle${Date.now()}`;
  const task = await apiPost<{ id: number }>(request, "/tasks", { project_id: project.id, title: `e2e: ${word} in the stack`, acceptance_criteria: ["x"], submit: false });
  await login(page);
  await page.keyboard.press("Control+k");
  await expect(page.getByTestId("find-input")).toBeFocused();
  await page.keyboard.type(word);
  await expect(page.getByTestId(`find-task-/tasks/${task.id}`)).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`/tasks/${task.id}$`));
  await expect(page.getByTestId("find")).toHaveCount(0);
});
