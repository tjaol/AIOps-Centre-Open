/** System pop-ups, for everything that shows one (ADR-232): task events, chats and terminals. */

export type Level = "off" | "attention" | "all";
export const NOTIFY_KEY = "aiops.notify";

/** Never chosen = "when I'm needed". It used to be "off", so a new browser stayed silent without saying so. */
export function savedLevel(): Level {
  try {
    const v = localStorage.getItem(NOTIFY_KEY);
    return v === "off" || v === "all" ? v : "attention";
  } catch { return "attention"; }
}

export const popupSupported = () => typeof window !== "undefined" && "Notification" in window;

/** Not looking at the page. A window behind another one, or on a second screen, still counts as "visible" for
 * the browser, so visibilityState alone missed the owner working in another program. */
export const away = () => document.visibilityState === "hidden" || !document.hasFocus();

export interface Popup { title: string; body: string; url: string; tag: string }

/** Show a system notification; true when the browser took it. */
export async function systemNote(note: Popup, open: (url: string) => void): Promise<boolean> {
  if (savedLevel() === "off" || !popupSupported() || Notification.permission !== "granted") return false;
  // renotify: without it a note whose tag is still in the notification centre is swapped there silently.
  const options = { body: note.body, tag: note.tag, renotify: true, icon: "/icon-192.png" } as NotificationOptions;
  try {
    const n = new Notification(note.title, options);
    n.onclick = () => { window.focus(); open(note.url); n.close(); };
    return true;
  } catch {   // Android only allows notifications from the service worker (sw.js opens data.path on a tap)
    try {
      const reg = await navigator.serviceWorker?.getRegistration("/");
      if (!reg) return false;
      await reg.showNotification(note.title, { ...options, data: { path: note.url } });
      return true;
    } catch { return false; }
  }
}
