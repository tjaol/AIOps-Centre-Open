import { ApiError, call, origin, store } from "./api.js";
import { button, el } from "./dom.js";
import { films as makeFilms } from "./films.js";
import { lang, t, translatePage } from "./i18n.js";
import { markdown } from "./markdown.js";
import { captions, hasCaptions, isVideo, picture, readTab, screen, whole } from "./page.js";
import { microphone } from "./voice.js";

const DEFAULT_BASE = "http://127.0.0.1:8080";
const EVERYWHERE = { origins: ["http://*/*", "https://*/*"] };
// The owner's own set, once edited, is kept in this browser (store "ideas").
const IDEAS = [t("这对我的平台有什么用？"), t("从这里想 3 个我能做的点子"), t("这靠谱吗？有什么坑？")];

const $ = (id) => document.getElementById(id);
const session = chrome.storage.session;
const state = { base: DEFAULT_BASE, token: "", windowId: 0, view: "", page: null, off: null, withText: true, withImages: true, withCaptions: true, carry: false, filming: false, shots: [], missed: false, ideas: IDEAS, editingIdeas: false, titling: 0, speed: "auto", item: null, items: [], busy: false };

// ------------------------------------------------------------------ small helpers

function show(view) {
  state.view = view;
  for (const id of ["connect", "settings", "main"]) $(id).hidden = id !== view;
  $("gear").hidden = view !== "main";
  const titling = view === "main" && state.titling && state.item?.id === state.titling;   // survives the next poll
  $("title").hidden = !titling;
  $("new").hidden = view !== "main" || !state.item || titling;
  $("history").hidden = view !== "main" || !state.items.length || titling;
  $("rename").hidden = $("new").hidden;
  $("brand").hidden = !$("history").hidden || titling;
}

function fail(error) {
  $("error").textContent = error ? t(error.message || String(error)) : "";
  $("error").hidden = !error;
}

/** Every call after connecting. A browser the owner disconnected goes back to the connect page. */
async function api(path, options = {}) {
  try {
    const out = await call(state.base, `/ext${path}`, { ...options, token: state.token });
    fail(null);
    return out;
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) {
      state.token = "";
      await store.set({ token: "" });
      connectView();
    }
    throw e;
  }
}

// Sent again after a lost answer, the same words must not start a second conversation: they keep their key.
let sent = { body: "", key: "" };
async function submit(path, body) {
  const text = path + JSON.stringify(body);
  if (sent.body !== text) sent = { body: text, key: crypto.randomUUID() };
  const out = await api(path, { method: "POST", body, key: sent.key });
  sent = { body: "", key: "" };
  return out;
}

/** One action at a time; its error is shown, never swallowed. */
async function run(action) {
  if (state.busy) return;
  state.busy = true; buttons(); fail(null);
  try { await action(); } catch (e) { fail(e); } finally { state.busy = false; buttons(); }
}

// ------------------------------------------------------------------ connecting

let pairTimer = 0;

function connectView() {
  clearTimeout(pollTimer);
  $("address").value = state.base;
  show("connect");
}

const browserName = () => {
  const ua = navigator.userAgentData;
  const brand = /Edg\//.test(navigator.userAgent) ? "Edge" : "Chrome";
  return `${brand}${ua?.platform ? ` · ${ua.platform}` : ""}`;
};

function pairingView(pair) {
  $("code").textContent = pair.code;
  $("pairlink").href = `${pair.base}/browser-extension?code=${pair.code}`;
  $("pairing").hidden = false;
}

async function connect() {
  const base = origin($("address").value);
  if (!base) throw new Error(t("地址不对，例如 http://127.0.0.1:8080"));
  const { protocol, hostname } = new URL(base);
  // Straight from the click, before any other await, or the browser refuses to ask.
  if (!(await chrome.permissions.request({ origins: [`${protocol}//${hostname}/*`] }))) throw new Error(t("要允许访问平台的地址才能连接。"));
  const asked = await call(base, "/ext/pair", { method: "POST", body: { name: browserName() } });
  const pair = { base, code: asked.code, device_code: asked.device_code };
  await session.set({ pair });   // the panel may close while the owner is on the platform's page
  pairingView(pair);
  await chrome.tabs.create({ url: `${base}/browser-extension?code=${pair.code}` });
  waitForOwner(pair);
}

function waitForOwner(pair) {
  clearTimeout(pairTimer);
  pairTimer = setTimeout(async () => {
    try {
      const got = await call(pair.base, "/ext/pair/poll", { method: "POST", body: { device_code: pair.device_code } });
      if (got.status !== "approved") return waitForOwner(pair);
      state.base = pair.base; state.token = got.token;
      await store.set({ base: pair.base, token: got.token });
      await session.remove("pair");
      $("pairing").hidden = true;
      fail(null);
      await start();
    } catch (e) {
      fail(e);
      if (e.status === 0) return waitForOwner(pair);
      await session.remove("pair");
      $("pairing").hidden = true;
    }
  }, 1500);
}

// ------------------------------------------------------------------ the page in front of the owner

async function currentTab() {
  const [tab] = await chrome.tabs.query({ active: true, windowId: state.windowId });
  return tab;
}

/** Read the page again: another tab, or a new selection. What was selected stays when the click into this panel
 * (or a PDF, which only the right-click menu can read) lost it. */
