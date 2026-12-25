import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Input, Select, Space, Switch, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { Machine, Task } from "../api/types";
import { useI18n } from "../locales/i18n";
import { IdleTag, NudgeButton, idleMinutes, useNow } from "./Nudge";

/** ADR-204: one machine's part of a task's machine stage, as the task page shows it. */
export interface TaskMachineJob {
  machine_id: number; machine: string; os: string; state: string; note?: string | null; sid?: number | null;
  steps_done?: number | null; agent_state?: string | null; last_command?: string | null; last_say?: string | null;
  confirm?: number | null; danger?: string | null; summary?: string | null; dir?: string | null; reconnects?: number | null;
  booking_pause?: boolean | null; last_step_at?: number | null; thinking?: boolean | null;
}
export interface TaskMachinesView {
  machine_ids: number[]; goal: string; enabled: boolean;
  stage: { active: boolean; cycle: number | null; commit_sha: string | null; jobs: TaskMachineJob[] } | null;
}

const COLOR: Record<string, string> = { queued: "processing", waiting: "gold", running: "blue", done: "green", stopped: "orange", failed: "red", skipped: "default" };

function JobLine({ job }: { job: TaskMachineJob }) {
  const { t } = useI18n();
  const qc = useQueryClient();
  const now = useNow();
  // ADR-221: no new step for a while → how long, and 催一下 (the agent says what it is doing, then goes on)
  const live = job.state === "running" && !!job.sid && !job.confirm && !job.booking_pause;
  const idle = live && !job.thinking && job.agent_state === "running" ? idleMinutes(job.last_step_at, now) : 0;
  const detail = job.state === "running"
    ? (job.confirm ? "" : [job.steps_done ? t("tmr.step").replace("{n}", String(job.steps_done)) : "", job.last_say || "",
      job.last_command ? `$ ${job.last_command}` : ""].filter(Boolean).join(" · "))
    : job.state === "done" || job.state === "stopped" ? (job.summary || job.note || "") : (job.note || "");
  return (
    <div className="tmr-job" style={{ padding: "6px 0", borderTop: "1px solid rgba(128,128,128,.15)" }} data-testid={`tm-job-${job.machine_id}`}>
      <Space wrap size={6}>
        <b>{job.machine}</b>
        <Tag color={COLOR[job.state] ?? "default"}>{t(`tmr.st.${job.state}` as never) || job.state}</Tag>
        {job.reconnects ? <Tag>{t("tmr.reconnects").replace("{n}", String(job.reconnects))}</Tag> : null}
        {job.sid ? <Link to={`/terminals/${job.sid}`} data-testid="tm-terminal">{t("tmr.openTerminal")}</Link> : null}
        <IdleTag minutes={idle} />
        {live && job.sid && ["running", "paused"].includes(String(job.agent_state)) ? <NudgeButton sid={job.sid} onDone={() => qc.invalidateQueries({ queryKey: ["task-machines"] })} /> : null}
      </Space>
      {job.confirm ? <div><Link to={`/terminals/${job.sid}`}><Tag color="red" data-testid="tm-confirm">{t("tmr.confirm").replace("{why}", job.danger || "")}</Tag></Link></div> : null}
      {detail ? <Typography.Paragraph type="secondary" style={{ margin: 0, fontSize: 12, whiteSpace: "pre-wrap" }} ellipsis={{ rows: 3, expandable: true }}>{detail}</Typography.Paragraph> : null}
      {job.dir && job.state !== "queued" ? <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("tmr.where").replace("{dir}", job.dir)}</Typography.Text> : null}
    </div>
  );
}

