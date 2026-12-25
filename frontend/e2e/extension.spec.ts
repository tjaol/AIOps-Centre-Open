import { type Browser, type BrowserContext, chromium, expect, type Page, test } from "@playwright/test";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import { type AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

// ADR-231: the browser extension in a real Chromium, in its real side panel, against the running platform (Mock
// agents): connect with one click, ask about a selected sentence, take it to a discussion, make it a project.
const TOKEN = process.env.E2E_TOKEN ?? "";
const SHOTS = process.env.E2E_SHOTS ?? "";   // a folder: also save what each step looks like
const VOICE = process.env.E2E_VOICE ?? "";   // a .wav of speech: the platform's real speech model listens to it
const EXT = resolve("../browser-extension");
const ARTICLE = `<!doctype html><meta charset="utf-8"><title>一个人怎么做出每天有人用的小工具</title>
<style>body{font:17px/1.8 system-ui,"Noto Sans CJK SC",sans-serif;max-width:640px;margin:40px auto;padding:0 20px;color:#222}</style>
<nav>首页 订阅 广告位 <a href="/ads">导航里的广告链接</a></nav><article><h1>一个人怎么做出每天有人用的小工具</h1>
<p id="s">先别写代码。每天下班前用一句话记下今天最烦的一件事，两周后数一数，出现三次以上的那件事就是你的第一个产品。</p>
<img src="/chart.svg" width="600" height="300" alt="两周的记录"><img src="/icon.svg" width="40" height="40">
<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ" width="400" height="200"></iframe>
${"<p>很多人一上来就选技术栈、画架构，做了三个月才发现没有人需要。更省力的办法是从自己的重复劳动里找题目，第一版只解决一步，当天就给自己用起来。</p>".repeat(6)}<p>参考：<a href="/method">两周记录法的完整说明</a></p></article>`;
// ADR-249: a page that is a list, like a video site's home page.
const HOME = ["一年只做一件事能坚持多久", "开源视频模型上手：本地跑起来要多少显存", "共享单车回来了，为什么我觉得搞不长", "Small tools, and why that is good news",
  "一个人的公司怎么接第一个客户", "SpaceX 第 16 次试飞：筷子接回火箭", "周末两天做一个能卖的小工具", "为什么你的 Agent 总是忘事", "独立开发者的一天，从修 bug 开始", "用三张旧显卡搭一台家用服务器"];
const LIST = `<!doctype html><meta charset="utf-8"><title>视频站首页</title><link rel="icon" href="/icon.svg"><style>body{font:16px system-ui,"Noto Sans CJK SC",sans-serif;margin:24px}main{display:grid;grid-template-columns:repeat(3,1fr);gap:18px}img{width:100%}</style>
<main>${HOME.map((w, i) => `<div><a href="/watch/${i}"><img src="/chart.svg" alt=""><span>12:3${i}</span></a><h3><a href="/watch/${i}">${w}</a></h3></div>`).join("")}</main>`;

const PICTURE = `<svg xmlns="http://www.w3.org/2000/svg" width="600" height="300"><rect width="600" height="300" fill="#fc6"/><text x="40" y="160" font-size="60">12 / 14</text></svg>`;

// ADR-234: what the extension uses of a YouTube page, as it was on Dec 22, 2026 (youtube.com itself is not asked).
const FILM = `<!doctype html><meta charset="utf-8"><title>Me at the zoo - YouTube</title><ytd-watch-flexy video-id="jNQXAC9IVRw">
<ytd-watch-metadata>Me at the zoo jawed<ytd-video-description-transcript-section-renderer><button onclick="
  setTimeout(() => { p.setAttribute('visibility', 'ENGAGEMENT_PANEL_VISIBILITY_EXPANDED');
    p.querySelector('#lines').innerHTML = '<transcript-segment-view-model><div>0:01</div><div>1 second</div><span role=text>in front of the elephants</span></transcript-segment-view-model><transcript-segment-view-model><div>0:07</div><div>7 seconds</div><span role=text>really long trunks</span></transcript-segment-view-model>'; }, 300)">Show transcript</button></ytd-video-description-transcript-section-renderer></ytd-watch-metadata>
<ytd-engagement-panel-section-list-renderer id="p" target-id="PAmodern_transcript_view" visibility="ENGAGEMENT_PANEL_VISIBILITY_HIDDEN">
<div id="visibility-button"><button onclick="p.setAttribute('visibility', 'ENGAGEMENT_PANEL_VISIBILITY_HIDDEN')">x</button></div><div id="lines"></div></ytd-engagement-panel-section-list-renderer></ytd-watch-flexy>`;

let site: Server;
let ctx: BrowserContext;
let cdp: Browser;
let profile = "";

const listen = (s: Server) => new Promise<number>((ok) => s.listen(0, "127.0.0.1", () => ok((s.address() as AddressInfo).port)));

test.beforeAll(() => { expect(TOKEN, "set E2E_TOKEN").toBeTruthy(); });
test.afterEach(async () => {
  await cdp?.close().catch(() => undefined);
  await ctx?.close().catch(() => undefined);
  site?.close();
  if (profile) rmSync(profile, { recursive: true, force: true });
});

/** The side panel opens only from a click inside the browser, and Playwright does not list it as a page: click in a
 * page of the extension, then find the panel over the debugging port. */
async function sidePanel(port: number): Promise<Page> {
  const worker = ctx.serviceWorkers()[0] ?? await ctx.waitForEvent("serviceworker");
  const opener = await ctx.newPage();
  await opener.goto(worker.url().replace("background.js", "manifest.json"));
  await opener.evaluate(() => {
    const b = document.createElement("button");
    b.textContent = "open";
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const c = (globalThis as any).chrome;
    b.onclick = () => c.windows.getCurrent((w: { id: number }) => c.sidePanel.open({ windowId: w.id }));
    document.body.append(b);
  });
  await opener.getByRole("button", { name: "open" }).click();
  cdp = await chromium.connectOverCDP(`http://127.0.0.1:${port}`);
  const find = () => cdp.contexts().flatMap((c) => c.pages()).find((p) => p.url().endsWith("/panel.html"));
  await expect.poll(() => Boolean(find()), { message: "the side panel opens" }).toBe(true);
  await opener.close();
  return find()!;
}

test("from a web page to a project, in the side panel", async ({ baseURL }) => {
  site = createServer((q, r) => {
    const svg = q.url?.endsWith(".svg");
    r.setHeader("Content-Type", svg ? "image/svg+xml" : "text/html; charset=utf-8"); r.end(svg ? PICTURE : q.url === "/home" ? LIST : ARTICLE);
  });
  const articleUrl = `http://127.0.0.1:${await listen(site)}/post`;
  const probe = createServer();
  const port = await listen(probe);
  await new Promise((ok) => probe.close(ok));
  profile = mkdtempSync(join(tmpdir(), "aiops-ext-"));
  // The owner's click on the icon lets the extension read a tab; a test cannot click there, so this copy may read YouTube.
  const ext = join(profile, "extension");
  cpSync(EXT, ext, { recursive: true });
  const manifest = JSON.parse(readFileSync(join(ext, "manifest.json"), "utf8"));
  manifest.host_permissions.push("https://www.youtube.com/*");
  writeFileSync(join(ext, "manifest.json"), JSON.stringify(manifest));
  ctx = await chromium.launchPersistentContext(join(profile, "browser"), {
    channel: "chromium", headless: true, locale: "zh-CN", viewport: { width: 1100, height: 860 },
    args: [`--disable-extensions-except=${ext}`, `--load-extension=${ext}`, `--remote-debugging-port=${port}`,
      "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", ...(VOICE ? [`--use-file-for-fake-audio-capture=${VOICE}%noloop`] : [])],
  });
  const worker = () => ctx.serviceWorkers()[0];
  const article = ctx.pages()[0];
  await article.goto(articleUrl);
  const panel = await sidePanel(port);
  await article.bringToFront();
  const problems: string[] = [];
  panel.on("pageerror", (e) => problems.push(String(e)));
  panel.on("console", (m) => { if (/^Unc(aught|hecked)/.test(m.text())) problems.push(m.text()); });
  const shot = async (name: string, page = panel) => { if (SHOTS) await page.screenshot({ path: join(SHOTS, `${name}.png`) }); };

  // Connect: the extension opens the platform's page, the owner allows it there. No token is typed into it.
  await expect(panel.locator("#connect")).toBeVisible();
  await panel.locator("#address").fill(baseURL!);
  await shot("1-连接");
  const opened = ctx.waitForEvent("page");
  await panel.locator("#pair").click();
  const platform = await opened;
  await expect(panel.locator("#code")).toHaveText(/^[A-Z2-9]{6}$/);
  await platform.locator("input[type=password]").fill(TOKEN);
  await platform.getByRole("button", { name: /进\s*入/ }).click();
  await expect(platform.getByTestId("ext-waiting")).toContainText(await panel.locator("#code").innerText());
  await shot("2-平台上允许", platform);
  await platform.getByTestId("ext-allow").click();
  await expect(platform.getByTestId("ext-allowed")).toBeVisible();
  await expect(panel.locator("#main")).toBeVisible();

  // Ask about what is selected on the page.
  await article.bringToFront();
  await article.locator("#s").selectText();
  await panel.evaluate(() => window.dispatchEvent(new Event("focus")));   // the click into the panel
  await expect(panel.locator("#chip")).toContainText("一个人怎么做出每天有人用的小工具");
  await expect(panel.locator("#about .quote")).toContainText("先别写代码");
  await panel.locator("#chip").click();   // what goes along can be chosen
  await expect(panel.locator("#page")).toContainText("带上正文");
  await expect(panel.locator("#page")).toContainText("带上图片（1 张）");   // not the small icon
  await panel.locator("#chip").click();
  await expect(panel.locator("#films")).toContainText("看懂这个视频");   // the player inside the article
  await panel.locator("#text").fill("这个办法能用在我的平台上吗？");
  await shot("3-看到灵感");
  await panel.locator("#text").press("Enter");
  const answer = panel.locator(".msg.agent.done").first();
  await expect(answer).toContainText("读了网页「一个人怎么做出每天有人用的小工具」", { timeout: 60_000 });
  await expect(answer).toContainText("选中「先别写代码");
  await expect(answer).toContainText("看了 1 张图");
  await expect(answer.getByRole("link", { name: "两周记录法的完整说明" })).toHaveAttribute("href", articleUrl.replace("/post", "/method"));   // not the menu's
  await expect(panel.locator(".msg.owner .src").first()).toContainText("1 张图");
  await expect(answer.locator(".tag.mock")).toBeVisible();   // a simulated answer says so here too
  await expect(panel.locator("#steps .on")).toHaveText("提问");
  // ADR-250: what kind of question it was and the model that got it; "能…用在我的平台上" is one that needs thinking.
  await expect(answer.locator(".route.strong")).toHaveText(/^思考 · /);
  await expect(answer.locator(".route")).toHaveAttribute("title", /归为思考/);
  await expect(answer.getByRole("button", { name: "想深一点再答" })).toHaveCount(0);
  await shot("4-回答");

  // Take it to a discussion: the agents read the page and the chat.
  await panel.locator("#mode").selectOption("debate");
  await panel.getByRole("button", { name: "拿去头脑风暴" }).click();
  await expect(panel.locator(".tag.pro").first()).toBeVisible({ timeout: 60_000 });
  await expect(panel.locator(".msg.summary.done")).toContainText("结论", { timeout: 90_000 });
  await expect(panel.locator(".msg.opinion").first()).toContainText("讨论前的问答");

  // Make it a project; the panel then links to it.
  await shot("5-讨论总结");
  await panel.locator("#open-project").click();
  const name = `插件测试 ${Date.now()}`;
  await panel.locator("#project-name").fill(name);
  await panel.locator("#project-wish").fill("先做网页版");
  await panel.getByLabel("马上让 Agent 拆出第一批任务").uncheck();
  await shot("6-建成项目");
  await panel.locator("#to-project").click();
  await expect(panel.locator("#next")).toContainText("已建成项目", { timeout: 30_000 });
  await expect(panel.locator("#steps li.done")).toHaveCount(4);
  await shot("7-项目");
  // asked of the platform, not looked for on its page: the list shows ten projects at a time, the oldest first
  const projects = await platform.request.get(`${baseURL}/api/v1/projects`, { headers: { Authorization: `Bearer ${TOKEN}` } });
  expect(await projects.text()).toContain(name);

  // It is all still there when the panel is opened again, and on the platform the page is linked under the words.
  await panel.reload();
  await expect(panel.locator("#next")).toContainText("已建成项目");
  await platform.goto(`${baseURL}/brainstorm`);
  await platform.getByText("这个办法能用在我的平台上吗？").first().click();
  await expect(platform.getByTestId("page-links").first()).toContainText("一个人怎么做出");
  await expect(platform.getByTestId("page-links").first().getByTestId("chat-file")).toHaveCount(1);
  await shot("8-平台上的讨论", platform);

  // A YouTube video: its captions go along and the page is left as it was. Not worth it: gone from the list, and back.
  await ctx.route("https://www.youtube.com/**", (q) => q.fulfill({ contentType: "text/html", body: FILM }));
  await article.bringToFront();
  await article.goto("https://www.youtube.com/watch?v=jNQXAC9IVRw");
  await panel.locator("#new").click();
  await expect(panel.locator("#chip")).toContainText("Me at the zoo");
  const about = `这个视频讲了什么 ${Date.now()}`;
  await panel.locator("#text").fill(about);
  await panel.locator("#text").press("Enter");
  await expect(panel.locator(".msg.agent.done").first()).toContainText("字幕 58 字", { timeout: 60_000 });
  await expect(panel.locator(".msg.agent .route").first()).toHaveText(/^速答 · /);
  await shot("28-速答");
  await panel.getByRole("button", { name: "想深一点再答" }).click();
  await expect(panel.locator(".msg.agent.done .route.strong")).toHaveAttribute("title", "你选了“深想”", { timeout: 60_000 });
  await expect(panel.locator(".msg.agent .route").last()).toHaveText(/^深想 · /);
  await shot("29-想深一点");

  // While it is on its way: what it does and for how long, and a way out. (The Mock agents are done too soon to look.)
  const slow = await panel.locator("#history").inputValue();
  await panel.route(`**/ext/items/${slow}`, async (r) => {
    const item = await (await r.fetch()).json();
    const last = item.messages.at(-1);
    Object.assign(last, { status: "running", text: "", stage: "search", detail: "Me at the zoo 播放量", seconds: 12, simulated: false,
      route: { ...last.route, kind: "think", word: "对比", want: "auto", model: "Opus 5.6" } });
    // The panel asks every second: an answer still on its way at "unroute" below comes too late, and that is fine.
    await r.fulfill({ json: { ...item, thinking: true } }).catch(() => undefined);
  });
  await panel.locator("#history").selectOption("0");
  await panel.locator("#history").selectOption(slow);
  const going = panel.locator(".msg.agent.running");
  await expect(going).toContainText("问到“对比”，归为思考");
  await expect(going.locator(".doing")).toContainText("在搜：Me at the zoo 播放量");
  await expect(going.locator(".clock")).toHaveText(/^1[3-9] 秒$/);   // it goes on by itself
  await expect(going.getByRole("button", { name: "不等了，快答" })).toBeVisible();
  await shot("30-正在回答");
  await panel.unroute(`**/ext/items/${slow}`);
  await expect(panel.locator(".msg.agent.done")).toHaveCount(2);
  await panel.locator("#chip").click();
  await expect(panel.locator("#page")).toContainText("已读过字幕");
  await panel.locator("#chip").click();
  await expect(article.locator("#p")).toHaveAttribute("visibility", /HIDDEN/);
  await panel.getByRole("button", { name: "拿去头脑风暴" }).click();
  await expect(panel.locator("#open-project")).toBeVisible({ timeout: 90_000 });
  await shot("10-不值得");
  await panel.getByRole("button", { name: "不值得" }).click();
  await expect(panel.locator("#note")).toContainText("已丢弃");
  await expect(panel.locator("#history option", { hasText: about })).toHaveCount(0);
  await shot("11-已丢弃");
  await panel.getByRole("button", { name: "撤销" }).click();
  await expect(panel.locator("#open-project")).toBeVisible();
  await expect(panel.locator("#history option", { hasText: about })).toHaveCount(2);   // the question and its discussion

  // ADR-244: understand the video here. The site turns the platform away or not: the page's own subtitles do. The
  // 视频 page of the platform has the same result, and the agents answer from it.
  await panel.getByRole("button", { name: "▶ 看懂视频" }).click();
  await panel.getByRole("button", { name: "▶ 看懂这个视频" }).click();
  await expect(panel.locator(".film .wait")).toBeVisible();
  await shot("20-正在看视频");
  await expect(panel.locator("#films.read .film .body")).toContainText("一句话", { timeout: 90_000 });
  await shot("21-看懂视频");
  await panel.locator("#toThread").click();
  await expect(panel.locator("#open-project")).toBeVisible();
  await panel.locator("#new").click();
  await expect(panel.locator("#films.read .film .body")).toContainText("一句话");
  await panel.locator("#chip").click();
  await expect(panel.locator("#page")).toContainText("✓ 视频解析");
  await panel.locator("#chip").click();
  await shot("22-再打开就有");
  const watched = platform.request.get(`${baseURL}/api/v1/videos`, { headers: { Authorization: `Bearer ${TOKEN}` } });
  expect((await (await watched).json()).filter((v: { url: string }) => v.url.includes("jNQXAC9IVRw"))).toMatchObject([{ status: "ready" }]);
  await platform.goto(`${baseURL}/videos`);
  await expect(platform.getByTestId("vp-card").first()).toBeVisible();
  await shot("23-平台视频页", platform);
  await article.bringToFront();
  const films = panel.waitForRequest((r) => r.url().endsWith("/ext/chats"));
  await panel.locator("#text").fill("大象怎么样？");
  await panel.locator("#text").press("Enter");
  expect((await films).postDataJSON().page).toMatchObject({ videos: ["https://www.youtube.com/watch?v=jNQXAC9IVRw"] });
  await expect(panel.locator(".msg.agent.done").first()).toBeVisible({ timeout: 60_000 });
  await expect(panel.locator(".msg.owner .body")).not.toContainText("https://");
  await shot("24-接着问视频");
  await panel.locator("#history").selectOption({ index: 2 });
  await expect(panel.locator("#open-project")).toBeVisible();

  // ADR-238: rename it, and keep an own set of questions.
  const named = `象的鼻子 ${Date.now()}`;
  await panel.locator("#rename").click();
  await expect(panel.locator("#title")).toBeFocused();
  await panel.locator("#title").fill(named);
  await shot("12-改标题");
  await panel.locator("#title").press("Enter");
  await expect(panel.locator("#title")).toBeHidden();
  await expect(panel.locator("#history option:checked")).toHaveText(`讨论 · ${named}`);
  await panel.locator("#rename").click();
  await panel.locator("#title").fill("不要这个");
  await panel.locator("#title").press("Escape");
  await expect(panel.locator("#history option:checked")).toHaveText(`讨论 · ${named}`);
  await panel.locator("#new").click();
  await panel.getByRole("button", { name: "✎ 常用句子" }).click();
  await panel.getByRole("button", { name: "＋ 加一句" }).click();
  await panel.keyboard.type("帮我总结成 3 点");
  await panel.evaluate(() => window.dispatchEvent(new Event("focus")));   // the page is read again meanwhile
  await panel.locator("#ideas .row").first().getByRole("button", { name: "×" }).click();
  await shot("13-常用句子");
  await panel.getByRole("button", { name: "完成" }).click();
  await panel.reload();
  await panel.getByRole("button", { name: "帮我总结成 3 点" }).click();
  await expect(panel.locator("#text")).toHaveValue("帮我总结成 3 点");
  await expect(panel.locator("#ideas")).not.toContainText("这对我的平台有什么用");
  await shot("14-自己的句子");
  await panel.locator("#text").fill("");

  // ADR-240: in English, the panel and the answers; what was open and typed stays. And back.
  await panel.locator("#text").fill("why?");
  await panel.locator("#gear").click();
  await panel.locator("#settings select.lang").selectOption("en");
  await expect(panel.locator("#ask")).toHaveText("Ask");
  await expect(panel.locator("#text")).toHaveValue("why?");
  await expect(panel.locator("#steps")).toHaveText("IdeaAskBrainstormProject");
  await expect(panel.locator("#ideas")).toContainText("帮我总结成 3 点");   // the owner's own words are not touched
  await shot("15-英文");
  const asked = panel.waitForRequest((r) => r.url().endsWith("/ext/chats"));
  await panel.locator("#ask").click();
  expect((await asked).postDataJSON().lang).toBe("en");
  await expect(panel.locator(".msg.agent.done").first()).toBeVisible({ timeout: 60_000 });
  await panel.getByRole("button", { name: "Brainstorm this" }).click();
  await expect(panel.locator("#open-project")).toHaveText("Create project →", { timeout: 90_000 });
  await shot("16-英文讨论");
  await panel.locator("#gear").click();
  await shot("17-设置");
  await panel.locator("#settings select.lang").selectOption("zh");
  await expect(panel.locator("#open-project")).toHaveText("建成项目 →");

  // ADR-241: speak. The first press asks for the microphone in a window of its own, and fetches the speech model.
  await panel.locator("#new").click();
  await panel.locator("#text").fill("先说一句：");
  let asks = 0;
  if (!VOICE) {
    const state = (name: string, done: number) => ({ json: { state: name, done, total: 239_549_735, error: "" } });
    await panel.route("**/ext/voice", (r) => r.fulfill(++asks < 5 ? state("preparing", asks * 40e6) : state("ready", 239_549_735)));
    await panel.route("**/ext/voice/text", (r) => {
      expect(r.request().postData()).toMatch(/name="lang"\r\n\r\nzh/);
      return r.fulfill({ json: { text: "这个办法能不能用在我的平台上？" } });
    });
  }
  await panel.locator("#mic").click();
  await expect(panel.locator("#mic")).toHaveText(/■ 0:0[1-9]/);
  await expect(panel.locator("#note")).toContainText("你可以先说");
  await shot("18-正在听");
  await panel.waitForTimeout(VOICE ? 9000 : 0);
  await panel.locator("#mic").click();
  await expect(panel.locator("#text")).toHaveValue(/^先说一句：.*平台上/, { timeout: 60_000 });
  await expect(panel.locator("#mic")).toHaveText("🎤");
  await shot("19-说的话");
  await panel.locator("#mic").click();   // allowed now; what is cancelled is not written down
  await expect(panel.locator("#unspoken")).toBeVisible();
  const words = await panel.locator("#text").inputValue();
  await panel.locator("#unspoken").click();
  await expect(panel.locator("#unspoken")).toBeHidden();
  await expect(panel.locator("#text")).toHaveValue(words);

  // ADR-249: the right-click menu on another page attaches it at once, and the next words typed are the question.
  await panel.locator("#text").fill("");
  await panel.locator("#history").selectOption({ index: 1 });
  await expect(panel.locator(".msg").first()).toBeVisible();
  await article.bringToFront();
  await article.goto(articleUrl.replace("/post", "/home"));
  // As during a recording, the open panel is left as it is: opening it anew takes a real click.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  await panel.evaluate(() => { const g = globalThis as any; g.held = g.chrome.runtime.connect({ name: "speaking" }); });
  await worker().evaluate(async () => {   // a test cannot press the browser's own menu: what the browser says when it is
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const c = (globalThis as any).chrome;
    const [tab] = await c.tabs.query({ active: true });
    c.contextMenus.onClicked.dispatch({ menuItemId: "aiops-ask" }, tab);
  });
  await expect(panel.locator("#chip")).toContainText("视频站首页");
  await expect(panel.locator("#chip .icon")).toHaveAttribute("src", /icon\.svg$/);
  await expect(panel.locator(".msg")).toHaveCount(0);   // that conversation was about another page
  await expect(panel.locator("#text")).toBeFocused();
  await panel.keyboard.type("你看看这页想表达啥");
  await shot("25-右键后");
  await panel.locator("#detach").click();   // left out, and back
  await expect(panel.locator("#chip")).toHaveCount(0);
  await panel.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(panel.locator("#page")).toContainText("＋ 附上“视频站首页”");
  await shot("26-去掉网页");
  await panel.locator(".attach").click();
  await panel.locator("#text").press("Enter");
  const feed = panel.locator(".msg.agent.done").first();
  await expect(feed).toContainText("有 10 个链接", { timeout: 60_000 });
  await expect(feed.getByRole("link", { name: HOME[0] })).toHaveAttribute("href", /\/watch\/0$/);
  await expect(panel.locator("#chip")).toContainText("视频站首页");   // still there for the next question
  await shot("27-列表页的回答");
  await article.goto(articleUrl);
  await expect(panel.locator("#chip")).toContainText("一个人怎么做出每天有人用的小工具");   // follows the tab
  await expect(panel.locator(".msg.agent.done").first()).toBeVisible();   // in the same conversation

  // Disconnected on the platform: the panel says so and offers to connect again.
  await platform.goto(`${baseURL}/browser-extension`);
  await expect(platform.getByTestId("ext-browser").first()).toBeVisible();   // count() does not wait for the list
  await shot("9-平台插件页", platform);
  const browsers = await platform.getByTestId("ext-browser").count();   // the newest, this one, comes first
  await platform.getByTestId("ext-browser").first().getByRole("button").click();
  await platform.locator(".ant-popconfirm-buttons .ant-btn-primary").click();
  await expect(platform.getByTestId("ext-browser")).toHaveCount(browsers - 1);
  await panel.locator("#history").selectOption({ index: 1 });
  await expect(panel.locator("#connect")).toBeVisible();
  await expect(panel.locator("#error")).toContainText("断开");
  expect(problems).toEqual([]);
});

/** The worker of 1.5: reads the page itself and hands over fewer fields, and knows nothing of recordings. */
const OLD_WORKER = `chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  await chrome.storage.session.set({ capture: { page: { url: tab.url, title: tab.title, selection: "", text: "旧版读到的正文", tabId: tab.id, readable: true }, windowId: tab.windowId, at: Date.now() } });
});`;

test("files updated under a running extension: the new panel works with the old worker, and offers the new version", async ({ baseURL }) => {
  site = createServer((_q, r) => { r.setHeader("Content-Type", "text/html; charset=utf-8"); r.end(ARTICLE); });
  const articleUrl = `http://127.0.0.1:${await listen(site)}/post`;
  const probe = createServer();
  const port = await listen(probe);
  await new Promise((ok) => probe.close(ok));
  profile = mkdtempSync(join(tmpdir(), "aiops-ext-"));
  const ext = join(profile, "extension");
  cpSync(EXT, ext, { recursive: true });
  const now = JSON.parse(readFileSync(join(EXT, "manifest.json"), "utf8"));
  writeFileSync(join(ext, "manifest.json"), JSON.stringify({ ...now, version: "1.5.0" }));
  writeFileSync(join(ext, "background.js"), OLD_WORKER);
  // Loading a folder needs developer mode; without it Chromium turns the extension off when it reloads.
  mkdirSync(join(profile, "browser", "Default"), { recursive: true });
  writeFileSync(join(profile, "browser", "Default", "Preferences"), JSON.stringify({ extensions: { ui: { developer_mode: true } } }));
  ctx = await chromium.launchPersistentContext(join(profile, "browser"), {
    channel: "chromium", headless: true, locale: "zh-CN", viewport: { width: 1100, height: 860 },
    args: [`--disable-extensions-except=${ext}`, `--load-extension=${ext}`, `--remote-debugging-port=${port}`,
      "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
  });
  const old = ctx.serviceWorkers()[0] ?? await ctx.waitForEvent("serviceworker");
  const pair = await (await ctx.request.post(`${baseURL}/api/v1/ext/pair`, { data: { name: "升级测试" } })).json();
  const allowed = await ctx.request.post(`${baseURL}/api/v1/browser-extension/approve`, { data: { code: pair.code }, headers: { Authorization: `Bearer ${TOKEN}` } });
  expect(allowed.ok()).toBe(true);
  const { token } = await (await ctx.request.post(`${baseURL}/api/v1/ext/pair/poll`, { data: { device_code: pair.device_code } })).json();
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  await old.evaluate((set) => (globalThis as any).chrome.storage.local.set(set), { base: baseURL, token });

  cpSync(EXT, ext, { recursive: true });   // git pull; nobody pressed the refresh button
  const article = ctx.pages()[0];
  await article.goto(articleUrl);
  const panel = await sidePanel(port);
  const problems: string[] = [];
  panel.on("pageerror", (e) => problems.push(String(e)));
  panel.on("console", (m) => { if (m.type() === "error") problems.push(m.text()); });
  await article.bringToFront();
  await expect(panel.locator("#chip")).toBeVisible();
  for (let i = 0; i < 2; i++) {
    await old.evaluate(async () => {
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      const c = (globalThis as any).chrome;
      const [tab] = await c.tabs.query({ active: true });
      c.contextMenus.onClicked.dispatch({ menuItemId: "aiops-ask" }, tab);
    });
    await expect(panel.locator("#text")).toBeFocused();
    await panel.waitForTimeout(400);
  }
  await panel.route("**/ext/voice", (r) => r.fulfill({ json: { state: "ready", done: 1, total: 1, error: "" } }));
  await panel.locator("#mic").click();
  await expect(panel.locator("#mic")).toHaveText(/■ 0:0[1-9]/);
  await panel.locator("#unspoken").click();
  await panel.locator("#text").fill("这个办法怎么样");
  await panel.locator("#text").press("Enter");
  await expect(panel.locator(".msg.agent.done").first()).toContainText("有 1 个链接", { timeout: 60_000 });
  expect(problems).toEqual([]);

  // One click puts the running extension on the new files.
  await expect(panel.locator("#update")).toContainText(now.version);
  if (SHOTS) await panel.screenshot({ path: join(SHOTS, "28-有新版本.png") });
  await panel.evaluate(() => { setTimeout(() => document.querySelector<HTMLButtonElement>("#update button")!.click(), 50); });
  const manifest = old.url().replace("background.js", "manifest.json");
  await expect.poll(async () => {
    const page = await ctx.newPage();
    try {
      await page.goto(manifest, { timeout: 3000 });
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      return await page.evaluate(() => (globalThis as any).chrome.runtime.getManifest().version);
    } catch { return ""; } finally { await page.close(); }
  }).toBe(now.version);
});