async function refreshPage() {
  const tab = await currentTab();
  if (!tab) return;
  setPage(await readTab(tab));
}

function setPage(page) {
  const before = state.page;
  if (page && (!/^https?:/.test(page.url) || page.url.startsWith(state.base))) page = null;
  if (page && state.off?.url === page.url) { state.off = page; page = null; }   // the owner took it off
  else state.off = null;
  if (page && before?.url === page.url) {
    if (!page.selection) page.selection = before.dropped ? "" : before.selection;
    if (!page.text) page.text = before.text;
    page.readable ||= before.readable;
    page.picked ||= before.picked;
    if (!page.images.length) page.images = before.images;
    if (!page.videos.length) page.videos = before.videos;
    if (!page.links.length) page.links = before.links;
    page.icon ||= before.icon;
  } else {
    state.withText = true; state.withImages = true; state.withCaptions = true; state.carry = false; state.filming = false; state.missed = false; state.shots = [];
    $("note").hidden = true;
  }
  state.page = page;
  startView();
  pageCard();
  buttons();
  if (state.token) void films.look(page ? videosOf(page).slice(0, MAX_FILMS) : []);
}

const MAX_FILMS = 3;   // shown; an article rarely has more, and a list of videos is not one to watch
const films = makeFilms({ api, lang, platform: () => state.base, changed: () => { startView(); pageCard(); },
  captions: async (url) => { const tab = await currentTab(); return tab?.url === url && hasCaptions(url) ? captions(tab) : ""; } });

/** Before a question: the page, its videos and the ready-made questions, where the answers will be. With a
 * conversation open it shows the videos only, when asked for. */
function startView() {
  const p = state.page;
  const item = state.item;
  const on = !item || (state.filming && p);
  $("start").hidden = !on;
  $("thread").hidden = $("next").hidden = Boolean(on);
  $("toThread").hidden = !item;
  ideas();
  if (!on) return;
  $("about").replaceChildren(...(item || (p && !p.selection) ? [] : p ? [quote(p)]
    : [el("p", { textContent: t("看到有意思的内容？选中一段，或者直接问整个网页。") }),
      !state.off && el("p", { className: "dim", textContent: t("在网页上点右键“问 AI Ops Centre”、点插件图标，或按 Alt+Q，网页就附上了。") })].filter(Boolean)));
  const urls = p ? videosOf(p).slice(0, MAX_FILMS) : [];
  $("films").replaceChildren(...urls.map((u) => films.card(u, u === p.url ? p.title : "", !item && u === p.url)));
  $("films").className = urls.some(films.ready) ? "read" : "";
}

const quote = (p) => p.selection && el("div", { className: "quote" }, el("span", { textContent: `“${p.selection}”`, title: p.selection }),
  Object.assign(button("×", () => { p.selection = ""; p.dropped = true; startView(); pageCard(); }, "quiet"), { title: t("不带选中的") }));

const GLOBE = `data:image/svg+xml,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="#8ba0b5" stroke-width="1.3"><circle cx="8" cy="8" r="6.5"/><path d="M1.5 8h13M8 1.5c4 4 4 9 0 13c-4-4-4-9 0-13"/></svg>')}`;

/** The page is attached to the input box with its icon and title. A click on the title opens what goes along of it,
 * ✕ takes it off. */
function pageCard() {
  const p = state.page;
  const box = $("page");
  $("text").placeholder = state.item ? t("接着问…（Enter 发送，Shift+Enter 换行）") : p ? t("关于这个网页，想问什么？") : t("想问什么？");
  if (!p) {
    $("thumbs").replaceChildren();
    const off = state.off;
    return box.replaceChildren(el("div", { className: "bar" }, off
      ? button(t("＋ 附上“{title}”", { title: off.title || off.url }), () => { state.off = null; setPage(off); $("text").focus(); }, "quiet attach")
      : Object.assign(button(t("＋ 附上当前网页"), () => void run(alwaysRead), "quiet attach"), { title: t("浏览器会问一次能不能读网页。允许后，换到哪个标签页就附上哪个。") })));
  }
  const pictures = toSend(p);
  const film = videosOf(p)[0];
  const icon = el("img", { className: "icon", alt: "", src: /^(https?|data):/.test(p.icon) ? p.icon : GLOBE, onerror: () => { icon.onerror = null; icon.src = GLOBE; } });
  const title = el("button", { type: "button", id: "chip", className: "quiet", title: `${p.title}\n${p.url}\n${t("点一下，选带上什么")}`, ariaExpanded: String(state.carry),
    onclick: () => { state.carry = !state.carry; pageCard(); } }, icon, el("span", { textContent: p.title || p.url }), state.carry ? "▴" : "▾");
  const bar = el("div", { className: "bar" }, title,
    state.item && film && films.brief(film) && button(films.brief(film), () => { state.filming = !state.filming; startView(); }),
    Object.assign(button(t("＋ 截图"), () => void run(addScreen)), { title: t("带上现在看到的画面") }),
    Object.assign(button("✕", () => { state.off = p; state.page = null; state.filming = state.carry = false; $("note").hidden = true; startView(); pageCard(); buttons(); $("text").focus(); }, "quiet"), { id: "detach", title: t("不带这个网页"), ariaLabel: t("不带这个网页") }));
  const checks = el("div", { className: "checks" });
  const check = (label, key) => {
    const input = el("input", { type: "checkbox", checked: state[key], onchange: () => { state[key] = input.checked; pageCard(); } });
    return el("label", { className: "check" }, input, label);
  };
  if (p.text) checks.append(check(t("带上正文（{n} 字）", { n: p.text.length.toLocaleString() }), "withText"));
  if (wantsScreen(p)) checks.append(check(t("带上看到的画面"), "withImages"));
  else if (pictures.length && !p.picked) checks.append(check(t("带上图片（{n} 张）", { n: pictures.length }), "withImages"));
  if (hasCaptions(p.url)) checks.append(knowsCaptions(p) ? t("✓ 已读过字幕") : check(t("带上视频字幕"), "withCaptions"));
  if (film && films.ready(film)) checks.append(t("✓ 视频解析"));
  if (!p.readable) checks.append(t("这个网页读不了正文，只带标题和链接。"));
  const thumb = (src, title, drop) => el("span", { className: "thumb", title }, el("img", { src, alt: title }),
    button("×", () => { drop(); pageCard(); }));
  $("thumbs").replaceChildren(
    ...(p.picked ? [thumb(p.picked, t("你点的图"), () => { p.picked = ""; })] : []),
    ...state.shots.map((s) => thumb(s.src, t("画面截图"), () => { state.shots = state.shots.filter((x) => x !== s); })));
  box.replaceChildren(...[bar, state.carry && checks.childNodes.length && checks, state.item && quote(p)].filter(Boolean));
}

