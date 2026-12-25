import { Tag, Timeline, Typography } from "antd";
import type { TaskEvent } from "../api/types";
import { fmtTime } from "./common";
import { autoText, isAuto } from "../features/autoEvents";
import { eventLabel, reasonText, stateLabel } from "../features/labels";
import { useI18n } from "../locales/i18n";

function summary(e: TaskEvent, t: ReturnType<typeof useI18n>["t"], lang: "zh" | "en"): string {
  const p = e.payload as Record<string, unknown>;
  if (e.event_type === "task.state_changed") return `${stateLabel(t, String(p.from ?? ""))} → ${stateLabel(t, String(p.to ?? ""))}${p.reason ? ` · ${reasonText(String(p.reason), lang)}` : ""}`;
  if (e.event_type === "task.priority_changed") return `${p.from} → ${p.to}`;   // ADR-122
  if (e.event_type === "task.cloned") return `→ #${p.to_task_id}`;              // ADR-104
  if (e.event_type === "task.note") return `📝 ${p.by ?? ""}：${p.text}`;   // ADR-096
  if (typeof p.text === "string") return p.text;
  if (typeof p.summary === "string") return `${p.severity ?? ""} ${p.file ?? ""} ${p.summary}`;
  return JSON.stringify(p);
}

export type EventFilter = "all" | "key" | "auto" | "notes";
const KEY_PREFIXES = ["task.", "approval.", "review.verdict", "run.started", "run.finished", "run.failed", "goal."];

/** Narrow a long timeline (ADR-103): key steps, only what the platform did by itself, or only notes. */
export function filterEvents<E extends Pick<TaskEvent, "event_type">>(events: E[], mode: EventFilter): E[] {
  if (mode === "auto") return events.filter((e) => isAuto(e));
  if (mode === "notes") return events.filter((e) => e.event_type === "task.note");
  if (mode === "key") return events.filter((e) => KEY_PREFIXES.some((p) => e.event_type.startsWith(p)));
  return events;
}

export function EventList({ events }: { events: TaskEvent[] }) {
  const { t, lang } = useI18n();
  return (
    <Timeline
      items={events.map((e) => ({
        key: e.event_id,
        color: e.event_type === "task.note" ? "green" : isAuto(e) ? "gold" : e.event_type.includes("failed") ? "red" : e.event_type.startsWith("review") ? "purple" : "blue",
        children: (
          <div>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>#{e.seq} {fmtTime(e.timestamp)} </Typography.Text>
            <Tag title={e.event_type} data-event={e.event_type}>{eventLabel(t, e.event_type)}</Tag>
            {e.provider && <Tag color={e.provider === "claude_code" ? "orange" : "cyan"}>{e.provider}{e.actor_role ? `/${e.actor_role}` : ""}</Tag>}
            {e.run_id && <Typography.Text type="secondary">run {e.run_id} </Typography.Text>}
            <div style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }} data-testid={isAuto(e) ? "auto-event" : undefined}>
              {autoText(e, t) ?? summary(e, t, lang)}</div>
          </div>
        ),
      }))}
    />
  );
}
