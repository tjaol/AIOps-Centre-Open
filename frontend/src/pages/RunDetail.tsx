import { useQuery } from "@tanstack/react-query";
import { Button, Card, Descriptions, Popconfirm, Space, Tabs, Tag } from "antd";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import type { Artifact, Run, Task, TaskEvent } from "../api/types";
import { AdapterTag, AgentTag, fmtTime, shortSha } from "../components/common";
import { DiffView } from "../components/DiffView";
import { EventList } from "../components/EventList";
import { useTaskAction } from "../features/useTaskAction";
import { useI18n } from "../locales/i18n";
import { roleLabel, runStatusLabel } from "../features/labels";
import { LogView } from "../components/LogView";

export default function RunDetail() {
  const { t } = useI18n();
  const id = Number(useParams().id);
  const run = useQuery({ queryKey: ["run", id], queryFn: () => api<Run>(`/runs/${id}`) });
  const events = useQuery({ queryKey: ["run-events", id], queryFn: () => api<TaskEvent[]>(`/runs/${id}/events`) });
  const arts = useQuery({ queryKey: ["artifacts", id], queryFn: () => api<Artifact[]>(`/runs/${id}/artifacts`) });
  const r = run.data;
  const task = useQuery({ queryKey: ["task", r?.task_id], enabled: Boolean(r), queryFn: () => api<Task>(`/tasks/${r!.task_id}`) });
  const act = useTaskAction();
  if (!r) return null;
  // Run Monitor controls (spec §11.6): they act on the task; the worker stops the agent at a safe point.
  const live = r.status === "running" && task.data && ["running", "awaiting_tool_approval", "reviewing"].includes(task.data.state);
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Card title={<Space wrap>Run #{r.id} <Tag title={r.role}>{roleLabel(t, r.role)}</Tag><AgentTag id={r.agent_instance_id} /><AdapterTag adapter={r.adapter} degraded={r.degraded_reason} /><Tag color={r.status === "succeeded" ? "green" : r.status === "failed" ? "red" : r.status === "running" ? "blue" : "default"} title={r.status}>{runStatusLabel(t, r.status)}</Tag></Space>}
            extra={<Space>
              {live && <Button size="small" onClick={() => act.mutate({ id: r.task_id, action: "pause" })}>{t("task.pause")}</Button>}
              {live && <Popconfirm title={t("task.cancelConfirm").replace("{id}", String(r.task_id))} description={t("task.cancelHint")}
                                   okButtonProps={{ danger: true }} onConfirm={() => act.mutate({ id: r.task_id, action: "cancel" })}>
                <Button size="small" danger>{t("task.cancel")}</Button></Popconfirm>}
              <Link to={`/tasks/${r.task_id}`}>← {t("ux.task")} #{r.task_id}{task.data ? ` ${task.data.title}` : ""}</Link>
            </Space>}>
        <Descriptions size="small" column={{ xs: 1, md: 2 }} items={[
          { key: "s", label: "session", children: <code>{r.session_id || "—"}</code> },
          { key: "m", label: "model", children: r.model || t("unknown") },
          ...(r.degraded_reason ? [{ key: "dg", label: t("run.degraded"), children: <span style={{ color: "#ff4d4f" }}>{r.degraded_reason}</span> }] : []),
          { key: "b", label: "branch", children: r.branch || "—" },
          { key: "base", label: "base", children: <code>{shortSha(r.base_commit_sha)}</code> },
          { key: "c", label: "commit", children: <code>{shortSha(r.commit_sha)}</code> },
          { key: "cy", label: t("task.cycle"), children: `${r.cycle} (attempt ${r.attempt})` },
          { key: "tp", label: t("task.tests"), children: r.tests_passed === null ? "—" : r.tests_passed ? "passed" : "failed" },
          { key: "st", label: "started", children: fmtTime(r.started_at) },
          { key: "f", label: "finished", children: fmtTime(r.finished_at) },
          { key: "hb", label: "heartbeat", children: fmtTime(r.last_heartbeat_at) },
          { key: "e", label: "error", children: r.error || "—" },
        ]} />
      </Card>
      <Card>
        <Tabs items={[
          { key: "events", label: t("run.events"), children: <EventList events={events.data ?? []} /> },
          { key: "artifacts", label: t("run.artifacts"), children: (
            <Space direction="vertical" style={{ width: "100%" }}>
              {(arts.data ?? []).map((a) => (
                <Card key={a.id} size="small" title={`${a.kind} · ${a.name}${a.truncated ? " (truncated)" : ""}`}>
                  {a.kind === "diff" ? <DiffView diff={a.content} /> : <LogView text={a.content} fontSize={12} testId="run-artifact-log" />}
                </Card>
              ))}
            </Space>) },
        ]} />
      </Card>
    </Space>
  );
}
