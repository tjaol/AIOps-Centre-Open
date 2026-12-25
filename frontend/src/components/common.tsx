import { dayTime } from "../features/time";
import { Tag, Tooltip } from "antd";
import type { ColumnsType } from "antd/es/table";
import type { TdHTMLAttributes } from "react";
import { Link } from "react-router-dom";
import type { Task, TaskState } from "../api/types";
import { useI18n } from "../locales/i18n";
import { severityLabel, stateLabel, verdictLabel } from "../features/labels";

const STATE_COLORS: Record<TaskState, string> = {
  draft: "default", ready: "blue", queued: "geekblue", running: "processing", awaiting_tool_approval: "magenta", reviewing: "purple",
  rework: "orange", awaiting_approval: "gold", completed: "success", paused: "default",
  blocked: "volcano", failed: "error", cancelled: "default",
};

// The word in the reader's language; the stored code stays in the tooltip (title) and in data-state.
export function StateTag({ state }: { state: string }) {
  const { t } = useI18n();
  return <Tag color={STATE_COLORS[state as TaskState] ?? "default"} title={state} data-state={state}>{stateLabel(t, state)}</Tag>;
}

const WAIT_COLORS = { approval: "gold", local_ci: "blue", merge: "cyan", confirm: "orange" } as const;
/** ADR-197: what a task in an approval state really waits for; nothing for the other states. */
export function WaitingTag({ task }: { task: Pick<Task, "id" | "waiting_on"> & { metadata_json?: Task["metadata_json"] } }) {
  const { t } = useI18n();
  const w = task.waiting_on;
  if (!w) return null;
  const chat = w === "confirm" ? Number(task.metadata_json?.conversation_id) || 0 : 0;   // ADR-265: the card is there
  return (
    <Tooltip title={t(`wait.${w}Hint`)}>
      <Tag color={WAIT_COLORS[w]} data-testid={`waiting-${task.id}`}>{chat ? <Link to={`/answers/${chat}`}>{t(`wait.${w}`)}</Link> : t(`wait.${w}`)}</Tag>
    </Tooltip>
  );
}

const VERDICT: Record<string, string> = { pass: "success", changes_requested: "warning", blocked: "error" };
export function VerdictTag({ verdict }: { verdict: string }) {
  const { t } = useI18n();
  return <Tag color={VERDICT[verdict] ?? "default"} title={verdict} data-verdict={verdict}>{verdictLabel(t, verdict)}</Tag>;
}

const SEVERITY: Record<string, string> = { critical: "red", major: "orange", minor: "blue", info: "default" };
export function SeverityTag({ severity }: { severity: string }) {
  const { t } = useI18n();
  return <Tag color={SEVERITY[severity] ?? "default"} title={severity}>{severityLabel(t, severity)}</Tag>;
}

export function AgentTag({ id, adapter }: { id: string | null; adapter?: string }) {
  if (!id) return <Tag>—</Tag>;
  const color = id.startsWith("claude") ? "orange" : id.startsWith("codex") ? "cyan" : "default";
  return <Tag color={color}>{id}{adapter === "mock" ? " · MOCK" : ""}</Tag>;
}

/** Which adapter actually executed a run. Mock (and especially a fallback to Mock) is always visible. */
export function AdapterTag({ adapter, degraded }: { adapter: string; degraded?: string }) {
  if (!adapter) return <Tag>—</Tag>;
  if (degraded) return <Tooltip title={degraded}><Tag color="red">MOCK · 降级 / fallback</Tag></Tooltip>;
  return <Tag color={adapter === "mock" ? "purple" : "blue"}>{adapter === "mock" ? "MOCK" : adapter}</Tag>;
}

export const shortSha = (sha?: string | null) => (sha ? sha.slice(0, 10) : "—");
export const fmtTime = (iso?: string | null) => dayTime(iso) || "—";
export const fmtNum = (n: number | null | undefined, unknown: string) => (n === null || n === undefined ? unknown : n.toLocaleString());

/**
 * Columns for a table that never needs a horizontal scrollbar (use with className="rt"): each cell carries
 * its column title, so on a phone responsive.css can stack every row into a labelled card.
 */
export function labeled<T>(cols: ColumnsType<T>): ColumnsType<T> {
  return cols.map((c) => ({
    ...c,
    onCell: (r: T, i?: number) => ({ ...(c.onCell?.(r, i) ?? {}), "data-label": typeof c.title === "string" ? c.title : "" }) as TdHTMLAttributes<HTMLTableCellElement>,
  }));
}
