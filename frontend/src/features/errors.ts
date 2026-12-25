import { ApiError, getToken } from "../api/client";

/** ADR-253: what breaks in a page is sent to the platform, which counts it and gets it fixed. Only the error, where in
 *  our code it happened and which page it was: no words the owner typed, no addresses. */

const PER_ERROR = 2;     // from one page: enough to be seen as "it happens again"
const PER_PAGE = 10;
const sent = new Map<string, number>();

/** The file this page was started from; its name changes with every build. */
export function build(doc: Document = document): string {
  const src = doc.querySelector<HTMLScriptElement>('script[type="module"][src*="/assets/"]')?.src ?? "";
  return /([^/]+)\.js/.exec(src)?.[1] ?? "";
}

/** Whether the platform was updated since this page was opened. */
export async function isStale(): Promise<boolean> {
  const mine = build();
  if (!mine) return false;   // not a built page (development, tests)
  try {
    const res = await fetch("/", { cache: "no-store" });
    const html = res.ok ? await res.text() : "";
    return html.includes("/assets/") && !html.includes(mine);
  } catch { return false; }
}

const pageName = () => window.location.pathname.replace(/\/share\/.*/, "/share").replace(/\d+/g, ":n");

export async function reportError(error: unknown, components = ""): Promise<void> {
  // The api's own errors are shown to the owner where they happen, and counted by the api when they are its fault.
  if (!(error instanceof Error) || error instanceof ApiError || !getToken()) return;
  const name = error.name || "Error";
  const message = `${name}: ${error.message}`;
  const total = [...sent.values()].reduce((a, b) => a + b, 0);
  const before = sent.get(message) ?? 0;
  if (before >= PER_ERROR || total >= PER_PAGE) return;
  sent.set(message, before + 1);
  try {
    const stale = await isStale();
    await fetch("/api/v1/client-errors", {
      method: "POST", keepalive: true,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${getToken()}` },
      body: JSON.stringify({ version: build(), stale, errors: [{ message: message.slice(0, 2000), page: pageName().slice(0, 200),
        stack: (error.stack ?? "").slice(0, 8000), components: components.slice(0, 4000) }] }),
    });
  } catch { /* the platform is away: nothing to be done from here */ }
}

export function watchErrors(): void {
  window.addEventListener("error", (e) => void reportError(e.error));
  window.addEventListener("unhandledrejection", (e) => void reportError(e.reason));
}
