// Reading the web page the owner is on.

export const MAX_TEXT = 30_000;       // the platform keeps 20,000 and says when it cut
export const MAX_SELECTION = 6_000;
const MAX_LINKS = 100;

/** Runs inside the page (chrome.scripting): must not use anything from outside this function. */
function read(maxText, maxSelection, maxLinks) {
  const visible = (el) => (el ? el.innerText || "" : "");
  const tidy = (s) => s.replace(/[ \t\u00a0]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  // The article when the page marks one, otherwise the whole page. Pages with many <article>s are lists.
  const articles = document.querySelectorAll("article");
  const main = [articles.length === 1 ? articles[0] : null, document.querySelector("main, [role=main]")]
    .map((el) => tidy(visible(el))).find((t) => t.length > 400);
  const fix = (s) => (s.toWellFormed ? s.toWellFormed() : s);   // a cut emoji is not valid text

  // The pictures that carry something: large enough to be content, largest first, in the order of the page.
  // YouTube's <main> is mostly other videos: take the title, the channel and the description.
  const film = location.pathname === "/watch" && /(^|\.)youtube\.com$/.test(location.hostname)
    ? tidy(visible(document.querySelector("ytd-watch-metadata"))) : "";
  const area = articles.length === 1 ? articles[0] : document.querySelector("main, [role=main]");
  const large = (root) => [...root.querySelectorAll("img")].map((img) => ({ img, r: img.getBoundingClientRect() }))
    .filter(({ img, r }) => r.width >= 200 && r.height >= 120 && /^(https?|data|blob):/.test(img.currentSrc || img.src)
      && !img.closest("nav, header, footer, aside"));
  let pictures = area ? large(area) : [];
  if (!pictures.length) pictures = large(document.body);
  const seen = new Set();
  pictures = pictures.filter(({ img }) => { const s = img.currentSrc || img.src; return !seen.has(s) && seen.add(s); });
  const kept = new Set([...pictures].sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height).slice(0, 4));

  // Videos: players of the known sites put into the page, and the page's own player.
  const videos = [];
  const add = (url, site) => { if (videos.length < 3 && !videos.some((v) => v.url === url)) videos.push({ url, site }); };
  for (const f of document.querySelectorAll("iframe[src], iframe[data-src]")) {
    let u;
    try { u = new URL(f.src || f.dataset.src, location.href); } catch { continue; }
    let m;
    if (/(^|\.)youtube(-nocookie)?\.com$/.test(u.hostname) && (m = u.pathname.match(/^\/embed\/([\w-]{11})/))) add(`https://www.youtube.com/watch?v=${m[1]}`, "YouTube");
    else if (u.hostname === "player.bilibili.com" && (m = u.search.match(/[?&]bvid=(BV\w{10})/i))) add(`https://www.bilibili.com/video/${m[1]}`, "B 站");
    else if (u.hostname === "player.vimeo.com" && (m = u.pathname.match(/^\/video\/(\d+)/))) add(`https://vimeo.com/${m[1]}`, "Vimeo");
  }
  for (const v of document.querySelectorAll("video")) {
    const r = v.getBoundingClientRect();
    if (r.width < 240 || r.height < 130) continue;
    const src = v.currentSrc || v.src || v.querySelector("source")?.src || "";
    // A player that streams (blob:) has no address of its own: the platform tries the page's.
    add(/^https?:/.test(src) ? src : location.href, "");
  }
  // What the page links to, for the answers to link too. A thumbnail and its title often share an address: the longer
  // words win. `list`: a home page, a feed, search results; there the screen says more than single pictures.
  const links = new Map();
  for (const a of (film ? document : area || document.body).querySelectorAll("a[href]")) {
    if (links.size >= maxLinks * 2 || !/^https?:$/.test(a.protocol) || a.closest("nav, header, footer")) continue;
    const r = a.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    const u = new URL(a.href);
    if (u.origin + u.pathname + u.search === location.origin + location.pathname + location.search) continue;
    u.hash = "";
    if (/(^|\.)youtube\.com$/.test(u.hostname)) for (const k of ["pp", "si", "start_radio"]) u.searchParams.delete(k);
    const words = (a.innerText || a.getAttribute("aria-label") || a.title || "").replace(/\s+/g, " ").trim().slice(0, 200);
    if (words.length < 4 || !/\p{L}{2}/u.test(words)) continue;   // "12:34", "1.2K", icons
    if ((links.get(u.href) || "").length < words.length) links.set(u.href, words);
  }
  const titled = [...links].filter(([, w]) => w.length >= 10);
  const list = !film && articles.length !== 1 && titled.length >= 8 && titled.reduce((n, [, w]) => n + w.length, 0) * 5 > (main || visible(document.body)).length;
  return {
    links: (titled.length > maxLinks ? titled : [...links]).slice(0, maxLinks).map(([url, title]) => ({ title: fix(title), url })), list,
    icon: document.querySelector("link[rel~=icon]")?.href || "",
    images: pictures.filter((p) => kept.has(p)).map(({ img }) => ({ src: img.currentSrc || img.src, alt: fix((img.alt || img.title || "").slice(0, 200)) })),
    videos,
    url: location.href,
    title: fix(document.title || ""),
    selection: fix(String(window.getSelection() || "").trim().slice(0, maxSelection)),
    text: fix((film || main || tidy(visible(document.body))).slice(0, maxText)),
  };
}

