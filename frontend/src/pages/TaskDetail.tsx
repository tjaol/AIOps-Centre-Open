import { dayTime } from "../features/time";
import { useState } from "react";
import { usePhone } from "../features/phone";
import { VideoLinks } from "../components/VideoLinks";
import { useQuery } from "@tanstack/react-query";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Breadcrumb, Button, Card, Descriptions, Dropdown, Input, List, Popconfirm, Segmented, Select, Space, Table, Tabs, Tag, Typography } from "antd";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, del, download, patch, post } from "../api/client";
import type { Agent, Approval, Artifact, Deliverables, Project, Review, Run, Task, TaskEvent, TaskUsage } from "../api/types";
import { ApprovalCard } from "../components/ApprovalCard";
import { AdapterTag, AgentTag, fmtTime, labeled, shortSha, StateTag, WaitingTag } from "../components/common";
import { DeliverablesView } from "../components/Deliverables";
import { DiffView } from "../components/DiffView";
import { EditTaskModal } from "../components/EditTaskModal";
import { startAtFor, type StartWhen } from "../components/CommandBar";
import { ReviewCard } from "../components/ReviewCard";
import { OutcomeCard } from "../components/OutcomeCard";
import { EventList, filterEvents, type EventFilter } from "../components/EventList";
import { FollowUpButton } from "../components/FollowUpButton";
import { TaskMachines } from "../components/TaskMachines";
import { PhoneFold } from "../components/PhoneFold";
import { useRole } from "../features/useRole";
import { availableActions, canDelete } from "../features/taskActions";
import { failureHint } from "../features/failureHint";
import { useTaskAction } from "../features/useTaskAction";
import { useI18n } from "../locales/i18n";
import { reasonText, roleLabel, runStatusLabel } from "../features/labels";

/** What the platform will do by itself for this task (ADR-086): one line each, newest facts from metadata. */
export function autoStatus(tk: Pick<Task, "state" | "metadata_json" | "depends_on">, t: ReturnType<typeof useI18n>["t"]): string[] {
  const m = (tk.metadata_json ?? {}) as Record<string, unknown>;
  const out: string[] = [];
  const wait = m.limit_wait as { until?: string; tries?: number } | undefined;
  if (tk.state === "blocked" && wait?.until) {
    out.push(t("auto.status.limit").replace("{time}", dayTime(wait.until)).replace("{n}", String(wait.tries ?? 1)));
  }
  if (m.auto_start && (tk.state === "ready" || tk.state === "draft") && (tk.depends_on ?? []).length) {
    out.push(t("auto.status.waiting").replace("{deps}", (tk.depends_on ?? []).map((d) => `#${d}`).join(" ")));
  }
  if (typeof m.auto_retries === "number" && m.auto_retries > 0) out.push(t("auto.status.retried").replace("{n}", String(m.auto_retries)));
  if (typeof m.start_at === "string" && tk.state === "ready") out.push(t("auto.status.scheduled").replace("{time}", dayTime(m.start_at)));
  if (m.paused_by_all && tk.state === "paused") out.push(t("auto.status.pausedAll"));
  return out;
}

