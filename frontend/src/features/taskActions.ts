import type { Task, TaskState } from "../api/types";

export type Action = "start" | "pause" | "resume" | "cancel" | "retry";

/** Which buttons to show. The server state machine is still the authority. */
export function availableActions(state: TaskState): Action[] {
  const out: Action[] = [];
  if (state === "draft" || state === "ready") out.push("start");
  if (["queued", "rework", "running", "awaiting_tool_approval", "reviewing"].includes(state)) out.push("pause");
  if (state === "paused") out.push("resume");
  if (state === "failed" || state === "blocked") out.push("retry");
  if (state !== "completed" && state !== "cancelled") out.push("cancel");
  return out;
}

export const COLUMNS: { key: string; states: TaskState[] }[] = [
  { key: "col.draft", states: ["draft", "ready"] },
  { key: "col.active", states: ["queued", "running", "rework", "paused"] },
  { key: "col.review", states: ["reviewing"] },
  { key: "col.approval", states: ["awaiting_tool_approval", "awaiting_approval"] },
  { key: "col.done", states: ["completed"] },
  { key: "col.problem", states: ["blocked", "failed", "cancelled"] },
];

/** ADR-197: an approved task that waits only for the local CI agent or the merge needs nobody's decision, so it
 *  leaves 待审批 and sits under 审核 / CI (the overview's pipeline counts it the same way). */
export function approvedWaiting(task: Pick<Task, "state" | "waiting_on">): boolean {
  return task.state === "awaiting_approval" && (task.waiting_on === "local_ci" || task.waiting_on === "merge");
}

export function columnOf(task: Pick<Task, "state" | "waiting_on">): string | undefined {
  if (approvedWaiting(task)) return "col.review";
  return COLUMNS.find((c) => c.states.includes(task.state))?.key;
}

/** What dropping a card on a board column means. Only moves the state machine allows map to an
 *  action; everything else returns null and the card stays where it is (the server still decides). */
export function dropAction(state: TaskState, column: string, waitingOn?: Task["waiting_on"]): Action | null {
  if (columnOf({ state, waiting_on: waitingOn }) === column) return null; // same column
  const offered = availableActions(state);
  const want: Action | null =
    column === "col.active" ? (state === "failed" || state === "blocked" ? "retry" : "start")
    : column === "col.problem" ? "cancel"
    : null;
  return want && offered.includes(want) ? want : null;
}

/** Column-wide actions on the board (ADR-092, pause added in ADR-110): start / pause / resume / retry every task in a column that allows it,
 * offered once at least two tasks can take it. */
export const BULK_ACTIONS: Action[] = ["start", "pause", "resume", "retry"];
export function bulkTargets(tasks: { id: number; state: TaskState }[]): { action: Action; ids: number[] }[] {
  return BULK_ACTIONS.map((action) => ({ action, ids: tasks.filter((x) => availableActions(x.state).includes(action)).map((x) => x.id) }))
    .filter((b) => b.ids.length >= 2);
}

/** ADR-129: the server deletes tasks nothing is working on any more; active ones are cancelled first. */
export const DELETABLE: TaskState[] = ["draft", "ready", "blocked", "failed", "completed", "cancelled"];
export const canDelete = (state: TaskState) => DELETABLE.includes(state);

/** ADR-129: the column-wide clean-up actions, offered next to bulkTargets once two tasks can take them:
 * cancel everything still waiting or working, delete everything finished or given up. */
export type CleanupAction = "cancel" | "delete";
export function bulkCleanup(column: string, tasks: { id: number; state: TaskState }[]): { action: CleanupAction; ids: number[] }[] {
  const pick = (action: CleanupAction, ok: (s: TaskState) => boolean) => ({ action, ids: tasks.filter((x) => ok(x.state)).map((x) => x.id) });
  const out = column === "col.draft" || column === "col.active" ? [pick("cancel", (s) => availableActions(s).includes("cancel"))]
    : column === "col.done" || column === "col.problem" ? [pick("delete", canDelete)]
    : [];
  return out.filter((b) => b.ids.length >= 2);
}