/** Every field a page has. What hands one over may be another version of this extension: after a git pull the panel
 * is the new one, while the worker (background.js) stays the old one until the extension is reloaded. */
export function whole(page) {
  const blank = { url: "", title: "", icon: "", selection: "", picked: "", text: "", images: [], videos: [], links: [], list: false, readable: false };
  const right = (k) => (Array.isArray(blank[k]) ? Array.isArray(page[k]) : typeof page[k] === typeof blank[k]);
  return { ...blank, ...Object.fromEntries(Object.entries(page).filter(([k]) => !(k in blank) || right(k))) };
}

/** The page in a tab, or only what the browser tells about it when it may not be read (settings pages, the web
 * store, a tab the owner has not clicked the icon on). `readable` says which of the two it is. */
export async function readTab(tab) {
  const known = whole({ url: tab.url, title: tab.title, icon: tab.favIconUrl, tabId: tab.id });
  try {
    const [r] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: read, args: [MAX_TEXT, MAX_SELECTION, MAX_LINKS] });
    return r?.result ? { ...known, ...r.result, icon: known.icon || r.result.icon, readable: true } : { ...known, readable: false };
  } catch {
    return { ...known, readable: false };
  }
}

export const isVideo = (url) =>
  /^https?:\/\/((www|m)\.)?(youtube\.com\/(watch|shorts)|youtu\.be\/|bilibili\.com\/video\/|douyin\.com\/video\/)/.test(url || "");

// ------------------------------------------------------------------ the captions of a YouTube video

export const hasCaptions = (url) => /^https:\/\/www\.youtube\.com\/watch\?/.test(url || "");
export const MAX_CAPTIONS = 60_000;   // what the platform keeps; one character more tells it that it was cut

/** Runs inside the page: opens YouTube's own transcript, as the owner would, reads it and closes it again. "" when
 * the video has none. Must not use anything from outside this function. */
async function transcript(max) {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const LINES = "transcript-segment-view-model, ytd-transcript-segment-renderer";   // the new and the older page
  const video = new URLSearchParams(location.search).get("v");
  // Going from one video to the next, YouTube changes the address first and the page a few seconds later.
  const current = () => new URLSearchParams(location.search).get("v") === video
    && document.querySelector("ytd-watch-flexy")?.getAttribute("video-id") === video;
  const lines = () => [...document.querySelectorAll(LINES)].map((n) => {
    const time = n.textContent.match(/\d{1,2}(:\d\d){1,2}/)?.[0] || "";
    const words = (n.querySelector("[role=text], .segment-text")?.textContent || "").replace(/\s+/g, " ").trim();
    return words && `[${time}] ${words}`;
  }).filter(Boolean).join("\n");
  const until = async (test, ms) => {
    for (let t = 0; t < ms; t += 200) { const got = test(); if (got) return got; await wait(200); }
    return test();
  };
  const panel = () => document.querySelector(LINES)?.closest("ytd-engagement-panel-section-list-renderer")
    || document.querySelector('ytd-engagement-panel-section-list-renderer[target-id*="transcript"][visibility$="EXPANDED"]');
  const shown = () => /EXPANDED/.test(panel()?.getAttribute("visibility") || "");

  if (!(await until(current, 8000))) return "";
  const wasOpen = shown() && Boolean(lines());
  const ready = () => shown() && lines();
  if (!wasOpen) {
    const button = () => document.querySelector("ytd-video-description-transcript-section-renderer button");
    if (!(await until(button, 8000))) return "";   // drawn late on a slow page; a video without captions has none
    // Usually there in half a second; seen on the real page: nothing for 9 seconds, and a second click brought it.
    for (let i = 0; i < 2 && !ready(); i++) { button()?.click(); await until(ready, 6000); }
  }
  let text = "";
  if (ready()) {
    // Complete, and not the previous video's: the same twice.
    for (let i = 0; i < 10; i++) { const now = lines(); if (now && now === text) break; text = now; await wait(400); }
  }
  if (!wasOpen) panel()?.querySelector("#visibility-button button")?.click();
  if (!current()) return "";
  return (text.toWellFormed ? text.toWellFormed() : text).slice(0, max);
}

