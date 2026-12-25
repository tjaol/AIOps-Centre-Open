// ADR-253: what breaks in the extension goes to the owner's own platform, which counts it and gets it fixed. Before,
// it was only on the browser's Errors page, where nobody looks. Only the error, where in the extension it happened and
// the version: no address, no question, nothing of the page. Not connected (or the platform is away): kept, sent later.
//
// Imports nothing: it has to work when another file of the extension is the broken one, and in the service worker,
// which may not wait for the store while it loads (as i18n.js does).

const MAX_KEPT = 20, PER_ERROR = 2, PER_PAGE = 10;
const store = chrome.storage.local;
const sent = new Map();
let total = 0;

async function send() {
  const { base, token, errors: kept } = await store.get(["base", "token", "errors"]);
  if (!kept?.length || !base || !token) return;
  const version = kept[0].version;   // what an older version left is not this one's
  const batch = kept.filter((e) => e.version === version).slice(0, 10);
  const res = await fetch(`${base}/api/v1/ext/errors`, {
    method: "POST", credentials: "omit", headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ version, errors: batch.map(({ message, stack, page }) => ({ message, stack, page })) }),
  });
  if (!res.ok) return;
  const { errors: now } = await store.get("errors");
  const left = (now || []).filter((e) => !batch.some((b) => b.id === e.id));
  await store.set({ errors: left });
  if (left.length) await send();
}

/** A page of the extension runs the files on the disk, which after a git pull are newer than the extension the browser
 * has loaded; the worker is still the loaded one. The version is that of the code that broke. */
async function whatRuns() {
  const loaded = chrome.runtime.getManifest().version;
  if (!self.document) return { version: loaded, page: "" };
  const files = await fetch(chrome.runtime.getURL("manifest.json"), { cache: "no-store" }).then((r) => r.json()).catch(() => null);
  const version = files?.version || loaded;
  return { version, page: version === loaded ? "" : `, with the worker of ${loaded}` };
}

async function report(error) {
  if (!(error instanceof Error) || "status" in error) return;   // the platform's answers (ApiError) are shown in the panel
  const message = `${error.name}: ${error.message}`.slice(0, 2000);
  if ((sent.get(message) || 0) >= PER_ERROR || total >= PER_PAGE) return;
  sent.set(message, (sent.get(message) || 0) + 1);
  total += 1;
  try {
    const { version, page } = await whatRuns();
    const one = { id: crypto.randomUUID(), message, stack: String(error.stack || "").slice(0, 8000),
      page: self.location.pathname.slice(1, 100) + page, version };
    const { errors: kept } = await store.get("errors");
    await store.set({ errors: [...(kept || []), one].slice(-MAX_KEPT) });
    await send();
  } catch { /* the platform is away: sent when the extension is opened next */ }
}

self.addEventListener("error", (e) => void report(e.error));
self.addEventListener("unhandledrejection", (e) => void report(e.reason));
void send().catch(() => undefined);