/** The conversation already has this video's captions: they are not read and sent again. */
const knowsCaptions = (p) => Boolean(state.item?.messages.some((m) => m.pages.some((q) => q.url === p.url && q.caption_chars)));

/** The owner's ready-made questions above the input box: one click fills it in. */
function ideas() {
  if (state.item) state.editingIdeas = false;
  if (state.editingIdeas) return;   // drawn once: a page read again must not take the words being typed
  const use = (words) => () => { $("text").value = words; $("text").focus(); saveDraft(); buttons(); };
  $("ideas").replaceChildren(...(state.item ? [] : [
    ...(state.page ? state.ideas.map((i) => Object.assign(button(i, use(i)), { title: i })) : []),
    button(t("✎ 常用句子"), editIdeas, "quiet")]));
}

const MAX_IDEAS = 20;
function editIdeas() {
  state.editingIdeas = true;
  const rows = el("div", { className: "rows" });
  const save = () => {
    state.ideas = [...new Set([...rows.querySelectorAll("input")].map((i) => i.value.trim()).filter(Boolean))].slice(0, MAX_IDEAS);
    // the ready-made ones are not kept: they follow the language
    if (state.ideas.join("\n") === IDEAS.join("\n")) void chrome.storage.local.remove("ideas");
    else void store.set({ ideas: state.ideas });
  };
  const add = (text = "") => {
    const input = el("input", { value: text, maxLength: 500, ariaLabel: t("常用句子"), placeholder: t("写一句常用的，例如：帮我总结成 3 点"), onchange: save });
    input.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();   // this form's Enter would send the question
      save();
      if (row === rows.lastElementChild && input.value.trim()) more(); else row.nextElementSibling?.querySelector("input").focus();
    });
    const row = el("div", { className: "row" }, input, Object.assign(button("×", () => { row.remove(); save(); }), { title: t("删除这句") }));
    rows.append(row);
    return input;
  };
  const more = () => { if (rows.children.length < MAX_IDEAS) { const i = add(); i.focus(); i.scrollIntoView({ block: "nearest" }); } };
  state.ideas.forEach((i) => add(i));
  $("ideas").replaceChildren(rows, el("div", { className: "row" }, button(t("＋ 加一句"), more),
    button(t("完成"), () => { save(); state.editingIdeas = false; ideas(); }),
    button(t("恢复默认"), () => { rows.replaceChildren(); IDEAS.forEach((i) => add(i)); save(); }, "quiet")));
  if (!state.ideas.length) more();
}

const MAX_IMAGES = 6;   // per question, as the platform takes
/** A picture the owner right-clicked is the one they mean: the page's other pictures stay out. So do those the
 * conversation already has, and the thumbnails around a video. */
function toSend(p) {
  if (p.picked) return [{ src: p.picked, alt: p.images.find((i) => i.src === p.picked)?.alt || "主人点的这张图" }];
  return !state.missed && knows(p) || isVideo(p.url) ? [] : p.images;
}
const knows = (p) => Boolean(state.item?.messages.some((m) => m.pages.some((q) => q.url === p.url)));
/** A home page, a feed: one look at the screen instead of single pictures out of it. */
const wantsScreen = (p) => p.list && !p.picked && !state.shots.length && !knows(p) && !isVideo(p.url);
const videosOf = (p) => (isVideo(p.url) ? [p.url] : p.videos.map((v) => v.url));

async function addScreen() {
  if (state.shots.length >= MAX_IMAGES) throw new Error(t("一次最多带 {n} 张图。", { n: MAX_IMAGES }));
  let blob;
  try { blob = await screen(state.windowId); } catch {
    throw new Error(t("浏览器还不让截这个网页：先在网页上按一下 Alt+Q（或点插件图标），再点“＋ 截图”。"));
  }
  state.shots.push({ blob, src: URL.createObjectURL(blob) });
  pageCard();
}

