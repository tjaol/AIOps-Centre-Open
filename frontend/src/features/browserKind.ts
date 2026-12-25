/** Which steps the notification guide shows (ADR-248). The buttons differ per browser and system. */
export type BrowserKind = "chrome" | "edge" | "firefox" | "safari" | "android" | "ios";

export function browserKind(ua: string = navigator.userAgent): BrowserKind {
  if (/iPhone|iPad/.test(ua)) return "ios";
  if (/Android/.test(ua)) return "android";
  if (/Edg\//.test(ua)) return "edge";
  if (/Firefox\//.test(ua)) return "firefox";
  return /Chrome\//.test(ua) ? "chrome" : /Safari\//.test(ua) ? "safari" : "chrome";
}

export const systemKind = (ua: string = navigator.userAgent): "windows" | "mac" | "other" =>
  /Windows/.test(ua) ? "windows" : /Mac OS X/.test(ua) && !/iPhone|iPad/.test(ua) ? "mac" : "other";

/** Installed as an app: its own window, with no address bar to click. */
export const appWindow = () => ["standalone", "minimal-ui", "window-controls-overlay"].some((m) => window.matchMedia(`(display-mode: ${m})`).matches);

/** The browser's own settings page for this site. A web page may not open it, so it is copied and pasted. */
export const siteSettingsUrl = (kind: BrowserKind, origin: string = window.location.origin) =>
  `${kind === "edge" ? "edge" : "chrome"}://settings/content/siteDetails?site=${encodeURIComponent(origin)}`;
