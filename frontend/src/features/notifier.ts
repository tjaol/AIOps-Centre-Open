import { createElement, useEffect, useRef, useState } from "react";
import { App } from "antd";
import type { TaskEvent } from "../api/types";
import type { Dict } from "../locales/zh";
import { keepDone } from "./missed";
import { noteToast } from "./noteToast";
import { away, NOTIFY_KEY, popupSupported, savedLevel, systemNote, type Level } from "./popup";

/** Desktop notifications in the browser (ADR-068). Same rules as the server's webhook push
 * (backend/app/services/notify.py): only events that need the human, plus "task merged". */

export interface Note { kind: "approval" | "problem" | "done"; title: string; body: string; url: string; tag: string }

type Tr = (key: keyof Dict) => string;
type K = keyof Dict;

export const APPROVAL_KEYS: Record<string, K> = {
  tool: "notify.approval.tool", final: "notify.approval.final", plan: "notify.approval.plan",
  breakdown: "notify.approval.breakdown", escalation: "notify.approval.escalation",
};
export const STATE_KEYS: Record<string, [Note["kind"], K]> = {
  failed: ["problem", "notify.failed"], blocked: ["problem", "notify.blocked"], completed: ["done", "notify.completed"],
};

/** An approval that waits for the owner: a new one, or one the delegate agent / the platform could not decide. */
const ASKS = new Set(["approval.requested", "approval.delegate_skipped", "approval.auto_approve_failed"]);

/** The approval this event settles or hands to an agent, so the owner need not hear about it (ADR-131, ADR-134). */
export function settledApproval(ev: TaskEvent): number | null {
  const id = ev.payload?.approval_id;
  return ev.event_type.startsWith("approval.") && !ASKS.has(ev.event_type) && typeof id === "number" ? id : null;
}

/** A block the platform clears by itself (waiting for a usage limit, ADR-077 / ADR-093): no notification. */
export const selfHandled = (reason: string) =>
  reason.startsWith("provider_limit") || (reason.startsWith("usage_limit") && !reason.startsWith("usage_limit: task #"));

/** The notification for one event, or null when the event does not need the human. */
export function describeEvent(ev: TaskEvent, t: Tr, taskTitle?: string): Note | null {
  const p = ev.payload ?? {};
  let kind: Note["kind"] | null = null;
  let title = "";
  let detail = "";
  if (ASKS.has(ev.event_type)) {
    kind = "approval";
    title = t(APPROVAL_KEYS[String(p.category)] ?? "notify.approval.other");
    detail = t("notify.openApprovals");
  } else if (ev.event_type === "task.escalated") {
    kind = "approval";
    title = t("notify.approval.escalation");
    detail = String(p.reason ?? "");
  } else if (ev.event_type === "task.state_changed" && String(p.to) in STATE_KEYS
             && !(p.to === "blocked" && selfHandled(String(p.reason ?? "")))) {
    const [k, key] = STATE_KEYS[String(p.to)];
    kind = k;
    title = t(key);
    detail = String(p.reason ?? "");
  }
  if (!kind) return null;
  // The exact place: the approval's own card, also for reviews that ran out of rounds (ADR-259).
  const url = kind === "approval" && (ev.event_type !== "task.escalated" || p.approval_id) ? `/approvals${p.approval_id ? `?focus=${p.approval_id}` : ""}` : `/tasks/${ev.task_id}`;
  const head = `#${ev.task_id}${taskTitle ? ` ${taskTitle}` : ""}`;
  return {
    kind, title, body: detail ? `${head}\n${detail.slice(0, 200)}` : head,
    url,
    // The same tag as the server's push (webpush.tag_of), so a browser that gets both keeps one entry.
    tag: `${ASKS.has(ev.event_type) ? "approval.requested" : ev.event_type}:${url}`,
  };
}

/** "(3) AI Ops Centre": how many notes arrived while the tab was in the background. */
export function badgeTitle(base: string, unread: number): string {
  return unread > 0 ? `(${unread > 99 ? "99+" : unread}) ${base}` : base;
}

/** Whether this note should pop up at the chosen level ("attention" skips "task merged"). */
export function wanted(level: Level, note: Note): boolean {
  return level === "all" || (level === "attention" && note.kind !== "done");
}

/** How long "task failed" waits for an automatic retry (ADR-072), and an approval for the platform or an agent
 * to decide it (both are written right after the request), before it shows. */
export const GRACE_MS = 3000;

/** Notification settings plus the handler to feed every live event into. The tab title counts unread
 * notes while the page is hidden, whatever the level, so a glance at the tab bar is enough. */
