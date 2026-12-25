import { EN } from "./en.js";

// Chinese or English, chosen in the panel (store "lang"). The code keeps its Chinese words; en.js has the English.

export const lang = (await chrome.storage.local.get("lang")).lang === "en" ? "en" : "zh";

/** `text` in `to`, with its {names} filled in. Words without a translation stay as they are. */
export function say(to, text, values = {}) {
  const words = (to === "en" && EN[text]) || text;
  return words.replace(/\{(\w+)\}/g, (all, name) => (name in values ? String(values[name]) : all));
}
export const t = (text, values) => say(lang, text, values);

/** The words written in panel.html. */
export function translatePage() {
  document.documentElement.lang = lang === "en" ? "en" : "zh-CN";
  document.title = t(document.title);
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const node = texts.currentNode, words = node.data.trim();
    if (words) node.data = node.data.replace(words, () => t(words));
  }
  for (const node of document.querySelectorAll("[aria-label], [title]")) {
    for (const name of ["aria-label", "title"]) if (node.hasAttribute(name)) node.setAttribute(name, t(node.getAttribute(name)));
  }
}