/** Upload what goes along with the question. A picture that cannot be read is said, not dropped silently. */
async function uploadImages(p) {
  const found = [];
  let missed = 0;
  const looked = state.withImages && wantsScreen(p) && (await currentTab())?.id === p.tabId
    ? await screen(state.windowId).catch(() => null) : null;
  if (looked) found.push({ blob: looked, alt: "主人当时看到的画面" });
  const wanted = !looked && (p.picked || state.withImages) ? toSend(p).slice(0, MAX_IMAGES - state.shots.length) : [];
  const tab = wanted.length ? await currentTab() : null;
  // one after another: two screenshots a second is the browser's limit
  for (const i of wanted) {
    const blob = tab?.id === p.tabId ? await picture(tab, i.src) : null;
    if (blob) found.push({ blob, alt: i.alt }); else missed++;
  }
  for (const s of state.shots) found.push({ blob: s.blob, alt: "主人当时看到的画面" });
  const images = await Promise.all(found.map(async ({ blob, alt }) => {
    const body = new FormData();
    body.append("file", blob, "picture.jpg");
    return { token: (await api("/images", { method: "POST", body })).token, alt };
  }));
  return { images, missed };
}

async function alwaysRead() {
  const ok = await chrome.permissions.request(EVERYWHERE);
  $("follow").checked = ok;
  if (!ok) return;
  state.withImages = true; $("note").hidden = true;
  await refreshPage();
  if (!state.page && !state.off && state.view === "main") note(t("现在这个标签页不是网页，附不上。"));
}

/** What is said in the video, from YouTube's own transcript in the owner's tab. */
async function readCaptions(p) {
  if (films.ready(p.url)) return {};   // the platform has them, and more
  if (!state.withCaptions || !hasCaptions(p.url) || knowsCaptions(p)) return {};
  const tab = await currentTab();
  note(t("正在读视频字幕…"));
  const text = tab?.id === p.tabId ? await captions(tab) : "";
  $("note").hidden = true;
  return text ? { captions: text } : { captions_missing: true };
}

function note(...parts) {
  $("note").replaceChildren(...parts);
  $("note").hidden = false;
}

/** The conversation has the video already: its address is not said again. */
const told = (url) => Boolean(state.item?.messages.some((m) => m.author === "owner" && m.text.includes(url)));

function pagePart({ images, said }, kind) {
  const p = state.page;
  if (!p) return { page: null };
  return { page: { url: p.url, title: p.title.slice(0, 1000), selection: p.selection, text: state.withText ? p.text : "", links: state.withText ? p.links : [],
                   images, ...said, videos: videosOf(p).slice(0, MAX_FILMS).filter((u) => films.usable(u) && (kind === "discuss" || !told(u))) } };
}

// ------------------------------------------------------------------ asking and discussing

let pollTimer = 0;

const NOTHING = { key: "", images: [], missed: 0, said: {} };
let uploaded = NOTHING;
async function send(kind) {
  let text = $("text").value.trim();
  await refreshPage().catch(() => undefined);
  // Sent again after a lost answer: the same pictures, or it would be another question.
  const page = state.page;
  const key = page && JSON.stringify([page.url, page.picked, state.withImages, state.withCaptions, state.item?.id, state.shots.map((s) => s.src)]);
  if (page && uploaded.key !== key) uploaded = { key, said: await readCaptions(page), ...(await uploadImages(page)) };
  const part = { ...pagePart(page ? uploaded : NOTHING, kind), lang, speed: state.speed };   // the answers follow the panel's language
  const missed = page ? uploaded.missed : 0;
  const unheard = Boolean(page && uploaded.said.captions_missing);
  const item = state.item;
  let out;
  // The platform's own opening words are Chinese.
  if (kind === "discuss" && !text && !item && lang === "en") text = `${t("从这个网页里能得到什么启发，值得做成什么？")}\n${page?.title ?? ""}`.trim();
  if (kind === "discuss") {
    out = await submit("/brainstorms", { text, ...part, mode: $("mode").value, from_id: item ? item.id : null });
  } else if (item) {
    out = await submit(`/items/${item.id}/messages`, { text, ...part });
  } else {
    out = await submit("/chats", { text, ...part });
  }
  $("text").value = ""; saveDraft();
  uploaded = NOTHING;
  if (state.page) Object.assign(state.page, { selection: "", dropped: true, picked: "" });
  for (const s of state.shots) URL.revokeObjectURL(s.src);
  state.shots = []; state.filming = state.carry = false;
  await open(out);
  state.missed = missed > 0;
  $("note").hidden = true;
  if (missed) { state.withImages = false; pageCard(); missedNote(missed); }
  else if (unheard) note(t("没读到字幕，Agent 不知道视频里说了什么，只看了标题和简介。网页刚打开的话，等它加载完再问一次；视频本来就没有字幕的话，可以点“看懂视频”，平台会听它说什么、看画面。"));
  void loadHistory();
}