/** ADR-204: where the task runs its code, what to do there, and how it is going. Admin only (the machines are his). */
export function TaskMachines({ task }: { task: Task }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const view = useQuery({
    queryKey: ["task-machines", task.id, task.updated_at],
    queryFn: () => api<TaskMachinesView>(`/machines/for-task/${task.id}`),
    refetchInterval: (q) => (q.state.data?.stage?.active ? 3000 : false),
  });
  const machines = useQuery({ queryKey: ["machines"], queryFn: () => api<Machine[]>("/machines") });
  const [editing, setEditing] = useState(false);
  const [ids, setIds] = useState<number[] | null>(null);
  const [goal, setGoal] = useState<string | null>(null);
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const save = useMutation({
    mutationFn: () => api<TaskMachinesView>(`/machines/for-task/${task.id}`, { method: "PUT", json: {
      machine_ids: ids ?? view.data?.machine_ids ?? [], goal: goal ?? view.data?.goal ?? "", enabled: enabled ?? view.data?.enabled ?? true } }),
    onSuccess: () => { message.success(t("tmr.saved")); setEditing(false); setIds(null); setGoal(null); setEnabled(null); qc.invalidateQueries(); },
    onError: (e: Error) => message.error(e.message),
  });
  const v = view.data;
  if (!v) return null;
  const all = machines.data ?? [];
  if (!v.machine_ids.length && !v.stage && !all.length) return null;   // nothing to pick: no card at all
  const names = v.machine_ids.map((id) => all.find((m) => m.id === id)?.name ?? `#${id}`);
  const active = Boolean(v.stage?.active);
  const ended = ["completed", "cancelled"].includes(task.state);
  return (
    <Card size="small" data-testid="task-machines" title={<Space wrap size={6}><span>🖥 {t("tmr.title")}</span>
      {names.map((n) => <Tag key={n} color={v.enabled ? "blue" : "default"}>{n}</Tag>)}</Space>}
      extra={!active && !ended && !editing ? <Button size="small" data-testid="tm-edit" onClick={() => setEditing(true)}>{t("tmr.edit")}</Button> : null}>
      {!v.machine_ids.length && !editing && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("tmr.none")}</Typography.Text>}
      {v.machine_ids.length > 0 && !v.enabled && !editing && <Typography.Text type="secondary">{t("tmr.off")}</Typography.Text>}
      {v.machine_ids.length > 0 && v.enabled && v.goal && !editing && <Typography.Paragraph style={{ margin: "0 0 6px", fontSize: 13 }}>{v.goal}</Typography.Paragraph>}
      {editing && (
        <Space direction="vertical" style={{ width: "100%" }} size={8}>
          {all.length ? (
            <Select mode="multiple" style={{ width: "100%" }} data-testid="tm-pick" placeholder={t("tmr.machines")}
                    value={ids ?? v.machine_ids} onChange={setIds}
                    options={all.map((m) => ({ value: m.id, label: `${m.name}${m.info?.gpu ? ` · ${m.info.gpu}` : ""}` }))} />
          ) : <Link to="/machines">{t("tmr.noMachines")}</Link>}
          <Input.TextArea rows={2} maxLength={2000} data-testid="tm-goal" placeholder={t("tmr.goalPh")}
                          value={goal ?? v.goal} onChange={(e) => setGoal(e.target.value)} />
          <Space wrap>
            <span><Switch size="small" checked={enabled ?? v.enabled} onChange={setEnabled} /> {t("tmr.enabled")}</span>
            <Button size="small" type="primary" data-testid="tm-save" loading={save.isPending} onClick={() => save.mutate()}>{t("tmr.save")}</Button>
            <Button size="small" onClick={() => setEditing(false)}>{t("tmr.cancel")}</Button>
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("tmr.hint")}</Typography.Text>
        </Space>
      )}
      {v.stage && (
        <div style={{ marginTop: 6 }}>
          {!active && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("tmr.lastResult").replace("{cycle}", String(v.stage.cycle ?? 1))}</Typography.Text>}
          {v.stage.jobs.map((j) => <JobLine key={j.machine_id} job={j} />)}
        </div>
      )}
      {active && editing && <Alert type="info" showIcon message={t("tmr.busy")} />}
    </Card>
  );
}
