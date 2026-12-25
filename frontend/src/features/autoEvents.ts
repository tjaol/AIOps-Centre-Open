import type { TaskEvent } from "../api/types";
import type { Dict } from "../locales/zh";

/** What the platform did by itself (ADR-071 … 081), as one readable line (ADR-082). */
const AUTO: Record<string, keyof Dict> = {
  "task.auto_started": "auto.started", "task.waiting_for_dependencies": "auto.waiting",
  "task.auto_retried": "auto.retried", "task.provider_limit": "auto.limit", "task.auto_resumed": "auto.resumed",
  "task.failover": "auto.failover", "task.rebalanced": "auto.rebalanced", "task.scheduled_started": "auto.scheduled",
};

export function isAuto(e: Pick<TaskEvent, "event_type">): boolean {
  return e.event_type in AUTO;
}

export function autoText(e: Pick<TaskEvent, "event_type" | "payload">, t: (k: keyof Dict) => string): string | null {
  const key = AUTO[e.event_type];
  if (!key) return null;
  const p = (e.payload ?? {}) as Record<string, unknown>;
  const vals: Record<string, string> = {
    after: String(p.after_task_id ?? ""), unmet: Array.isArray(p.unmet) ? p.unmet.map((x) => `#${x}`).join(" ") : "",
    attempt: String(p.attempt ?? ""), of: String(p.of ?? ""), agent: String(p.agent_id ?? ""),
    minutes: String(p.minutes ?? ""), from: String(p.from ?? ""), role: String(p.role ?? ""),
    // ADR-210: the agent that took over may be another provider's, with its own model.
    to: String(p.to ?? "") + (p.model ? ` · ${String(p.model)}` : ""),
    why: String(p.why ?? ""), reviewer: String(p.reviewer ?? ""),
  };
  const fill = (k: keyof Dict) => t(k).replace(/\{(\w+)\}/g, (_, x: string) => vals[x] ?? "");
  return fill(key) + (e.event_type === "task.failover" && p.reviewer ? fill("auto.failoverReviewer") : "");
}

/** Counts of what the platform did by itself on one task (ADR-119), or null when it did nothing notable. */
export function autoSummary(events: Pick<TaskEvent, "event_type">[]): { retried: number; moved: number; waited: number } | null {
  // a response that is not a list (an error body, a test's catch-all reply) means nothing to count, not a crash
  const list = Array.isArray(events) ? events : [];
  const n = (types: string[]) => list.filter((e) => types.includes(e.event_type)).length;
  const out = { retried: n(["task.auto_retried"]), moved: n(["task.failover", "task.rebalanced"]), waited: n(["task.provider_limit"]) };
  return out.retried || out.moved || out.waited ? out : null;
}
