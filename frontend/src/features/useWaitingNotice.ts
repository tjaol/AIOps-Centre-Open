import { useEffect, useRef } from "react";
import { App } from "antd";
import type { Dict } from "../locales/zh";
import { waitTitle, type WaitingItem } from "./useWaiting";
import { noteToast } from "./noteToast";
import { away, systemNote } from "./popup";

/** On the overview only a fresh one pops up: what was already waiting is in its list when the page opens. */
export const FRESH_MS = 60_000;

/** ADR-225: an agent stopped in a chat or a terminal the owner is not looking at: a note on whatever page is
 * open (a click goes there), and a system notification when the owner is not looking at the page (ADR-232). Once per step. */
export function useWaitingNotice(items: WaitingItem[], path: string, navigate: (url: string) => void, t: (k: keyof Dict) => string) {
  const { message } = App.useApp();
  const told = useRef(new Set<string>());
  useEffect(() => {
    for (const w of items) {
      if (told.current.has(w.key)) continue;
      if (path === "/answers") continue;   // on its way to a conversation, perhaps this very one: look again there
      told.current.add(w.key);
      const gone = away();
      if (!gone && (path === w.url || path === "/approvals")) continue;   // its card is on the screen
      if (!gone && path === "/" && Date.now() - Date.parse(w.since) > FRESH_MS) continue;
      const head = t(waitTitle(w.kind));
      const key = `wait-${w.key}`;
      noteToast(message, { key, type: "warning", go: t("missed.go"), testId: "waiting-note", text: `${head}：${w.title.slice(0, 40)}`, open: () => navigate(w.url) });
      if (gone) void systemNote({ title: head, body: w.title.slice(0, 80), tag: key, url: w.url }, navigate);
    }
  }, [items, path]);   // eslint-disable-line react-hooks/exhaustive-deps
}
