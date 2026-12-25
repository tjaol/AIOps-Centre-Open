import "./errors.js";
import { EN } from "./en.js";

// Opens the side panel and hands it the page. The panel does everything else.

const MENU = "aiops-ask";

const ASK = "问 AI Ops Centre", ICON = "问 AI Ops Centre（Alt+Q）";
// Not i18n.js: a service worker may not wait for the store while it loads.
async function inOwnersLanguage() {
  const { lang } = await chrome.storage.local.get("lang");
  const t = (text) => (lang === "en" ? EN[text] : text);
  await chrome.action.setTitle({ title: t(ICON) });
  chrome.contextMenus.update(MENU, { title: t(ASK) }, () => void chrome.runtime.lastError);   // not made yet: made below
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => chrome.contextMenus.create({
    id: MENU, title: ASK, contexts: ["page", "selection", "link", "image", "video"],
  }, () => void inOwnersLanguage()));
});
chrome.runtime.onStartup.addListener(() => void inOwnersLanguage());
chrome.storage.onChanged.addListener((changes, area) => { if (area === "local" && changes.lang) void inOwnersLanguage(); });

// Panels with a recording that would be lost (voice.js). Their messages keep this worker, and so this list, alive.
const speaking = new Set();
chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "speaking") return;
  speaking.add(port);
  port.onMessage.addListener(() => undefined);
  port.onDisconnect.addListener(() => speaking.delete(port));
});

/** The icon, Alt+Q and the right-click menu each give access to this one tab (activeTab). */
async function open(tab, extra = {}) {
  if (!tab?.id) return;
  // Must come first, before anything is awaited: Chrome only opens the panel straight from the click. A panel that is
  // open already does not get the keyboard that way, one that opens does: so it is closed and opened in one go. What
  // it showed and what was typed is kept in the session.
  if (!speaking.size) {
    void chrome.sidePanel.setOptions({ enabled: false });
    void chrome.sidePanel.setOptions({ enabled: true, path: "panel.html" });
  }
  const opened = chrome.sidePanel.open({ windowId: tab.windowId }).catch(() => undefined);
  // What the browser knows without reading the page, so that it is attached at once; the panel then reads it. The
  // browser's own record of the selection also covers PDFs and frames a script cannot read.
  const page = { url: tab.url || "", title: tab.title || "", icon: tab.favIconUrl || "", tabId: tab.id, text: "",
    selection: extra.selection || "", picked: extra.picked || "", images: [], videos: [], links: [], list: false, readable: true };
  await chrome.storage.session.set({ capture: { page, windowId: tab.windowId, at: Date.now() } });
  await opened;
}

chrome.action.onClicked.addListener((tab) => void open(tab));
chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === MENU) void open(tab, { selection: info.selectionText, picked: info.mediaType === "image" ? info.srcUrl : "" });
});
