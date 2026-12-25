import { t } from "./i18n.js";

// The microphone button: press, speak, press again, and the words are in the input box. The sound goes to the
// owner's own platform and nowhere else; the speech model is fetched there at the first press, while they speak.

const MAX_SECONDS = 5 * 60;
const wait = (ms) => new Promise((ok) => setTimeout(ok, ms));

/** `api` calls the platform, `insert(text)` puts the words where they belong, `say(...parts)` / `say()` shows or
 * clears one line, `fail(error)` shows an error. */
export function microphone({ button, cancel, lang, api, insert, say, fail }) {
  let state = "idle", recorder = null, clock = 0, asking = false, kept = null;

  function draw(seconds = 0) {
    button.classList.toggle("on", state === "listening");
    button.disabled = state === "starting" || state === "writing";
    button.textContent = state === "listening" ? `■ ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}` : state === "writing" ? "…" : "🎤";
    button.title = state === "listening" ? t("说完了，变成文字") : t("语音输入");
    button.ariaLabel = button.title;
    cancel.hidden = state !== "listening";
    hold(state !== "idle" || kept);
  }

  // While something was said and is not written down yet, a click on a page must not open the panel anew.
  let port = null, beat = 0;
  function hold(on) {
    if (Boolean(on) === Boolean(port)) return;
    clearInterval(beat);
    if (!on) { port.disconnect(); port = null; return; }
    port = chrome.runtime.connect({ name: "speaking" });
    port.onDisconnect.addListener(() => {
      void chrome.runtime.lastError;   // the worker is an older version that does not listen (page.js whole())
      clearInterval(beat); port = null;
    });
    beat = setInterval(() => port?.postMessage(1), 20_000);   // a worker nobody talks to is stopped after 30 s
  }

  /** The model on the platform, downloaded when it is the first time. Resolves when it can listen. */
  async function ready() {
    let got = await api("/voice", { method: "POST", body: { lang } });
    while (got.state === "preparing") {
      if (state !== "listening" && state !== "writing") return;   // cancelled: it goes on by itself
      if (got.done < got.total) {
        const n = { done: Math.floor(got.done / 1e6), total: Math.round(got.total / 1e6) };
        say(state === "listening" ? t("第一次用，正在下载语音模型 {done}/{total} MB。你可以先说。", n) : t("第一次用，正在下载语音模型 {done}/{total} MB。下完就出文字。", n));
      } else say(state === "writing" ? t("正在变成文字…") : "");
      await wait(700);
      got = await api("/voice");
    }
    say(state === "writing" ? t("正在变成文字…") : "");
    if (got.state !== "ready") throw new Error(got.error || t("语音模型没能启动，再点一次话筒试试。"));
  }

  async function listen() {
    const allowed = asking || (await navigator.permissions.query({ name: "microphone" })).state === "granted";
    asking = false; kept = null;
    state = "starting"; draw(); say(""); fail(null);
    let stream;
    try {
      if (!allowed) throw new DOMException("not asked yet", "NotAllowedError");
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    } catch (e) {
      state = "idle"; draw();
      if (e.name !== "NotAllowedError") return fail(new Error(e.name === "NotFoundError" ? t("没找到话筒：插上再点一次。") : t("话筒打不开：可能别的程序正占着它。")));
      asking = true;
      await chrome.windows.create({ url: "mic.html", type: "popup", width: 460, height: 340 });
      return;
    }
    const sound = [];
    recorder = new MediaRecorder(stream, { mimeType: "audio/webm;codecs=opus", audioBitsPerSecond: 48_000 });
    recorder.ondataavailable = (e) => sound.push(e.data);
    recorder.onstop = () => {
      clearInterval(clock);
      for (const track of stream.getTracks()) track.stop();
      recorder = null;
      if (state !== "listening") { draw(); say(""); return; }   // cancelled
      kept = new Blob(sound, { type: "audio/webm" });
      void write();
    };
    recorder.start();
    state = "listening";
    const began = Date.now();
    draw();
    clock = setInterval(() => {
      const seconds = Math.floor((Date.now() - began) / 1000);
      if (seconds >= MAX_SECONDS) stop(); else draw(seconds);
    }, 250);
    prepared = ready();
    prepared.catch(() => undefined);   // said when the words are wanted
  }

  let prepared = Promise.resolve();
  async function write() {
    state = "writing"; draw(); say(t("正在变成文字…"));
    try {
      await prepared;
      const body = new FormData();
      body.append("file", kept, "voice.webm");
      body.append("lang", lang);
      const { text } = await api("/voice/text", { method: "POST", body, wait: 180 });
      say(""); kept = null;
      insert(text);
    } catch (e) {
      say(""); fail(e);
      // what was said is not lost to a cut download or a platform that was away
      if (kept && e.status !== 400) say(t("录音还在。"), Object.assign(document.createElement("button"), { type: "button", textContent: t("再试一次"), onclick: () => { fail(null); state = "writing"; prepared = ready(); void write(); } }));
    } finally { state = "idle"; draw(); }
  }

  const stop = () => recorder?.stop();
  function drop() { if (state === "listening") { state = "idle"; stop(); } }

  button.onclick = () => { if (state === "listening") stop(); else if (state === "idle") void listen().catch((e) => { state = "idle"; draw(); fail(e); }); };
  cancel.onclick = drop;
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") drop(); });
  chrome.storage.session.onChanged.addListener((changes) => { if (changes.mic?.newValue && asking) void listen(); });
  draw();
}
