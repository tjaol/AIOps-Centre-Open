// The videos of the page (ADR-244): what the platform's 视频 page knows of them is shown here, and what is understood
// from here is there too. A video is read once, whichever side asked.

import { button, el } from "./dom.js";
import { t } from "./i18n.js";
import { markdown } from "./markdown.js";

const busy = (v) => ["pending", "running", "vision", "summarize"].includes(v?.status);
const clock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

/** The platform says its steps in Chinese, some with a time or a name in them. */
function stage(v) {
  if (v.status === "pending" || !v.stage) return t("排队中");
  const [, words, rest] = /^(\D*?)(\s*[\d（].*)?$/.exec(v.stage) ?? ["", v.stage, ""];
  return t(words) + (rest ?? "").replace(/（.*/, "");
}

/** `captions(url)`: the subtitles of a video that is open in the owner's tab, "" for any other.
 * `changed()`: a video's state is another one, draw again. */
export function films({ api, platform, captions, lang, changed }) {
  const known = new Map();      // address -> the platform's answer, or null when it does not know the video
  const errors = new Map();     // address -> why it could not be started
  const pictures = new Map();   // "ref/file" -> its address in this panel
  const starting = new Set();
  let shown = [];
  let timer = 0;
  let old = false;              // the platform is a version without this

  function set(url, video) {
    const is = JSON.stringify(video);
    if (known.has(url) && JSON.stringify(known.get(url)) === is) return;
    known.set(url, video);
    changed();
  }

  function follow() {
    clearTimeout(timer);
    const open = shown.filter((u) => busy(known.get(u)));
    if (!open.length) return;
    timer = setTimeout(async () => {
      if (document.visibilityState === "visible") {   // else it goes on when the panel is seen again
        await Promise.all(open.map(async (u) => {
          try { set(u, await api(`/videos/${known.get(u).ref}`)); } catch (e) { if (e.status === 404) set(u, null); }
        }));
        follow();
      }
    }, 2500);
  }

  /** The page has these videos: ask what is known of them. Nothing is started. */
  async function look(urls) {
    shown = urls;
    if (urls.length && !old) {
      try {
        const got = await api("/videos/look", { method: "POST", body: { urls } });
        urls.forEach((u, i) => set(u, got[i]));
      } catch (e) { if (e.status === 426) { old = true; changed(); } }
    }
    follow();
  }

  async function start(url, title, again = false) {
    if (starting.has(url)) return;
    starting.add(url); errors.delete(url); changed();
    try {
      const body = { url, title: title.slice(0, 1000), captions: await captions(url), again, lang };
      known.set(url, await api("/videos", { method: "POST", body }));
    } catch (e) { errors.set(url, t(e.message)); }
    starting.delete(url); changed(); follow();
  }

  function frame(v, f) {
    const key = `${v.ref}/${f.file}`;
    const img = el("img", { alt: f.text || clock(f.t), src: pictures.get(key) ?? "" });
    if (!pictures.has(key)) {
      void api(`/videos/${v.ref}/frames/${encodeURIComponent(f.file)}`, { blob: true })
        .then((b) => { pictures.set(key, URL.createObjectURL(b)); img.src = pictures.get(key); }).catch(() => undefined);
    }
    return el("figure", { title: f.text }, img, el("figcaption", {}, el("b", { textContent: clock(f.t) }), f.text && ` ${f.text}`));
  }

  function result(v) {
    return [
      v.summary && el("div", { className: "body" }, markdown(v.summary)),
      v.frames.length > 0 && el("div", { className: "frames" }, ...v.frames.map((f) => frame(v, f))),
      v.overview && el("details", {}, el("summary", { textContent: t("画面里看到的") }), v.overview),
      v.note && el("p", { className: "dim", textContent: v.note })];
  }

  /** `named`: the video's title stands above it already. */
  function card(url, title, named) {
    if (old) return el("div", { className: "film dim", textContent: t("更新平台后，这里可以看懂视频：在电脑上双击「安全重建.cmd」。") });
    const v = known.get(url);
    const again = (label, className) => button(label, () => void start(url, title, true), className);
    const box = el("div", { className: "film" });
    if (v?.title && !named) box.append(el("div", { className: "filmname", textContent: `▶ ${v.title}`, title: v.title }));
    const error = errors.get(url);
    if (error) box.append(el("p", { className: "bad", textContent: error }));
    if (starting.has(url)) box.append(el("span", { className: "wait", textContent: t("正在开始") }));
    else if (busy(v)) {
      box.append(el("div", { className: "wait", textContent: stage(v) }));
      box.append(...(v.summary ? [el("p", { className: "dim", textContent: t("先看这一版：按字幕写的。画面还在看，看完会自动换成完整的。") }), ...result(v)]
        : [el("p", { className: "dim", textContent: t("可以先提问，或者去做别的，看完会留在这里。") })]).filter(Boolean));
    } else if (v?.status === "ready") {
      box.append(...result(v).filter(Boolean), el("div", { className: "row" }, el("a", { href: platform() + v.path, target: "_blank", rel: "noreferrer", textContent: t("在平台的视频页打开 →") }),
        again(t("重新看一遍"), "quiet")));
    } else {
      if (v?.status === "failed") box.append(el("p", { className: "bad", textContent: v.error }));
      box.append(again(v?.status === "failed" ? t("再试一次") : t("▶ 看懂这个视频"), "watch"),
        el("p", { className: "dim", textContent: t("讲什么、想表达什么、你能怎么用，还有关键画面。") }));
    }
    return box;
  }

  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") follow(); });
  return {
    look, card,
    /** The agents can read it, or wait for it. */
    usable: (url) => busy(known.get(url)) || known.get(url)?.status === "ready",
    ready: (url) => known.get(url)?.status === "ready",
    /** One line for the bar over the input box. */
    brief(url) {
      const v = known.get(url);
      if (old) return "";
      return starting.has(url) || busy(v) ? t("▶ 正在看视频…") : v?.status === "ready" ? t("▶ 看视频解析") : t("▶ 看懂视频");
    },
  };
}