/** The site keeps its pictures from scripts. Allowed to read every site, the extension can fetch them itself. */
function missedNote(n) {
  // not #error: the next good answer from the platform clears that
  note(t("有 {n} 张图网站不让读，没带上。", { n }), button(t("允许读图片"), () => void run(alwaysRead)), ` ${t("再问一次，或把图滚到眼前点“＋ 截图”。")}`);
}

async function open(item) {
  state.item = item;
  await session.set({ itemId: item ? item.id : 0 });
  render(true);
  poll();
}

let failures = 0;
function poll() {
  clearTimeout(pollTimer);
  if (!state.item?.thinking) return;
  const id = state.item.id;
  pollTimer = setTimeout(async () => {
    if (document.visibilityState === "hidden") return;   // goes on when the panel is seen again
    try {
      const got = await api(`/items/${id}`);
      failures = 0;
      if (state.item?.id !== id) return;
      const done = !got.thinking;
      state.item = got;
      render();
      if (done) void loadHistory();
    } catch (e) {
      if (state.view !== "main") return;
      failures++; fail(e);
      if (e.status === 404) return;
    }
    if (state.item?.id === id) poll();
  }, Math.min((state.item.messages.some((m) => m.status === "running") ? 800 : 1500) * 2 ** failures, 15_000));
}

async function loadHistory() {
  try { state.items = await api("/items"); } catch { return; }
  const pick = $("history");
  pick.replaceChildren(el("option", { value: "0", textContent: state.item ? t("＋ 新灵感") : t("最近的灵感…") }),
    ...state.items.map((i) => el("option", { value: String(i.id), textContent: i.kind === "brainstorm" ? t("讨论 · {title}", { title: i.title }) : t("提问 · {title}", { title: i.title }) })));
  pick.value = String(state.item?.id ?? 0);
  if (state.view === "main") show("main");
}

// ------------------------------------------------------------------ drawing a conversation

const SIDES = { pro: t("正方"), con: t("反方") };
const link = (path, label) => el("a", { href: state.base + path, target: "_blank", rel: "noreferrer", textContent: label });

const KINDS = { quick: t("速答"), search: t("搜索"), think: t("思考"), deep: t("深想") };

/** Why this model, in words (ADR-250). */
function why({ kind, word, want, own, fallback }) {
  if (own) return t("模型是你在平台上给这段对话选的");
  if (fallback) return t("选的模型没用上，改用 Agent 自己的默认模型");
  if (want === "fast") return t("你选了“快”");
  if (want === "deep") return t("你选了“深想”");
  return word ? t("问到“{word}”，归为{kind}", { word, kind: KINDS[kind] }) : t("归为{kind}", { kind: KINDS[kind] });
}

/** What an answer that is still on its way is doing. */
function doing(m) {
  if (m.stage === "queued") return state.item?.kind === "brainstorm" ? t("等着发言") : t("排队中，马上开始");
  if (m.stage === "video") return (lang === "zh" && m.detail) || t("先看懂视频");
  if (m.stage === "search") return t("在搜：{what}", { what: m.detail });
  if (m.stage === "read") return t("在读材料");
  if (m.stage === "write") return t("正在写");
  return m.status === "pending" ? t("等着发言") : m.text ? "" : t("在想");
}

const again = (speed) => () => void run(async () => open(await submit(`/items/${state.item.id}/again`, { speed })));

function message(m, latest) {
  const summary = m.kind === "summary";
  const waiting = ["pending", "running", "machine"].includes(m.status);
  const node = el("div", { className: `msg ${m.author} ${m.status} ${m.kind} ${m.author === "platform" ? "note" : ""}` });
  if (m.author === "agent") {
    const side = SIDES[m.side];
    node.append(el("div", { className: "who" }, summary && el("span", { className: "tag sum", textContent: t("总结") }),
      side && el("span", { className: `tag ${m.side}`, textContent: side }), el("b", { textContent: m.agent_name }),
      m.simulated && el("span", { className: "tag mock", textContent: t("模拟") }), m.round > 0 && t("第 {n} 轮", { n: m.round }),
      m.route && el("span", { className: `route ${m.route.strong ? "strong" : ""}`, title: why(m.route),
        textContent: [KINDS[m.route.kind], m.route.model, m.status === "done" && m.seconds > 0 && state.item?.kind === "chat" && t("{n} 秒", { n: m.seconds })].filter(Boolean).join(" · ") }), m.status === "done" && m.text && copyButton(m.text)));
  }
  const body = el("div", { className: "body" });
  if (m.author === "agent" && m.text && m.status !== "failed") body.append(markdown(m.text));
  else {
    // A video's address is there for the platform; to the owner it is a line that opens the video.
    const links = m.author === "owner" ? m.text.split("\n").filter((l) => /^https?:\/\/\S+$/.test(l)) : [];
    body.append(m.text.split("\n").filter((l) => !links.includes(l)).join("\n"));
    if (!m.pages.some((p) => links.includes(p.url))) body.append(...links.map((l) => el("a", { className: "src", href: l, target: "_blank", rel: "noreferrer", textContent: `▶ ${l}` })));
  }
  const chat = m.author === "agent" && state.item?.kind === "chat";
  if (waiting) {
    if (chat && m.route && !m.text) body.append(el("div", { className: "dim", textContent: why(m.route) }));
    const clock = el("span", { className: "clock" });
    clock.dataset.since = String(Date.now() - (m.seconds ?? 0) * 1000);
    body.append(el("div", { className: "doing" }, el("span", { className: "wait" }, doing(m), m.stage && m.status !== "pending" && " · ", m.stage && m.status !== "pending" && clock),
      chat && m.route?.strong && button(t("不等了，快答"), again("fast"))));
    tick(body);
  }
  for (const p of m.pages) {
    const label = `🔗 ${p.title}${p.selection ? `：“${p.selection.slice(0, 80)}”` : ""}${p.caption_chars ? ` · ${t("有字幕")}` : ""}${p.images ? ` · ${t("{n} 张图", { n: p.images })}` : ""}`;
    if (p.url) body.append(el("a", { className: "src", href: p.url, target: "_blank", rel: "noreferrer", textContent: label }));
  }
  node.append(body);
  // The quick answer was not enough: the same question again, with the thinking model.
  if (chat && latest && m.status === "done" && m.route && !m.route.strong) node.append(button(t("想深一点再答"), again("deep"), "deeper"));
  return node;
}