export function useNotifier(t: Tr, titleOf: (taskId: number) => string | undefined, navigate: (url: string) => void) {
  const { message } = App.useApp();
  const [level, setLevelState] = useState<Level>(savedLevel);
  const readPermission = () => (popupSupported() ? Notification.permission : "unsupported" as const);
  const [permission, setPermission] = useState<NotificationPermission | "unsupported">(readPermission);
  const unread = useRef(0);
  const base = useRef(typeof document !== "undefined" ? document.title : "");

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") { unread.current = 0; document.title = base.current; }
      setPermission(readPermission());   // it may have been changed in the browser's own settings
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onVisible);
    // ADR-248: the browser says so the moment its own switch is moved, also while this page is in front.
    let status: PermissionStatus | undefined, gone = false;
    const onChange = () => setPermission(readPermission());
    navigator.permissions?.query({ name: "notifications" }).then((s) => { if (!gone) { status = s; s.addEventListener("change", onChange); } }).catch(() => undefined);
    return () => { gone = true; status?.removeEventListener("change", onChange); document.removeEventListener("visibilitychange", onVisible); window.removeEventListener("focus", onVisible); };
  }, []);

  /** Choosing a level asks the browser when needed and shows a test pop-up, or says why there is none. */
  const setLevel = async (next: Level) => {
    try { localStorage.setItem(NOTIFY_KEY, next); } catch { /* private mode */ }
    setLevelState(next);
    if (next === "off") return;
    if (popupSupported() && Notification.permission === "default") await Notification.requestPermission();
    const now = readPermission();
    setPermission(now);
    if (now === "denied") { setGuide(true); return; }
    if (now !== "granted") { message.warning(t(now === "unsupported" ? "notify.unsupported" : "notify.notYet"), 8); return; }
    if (permission === "granted") await test();   // just allowed: the effect below sends it
  };

  const [guide, setGuide] = useState(false);
  const test = async () => {
    const ok = await systemNote({ title: t("notify.testTitle"), body: t("notify.testBody"), url: "/", tag: "aiops-test" }, navigate);
    if (!ok) { message.warning(t("notify.unsupported"), 8); return; }
    if (guide) return;   // the guide itself asks whether it was seen
    message.open({ key: "aiops-test", type: "success", duration: 10, content: createElement("span", null, createElement("span", null, t("notify.testSent")), " ",
      createElement("a", { "data-testid": "test-missing", onClick: () => { message.destroy("aiops-test"); setGuide(true); } }, t("ng.missing"))) });
  };
  // Allowed a moment ago, here or in the browser's settings: show at once that it works.
  const before = useRef(permission);
  useEffect(() => {
    if (before.current !== "granted" && permission === "granted" && savedLevel() !== "off") void test();
    before.current = permission;
  }, [permission]);   // eslint-disable-line react-hooks/exhaustive-deps

  const retried = useRef(new Map<number, number>());
  const held = useRef(new Map<number, ReturnType<typeof setTimeout>>());
  const handle = (ev: TaskEvent) => {
    if (ev.event_type === "task.auto_retried") { retried.current.set(ev.task_id, Date.now()); return; }
    const settled = settledApproval(ev);
    if (settled != null) { clearTimeout(held.current.get(settled)); held.current.delete(settled); return; }
    const note = describeEvent(ev, t, titleOf(ev.task_id));
    if (!note) return;
    const id = ev.payload?.approval_id;
    if (ASKS.has(ev.event_type) && typeof id === "number") {
      clearTimeout(held.current.get(id));
      held.current.set(id, setTimeout(() => { held.current.delete(id); show(note); }, GRACE_MS));
      return;
    }
    if (ev.event_type === "task.state_changed" && ev.payload?.to === "failed") {
      // The platform may retry it by itself right away (ADR-072): wait a moment and stay quiet if it did.
      setTimeout(() => { if (Date.now() - (retried.current.get(ev.task_id) ?? 0) > GRACE_MS) show(note); }, GRACE_MS);
      return;
    }
    show(note);
  };

  const show = (note: Note) => {
    if (document.visibilityState === "hidden" && note.kind !== "done") {
      unread.current += 1;
      document.title = badgeTitle(base.current, unread.current);
    }
    if (!wanted(savedLevel(), note)) return;
    // ADR-232: always on the page too, so a browser or Windows that blocks pop-ups does not swallow it.
    noteToast(message, { key: note.tag, type: note.kind === "done" ? "success" : "warning", go: t("missed.go"), testId: "event-note",
      text: `${note.title}：${note.body.split("\n")[0].slice(0, 60)}`, open: () => navigate(note.url) });
    if (note.kind === "done") keepDone({ ...note, body: note.body.split("\n")[0] });
    if (away()) void systemNote(note, navigate);
  };

  return { level, setLevel, permission, handle, test, guide, setGuide };
}
