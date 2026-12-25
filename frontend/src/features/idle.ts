import { useEffect, useSyncExternalStore } from "react";
import { focusManager, useQueryClient, type Query, type QueryClient } from "@tanstack/react-query";
import { getToken } from "../api/client";

/** ADR-254: the platform sleeps while nobody uses it. The socket says when ({"event_type": "idle", "asleep": …});
 * an open page then stops its own polling, and the first movement at the page wakes everything.
 *
 * Polling stops by telling React Query that nobody looks at the page: its intervals pause as in a hidden tab, and on
 * waking it re-reads what is old. A change the server announces is still shown at once.
 *
 * Before that comes `quiet`: awake, but nothing runs and nobody has touched any page for two minutes. React Query's own
 * intervals pause then too, and useQuietPolling reads instead, at most once a minute. */
let asleep = false;
let quiet = false;
const listeners = new Set<() => void>();

export const isAsleep = () => asleep;
export const isQuiet = () => quiet;
/** What the server says about the whole platform. Neither: the page polls as usual, after re-reading what is old. */
export function setRest(nowAsleep: boolean, nowQuiet: boolean) {
  if (nowAsleep === asleep && nowQuiet === quiet) return;
  asleep = nowAsleep;
  quiet = nowQuiet;
  focusManager.setFocused(asleep || quiet ? false : undefined);   // undefined: by the tab's own visibility again
  listeners.forEach((f) => f());
}
export const setAsleep = (value: boolean) => setRest(value, false);
const subscribe = (f: () => void) => { listeners.add(f); return () => { listeners.delete(f); }; };
export const useAsleep = () => useSyncExternalStore(subscribe, isAsleep);

export const TELL_EVERY_MS = 60_000;
const RETRY_MS = 5_000;
const SIGNS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"] as const;

/** Tells the platform that a person is at this page: on opening it, coming back to it, and on any sign of use, at
 * most once a minute. */
export function usePresence() {
  useEffect(() => {
    let next = 0;
    const here = () => {
      if (document.visibilityState === "hidden") return;
      const now = Date.now();
      if (now < next && !asleep && !quiet) return;
      setRest(false, false);   // the page is awake at once; the platform follows with the request
      next = now + TELL_EVERY_MS;
      fetch("/api/v1/system/presence", { method: "POST", headers: { Authorization: `Bearer ${getToken()}` } })
        .then((r) => { if (!r.ok) next = Math.min(next, Date.now() + RETRY_MS); },
              () => { next = Math.min(next, Date.now() + RETRY_MS); });
    };
    here();
    for (const s of SIGNS) window.addEventListener(s, here, { passive: true });
    document.addEventListener("visibilitychange", here);
    return () => {
      for (const s of SIGNS) window.removeEventListener(s, here);
      document.removeEventListener("visibilitychange", here);
      setAsleep(false);
    };
  }, []);
}

export const QUIET_EVERY_MS = 60_000;
/** Polled this often, somebody waits for another device at this page (a phone, a browser, a machine that joins). */
const WAITED_FOR_MS = 5_000;

/** How often a query on the page is read while quiet; undefined: nobody polls it. */
function quietInterval(q: Query): number | undefined {
  const every = q.observers.filter((o) => o.options.enabled !== false).map((o) => {
    const i = o.options.refetchInterval;
    return typeof i === "function" ? i(q) : i;
  }).filter((i): i is number => typeof i === "number" && i > 0);
  if (!every.length) return undefined;
  const own = Math.min(...every);
  return own <= WAITED_FOR_MS ? own : Math.max(own, QUIET_EVERY_MS);
}

/** When a query was last asked for in quiet: a failed read waits for its retry until the rest is over and has no time of
 * its own yet; without this a broken address would be asked every second. */
const asked = new WeakMap<Query, number>();

function readQuietly(qc: QueryClient, now = Date.now()) {
  if (!quiet || asleep || document.visibilityState === "hidden") return;
  void qc.refetchQueries({ type: "active", predicate: (q) => {
    if (q.state.fetchStatus === "fetching") return false;
    const every = quietInterval(q);
    if (every === undefined || now - Math.max(q.state.dataUpdatedAt, q.state.errorUpdatedAt, asked.get(q) ?? 0) < every) return false;
    asked.set(q, now);
    return true;
  } });
}

export function useQuietPolling() {
  const qc = useQueryClient();
  const on = useSyncExternalStore(subscribe, isQuiet);
  useEffect(() => {
    if (!on) return;
    const id = setInterval(() => readQuietly(qc), 1_000);
    return () => clearInterval(id);
  }, [on, qc]);
}
