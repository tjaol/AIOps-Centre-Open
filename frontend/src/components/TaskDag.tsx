import { useQuery } from "@tanstack/react-query";
import { Empty, theme } from "antd";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import type { Task } from "../api/types";
import { useI18n } from "../locales/i18n";

const NODE_W = 200;
const NODE_H = 46;
const GAP_X = 56;
const GAP_Y = 14;

/** Layered layout: a task's column is the length of its longest dependency chain. */
export function layout(tasks: Pick<Task, "id" | "depends_on">[]): Map<number, { col: number; row: number }> {
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const depth = new Map<number, number>();
  const visit = (id: number, seen: Set<number>): number => {
    if (depth.has(id)) return depth.get(id)!;
    if (seen.has(id)) return 0; // cycles are refused by the server; never loop here
    seen.add(id);
    const deps = (byId.get(id)?.depends_on ?? []).filter((d) => byId.has(d));
    const d = deps.length ? Math.max(...deps.map((x) => visit(x, seen) + 1)) : 0;
    depth.set(id, d);
    return d;
  };
  tasks.forEach((t) => visit(t.id, new Set()));
  const rows = new Map<number, number>();
  const out = new Map<number, { col: number; row: number }>();
  [...tasks].sort((a, b) => a.id - b.id).forEach((t) => {
    const col = depth.get(t.id) ?? 0;
    const row = rows.get(col) ?? 0;
    rows.set(col, row + 1);
    out.set(t.id, { col, row });
  });
  return out;
}

/** Cut to roughly `units` half-width characters (CJK counts double) so a title stays inside its box. */
export function fit(text: string, units: number): string {
  let used = 0;
  for (let i = 0; i < text.length; i++) {
    used += text.charCodeAt(i) > 0x2e80 ? 2 : 1;
    if (used > units) return text.slice(0, i - 1) + "…";
  }
  return text;
}

const STATE_TOKEN: Record<string, "colorSuccess" | "colorError" | "colorWarning" | "colorPrimary" | "colorTextQuaternary"> = {
  completed: "colorSuccess", failed: "colorError", blocked: "colorError", awaiting_approval: "colorWarning",
  awaiting_tool_approval: "colorWarning", running: "colorPrimary", reviewing: "colorPrimary", rework: "colorWarning",
  queued: "colorPrimary",
};

/** Spec §11.2: the project's task DAG. Click a task to open it. Goals are left out (they only plan). */
export function TaskDag({ projectId }: { projectId: number }) {
  const { t } = useI18n();
  const { token } = theme.useToken();
  const nav = useNavigate();
  const { data = [] } = useQuery({ queryKey: ["tasks", projectId], queryFn: () => api<Task[]>(`/tasks?project_id=${projectId}`) });
  const tasks = data.filter((x) => x.metadata_json.kind !== "goal" && x.state !== "cancelled");
  if (!tasks.length) return <Empty description={t("project.dagEmpty")} />;
  const pos = layout(tasks);
  const cols = Math.max(...[...pos.values()].map((p) => p.col)) + 1;
  const rows = Math.max(...[...pos.values()].map((p) => p.row)) + 1;
  const x = (c: number) => 8 + c * (NODE_W + GAP_X);
  const y = (r: number) => 8 + r * (NODE_H + GAP_Y);
  const width = x(cols) - GAP_X + 8;
  const height = y(rows) - GAP_Y + 8;
  return (
    <div style={{ overflowX: "auto" }} data-testid="task-dag">
      <svg width={width} height={height} role="img" aria-label={t("project.dag")}>
        {tasks.flatMap((tk) => tk.depends_on.filter((d) => pos.has(d)).map((d) => {
          const a = pos.get(d)!, b = pos.get(tk.id)!;
          const x1 = x(a.col) + NODE_W, y1 = y(a.row) + NODE_H / 2, x2 = x(b.col), y2 = y(b.row) + NODE_H / 2;
          const mid = (x1 + x2) / 2;
          return <path key={`${d}-${tk.id}`} d={`M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2 - 6},${y2}`}
                       fill="none" stroke={token.colorBorder} strokeWidth={1.5} markerEnd="url(#dag-arrow)" />;
        }))}
        <defs>
          <marker id="dag-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto">
            <path d="M0,0 L10,5 L0,10 z" fill={token.colorBorder} />
          </marker>
        </defs>
        {tasks.map((tk) => {
          const p = pos.get(tk.id)!;
          const accent = token[STATE_TOKEN[tk.state] ?? "colorTextQuaternary"];
          const title = fit(`#${tk.id} ${tk.title}`, 30);
          return (
            <g key={tk.id} transform={`translate(${x(p.col)},${y(p.row)})`} style={{ cursor: "pointer" }}
               onClick={() => nav(`/tasks/${tk.id}`)} data-testid={`dag-node-${tk.id}`}>
              <title>{`#${tk.id} ${tk.title} (${tk.state})`}</title>
              <rect width={NODE_W} height={NODE_H} rx={6} fill={token.colorBgContainer} stroke={token.colorBorderSecondary} />
              <rect width={4} height={NODE_H} rx={2} fill={accent} />
              <text x={12} y={19} fontSize={13} fill={token.colorText}>{title}</text>
              <text x={12} y={36} fontSize={11} fill={token.colorTextSecondary}>{tk.state}</text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