/** A person's own note on the timeline (ADR-096): kept with the task's history, never sent to an agent. */
function NoteBox({ taskId }: { taskId: number }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const add = useMutation({
    mutationFn: () => post(`/tasks/${taskId}/notes`, { text }),
    onSuccess: () => { setText(""); qc.invalidateQueries({ queryKey: ["task-events", taskId] }); },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <Space.Compact style={{ width: "100%", marginBottom: 16 }}>
      <Input data-testid="note-input" value={text} maxLength={2000} placeholder={t("task.notePlaceholder")}
             onChange={(e) => setText(e.target.value)} onPressEnter={() => text.trim() && add.mutate()} />
      <Button data-testid="note-add" disabled={!text.trim()} loading={add.isPending} onClick={() => add.mutate()}>{t("task.noteAdd")}</Button>
    </Space.Compact>
  );
}

interface ChainItem { id: number; title: string; state: string; auto_start: boolean }

/** Tasks before / after this one with their state (ADR-113), so a stuck chain is visible on the task itself. */
function ChainLinks({ items, fallback }: { items?: ChainItem[]; fallback: number[] }) {
  if (!items) return fallback.length ? <>{fallback.map((d) => <Link key={d} to={`/tasks/${d}`}>#{d} </Link>)}</> : <>—</>;
  if (!items.length) return <>—</>;
  return (
    <Space size={4} wrap data-testid="chain-links">
      {items.map((x) => <Link key={x.id} to={`/tasks/${x.id}`}><Tag>#{x.id} {x.title.slice(0, 30)} · <StateTag state={x.state as Task["state"]} />{x.auto_start ? " ⚙" : ""}</Tag></Link>)}
    </Space>
  );
}

function Timeline({ events }: { events: TaskEvent[] }) {
  const { t } = useI18n();
  const [mode, setMode] = useState<EventFilter>("all");
  const shown = filterEvents(events, mode);
  return (
    <>
      <Segmented size="small" style={{ marginBottom: 12 }} value={mode} onChange={(v) => setMode(v as EventFilter)} data-testid="timeline-filter"
                 options={(["all", "key", "auto", "notes"] as const).map((m) => ({ value: m, label: `${t(`timeline.${m}`)} ${filterEvents(events, m).length}` }))} />
      <EventList events={shown} />
    </>
  );
}

export default function TaskDetail() {
  const { t, lang } = useI18n();
  const id = Number(useParams().id);
  const navigate = useNavigate();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const task = useQuery({ queryKey: ["task", id], queryFn: () => api<Task>(`/tasks/${id}`) });
  const runs = useQuery({ queryKey: ["task-runs", id], queryFn: () => api<Run[]>(`/tasks/${id}/runs`) });
  const reviews = useQuery({ queryKey: ["reviews", id], queryFn: () => api<Review[]>(`/reviews?task_id=${id}`) });
  const events = useQuery({ queryKey: ["task-events", id], queryFn: () => api<TaskEvent[]>(`/tasks/${id}/events`) });
  const approvals = useQuery({ queryKey: ["approvals", "task", id], queryFn: () => api<Approval[]>(`/approvals?task_id=${id}`) });
  const usage = useQuery({ queryKey: ["task-usage", id], queryFn: () => api<TaskUsage>(`/tasks/${id}/usage`) });
  const agents = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects") });
  const lastDev = [...(runs.data ?? [])].reverse().find((r) => r.role === "developer" && r.status === "succeeded");
  const artifacts = useQuery({
    queryKey: ["artifacts", lastDev?.id], enabled: Boolean(lastDev),
    queryFn: () => api<Artifact[]>(`/runs/${lastDev!.id}/artifacts`),
  });
  const isDoc = task.data?.metadata_json.kind === "document";
  const deliverables = useQuery({
    queryKey: ["deliverables", id, lastDev?.id], enabled: isDoc,
    queryFn: () => api<Deliverables>(`/tasks/${id}/deliverables`),
  });
  const chain = useQuery({ queryKey: ["task-chain", id], queryFn: () => api<{ depends_on: ChainItem[]; dependents: ChainItem[] }>(`/tasks/${id}/chain`) });
  const act = useTaskAction();
  // Declared before any early return: a hook after one breaks the page when the task fails to load.
  const [editing, setEditing] = useState(false);
  const phone = usePhone();
  const [tab, setTab] = useState<string | undefined>(undefined);
  const admin = useRole() === "admin";   // ADR-204: the machines are the owner's (admin only)
  // ADR-129: remove a task nothing works on any more; the list it came from is shown afterwards.
  const remove = useMutation({
    mutationFn: (tk: Task) => del(`/tasks/${tk.id}`),
    onSuccess: (_r, tk) => { message.success(t("task.deleted")); qc.invalidateQueries(); navigate(`/board?project=${tk.project_id}`); },
    onError: (e: Error) => message.error(e.message),
  });
  const assign = useMutation({
    mutationFn: (body: { developer_agent_id?: string; reviewer_agent_id?: string }) => post(`/tasks/${id}/assign`, body),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => message.error(e.message),
  });

  // ADR-089: drop the scheduled time; the task stays ready and is started by hand.
  const unschedule = useMutation({
    mutationFn: (tk: Task) => patch(`/tasks/${tk.id}`, { expected_version: tk.version,
      metadata_json: Object.fromEntries(Object.entries(tk.metadata_json).filter(([k]) => k !== "start_at")) }),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => message.error(e.message),
  });

  // ADR-116: set a start time on an existing ready / draft task, same presets as the command bar.
  const schedule = useMutation({
    mutationFn: ({ tk, when }: { tk: Task; when: StartWhen }) => patch(`/tasks/${tk.id}`, { expected_version: tk.version,
      ...(tk.state === "draft" ? { state: "ready" } : {}),
      metadata_json: { ...tk.metadata_json, start_at: startAtFor(when)!.toISOString() } }),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => message.error(e.message),
  });
  const setPriority = useMutation({
    mutationFn: (priority: number) => post(`/tasks/${id}/priority`, { priority }),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => message.error(e.message),
  });
  // ADR-104: run the same order again as a new task.
  const clone = useMutation({
    mutationFn: (taskId: number) => post<Task>(`/tasks/${taskId}/clone`),
    onSuccess: (n) => { message.success(t("task.cloned").replace("{id}", String(n.id))); qc.invalidateQueries(); navigate(`/tasks/${n.id}`); },
    onError: (e: Error) => message.error(e.message),
  });

  if (task.error) return <Alert type="error" message={(task.error as Error).message} />;
  const tk = task.data;
  if (!tk) return null;
  const editable = ["draft", "ready", "blocked", "failed"].includes(tk.state);
  const wordsEditable = editable || tk.state === "paused";   // ADR-129: a paused task's text can change
  const isGoal = tk.metadata_json.kind === "goal";
  const subtaskIds = (tk.metadata_json.subtask_ids as number[] | undefined) ?? [];
  const parentGoal = tk.metadata_json.parent_goal_id as number | undefined;
  const diff = artifacts.data?.find((a) => a.kind === "diff");
  const tests = artifacts.data?.find((a) => a.kind === "test_report");
  const projectName = projects.data?.find((p) => p.id === tk.project_id)?.name ?? `#${tk.project_id}`;
  const pendingApprovals = (approvals.data ?? []).filter((a) => a.status === "pending");
  const agentOpts = (agents.data ?? []).map((a) => ({ label: `${a.id} (${a.provider_id})`, value: a.id }));

  return (
    <Space direction="vertical" style={{ width: "100%" }} size="middle">
      {/* ADR-213: where this task is (board > project > goal), so there is a way back without the browser's button. */}
      <Breadcrumb data-testid="task-crumbs" items={[
        { title: <Link to="/board">{t("nav.board")}</Link> },
        { title: <Link to={`/board?project=${tk.project_id}`}>{projectName}</Link> },
        ...(parentGoal ? [{ title: <Link to={`/tasks/${parentGoal}`}>{t("goal.tag")} #{parentGoal}</Link> }] : []),
        { title: `#${tk.id}` },
      ]} />
      {/* ADR-230: on a phone the decision comes first, not after two screens of details */}
      {phone && pendingApprovals.map((a) => <ApprovalCard key={a.id} approval={a} />)}
      {/* ADR-140: the result first (goal progress, review conclusion, retrospective); the process below. */}
      <OutcomeCard task={tk} runs={runs.data ?? []} reviews={reviews.data ?? []}
                   onDetails={() => { setTab("reviews"); document.getElementById("task-tabs")?.scrollIntoView({ behavior: "smooth" }); }} />
      <Card title={<Space wrap><span>#{tk.id} {tk.title}</span><StateTag state={tk.state} /><WaitingTag task={tk} />{isGoal && <Tag color="cyan">{t("goal.tag")}</Tag>}{isDoc && <Tag color="purple">{t("task.documentTag")}</Tag>}</Space>}
            extra={<Space wrap><Button size="small" data-testid="export-task" onClick={() => download(`task-${tk.id}-export.json`, { path: `/tasks/${tk.id}/export` }).catch((e: Error) => message.error(e.message))}>{t("task.export")}</Button>{["completed", "failed", "blocked", "cancelled"].includes(tk.state) && !isGoal && <FollowUpButton task={tk} />}{wordsEditable && <Button size="small" data-testid="edit-task" onClick={() => setEditing(true)}>{t("task.edit")}</Button>}{["ready", "draft"].includes(tk.state) && typeof tk.metadata_json.start_at !== "string" && <Dropdown trigger={["click"]}
              menu={{ items: (["h1", "h3", "tonight", "morning"] as const).map((w) => ({ key: w, label: t(`cmd.when.${w}`) })),
                      onClick: ({ key }) => schedule.mutate({ tk, when: key as StartWhen }) }}>
              <Button size="small" data-testid="schedule-task" loading={schedule.isPending}>⏰ {t("task.schedule")}</Button></Dropdown>}<Button size="small" data-testid="clone-task" loading={clone.isPending} onClick={() => clone.mutate(tk.id)}>{t("task.clone")}</Button>{availableActions(tk.state).map((a) => a === "cancel"
              ? <Popconfirm key={a} title={t("task.cancelConfirm").replace("{id}", String(tk.id))} description={t("task.cancelHint")}
                            okButtonProps={{ danger: true }} onConfirm={() => act.mutate({ id: tk.id, action: a })}>
                  <Button size="small" danger data-testid="cancel-task">{t("task.cancel")}</Button></Popconfirm>
              : <Button key={a} size="small" onClick={() => act.mutate({ id: tk.id, action: a })}>
                {t(`task.${a}` as never)}</Button>)}{canDelete(tk.state) && <Popconfirm title={t("task.deleteConfirm").replace("{id}", String(tk.id))}
                description={<div style={{ maxWidth: 320 }}>{t("task.deleteHint")}</div>} okButtonProps={{ danger: true }} onConfirm={() => remove.mutate(tk)}>
                <Button size="small" danger type="text" loading={remove.isPending} data-testid="delete-task">{t("task.delete")}</Button></Popconfirm>}</Space>}>
        {autoStatus(tk, t).map((line) => <Alert key={line} style={{ marginBottom: 8 }} type="info" showIcon data-testid="auto-status" message={line}
          action={line.startsWith("⏰") ? <Button size="small" data-testid="unschedule" loading={unschedule.isPending} onClick={() => unschedule.mutate(tk)}>{t("auto.unschedule")}</Button> : undefined} />)}
        {tk.state_reason && <Alert style={{ marginBottom: 12 }} type={["failed", "blocked"].includes(tk.state) ? "warning" : "info"} message={<span title={tk.state_reason}>{reasonText(tk.state_reason, lang)}</span>}
          description={["failed", "blocked"].includes(tk.state) && failureHint(tk.state_reason) ? <span data-testid="failure-hint">{t(failureHint(tk.state_reason)!)}</span> : undefined} />}
        <PhoneFold id="task-info" label={t("ph.info")}>
        <Descriptions size="small" column={{ xs: 1, md: 2 }} items={[
          { key: "p", label: t("task.project"), children: <Link to={`/board?project=${tk.project_id}`} data-testid="task-project">{projectName}</Link> },
          { key: "c", label: t("task.cycle"), children: `${tk.review_cycle} / ${tk.max_review_cycles}` },
          ...(isGoal ? [
            { key: "pl", label: t("goal.planner"), children: tk.planner_agent_id ? <AgentTag id={tk.planner_agent_id} /> : t("task.auto") },
            { key: "st", label: t("goal.subtasks"), children: subtaskIds.length
                ? <span data-testid="subtask-links">{subtaskIds.map((d) => <Link key={d} to={`/tasks/${d}`}>#{d} </Link>)}</span> : "—" },
          ] : []),
          ...(Number(tk.metadata_json.conversation_id) ? [{ key: "cv", label: t("task.conversation"),   // ADR-225: back to where it was asked for
            children: <Link data-testid="task-conversation" to={`/answers/${Number(tk.metadata_json.conversation_id)}`}>{t("task.openChat")}</Link> }] : []),
          ...(tk.metadata_json.cloned_from ? [{ key: "cl", label: t("task.clonedFrom"), children: <Link data-testid="cloned-from" to={`/tasks/${String(tk.metadata_json.cloned_from)}`}>#{String(tk.metadata_json.cloned_from)}</Link> }] : []),
          ...(tk.metadata_json.follow_up_of ? [{ key: "fu", label: t("followUp.of"), children: <Link data-testid="follow-up-of" to={`/tasks/${String(tk.metadata_json.follow_up_of)}`}>#{String(tk.metadata_json.follow_up_of)}</Link> }] : []),
          ...(parentGoal ? [{ key: "pg", label: t("goal.parent"), children: <Link to={`/tasks/${parentGoal}`}>#{parentGoal}</Link> }] : []),
          ...(isGoal ? [] : [{ key: "d", label: t("task.developer"), children: editable
              ? <Select size="small" style={{ minWidth: 200 }} value={tk.developer_agent_id ?? undefined} placeholder={t("task.auto")} options={agentOpts}
                        onChange={(v) => assign.mutate({ developer_agent_id: v })} />
              : <AgentTag id={tk.developer_agent_id} /> },
          { key: "r", label: t("task.reviewer"), children: editable
              ? <Select size="small" style={{ minWidth: 200 }} value={tk.reviewer_agent_id ?? undefined} placeholder={t("task.auto")} options={agentOpts}
                        onChange={(v) => assign.mutate({ reviewer_agent_id: v })} />
              : <AgentTag id={tk.reviewer_agent_id} /> }]),
          ...(tk.metadata_json.pull_request_url || tk.metadata_json.pushed_branch ? [{ key: "gh", label: t("task.pullRequest"), children: tk.metadata_json.pull_request_url
              ? <a href={String(tk.metadata_json.pull_request_url)} target="_blank" rel="noreferrer" data-testid="pr-link">{String(tk.metadata_json.pull_request_url)}</a>
              : <code>{String(tk.metadata_json.pushed_branch)}</code> }] : []),
          { key: "pr", label: t("task.priority"), children: ["completed", "cancelled"].includes(tk.state) ? tk.priority
              // ADR-122: change it any time before the end; a raised queued task runs next.
              : <Select size="small" style={{ width: 130 }} value={tk.priority} data-testid="task-priority"
                        onChange={(v: number) => setPriority.mutate(v)}
                        options={[1, 2, 3, 4, 5].map((n) => ({ value: n, label: `${n}${n === 1 ? ` · ${t("cmd.urgent")}` : n === 2 ? ` · ${t("cmd.high")}` : ""}` }))} /> },
          { key: "dep", label: t("task.dependsOn"), children: <ChainLinks items={chain.data?.depends_on} fallback={tk.depends_on} /> },
          ...(chain.data?.dependents.length ? [{ key: "dnt", label: t("task.dependents"), children: <ChainLinks items={chain.data.dependents} fallback={[]} /> }] : []),
          ...(usage.data ? [{ key: "budget", label: t("task.usage"), children: <span data-testid="task-usage">{budgetText(usage.data, (k) => t(k as never))}</span> }] : []),
          { key: "s", label: t("task.scenario"), children: String(tk.metadata_json.mock_scenario ?? "reject_once") },
          { key: "u", label: t("ux.updated"), children: fmtTime(tk.updated_at) },
        ]} />
        </PhoneFold>
        <Typography.Paragraph style={{ marginTop: 12, whiteSpace: "pre-wrap" }}>{tk.description}</Typography.Paragraph>
        <VideoLinks text={`${tk.title}\n${tk.description}`} />
        <List size="small" header={t("task.acceptance")} dataSource={tk.acceptance_criteria} renderItem={(c) => <List.Item>{c}</List.Item>} />
      </Card>

      {admin && !isGoal && <TaskMachines task={tk} />}
      {editing && <EditTaskModal task={tk} open={editing} onClose={() => setEditing(false)} />}
      {!phone && pendingApprovals.map((a) => <ApprovalCard key={a.id} approval={a} />)}

      <Card id="task-tabs">
        <Tabs activeKey={tab} onChange={setTab} items={[
          ...(isDoc ? [{ key: "deliverables", label: t("task.deliverables"), children: (
            <DeliverablesView taskId={Number(id)} data={deliverables.data} />) }] : []),
          { key: "reviews", label: t("task.reviews"), children: (
            <Space direction="vertical" style={{ width: "100%" }}>
              {(reviews.data ?? []).length === 0 && <Typography.Text type="secondary">{t("empty")}</Typography.Text>}
              {(reviews.data ?? []).map((r) => <ReviewCard key={r.id} review={r} />)}
            </Space>) },
          { key: "diff", label: t("task.diff"), children: (
            <>
              {lastDev && <Typography.Paragraph type="secondary">run {lastDev.id} · {lastDev.branch} · <code>{shortSha(lastDev.commit_sha)}</code></Typography.Paragraph>}
              <DiffView diff={diff?.content ?? ""} />
            </>) },
          { key: "tests", label: t("task.tests"), children: <pre style={{ whiteSpace: "pre-wrap", fontSize: 12 }}>{tests?.content ?? "—"}</pre> },
          { key: "runs", label: t("task.runs"), children: (
            <Table size="small" rowKey="id" dataSource={runs.data ?? []} pagination={false} className="rt" columns={labeled<Run>([
              { title: t("ux.col.run"), dataIndex: "id", render: (rid: number) => <Link to={`/runs/${rid}`}>#{rid}</Link> },
              { title: t("run.role"), dataIndex: "role", render: (x: string) => <span title={x}>{roleLabel(t, x)}</span> },
              { title: t("run.agent"), dataIndex: "agent_instance_id", render: (a: string) => <AgentTag id={a} /> },
              { title: t("agent.adapter"), dataIndex: "adapter", render: (x: string, r: Run) => <AdapterTag adapter={x} degraded={r.degraded_reason} /> },
              { title: t("task.cycle"), dataIndex: "cycle" },
              { title: t("ux.col.attempt"), dataIndex: "attempt" },
              { title: t("run.status"), dataIndex: "status", render: (s: string) => <Tag color={s === "succeeded" ? "green" : s === "failed" ? "red" : s === "running" ? "blue" : "default"} title={s}>{runStatusLabel(t, s)}</Tag> },
              { title: t("ux.col.commit"), dataIndex: "commit_sha", render: shortSha },
              { title: t("ux.col.error"), dataIndex: "error" },
              { title: t("ux.col.started"), dataIndex: "started_at", render: fmtTime },
            ])} />) },
          { key: "timeline", label: t("task.timeline"), children: <><NoteBox taskId={tk.id} /><Timeline events={events.data ?? []} /></> },
          { key: "approvals", label: t("task.approvals"), children: (
            <Space direction="vertical" style={{ width: "100%" }}>
              {(approvals.data ?? []).map((a) => <ApprovalCard key={a.id} approval={a} />)}
            </Space>) },
        ]} />
      </Card>
    </Space>
  );
}

/** "1,200 / 5,000 tokens · $0.40 / no budget", with "(default)" when the platform default applies. */
export function budgetText(u: TaskUsage, tr: (key: string) => string): string {
  const part = (used: string, budget: number, fmt: (n: number) => string, source: string) =>
    `${used} / ${budget ? fmt(budget) : tr("task.noBudget")}${budget && source === "default" ? ` ${tr("task.budgetDefault")}` : ""}`;
  return `${part(u.tokens.toLocaleString("en-US"), u.token_budget, (n) => n.toLocaleString("en-US"), u.token_budget_source)} tokens · `
    + part(`$${u.cost_usd.toFixed(2)}`, u.cost_budget_usd, (n) => `$${n.toFixed(2)}`, u.cost_budget_usd_source);
}
