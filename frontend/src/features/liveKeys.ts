import type { QueryClient, QueryKey } from "@tanstack/react-query";

/** ADR-229: what a live change makes stale. Every event used to re-read every query of the page: three Mock tasks
 * cost the overview 159 requests in 12 seconds.
 *
 * - an agent's running commentary (a tool call, a line of text, token counts) only shows in the run, the task's
 *   timeline, the workbench and the event stream;
 * - "talk" is a message in a conversation, a terminal or a discussion;
 * - everything else about tasks ("work") re-reads all but the queries that have nothing to do with tasks. A query
 *   this file does not know is re-read, so a new page is right first and cheap once it is listed here. */

/** What the server says changed without a task event (backend/app/api/ws.py PARTS). */
export type Scope = "chatter" | "talk" | "lessons" | "work" | "all";

const CHATTER = new Set(["run.message", "run.thinking", "run.tool_call", "run.tool_result", "run.tool_decision", "run.file_changed",
  "run.usage", "run.model", "run.session_started", "run.bundle"]);

const SHOWS: Record<"chatter" | "talk" | "lessons", readonly string[]> = {
  chatter: ["run", "run-events", "task-events", "events", "workbench"],
  talk: ["conversation", "conversations", "chat-list", "chat-diff", "workbench", "waiting", "brainstorm", "brainstorms", "terminals", "ideas"],
  lessons: ["lessons", "learning"],
};

/** Nothing a task does shows in these; an open conversation is pushed by its own stream, and what waits in a chat or a
 * terminal is announced as "talk". */
const NOT_TASKS = new Set(["settings", "agent-models", "machines", "schedule", "shares", "shared", "users", "me", "phone-access", "browser-extension", "push",
  "video", "videos", "video-lookup", "video-settings", "brainstorm", "brainstorms", "brainstorm-setup", "terminals", "browse", "chat-files",
  "chat-diff", "conversation", "waiting", "upgrade", "drain", "ideas", "ideas-brief"]);

/** Sums over days or whole histories: a few seconds late is fine, and they are the slow ones to compute. */
const SLOW = new Set(["learning", "lessons", "digest", "usage-daily", "agent-stats", "attention", "selfcheck", "preflight", "incubator",
  "inc-usage", "inc-monthly", "inc-costs", "inc-rehearsal", "model-auto", "projects", "agents"]);

export const WAIT_MS = { first: 300, again: 1_500, slow: 10_000 } as const;

export function scopesOf(ev: { event_type: string; parts?: unknown }): Scope[] {
  if (ev.event_type !== "data.changed") return [CHATTER.has(ev.event_type) ? "chatter" : "work"];
  if (!Array.isArray(ev.parts)) return ["all"];   // a server from before ADR-229
  return ev.parts.map((p): Scope => (p === "work" || p === "talk" || p === "lessons" ? p : "all"));
}

const head = (key: QueryKey) => String(key[0] ?? "");
export function touches(scope: Scope, key: QueryKey): boolean {
  const k = head(key);
  if (scope === "all") return true;
  if (scope === "work") return !NOT_TASKS.has(k) && !k.startsWith("terminal-");
  return SHOWS[scope].includes(k) || (scope === "talk" && k.startsWith("terminal-"));
}

/** Collects changes and re-reads what they touch: soon after the first one, then at most every 1.5 s while they
 * keep coming, the slow sums every 10 s. A change is never dropped, only grouped with the next ones. */
export function liveRefresher(qc: QueryClient) {
  const quick = { scopes: new Set<Scope>(), timer: undefined as ReturnType<typeof setTimeout> | undefined, last: 0 };
  const slow = { scopes: new Set<Scope>(), timer: undefined as ReturnType<typeof setTimeout> | undefined, last: 0 };
  const lane = (l: typeof quick, every: number, mine: (key: QueryKey) => boolean) => {
    if (l.timer !== undefined) return;
    l.timer = setTimeout(() => {
      const scopes = [...l.scopes];
      l.scopes.clear();
      l.timer = undefined;
      l.last = Date.now();
      void qc.invalidateQueries({ predicate: (q) => mine(q.queryKey) && scopes.some((s) => touches(s, q.queryKey)) });
    }, Math.max(WAIT_MS.first, l.last + every - Date.now()));
  };
  return {
    push(scopes: Scope[]) {
      for (const s of scopes) { quick.scopes.add(s); if (s !== "chatter" && s !== "talk") slow.scopes.add(s); }
      if (quick.scopes.size) lane(quick, WAIT_MS.again, (key) => !SLOW.has(head(key)));
      if (slow.scopes.size) lane(slow, WAIT_MS.slow, (key) => SLOW.has(head(key)));
    },
    stop() { clearTimeout(quick.timer); clearTimeout(slow.timer); quick.timer = slow.timer = undefined; },
  };
}