/** The seconds go on between two looks at the platform. */
function tick(box = $("thread")) {
  for (const c of box.querySelectorAll(".clock")) c.textContent = t("{n} 秒", { n: Math.max(0, Math.round((Date.now() - Number(c.dataset.since)) / 1000)) });
}
setInterval(tick, 1000);

function copyButton(text) {
  const b = button(t("复制"), () => void navigator.clipboard.writeText(text).then(() => {
    b.textContent = t("已复制"); setTimeout(() => { b.textContent = t("复制"); }, 1500);
  }).catch(fail), "quiet copy");
  return b;
}

const drawn = new Map();   // message id -> what it was drawn from, so a selection or a scroll survives the next poll

function render(fresh = false) {
  const item = state.item;
  const box = $("thread");
  if (fresh) { box.replaceChildren(); drawn.clear(); $("next").replaceChildren(); $("next").dataset.is = ""; }
  const atEnd = fresh || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  // Turns still waiting for their speaker are one line of progress below, not a stack of empty bubbles.
  const running = item?.messages.some((m) => m.status === "running" || m.status === "machine");
  const firstWaiting = running ? null : item?.messages.find((m) => m.status === "pending");
  const messages = (item?.messages ?? []).filter((m) => m.status !== "pending" || m === firstWaiting);
  const ids = new Set(messages.map((m) => m.id));
  for (const [id, d] of drawn) if (!ids.has(id)) { d.node.remove(); drawn.delete(id); }
  for (const m of messages) {
    const latest = !item.thinking && m === messages.at(-1);
    const from = JSON.stringify({ ...m, latest, seconds: m.status === "done" ? m.seconds : 0 });
    const old = drawn.get(m.id);
    if (old?.from === from) continue;
    const node = message(m, latest);
    if (old) old.node.replaceWith(node); else box.append(node);
    drawn.set(m.id, { from, node });
  }
  const last = messages.at(-1);
  const summary = messages.findLast((m) => m.kind === "summary" && m.status === "done");
  if (atEnd) {
    box.scrollTop = box.scrollHeight;
    // A finished summary is read from its first line, not from its last.
    if (summary && (last === summary || last.author === "platform")) {
      box.scrollTop = Math.min(box.scrollTop, drawn.get(summary.id).node.offsetTop - box.offsetTop - 6);
    }
  }

  const at = !item ? 0 : item.kind === "chat" ? 1 : item.summarized || item.project_id ? 3 : 2;
  [...$("steps").children].forEach((li, i) => {
    const done = i < at || (i === 3 && item?.project_id);
    li.className = done ? "done" : i === at ? "on" : "";
  });
  next();
  startView();
  pageCard();
  buttons();
  $("history").options[0]?.replaceChildren(item ? t("＋ 新灵感") : t("最近的灵感…"));
  $("history").value = String(item?.id ?? 0);
  show("main");
}

