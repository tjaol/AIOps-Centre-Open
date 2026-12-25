import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { components } from "../api/schema.gen";
import type { Approval } from "../api/types";

export type WaitingItem = components["schemas"]["WaitingOut"];
/** What an item is called, everywhere it is listed or pops up. */
export const waitTitle = (kind: string) => (({ chat: "wait.chat", align: "wait.align", relay: "wait.relay" } as const)[kind as "chat"] ?? "wait.terminal");

/** ADR-225: everything an agent has stopped for until the owner decides: task approvals, a chat agent's 允许 /
 * 拒绝 and a terminal command. The tab badge, the overview and the inbox all count with this one hook. */
export function useWaiting() {
  const approvals = useQuery({ queryKey: ["approvals", "pending"], refetchInterval: 30_000,
                               queryFn: () => api<Approval[]>("/approvals?status=pending") });
  // The socket announces a new question at once ("talk", ws.py); that one is gone again (the agent was stopped, its time is
  // up) is not always announced, so only a list with something in it is read often.
  const waiting = useQuery({ queryKey: ["waiting"], refetchInterval: (q) => (Array.isArray(q.state.data) && !q.state.data.length ? 60_000 : 10_000), queryFn: () => api<WaitingItem[]>("/waiting") });
  const a = Array.isArray(approvals.data) ? approvals.data : [];
  const items = Array.isArray(waiting.data) ? waiting.data : [];
  return { approvals: a, items, count: a.length + items.length, ready: approvals.isSuccess && waiting.isSuccess };
}
