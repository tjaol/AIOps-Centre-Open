import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Approval } from "../api/types";
import type { AttentionItem } from "../components/Attention";
import type { Dict } from "../locales/zh";
import { APPROVAL_KEYS, STATE_KEYS, type Note } from "./notifier";
import { savedLevel } from "./popup";
import { useWaiting, waitTitle, type WaitingItem } from "./useWaiting";

/** ADR-259: a pop-up the owner did not look at stays at the top of the overview until they open what it is about,
 * put it away, or it is dealt with.
 *
 * What still waits (approvals, chat steps, terminal commands, stopped tasks) is read from the server, so a note that
 * came while no page was open counts too, and one that is settled anywhere goes away by itself. Only "done" notes
 * (an answer is ready, a task was merged) leave nothing behind to read, so those are kept here. Per browser. */

export interface Missed { key: string; kind: Note["kind"]; title: string; body: string; url: string; at: number }
interface Store { from: number; looked: Record<string, number>; done: Missed[] }

export const MISSED_KEY = "aiops.notes";
/** While its pop-up can still be on the screen (3 s grace + 10 s), a note is not "missed" yet. */
export const SHOWN_MS = 13_000;
const DAY = 86_400_000;
const KEEP_DONE = 20, KEEP_LOOKED = 300;

const EMPTY: Store = { from: 0, looked: {}, done: [] };
let raw: string | null = null;
let parsed: Store = EMPTY;
const listeners = new Set<() => void>();

function read(): Store {
  let now: string | null;
  try { now = localStorage.getItem(MISSED_KEY); } catch { return parsed; }   // private mode: this page's memory only
  if (now === raw) return parsed;
  raw = now;
  try {
    const v = JSON.parse(now ?? "{}") as Partial<Store>;
    parsed = { from: Number(v.from) || 0, looked: v.looked && typeof v.looked === "object" ? v.looked : {}, done: Array.isArray(v.done) ? v.done : [] };
  } catch { parsed = EMPTY; }
  return parsed;
}
function write(next: Store) {
  parsed = next;
  try { localStorage.setItem(MISSED_KEY, JSON.stringify(next)); raw = localStorage.getItem(MISSED_KEY); } catch { /* private mode */ }
  listeners.forEach((f) => f());
}
function subscribe(f: () => void) {
  const other = (e: StorageEvent) => { if (e.key === MISSED_KEY || e.key === null) f(); };   // seen in another tab
  listeners.add(f);
  window.addEventListener("storage", other);
  return () => { listeners.delete(f); window.removeEventListener("storage", other); };
}

/** Everything up to `at` that `url` is about has been seen (opened, or put away). */
export function looked(urls: string[], at = Date.now()) {
  const s = read();
  const next = { ...s.looked };
  for (const u of urls) next[u] = Math.max(next[u] ?? 0, at);
  const keep = Object.entries(next).sort((a, b) => b[1] - a[1]).slice(0, KEEP_LOOKED);
  write({ ...s, looked: Object.fromEntries(keep), done: s.done.filter((d) => !(urls.includes(d.url) && d.at <= at)) });
}
/** Keep a "done" note that just popped up. */
export function keepDone(note: Omit<Note, "tag">, at = Date.now()) {
  const s = read();
  const item: Missed = { key: `done:${note.url}`, kind: note.kind, title: note.title, body: note.body, url: note.url, at };
  write({ ...s, done: [item, ...s.done.filter((d) => d.key !== item.key)].slice(0, KEEP_DONE) });
}

/** The address as the notes write it: the inbox with one card in focus is about that card only. */
export const placeOf = (path: string, search: string) => {
  const focus = path === "/approvals" ? new URLSearchParams(search).get("focus") : null;
  return focus ? `/approvals?focus=${focus}` : path;
};