/** What comes after a discussion. Redrawn only when its state changes, so words typed into the form stay. */
function next() {
  const item = state.item;
  const box = $("next");
  const is = !item ? "" : item.kind === "chat" ? `chat ${item.discussion_id ?? ""}`
    : item.project_id ? `project ${item.project_id}` : item.thinking ? `busy ${item.turns_done}/${item.turns_total} ${item.summarized}` : `done ${item.summarized} ${item.idea_id ?? ""}`;
  if (box.dataset.is === is) return;
  box.dataset.is = is;
  box.replaceChildren();
  if (!item) return;
  if (item.kind === "chat") {
    if (item.discussion_id) box.append(el("div", {}, button(t("看这段的讨论 →"), () => void run(async () => open(await api(`/items/${item.discussion_id}`))))));
  } else if (item.project_id) {
    box.append(el("div", {}, el("b", { textContent: t("✓ 已建成项目") }), link(item.project_path, t("在平台上接着做 →"))));
  } else if (item.thinking) {
    box.append(el("div", {}, el("div", { className: "row" }, el("span", { className: "wait", textContent: t("讨论中 {done}/{total}", { done: item.turns_done, total: item.turns_total }) }),
      button(t("现在总结"), () => void run(async () => open(await api(`/items/${item.id}/summarize`, { method: "POST" })))))));
  } else if (item.summarized) {
    const pool = item.idea_id ? el("span", { className: "dim", textContent: t("✓ 已放进点子池") }) : button(t("放点子池"), () => void run(async () => {
      await submit(`/items/${item.id}/to-idea`, {});
      state.item = await api(`/items/${item.id}`); render();
    }));
    const name = el("input", { value: item.suggested_title || item.title, maxLength: 120, ariaLabel: t("项目名称"), id: "project-name" });
    const wish = el("textarea", { rows: 2, maxLength: 4000, placeholder: t("还有什么要求？（可不填，按讨论结论做最小能用的版本）"), id: "project-wish" });
    const begin = el("input", { type: "checkbox", checked: true });
    const form = el("div", {}, name, wish,
      el("label", { className: "check" }, begin, t("马上让 Agent 拆出第一批任务")),
      el("div", { className: "row" },
        el("button", { type: "button", className: "primary", id: "to-project", textContent: t("建成项目"), onclick: () => void run(async () => {
          await submit(`/items/${item.id}/to-project`, { name: name.value, wish: wish.value, start: begin.checked });
          await open(await api(`/items/${item.id}`));
        }) }), button(t("取消"), () => { form.replaceWith(choice); })));
    // The form opens on demand: the summary above it is what decides, so it keeps the room.
    const choice = el("div", {}, el("div", { className: "row" }, el("span", { textContent: t("值得做吗？") }),
      el("button", { type: "button", className: "primary", id: "open-project", textContent: t("建成项目 →"), onclick: () => { choice.replaceWith(form); name.focus(); } }), pool,
      !item.idea_id && button(t("不值得"), () => void run(discard))));
    box.append(choice);
  }
}

/** The title in the list, changed in place: Enter or a click elsewhere keeps it, Escape does not. */
function editTitle() {
  const input = $("title");
  input.value = state.item.title;
  state.titling = state.item.id;
  show("main");
  input.focus(); input.select();
}

function endTitle(keep) {
  const id = state.titling;
  if (!id) return;
  state.titling = 0;   // first: hiding the box takes the focus away, which ends here again
  const title = $("title").value.trim();
  const was = state.item?.id === id ? state.item.title : "";
  show("main");
  if (!keep || !title || title === was) return;
  // not through run(): it drops what comes while an answer is being sent
  void api(`/items/${id}`, { method: "PATCH", body: { title } }).then((got) => {
    if (state.item?.id === id) state.item.title = got.title;
    return loadHistory();
  }).catch(fail);
}

/** "不值得": put away without asking first, because it can be taken back from the line that says so. */
async function discard() {
  const { id, title } = state.item;
  await api(`/items/${id}/discard`, { method: "POST" });
  await open(null);
  await loadHistory();
  await refreshPage().catch(() => undefined);
  note(t("已丢弃“{title}”。", { title: title.length > 24 ? `${title.slice(0, 24)}…` : title }), button(t("撤销"), () => void run(async () => {
    const back = await api(`/items/${id}/discard`, { method: "DELETE" });
    $("note").hidden = true;
    await open(back);
    await loadHistory();
  })));
}

function buttons() {
  const item = state.item;
  const text = $("text").value.trim();
  const discussion = item?.kind === "brainstorm";
  $("ask").textContent = discussion ? t("追问") : t("提问");
  $("ask").disabled = state.busy || !text;
  $("discuss").hidden = $("mode").hidden = discussion || Boolean(item?.discussion_id);
  $("mode").hidden ||= Boolean(item?.thinking);   // makes room for the stop button
  $("discuss").textContent = item ? t("拿去头脑风暴") : t("头脑风暴");
  // A page alone is enough to discuss; a chat is once it has an answer.
  $("discuss").disabled = state.busy || (item ? item.thinking : !text && !state.page);
  $("stop").hidden = !item?.thinking;
  for (const b of document.querySelectorAll("#pair, #next button, #leave")) b.disabled = state.busy;
}

const saveDraft = () => void session.set({ draft: $("text").value });

// ------------------------------------------------------------------ start

/** The files are newer than the extension that runs (after a git pull): one click takes the new ones. */
async function offerUpdate() {
  const running = chrome.runtime.getManifest().version;
  const files = await fetch(chrome.runtime.getURL("manifest.json"), { cache: "no-store" }).then((r) => r.json()).catch(() => null);
  $("update").hidden = !files?.version || files.version === running;
  if ($("update").hidden) return;
  $("update").replaceChildren(t("插件有新版本 {version}，现在开着的还是 {running}。", { version: files.version, running }),
    button(t("换上新版"), () => chrome.runtime.reload(), "primary"), el("div", { className: "dim", textContent: t("侧边栏会关上，再点一次插件图标就好。") }));
}

async function start() {
  render(true);
  const { capture } = await session.get("capture");
  if (capture?.windowId === state.windowId) attach(capture.page);   // at once: the owner may be typing already
  await Promise.all([refreshPage().catch(() => undefined), loadHistory()]);
  const { itemId, draft } = await session.get(["itemId", "draft"]);
  if (draft && !$("text").value) $("text").value = draft;
  if (itemId) {
    try { await open(await api(`/items/${itemId}`)); } catch (e) { if (e.status !== 404) fail(e); }
  }
  buttons();
  await takeCapture();
}