/** What is said in the YouTube video in `tab`, "[m:ss] words" per line; "" when it cannot be read. */
export async function captions(tab) {
  try {
    const [r] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: transcript, args: [MAX_CAPTIONS + 1] });
    return r?.result || "";
  } catch {
    return "";
  }
}

// ------------------------------------------------------------------ pictures

const MAX_SIDE = 1600;   // what the agents' models look at; more only costs time

/** Runs inside the page: the picture as a JPEG data URL, or where it is on the screen when the site does not let a
 * script read it. Must not use anything from outside this function. */
async function grab(src, maxSide) {
  const jpeg = (source, w, h) => {
    const k = Math.min(1, maxSide / Math.max(w, h));
    const c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(w * k)); c.height = Math.max(1, Math.round(h * k));
    const g = c.getContext("2d");
    g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height);   // a transparent picture is not black
    g.drawImage(source, 0, 0, c.width, c.height);
    return c.toDataURL("image/jpeg", 0.85);
  };
  const img = [...document.images].find((i) => (i.currentSrc || i.src) === src);
  if (img?.naturalWidth) { try { return { data: jpeg(img, img.naturalWidth, img.naturalHeight) }; } catch { /* another site's */ } }
  try {
    const r = await fetch(src, { signal: AbortSignal.timeout(8000) });
    const b = r.ok && await createImageBitmap(await r.blob());
    if (b) return { data: jpeg(b, b.width, b.height) };
  } catch { /* not allowed */ }
  const r = img?.getBoundingClientRect();
  const inside = r && r.width > 40 && r.height > 40 && r.top >= 0 && r.left >= 0 && r.bottom <= innerHeight && r.right <= innerWidth;
  return { box: inside ? { x: r.left, y: r.top, w: r.width, h: r.height, of: innerWidth } : null };
}

/** A JPEG of `blob` (or of `box` in it, in page pixels). */
export async function jpeg(blob, box = null) {
  const b = await createImageBitmap(blob);
  const k = box ? b.width / box.of : 1;
  const [x, y, w, h] = box ? [box.x * k, box.y * k, box.w * k, box.h * k] : [0, 0, b.width, b.height];
  const s = Math.min(1, MAX_SIDE / Math.max(w, h));
  const c = new OffscreenCanvas(Math.max(1, Math.round(w * s)), Math.max(1, Math.round(h * s)));
  const g = c.getContext("2d");
  g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height);
  g.drawImage(b, x, y, w, h, 0, 0, c.width, c.height);
  return c.convertToBlob({ type: "image/jpeg", quality: 0.85 });
}

const blobOf = async (dataUrl) => (await fetch(dataUrl)).blob();

/** What the owner sees in that window now. Needs the icon, Alt+Q or the menu to have been used on the tab. */
export async function screen(windowId, box = null) {
  return jpeg(await blobOf(await chrome.tabs.captureVisibleTab(windowId, { format: "png" })), box);
}

/** One picture of the page in `tab`; null when the site does not hand it out and it is not in view. */
export async function picture(tab, src) {
  let got = {};
  try {
    const [r] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: grab, args: [src, MAX_SIDE] });
    got = r?.result || {};
  } catch { /* the page may not be read */ }
  if (got.data) return blobOf(got.data);
  // With "总是自动读" the extension itself may fetch from any site.
  try {
    const r = await fetch(src, { signal: AbortSignal.timeout(8000) });
    if (r.ok) return await jpeg(await r.blob());
  } catch { /* not allowed either */ }
  if (got.box && tab.active) { try { return await screen(tab.windowId, got.box); } catch { /* no access to the screen */ } }
  return null;
}