/** The page in front of the owner is seen: when it opens, when they come back to it and until they leave it. */
export function useLooked(path: string, search: string) {
  useEffect(() => {
    const url = placeOf(path, search);
    const here = () => looked([url]);
    const back = () => { if (document.visibilityState === "visible" && document.hasFocus()) here(); };
    back();
    window.addEventListener("focus", back);
    window.addEventListener("blur", here);
    document.addEventListener("visibilitychange", back);
    return () => {
      back();
      window.removeEventListener("focus", back);
      window.removeEventListener("blur", here);
      document.removeEventListener("visibilitychange", back);
    };
  }, [path, search]);
}

type Tr = (k: keyof Dict) => string;
interface Sources { approvals: Approval[]; waiting: WaitingItem[]; attention: AttentionItem[] }

/** Every note that is still open, seen or not. */
export function openNotes({ approvals, waiting, attention }: Sources, t: Tr): Missed[] {
  const out: Missed[] = [];
  for (const a of approvals) {
    if (a.delegated) continue;   // an agent is deciding it: no pop-up either (ADR-131)
    out.push({ key: `approval:${a.id}`, kind: "approval", title: t(APPROVAL_KEYS[a.category] ?? "notify.approval.other"),
               body: `#${a.task_id} ${a.task_title ?? ""}`.trim(), url: `/approvals?focus=${a.id}`, at: Date.parse(a.created_at) });
  }
  for (const w of waiting) {
    out.push({ key: `wait:${w.key}`, kind: "approval", title: t(waitTitle(w.kind)), body: w.title, url: w.url, at: Date.parse(w.since) });
  }
  const asked = new Set(approvals.map((a) => a.task_id));
  for (const i of attention) {
    const state = i.kind === "task_failed" ? "failed" : i.kind === "task_blocked" ? "blocked" : null;
    // A task blocked by its own open approval is one note, the approval's.
    if (!state || !i.task_id || asked.has(i.task_id)) continue;
    const why = typeof i.headline === "string" && i.headline ? ` — ${i.headline}` : "";
    out.push({ key: `task:${i.task_id}`, kind: "problem", title: t(STATE_KEYS[state][1]), body: `#${i.task_id} ${String(i.title ?? "")}${why}`,
               url: `/tasks/${i.task_id}`, at: Date.parse(String(i.stopped_at ?? i.since ?? "")) });
  }
  return out;
}

export function unseen(notes: Missed[], s: Store): Missed[] {
  const seenAt = (m: Missed) => Math.max(s.looked[m.url] ?? 0, m.kind === "approval" ? s.looked["/approvals"] ?? 0 : 0);
  return notes.filter((m) => m.at > seenAt(m) && (m.kind !== "problem" || m.at > s.from)).sort((a, b) => b.at - a.at);
}

export function useMissed(t: Tr): { items: Missed[]; close: (items: Missed[]) => void } {
  const store = useSyncExternalStore(subscribe, read);
  const { approvals, items: waiting } = useWaiting();
  const { data } = useQuery({ queryKey: ["attention"], queryFn: () => api<{ items: AttentionItem[] }>("/attention"), refetchInterval: 30_000 });
  // The first time, tasks that stopped long ago are not news.
  useEffect(() => { const s = read(); if (!s.from) write({ ...s, from: Date.now() - DAY }); }, []);
  const [now, setNow] = useState(() => Date.now());
  const level = savedLevel();
  const attention = Array.isArray(data?.items) ? data.items : undefined;
  const all = useMemo(() => (level === "off" || !store.from ? [] : unseen([...openNotes({ approvals, waiting, attention: attention ?? [] }, t), ...store.done], store)),
    [level, store, approvals, waiting, attention, t]);
  // `now` moves only when the next note is due: an idle page has no timer (ADR-254).
  const soon = Math.min(...all.map((m) => m.at + SHOWN_MS).filter((at) => at > now));
  useEffect(() => {
    if (!Number.isFinite(soon)) return;
    const id = setTimeout(() => setNow(Date.now()), Math.max(0, soon - Date.now()) + 50);
    return () => clearTimeout(id);
  }, [soon, now]);
  return {
    items: all.filter((m) => m.at + SHOWN_MS <= now),
    close: (items) => looked(items.map((m) => m.url), Math.max(Date.now(), ...items.map((m) => m.at))),
  };
}