/** The page the owner clicked on goes to the input box, ready for a question. */
function attach(page) {
  page = whole(page);
  state.off = null;
  // clicked again: what was selected or left out the last time does not count any more
  state.page = state.page?.url === page.url ? { ...state.page, selection: page.selection, picked: page.picked, dropped: false } : null;
  setPage(page);
  window.focus(); $("text").focus();
}

/** The icon, Alt+Q or the right-click menu on a page: a page the open conversation is not about starts a new one. */
async function takeCapture() {
  const { capture } = await session.get("capture");
  if (!capture || capture.windowId !== state.windowId || !state.token) return;
  await session.remove("capture");
  if (state.view === "settings") show("main");
  attach(capture.page);
  if (state.item && !knows(capture.page) && /^https?:/.test(capture.page.url)) {
    await open(null);
    $("text").focus();
  }
  await refreshPage().catch(() => undefined);
}

$("address").addEventListener("keydown", (e) => { if (e.key === "Enter") void run(connect); });
$("pair").onclick = () => void run(connect);
$("new").onclick = () => void open(null).then(() => {
  state.withImages = true; state.withCaptions = true; state.missed = false; $("note").hidden = true;
  return refreshPage();
});
$("rename").onclick = editTitle;
$("title").addEventListener("blur", () => endTitle(true));
$("title").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") endTitle(true);
  if (e.key === "Escape") endTitle(false);
});
$("history").onchange = (e) => void run(async () => {
  const id = Number(e.target.value);
  await open(id ? await api(`/items/${id}`) : null);
});
$("composer").onsubmit = (e) => { e.preventDefault(); if (!$("ask").disabled) void run(() => send("ask")); };
$("discuss").onclick = () => void run(() => send("discuss"));
$("speed").onchange = () => { state.speed = $("speed").value; void store.set({ speed: state.speed }); $("text").focus(); };
$("stop").onclick = () => void run(async () => open(await api(`/items/${state.item.id}/stop`, { method: "POST" })));
$("text").addEventListener("input", () => { saveDraft(); buttons(); });
$("text").addEventListener("keydown", (e) => {
  // isComposing: Enter that picks a word in a Chinese input method does not send
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); $("composer").requestSubmit(); }
});
/** What was spoken goes where the cursor is, for the owner to look at and send. */
function spoken(text) {
  const box = $("text");
  const before = box.value.slice(0, box.selectionStart);
  const space = lang === "en" && before && !/\s$/.test(before) ? " " : "";
  box.setRangeText(space + text, box.selectionStart, box.selectionEnd, "end");
  box.focus(); saveDraft(); buttons();
}
microphone({ button: $("mic"), cancel: $("unspoken"), lang, api, insert: spoken, fail,
  say: (...parts) => { if (parts[0]) note(...parts); else $("note").hidden = true; } });
$("toThread").onclick = () => { state.filming = false; startView(); };
$("gear").onclick = () => void run(async () => {
  show("settings");
  $("who").textContent = t("已连接 {address}", { address: state.base });
  $("follow").checked = await chrome.permissions.contains(EVERYWHERE);
});
$("back").onclick = () => { fail(null); show("main"); };
$("follow").onchange = () => void run(async () => {
  if ($("follow").checked) await alwaysRead();
  else {
    await chrome.permissions.remove(EVERYWHERE);
    $("follow").checked = await chrome.permissions.contains(EVERYWHERE);
  }
});
$("leave").onclick = () => void run(async () => {
  await api("/me", { method: "DELETE" }).catch((e) => { if (e.status !== 401) throw e; });
  state.token = ""; state.item = null; state.items = [];
  await store.set({ token: "" });
  await session.remove(["itemId", "draft"]);
  connectView();
});

session.onChanged.addListener((changes) => { if (changes.capture?.newValue) void takeCapture(); });
chrome.tabs.onActivated.addListener((t) => { if (t.windowId === state.windowId && state.view === "main") void refreshPage(); });
chrome.tabs.onUpdated.addListener((_id, change, tab) => {
  // a site that changes its page without loading one (YouTube) says so by the address, then the title
  if ((change.status === "complete" || change.url || change.title) && tab.active && tab.windowId === state.windowId && state.view === "main") void refreshPage();
});
window.addEventListener("focus", () => void offerUpdate());
window.addEventListener("focus", () => { if (state.view === "main" && !state.busy) void refreshPage(); });
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") poll(); });

translatePage();
void offerUpdate();
for (const pick of document.querySelectorAll("select.lang")) {
  pick.value = lang;
  // The panel starts again in the other language; the draft and the open conversation are kept.
  pick.onchange = () => void store.set({ lang: pick.value }).then(() => location.reload());
}
state.windowId = (await chrome.windows.getCurrent()).id;
state.base = (await store.get("base")) || DEFAULT_BASE;
state.token = (await store.get("token")) || "";
const speed = await store.get("speed");
if (["auto", "fast", "deep"].includes(speed)) $("speed").value = state.speed = speed;
const own = await store.get("ideas");
if (Array.isArray(own)) state.ideas = own.filter((t) => typeof t === "string");
if (state.token) await start();
else {
  connectView();
  const { pair } = await session.get("pair");
  if (pair) { pairingView(pair); waitForOwner(pair); }
}
