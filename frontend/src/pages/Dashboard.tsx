import { day, dayTime, hhmm, hhmmss } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Drawer, Popconfirm } from "antd";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, download, post } from "../api/client";
import type { Dashboard, LearningOverview, Run, Task, TaskEvent } from "../api/types";
import { attnDetail, fill, type AttentionItem } from "../components/Attention";
import { ChatWindow } from "../components/Chat";
import { CommandBar } from "../components/CommandBar";
import { WaitingCard } from "../components/WaitingCard";
import { usePhone } from "../features/phone";
import { useWaiting } from "../features/useWaiting";
import { ApprovalCard } from "../components/ApprovalCard";
import { MissedBanner } from "../components/MissedBanner";
import { looked } from "../features/missed";
import { UsageTrend } from "../components/UsageTrend";
import { SelfCheckButton } from "../components/SelfCheck";
import { GettingStarted } from "../components/GettingStarted";
import { fmtNum } from "../components/common";
import { useI18n } from "../locales/i18n";
import { approvedWaiting, availableActions } from "../features/taskActions";
import { autoText, isAuto } from "../features/autoEvents";
import { filterEvents, type EventFilter } from "../components/EventList";
import { categoryLabel, eventLabel, healthLabel, reasonText, stateLabel, verdictLabel } from "../features/labels";
import { useTaskAction } from "../features/useTaskAction";
import type { AgentStat } from "./Agents";
import { QuotaBadge } from "../components/QuotaBadge";
import { PanelSizeProvider, usePanelSizes, useResizable } from "../features/panelSize";
import "../command.css";
import "../chat.css";

type T = ReturnType<typeof useI18n>["t"];
const LIVE = { refetchInterval: 15_000 };
/** The socket announces every change of these at once (ADR-193, ws.py); the poll is only a safety net. */
const ANNOUNCED = { refetchInterval: 60_000 };
/** Announced too, but for the heartbeat of a run and what an approved task waits for: polled while there is one. */
const RUNNING = { refetchInterval: (q: { state: { data?: Run[] } }) => (Array.isArray(q.state.data) && !q.state.data.length ? 60_000 : 15_000) };
const FLOWING = { refetchInterval: (q: { state: { data?: Task[] } }) =>
  (Array.isArray(q.state.data) && !q.state.data.some((x) => FLOW_STATES.has(x.state)) ? 60_000 : 15_000) };
const BATCH_KEY = "aiops.cc.batch";

const n = (v: unknown) => Number(v ?? 0) || 0;
function since(iso: string | null | undefined, now: number) {
  if (!iso) return "—";
  const s = Math.max(0, Math.round((now - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
}

function useNow(ms = 1000) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const id = setInterval(() => setNow(Date.now()), ms); return () => clearInterval(id); }, [ms]);
  return now;
}

/** `quiet` (ADR-228): the panel has nothing to show; it folds to its title and these few words. */
function Panel({ title, en, extra, children, className, testId, quiet, fold }: {
  title: string; en: string; extra?: React.ReactNode; children: React.ReactNode; className?: string; testId?: string; quiet?: string | false; fold?: boolean;
}) {
  const { t } = useI18n();
  const rz = useResizable(testId, { label: t("cc.resizeHandle") });
  const [open, setOpen] = useState(() => { try { return localStorage.getItem(`aiops.fold.${testId}`) === "1"; } catch { return false; } });
  const toggle = () => { setOpen(!open); try { localStorage.setItem(`aiops.fold.${testId}`, open ? "0" : "1"); } catch { /* private mode */ } };
  if (quiet) return (
    <section className={`cc-panel cc-quiet ${className ?? ""}`} data-testid={testId}>
      <div className="cc-ph"><span className="cc-bar" /><h3>{title}</h3><span className="cc-quiet-t">{quiet}</span>
        {extra && <span className="cc-extra">{extra}</span>}</div>
    </section>
  );
  return (
    <section ref={rz.ref} className={`cc-panel ${className ?? ""} ${rz.className} ${fold ? `cc-fold ${open ? "open" : ""}` : ""}`} style={rz.style} data-testid={testId}>
      <div className="cc-ph"><span className="cc-bar" /><h3>{title}</h3>
        {/* ADR-230: on a phone these panels are one row each until tapped; the button exists only there (mobile.css) */}
        {fold && <button type="button" className="cc-fold-btn" aria-expanded={open} aria-label={title} onClick={toggle} data-testid={`${testId}-fold`}>›</button>}
        <span className="cc-en">{en}</span>
        {extra && <span className="cc-extra">{extra}</span>}</div>
      <div className="cc-pbody">{children}</div>
      {rz.handle}
    </section>
  );
}

/** Health with an icon-like dot and a word, never colour alone. */
function Health({ health, enabled, t }: { health: string; enabled: boolean; t: T }) {
  if (!enabled) return <span className="cc-health"><span className="cc-dot" />{t("cc.disabled")}</span>;
  const cls = health === "healthy" ? "good" : health === "unhealthy" ? "crit" : health === "degraded" ? "warn" : "";
  return <span className="cc-health"><span className={`cc-dot ${cls}`} />{healthLabel(t, health)}</span>;
}

/** Concurrency in use, as a ring: active / max. Spins while the agent is working. */
function Ring({ active, max }: { active: number; max: number }) {
  const r = 20, c = 2 * Math.PI * r, f = max > 0 ? Math.min(1, active / max) : 0;
  return (
    <svg className="cc-ring" width={52} height={52} viewBox="0 0 52 52" role="img" aria-label={`${active}/${max}`}>
      <circle cx={26} cy={26} r={r} fill="none" stroke="rgba(255,255,255,0.08)" strokeWidth={4} />
      {active > 0 && <circle className="spin" cx={26} cy={26} r={24.5} fill="none" stroke="rgba(62,224,255,0.35)" strokeWidth={1} strokeDasharray="4 6" />}
      <circle cx={26} cy={26} r={r} fill="none" stroke="#3ee0ff" strokeWidth={4} strokeLinecap="round"
              strokeDasharray={`${f * c} ${c}`} transform="rotate(-90 26 26)" style={{ filter: "drop-shadow(0 0 4px #3ee0ff)" }} />
      <text x={26} y={30} textAnchor="middle" fontSize={12} fill="#fff" fontFamily="var(--cc-mono)">{active}/{max}</text>
    </svg>
  );
}

function toggleFullscreen() {
  const el = document.querySelector(".cc");
  if (document.fullscreenElement) void document.exitFullscreen?.();
  else void (el as HTMLElement | null)?.requestFullscreen?.();
}

/** Stop everything / carry on (ADR-083). Both ask first. */
function StopAll({ onHold, t }: { onHold: boolean; t: T }) {
  const qc = useQueryClient();
  const { message } = App.useApp();
  const act = useMutation({
    mutationFn: () => post<{ paused?: number[]; resumed?: number[] }>(onHold ? "/tasks/resume-all" : "/tasks/pause-all"),
    onSuccess: (r) => {
      message.success(t(onHold ? "cc.resumedAll" : "cc.pausedAll").replace("{n}", String((r.paused ?? r.resumed ?? []).length)));
      qc.invalidateQueries();
    },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <Popconfirm title={t(onHold ? "cc.resumeAllConfirm" : "cc.pauseAllConfirm")} onConfirm={() => act.mutate()}>
      <button type="button" className={`cc-status cc-fs ${onHold ? "cc-hold" : ""}`} data-testid="cc-stop-all" disabled={act.isPending}>
        {onHold ? `▶ ${t("cc.resumeAll")}` : `⏸ ${t("cc.pauseAll")}`}
      </button>
    </Popconfirm>
  );
}

/** Retry every failed task at once (ADR-088); tasks that cannot be retried are named in the message. */
function RetryFailed({ n, t }: { n: number; t: T }) {
  const qc = useQueryClient();
  const { message } = App.useApp();
  const act = useMutation({
    mutationFn: () => post<{ retried: number[]; skipped: { task_id: number; error: string }[] }>("/tasks/retry-failed"),
    onSuccess: (r) => {
      message.success(t("cc.retriedFailed").replace("{n}", String(r.retried.length)));
      if (r.skipped.length) message.warning(t("cc.retrySkipped").replace("{list}", r.skipped.map((x) => `#${x.task_id} ${x.error}`).join("；")), 8);
      qc.invalidateQueries();
    },
    onError: (e: Error) => message.error(e.message),
  });
  if (!n) return null;
  return (
    <Popconfirm title={t("cc.retryFailedConfirm").replace("{n}", String(n))} onConfirm={() => act.mutate()}>
      <button type="button" className="cc-status cc-fs" data-testid="cc-retry-failed" disabled={act.isPending}>↻ {t("cc.retryFailed").replace("{n}", String(n))}</button>
    </Popconfirm>
  );
}

function EditingRoot({ children }: { children: React.ReactNode }) {
  const ps = usePanelSizes();
  return <div className={`cc ${ps?.editing ? "cc-editing" : ""}`} data-testid="command-center">{children}</div>;
}

/** Turns the drag handles on for every panel (ADR-127); "reset" puts all sizes back. */
function ResizeMode({ t }: { t: T }) {
  const ps = usePanelSizes();
  if (!ps) return null;
  const any = Object.keys(ps.sizes).length > 0;
  return (
    <>
      {(ps.editing || any) && (
        <Popconfirm title={t("cc.resizeResetConfirm")} onConfirm={ps.reset} disabled={!any}>
          <button type="button" className="cc-status cc-fs cc-rz-btn" data-testid="cc-resize-reset" disabled={!any}>↺ {t("cc.resizeReset")}</button>
        </Popconfirm>)}
      <button type="button" className={`cc-status cc-fs cc-rz-btn ${ps.editing ? "on" : ""}`} data-testid="cc-resize-mode"
              aria-pressed={ps.editing} title={t("cc.resizeHint")} onClick={() => ps.setEditing(!ps.editing)}>
        ⤡ {ps.editing ? t("cc.resizeDone") : t("cc.resize")}
      </button>
    </>
  );
}

function Header({ items, online, onHold, failed, scheduled, t }: { items: AttentionItem[] | undefined; online: boolean; onHold: boolean; failed: number;
  scheduled?: { count: number; next_at: string | null }; t: T }) {
  const now = useNow();
  const d = new Date(now);
  const errors = items?.filter((i) => i.severity === "error").length ?? 0;
  const state = !items ? ["", t("cc.checking")] : errors ? ["crit", t("cc.statusErrors").replace("{n}", String(errors))]
    : items.length ? ["warn", t("cc.statusWarn").replace("{n}", String(items.length))] : ["good", t("cc.statusOk")];
  return (
    <header className="cc-head">
      <div className="cc-title"><b>{t("cc.title")}</b><span>AI OPS · COMMAND CENTER</span></div>
      <div className="cc-status" data-testid="cc-status"><span className={`cc-dot ${state[0]}`} />{state[1]}</div>
      <div className="cc-head-right">
        {scheduled?.count ? <Link to="/board?q=定时" className="cc-status cc-fs" data-testid="cc-scheduled" title={t("cmd.when.hint")}>
          {t("cc.scheduled").replace("{n}", String(scheduled.count)).replace("{time}", dayTime(scheduled.next_at))}</Link> : null}
        <SelfCheckButton online={online} t={t} />
        <RetryFailed n={failed} t={t} />
        <StopAll onHold={onHold} t={t} />
        <ResizeMode t={t} />
        <button type="button" className="cc-status cc-fs" onClick={toggleFullscreen} data-testid="cc-fullscreen">⛶ {t("cc.fullscreen")}</button>
        <div className="cc-status cc-link"><span className={`cc-dot ${online ? "live" : "warn"}`} />{online ? t("cc.linkLive") : t("ws.offline")}</div>
        <div className="cc-clock"><span className="cc-num">{hhmmss(d)}</span>
          <small>{day(d)} · UTC {d.toISOString().slice(11, 19)}</small></div>
      </div>
    </header>
  );
}

function Kpis({ data, t }: { data: Dashboard; t: T }) {
  const s = data.task_states;
  const w = useWaiting();   // ADR-225: the same number as the tab badge and the inbox, chat steps and commands included
  const waiting = w.ready ? w.count : data.pending_approvals;
  const problems = n(s.failed) + n(s.blocked);
  // ADR-193: this tile counts every project. Name where the problems are (the old "近 7 天失败 Run 22" read like
  // a second count that the board never showed) and open the board on that project, or on 全部项目.
  const where = data.problem_projects ?? [];
  const problemsSub = !problems ? t("cc.kProblemsNone")
    : where.length ? t("cc.kProblemsWhere").replace("{p}", where.map((p) => `${p.name} ${p.failed + p.blocked}`).join("、"))
    : t("cc.kProblemsSub").replace("{n}", String(data.failed_runs_7d ?? data.failed_runs));
  const problemsTo = where.length === 1 ? `/board?project=${where[0].project_id}` : "/board";
  const tiles: [string, number, string, string, string][] = [
    [t("cc.kRunning"), data.running_runs, "#3ee0ff", t("cc.kRunningSub"), "/board"],
    [t("cc.kQueued"), n(s.queued), "#7c8cff", t("cc.kQueuedSub").replace("{n}", String(data.queued_jobs)), "/board"],
    [t("cc.kReviewing"), n(s.reviewing) + n(s.rework), "#b48cff", t("cc.kReviewingSub").replace("{n}", String(n(s.rework))), "/reviews"],
    [t("cc.kApprovals"), waiting, waiting ? "#fbb315" : "#3ee0ff",
      w.items.length ? t("wait.kAll").replace("{a}", String(w.approvals.length)).replace("{b}", String(w.items.length)) : t("cc.kApprovalsSub"), "/approvals"],
    [t("cc.kProblems"), problems, problems ? "#dc3c3d" : "#0aac23", problemsSub, problemsTo],
    [t("cc.kDone"), n(s.completed), "#0aac23", t("cc.kDoneSub").replace("{n}", String(data.projects)), "/projects"],
  ];
  const rz = useResizable("cc-kpis", { label: t("cc.resizeHandle") });
  return (
    <div ref={rz.ref} className={`cc-kpis ${rz.className}`} style={rz.style} data-testid="cc-kpis">
      {tiles.map(([label, value, color, sub, to]) => (
        <Link to={to} className="cc-kpi" key={label} style={{ ["--k" as string]: color }} data-testid="cc-kpi">
          <label>{label}</label><span className={`cc-num ${value ? "glow" : ""}`}>{value}</span><small title={sub}>{sub}</small>
        </Link>
      ))}
      {rz.handle}
    </div>
  );
}

/** Runs executing right now, with their task titles (shared by the fleet and the live list). */
function useRunning() {
  const { data: runs } = useQuery({ queryKey: ["runs", "running"], queryFn: () => api<Run[]>("/runs?status=running&limit=50"), ...RUNNING });
  const { data: tasks } = useQuery({ queryKey: ["tasks", "recent"], queryFn: () => api<Task[]>("/tasks?limit=300"), ...FLOWING });
  const title = new Map((tasks ?? []).map((x) => [x.id, x.title]));
  return { runs, title };
}

const ROLE_KEY: Record<string, string> = { developer: "cc.role.developer", reviewer: "cc.role.reviewer", planner: "cc.role.planner",
  tester: "cc.role.tester", fixer: "cc.role.fixer", challenger: "cc.role.challenger" };

function Fleet({ data, t }: { data: Dashboard; t: T }) {
  const { runs, title } = useRunning();
  const qc = useQueryClient();
  const { message } = App.useApp();
  const { data: stats } = useQuery({ queryKey: ["agent-stats", 7], queryFn: () => api<{ agents: AgentStat[] }>("/stats/agents?days=7"), ...LIVE });
  const seed = useMutation({
    mutationFn: () => post("/demo/seed"),
    onSuccess: () => { message.success(t("dash.seeded")); qc.invalidateQueries(); },
    onError: (e: Error) => message.error(e.message),
  });
  const by = new Map((stats?.agents ?? []).map((a) => [a.agent_id, a]));
  // Disabled agents are left out of the overview (the owner, 6 Dec: keep it simple); they stay in the Agent centre.
  const agents = data.agents.filter((a) => a.enabled).sort((a, b) => b.active_runs - a.active_runs);
  const off = data.agents.length - agents.length;
  const online = agents.filter((a) => a.health === "healthy").length;
  return (
    <Panel title={t("cc.fleet")} en="AGENT FLEET" testId="cc-fleet" fold
           extra={<><span className="cc-num">{online}/{agents.length} {t("cc.online")}</span>
             {off > 0 && <Link to="/agents" className="cc-off-count" data-testid="cc-fleet-off">{t("cc.offCount").replace("{n}", String(off))}</Link>}
             <Button size="small" type="text" loading={seed.isPending} onClick={() => seed.mutate()} style={{ color: "var(--cc-dim)" }}>{t("dash.seed")}</Button></>}>
      <div className="cc-agents">
        {agents.length === 0 && <Link to="/agents" className="cc-empty" data-testid="cc-fleet-none">{t("cc.noEnabledAgents")}</Link>}
        {agents.map((a) => {
          const st = by.get(a.id);
          return (
            <Link to="/agents" key={a.id} className={`cc-agent ${a.enabled ? "" : "off"}`}>
              <Ring active={a.active_runs} max={a.max_concurrency} />
              <div className="cc-meta">
                <div className="cc-name">{a.display_name || a.id}</div>
                <div className="cc-sub">{a.provider_id} <span className={`cc-badge ${a.adapter === "mock" ? "mock" : "real"}`}>{a.adapter === "mock" ? "MOCK" : a.adapter.toUpperCase()}</span></div>
                <div className="cc-line">
                  <Health health={a.health} enabled={a.enabled} t={t} />
                  <span>{t("cc.success7d")} <b>{st?.success_rate == null ? "—" : `${Math.round(st.success_rate * 100)}%`}</b></span>
                  <span>Run <b>{st?.runs ?? 0}</b></span>
                  {a.enabled && <span data-testid={`cc-backlog-${a.id}`}>{t("cc.backlog")} <b>{a.backlog ?? 0}</b></span>}
                  {a.off_hours && <span className="cc-limited" data-testid={`cc-offhours-${a.id}`}>🌙 {t("cc.offHours")}</span>}
                  {a.limited_until && <span className="cc-limited" data-testid={`cc-limited-${a.id}`}>⏸ {t("cc.limitedUntil")
                    .replace("{t}", hhmm(a.limited_until))}</span>}
                  {a.enabled && a.adapter !== "mock" && <span data-testid={`cc-agent-usage-${a.id}`}>24h <b>{(a.tokens_24h ?? 0).toLocaleString()}</b>
                    {a.token_limit ? ` / ${a.token_limit.toLocaleString()}` : ""}</span>}
                  {a.enabled && <QuotaBadge q={a.quota} testId={`cc-quota-${a.id}`} agentId={a.id} />}
                </div>
                {a.enabled && (() => {
                  const mine = (runs ?? []).filter((r) => r.agent_instance_id === a.id);
                  if (!mine.length) return <div className="cc-doing idle">{t("cc.idle")}</div>;
                  return mine.map((r) => (
                    <div className="cc-doing" key={r.id} data-testid={`cc-doing-${a.id}`}>
                      ▶ {t((ROLE_KEY[r.role] ?? "cc.role.developer") as Parameters<T>[0])} #{r.task_id} {title.get(r.task_id) ?? ""}
                    </div>));
                })()}
              </div>
            </Link>
          );
        })}
      </div>
    </Panel>
  );
}

const STAGES: { key: string; states: string[]; tone?: "hot" | "waiting" }[] = [
  { key: "ready", states: ["draft", "ready"] },
  { key: "queued", states: ["queued"] },
  { key: "running", states: ["running"], tone: "hot" },
  { key: "reviewing", states: ["reviewing", "rework"], tone: "hot" },
  // ADR-193: a task waiting for a tool approval sits in the board's 待审批 column, so it is counted here too.
  { key: "awaiting_approval", states: ["awaiting_approval", "awaiting_tool_approval"], tone: "waiting" },
  { key: "completed", states: ["completed"] },
];

function Pipeline({ data, t }: { data: Dashboard; t: T }) {
  const s = data.task_states;
  // ADR-197: approved tasks that only wait for the local CI agent or the merge are not 待批; the board shows them
  // under 审核 / CI, so they are counted there here too.
  const moved = n(data.delivering);
  const shift: Record<string, number> = { reviewing: moved, awaiting_approval: -moved };
  const side: [string, number, string][] = [
    [t("cc.sFailed"), n(s.failed), "crit"], [t("cc.sBlocked"), n(s.blocked), "crit"],
    [t("cc.sPaused"), n(s.paused), "warn"], [t("cc.sCancelled"), n(s.cancelled), ""],
  ];
  return (
    <Panel title={t("cc.pipeline")} en="TASK PIPELINE" testId="cc-pipeline" fold extra={<Link to="/board">{t("cc.openBoard")}</Link>}>
      <div className="cc-pipe">
        {STAGES.map((st) => {
          const v = st.states.reduce((acc, k) => acc + n(s[k]), 0) + (shift[st.key] ?? 0);
          return (
            <Link to="/board" key={st.key} className={`cc-stage ${v && st.tone ? st.tone : ""}`} data-testid={`cc-stage-${st.key}`}>
              <div className="cc-node cc-num">{v}</div>
              <div className="cc-label">{t(`cc.st.${st.key}` as Parameters<T>[0])}</div>
            </Link>
          );
        })}
      </div>
      <div className="cc-pipe-side">
        {side.map(([label, v, tone]) => (
          <span className="cc-chip" key={label}><span className={`cc-dot ${v ? tone : ""}`} />{label} <b>{v}</b></span>
        ))}
      </div>
    </Panel>
  );
}

function LiveRuns({ t }: { t: T }) {
  const now = useNow();
  const { runs, title } = useRunning();
  return (
    <Panel title={t("cc.liveRuns")} en="LIVE OPERATIONS" testId="cc-runs" quiet={!runs?.length && t("cc.noRuns")} extra={<span className="cc-num">{runs?.length ?? 0}</span>}>
      {!runs?.length ? null : (
        <div className="cc-list">
          {runs.map((r) => (
            <Link to={`/runs/${r.id}`} key={r.id} className="cc-row" style={{ ["--r" as string]: "#3ee0ff" }}>
              <div className="cc-grow">
                <div className="cc-t">#{r.task_id} {title.get(r.task_id) ?? ""}</div>
                <div className="cc-s">{r.agent_instance_id} · {t((ROLE_KEY[r.role] ?? "cc.role.developer") as Parameters<T>[0])} · {t("cc.cycle")} {r.cycle} · {r.adapter === "mock" ? "MOCK" : r.adapter}
                  {r.degraded_reason ? ` · ${t("cc.degraded")}` : ""}</div>
                <div className="cc-scanbar" />
              </div>
              <div style={{ textAlign: "right" }}>
                <div className="cc-num">{since(r.started_at, now)}</div>
                <div className="cc-s">♥ {since(r.last_heartbeat_at, now)}</div>
              </div>
            </Link>
          ))}
        </div>
      )}
    </Panel>
  );
}

type Step = { key: string; agent: string | null; status: "done" | "active" | "todo" | "fail" | "skip" };
const FLOW_STATES = new Set(["queued", "running", "awaiting_tool_approval", "reviewing", "rework", "awaiting_approval", "blocked", "paused", "failed"]);

/** Where each in-flight task is: develop → pro review → con review → approval, and who does each step. */
export function taskSteps(task: Task, runs: Run[]): Step[] {
  const mine = runs.filter((r) => r.task_id === task.id);
  const cycle = Math.max(0, ...mine.map((r) => r.cycle));
  const last = (role: string) => mine.filter((r) => r.role === role && r.cycle === cycle).sort((a, b) => b.id - a.id)[0];
  const st = (role: string): Step["status"] => {
    const r = last(role);
    return !r ? "todo" : r.status === "running" ? "active" : r.status === "succeeded" ? "done" : "fail";
  };
  const dev = last("developer") ?? last("fixer");
  const steps: Step[] = [
    { key: "developer", agent: task.developer_agent_id, status: dev ? st(dev.role) : (task.state === "running" ? "active" : "todo") },
    { key: "reviewer", agent: task.reviewer_agent_id, status: st("reviewer") },
  ];
  if (task.metadata_json?.challenge) steps.push({ key: "challenger", agent: task.challenger_agent_id ?? null, status: st("challenger") });
  // ADR-197: an approved task that waits for the local CI agent shows the approval done and CI as the live step.
  const approved = approvedWaiting(task);
  steps.push({ key: "approval", agent: null, status: approved ? "done" : task.state === "awaiting_approval" ? "active" : "todo" });
  if (approved) steps.push({ key: "ci", agent: null, status: task.waiting_on === "local_ci" ? "active" : "done" });
  if (task.state === "rework") steps[0].status = "active";
  if (task.state === "awaiting_approval") steps.forEach((x) => { if (x.key !== "approval" && x.key !== "ci" && x.status === "todo") x.status = "skip"; });
  return steps;
}

const STEP_ICON: Record<Step["status"], string> = { done: "✓", active: "◉", todo: "○", fail: "✕", skip: "–" };

/** Pause / resume / retry / cancel right on the task-flow row (ADR-074); cancel asks first. */
function FlowActions({ task, t }: { task: Task; t: T }) {
  const act = useTaskAction();
  const stop = (e: React.SyntheticEvent) => { e.preventDefault(); e.stopPropagation(); };
  const actions = availableActions(task.state).filter((a) => a !== "start");
  const qc = useQueryClient();
  // ADR-123: "run this next" from the overview: queued tasks can jump to priority 1.
  const urgent = useMutation({ mutationFn: () => post(`/tasks/${task.id}/priority`, { priority: 1 }), onSuccess: () => qc.invalidateQueries() });
  if (!actions.length) return null;
  return (
    <span className="cc-flow-acts" onClick={stop} data-testid={`cc-flow-acts-${task.id}`}>
      {task.state === "queued" && task.priority > 1 && (
        <button type="button" className="cc-chip" disabled={urgent.isPending} data-testid={`cc-flow-urgent-${task.id}`}
                onClick={(e) => { stop(e); urgent.mutate(); }}>↑ {t("cmd.urgent")}</button>)}
      {actions.map((a) => {
        const btn = (
          <button type="button" key={a} className={`cc-chip ${a === "cancel" ? "danger" : ""}`} disabled={act.isPending}
                  data-testid={`cc-flow-${a}-${task.id}`}
                  onClick={a === "cancel" ? undefined : (e) => { stop(e); act.mutate({ id: task.id, action: a }); }}>
            {t(`task.${a}` as Parameters<T>[0])}
          </button>
        );
        return a === "cancel"
          ? <Popconfirm key={a} title={t("cc.cancelConfirm")} onConfirm={() => act.mutate({ id: task.id, action: a })}>{btn}</Popconfirm>
          : btn;
      })}
    </span>
  );
}

function TaskFlow({ t }: { t: T }) {
  const { data: tasks } = useQuery({ queryKey: ["tasks", "recent"], queryFn: () => api<Task[]>("/tasks?limit=300"), ...FLOWING });
  const { data: runs } = useQuery({ queryKey: ["runs", "recent"], queryFn: () => api<Run[]>("/runs?limit=300"), ...ANNOUNCED });
  const active = (tasks ?? []).filter((x) => FLOW_STATES.has(x.state)).sort((a, b) => b.id - a.id).slice(0, 10);
  return (
    <Panel title={t("cc.flow")} en="TASK FLOW" testId="cc-flow" quiet={!active.length && t("cc.noFlow")} extra={<span className="cc-num">{active.length}</span>}>
      {!active.length ? null : (
        <div className="cc-list">
          {active.map((task) => (
            <Link to={`/tasks/${task.id}`} key={task.id} className="cc-row cc-flowrow" data-testid={`cc-flow-${task.id}`}>
              <div className="cc-grow">
                <div className="cc-t">#{task.id} {task.title} <span className="cc-s">· {task.waiting_on && task.waiting_on !== "approval" ? t(`wait.${task.waiting_on}`) : stateLabel(t, task.state)}{task.review_cycle ? ` · ${t("cc.cycle")} ${task.review_cycle}` : ""}</span>
                  <FlowActions task={task} t={t} /></div>
                <div className="cc-steps">
                  {taskSteps(task, runs ?? []).map((step) => (
                    <span key={step.key} className={`cc-step ${step.status}`}>
                      {STEP_ICON[step.status]} {t(`cc.step.${step.key}` as Parameters<T>[0])}{step.agent ? <em> {step.agent}</em> : null}
                    </span>
                  ))}
                </div>
              </div>
            </Link>
          ))}
        </div>
      )}
    </Panel>
  );
}

function attnLink(item: AttentionItem) {
  if (item.kind === "old_approval") return "/approvals";
  if (item.run_id) return `/runs/${item.run_id}`;
  if (item.task_id) return `/tasks/${item.task_id}`;
  if (item.agent_id) return "/agents";
  return "/";
}

function AttentionPanel({ items, t }: { items: AttentionItem[] | undefined; t: T }) {
  const { lang } = useI18n();
  return (
    <Panel title={t("attn.title")} en="ALERTS" testId="attention" quiet={items?.length === 0 && t("attn.none")}
           extra={items?.length ? <span className="cc-num">{items.length}</span> : null}>
      {!items?.length ? null : (
        <div className="cc-list">
          {items.map((item, i) => {
            const err = item.severity === "error";
            const { reason, hint } = attnDetail(item, lang, t);
            return (
              <Link to={attnLink(item)} key={i} className="cc-row" style={{ ["--r" as string]: err ? "#dc3c3d" : "#fbb315" }}>
                <span className="cc-sev" style={{ color: err ? "#ff7b7b" : "#fbb315" }}>{err ? "▲" : "●"} {t(err ? "attn.error" : "attn.warning")}</span>
                <div className="cc-grow" style={{ whiteSpace: "normal" }}>{fill(t(`attn.${item.kind}` as Parameters<T>[0]), item)}
                  <span style={{ color: "var(--cc-dim)" }}>{reason}</span>
                  {hint && <div className="cc-s" data-testid="attn-hint">{hint}</div>}
                  {typeof item.waiting === "string" && item.waiting && <div className="cc-s" data-testid="attn-waiting">{fill(t("attn.waitingOn"), item)}</div>}</div>
              </Link>
            );
          })}
        </div>
      )}
    </Panel>
  );
}

export interface Digest {
  hours: number; since: string; until: string; created: number; auto_started: number; auto_retried: number; findings: number;
  pending_approvals: number; review_verdicts: Record<string, number>;
  auto_resumed?: number; failovers?: number; scheduled_started?: number;
  upcoming?: { task_id: number; title: string; start_at: string }[];
  delivered: { task_id: number; title: string; at: string; merge_commit_sha: string | null; pull_request_url: string | null }[];
  stuck: { task_id: number; title: string; state: string; reason: string }[];
  agents: { agent_id: string; runs: number; succeeded: number; failed: number; tokens: number; cost_usd: number | null }[];
}

/** "While you were away" (ADR-073): the last 24 hours (or 12 / 72) in one panel, downloadable as Markdown. */
function DigestPanel({ t }: { t: T }) {
  const { lang } = useI18n();
  const [hours, setHours] = useState(24);
  const { message } = App.useApp();
  const { data } = useQuery({ queryKey: ["digest", hours], queryFn: () => api<Digest>(`/reports/digest?hours=${hours}`), refetchInterval: 60_000 });
  const save = () => download(`aiops-digest-${new Date().toISOString().slice(0, 10)}.md`, { path: `/reports/digest.md?hours=${hours}` })
    .catch((e: Error) => message.error(e.message));
  const still = !!data?.delivered && !data.delivered.length && !data.stuck.length && !data.created && !data.auto_retried && !data.upcoming?.length
    && !data.auto_resumed && !data.failovers && !data.scheduled_started;
  return (
    <Panel title={t("digest.title")} en="WHILE YOU WERE AWAY" testId="cc-digest" quiet={still && t("digest.quiet")}
           extra={<span className="cc-digest-opts">
             {[12, 24, 72, 168].map((h) => <button type="button" key={h} className={`cc-chip ${h === hours ? "on" : ""}`}
               onClick={() => setHours(h)} data-testid={`digest-${h}`}>{h === 168 ? "7d" : `${h}h`}</button>)}
             <button type="button" className="cc-chip" onClick={() => void save()} data-testid="digest-md">⤓ MD</button></span>}>
      {!data?.delivered ? null : <>
        <div className="cc-digest-nums">
          {([[t("digest.delivered"), data.delivered.length, "#0aac23"], [t("digest.stuck"), data.stuck.length, data.stuck.length ? "#dc3c3d" : "#3ee0ff"],
             [t("digest.created"), data.created, "#7c8cff"], [t("digest.retried"), data.auto_retried, "#fbb315"]] as [string, number, string][])
            .map(([label, v, c]) => <div key={label}><span className="cc-num" style={{ color: c }}>{v}</span><small>{label}</small></div>)}
        </div>
        {(data.auto_resumed || data.failovers || data.scheduled_started) ? <div className="cc-s" data-testid="digest-self">
          {t("digest.self").replace("{resumed}", String(data.auto_resumed ?? 0)).replace("{moved}", String(data.failovers ?? 0))
            .replace("{scheduled}", String(data.scheduled_started ?? 0))}</div> : null}
        <div className="cc-list">
          {(data.upcoming ?? []).slice(0, 5).map((x) => (
            <Link key={`u${x.task_id}`} to={`/tasks/${x.task_id}`} className="cc-row" style={{ ["--r" as string]: "#3ee0ff" }}>
              <div className="cc-grow"><div className="cc-t">⏰ #{x.task_id} {x.title}</div>
                <div className="cc-s">{dayTime(x.start_at)}</div></div>
            </Link>))}
          {data.stuck.map((x) => (
            <Link key={`s${x.task_id}`} to={`/tasks/${x.task_id}`} className="cc-row" style={{ ["--r" as string]: "#dc3c3d" }}>
              <div className="cc-grow"><div className="cc-t">#{x.task_id} {x.title}</div><div className="cc-s">{stateLabel(t, x.state)} {x.reason && `· ${reasonText(x.reason, lang)}`}</div></div>
            </Link>))}
          {data.delivered.slice(-8).reverse().map((x) => (
            <Link key={`d${x.task_id}`} to={`/tasks/${x.task_id}`} className="cc-row" style={{ ["--r" as string]: "#0aac23" }}>
              <div className="cc-grow"><div className="cc-t">✓ #{x.task_id} {x.title}</div>
                <div className="cc-s">{dayTime(x.at)}</div></div>
            </Link>))}
          {data.delivered.length === 0 && data.stuck.length === 0 && <div className="cc-empty">{t("digest.quiet")}</div>}
        </div>
      </>}
    </Panel>
  );
}

/** Everything that has stopped for the owner (ADR-225): a chat step or a command is answered right in the row, a
 * task approval opens its card. */
function ApprovalsPanel({ t }: { t: T }) {
  const now = useNow(10_000);
  const { approvals, items, count, ready } = useWaiting();
  // ADR-065: decide right here: the full approval card (diff, tests, pro/con, gap checklist) in a drawer.
  const [openId, setOpenId] = useState<number | null>(null);
  const phone = usePhone();
  const open = approvals.find((a) => a.id === openId) ?? null;
  return (
    <Panel title={t("cc.approvals")} en="AWAITING DECISION" testId="cc-approvals" className={count ? "cc-needs" : ""} quiet={ready && !count && t("wait.none")}
           extra={<>{count > 0 && <span className="cc-num">{count}</span>} <Link to="/approvals">{t("cc.open")}</Link></>}>
      {count === 0 ? null : (
        <div className="cc-list">
          {items.map((w) => <WaitingCard key={w.key} item={w} />)}
          {approvals.slice(0, 8).map((a) => (
            <a key={a.id} className="cc-row" style={{ ["--r" as string]: "#fbb315" }} data-testid={`cc-approval-${a.id}`}
               onClick={(e) => { e.preventDefault(); setOpenId(a.id); looked([`/approvals?focus=${a.id}`]); }} href={`/approvals?focus=${a.id}`}>
              <div className="cc-grow"><div className="cc-t">#{a.task_id} {a.task_title ?? ""}</div>
                <div className="cc-s">{categoryLabel(t, a.category)} · {t("cc.waiting")} {since(a.created_at, now)}
                  {(a.snapshot as { challenge?: { gaps?: unknown[] } })?.challenge ? ` · ${t("cmd.challenge")}` : ""}</div></div>
              <span className="cc-s">{t("cc.decide")} ›</span>
            </a>
          ))}
          {approvals.length > 8 && <Link className="cc-more" to="/approvals">{t("cc.moreApprovals").replace("{n}", String(approvals.length - 8))} ›</Link>}
        </div>
      )}
      <Drawer open={!!open} onClose={() => setOpenId(null)} width={720} {...(phone ? { placement: "bottom" as const, height: "auto" } : {})} rootClassName="aiops-sheet" title={t("cc.approvals")} destroyOnClose>
        {open && <ApprovalCard approval={open} />}
      </Drawer>
    </Panel>
  );
}

/** ADR-140: are results getting better, and what has the platform learned (details on the Results page). */
function LearningPanel({ t }: { t: T }) {
  const { data } = useQuery({ queryKey: ["learning", 7], queryFn: () => api<LearningOverview>("/learning/overview?days=7"), refetchInterval: 60_000 });
  const pct = (v: number | null | undefined) => (v === null || v === undefined ? "—" : `${Math.round(v * 100)}%`);
  const ok = Boolean(data?.summary && Array.isArray(data.trend) && Array.isArray(data.recent) && data.lessons);
  const s = ok ? data!.summary : undefined;
  const last = !ok ? [] : data!.trend.filter((p) => p.tasks).slice(-2) ?? [];
  const delta = last.length === 2 && last[0].first_pass_rate !== null && last[1].first_pass_rate !== null
    ? Math.round((last[1].first_pass_rate! - last[0].first_pass_rate!) * 100) : null;
  return (
    <Panel title={t("nav.insights")} en="LEARNING" testId="cc-learning" fold quiet={!s?.tasks && t("ins.empty")} extra={<Link to="/insights">{t("ins.open")}</Link>}>
      {!s || !s.tasks ? null : (
        <div className="cc-list">
          <div className="cc-row"><div className="cc-grow"><div className="cc-t">{t("ins.firstPass")} <b className="cc-num">{pct(s.first_pass_rate)}</b>
            {delta !== null && <span className="cc-s"> {delta >= 0 ? "▲" : "▼"} {Math.abs(delta)}%</span>}
            {" · "}{t("ins.avgScore")} <b className="cc-num">{s.avg_score ?? "—"}</b>{" · "}{t("ins.completion")} <b className="cc-num">{pct(s.completion_rate)}</b></div>
            <div className="cc-s">{t("ins.lessonsStat").replace("{active}", String(data!.lessons.active)).replace("{applied}", String(data!.lessons.applied))
              .replace("{helped}", String(data!.lessons.helped)).replace("{repeats}", String(data!.lessons.repeats))}</div></div></div>
          {data!.recent.slice(0, 3).map((r) => (
            <Link key={r.task_id} to={`/tasks/${r.task_id}`} className="cc-row">
              <div className="cc-grow"><div className="cc-t">#{r.task_id} {r.title} <span className="cc-s">· {r.score}</span></div>
                {r.shortfalls[0] && <div className="cc-s">△ {r.shortfalls[0]}</div>}</div>
            </Link>))}
        </div>)}
    </Panel>
  );
}

function Usage({ data, t }: { data: Dashboard; t: T }) {
  return (
    <Panel title={t("cc.usage")} en="TOKEN TELEMETRY" testId="cc-usage" fold>
      <UsageTrend />
      {data.limits_24h?.map((l) => {
        const over = (l.token_limit > 0 && l.tokens_24h >= l.token_limit) || (l.cost_limit > 0 && l.cost_24h >= l.cost_limit);
        const f = l.token_limit > 0 ? Math.min(1, l.tokens_24h / l.token_limit) : 0;
        return (
          <div className="cc-meter" key={l.provider} data-testid={`limit-${l.provider}`}>
            <div className="cc-mh"><span>{l.provider} · 24h {over && <b style={{ color: "#ff7b7b" }}>▲ {t("cc.overLimit")}</b>}</span>
              <span className="cc-num">{fmtNum(l.tokens_24h, "0")} / {l.token_limit > 0 ? fmtNum(l.token_limit, "0") : t("dash.noLimit")}
                {" · "}${l.cost_24h.toFixed(2)} / {l.cost_limit > 0 ? `$${l.cost_limit.toFixed(2)}` : t("dash.noLimit")}</span></div>
            <div className="cc-track"><div className={`cc-fill ${over ? "over" : ""}`} style={{ width: `${l.token_limit > 0 ? f * 100 : 0}%` }} /></div>
          </div>
        );
      })}
    </Panel>
  );
}

const EV_COLOR: Record<string, string> = { task: "#3ee0ff", run: "#7c8cff", approval: "#fbb315", review: "#b48cff", goal: "#53c556" };

function eventText(e: TaskEvent, t: T) {
  const p = e.payload ?? {};
  const bits = [p.from && p.to ? `${stateLabel(t, String(p.from))} → ${stateLabel(t, String(p.to))}` : p.to ?? p.state, p.agent_id, p.tool ?? p.name,
    p.category ? categoryLabel(t, String(p.category)) : null, p.verdict ? verdictLabel(t, String(p.verdict)) : null]
    .filter((x) => typeof x === "string" && x) as string[];
  return bits.slice(0, 2).join(" · ");
}

function EventStream({ t }: { t: T }) {
  // ADR-105: the same filter as a task's timeline, so the overnight story is readable at a glance.
  const [mode, setMode] = useState<EventFilter>("all");
  const { data: all } = useQuery({
    queryKey: ["events", "latest"],
    queryFn: async () => {
      const { latest_id } = await api<{ latest_id: number }>("/events/cursor");
      const evs = await api<TaskEvent[]>(`/events?after_id=${Math.max(0, latest_id - 150)}&limit=150`);
      return evs.filter((e) => e.event_type !== "run.thinking").reverse();
    },
    ...ANNOUNCED,
  });
  const data = filterEvents(all ?? [], mode).slice(0, 40);
  return (
    <Panel title={t("cc.events")} en="EVENT STREAM" testId="cc-events" fold quiet={!!all && !all.length && t("empty")} extra={<span className="cc-digest-opts">
      {(["all", "key", "auto"] as const).map((m) => <button type="button" key={m} className={`cc-chip ${m === mode ? "on" : ""}`}
        data-testid={`events-${m}`} onClick={() => setMode(m)}>{t(`timeline.${m}`)}</button>)}<span className="cc-dot live" /></span>}>
      {!data?.length ? <div className="cc-empty">{t("empty")}</div> : (
        <div className="cc-feed">
          {data.map((e) => (
            <div className="cc-ev" key={e.event_id}>
              <time>{e.timestamp ? hhmmss(e.timestamp) : "—"}</time>
              <span className="cc-dot" style={{ background: EV_COLOR[e.event_type.split(".")[0]] ?? "rgba(255,255,255,0.3)" }} />
              <span className="cc-et"><Link to={`/tasks/${e.task_id}`}>#{e.task_id}</Link> {isAuto(e)
                ? <b className="cc-auto">{autoText(e, t)}</b> : <><span title={e.event_type}>{eventLabel(t, e.event_type)}</span> <em>{eventText(e, t)}</em></>}</span>
            </div>
          ))}
        </div>
      )}
    </Panel>
  );
}

/** ADR-228: the overview takes orders in the chat's own box: Enter sends and the conversation opens. A list of
 * tasks, a start time, a kept order or the pro/con review need the order form, one click away. */
function OrderBox({ t }: { t: T }) {
  const [batch, setBatchState] = useState(() => { try { return localStorage.getItem(BATCH_KEY) === "1"; } catch { return false; } });
  const setBatch = (v: boolean) => { setBatchState(v); try { localStorage.setItem(BATCH_KEY, v ? "1" : "0"); } catch { /* private mode */ } };
  return (
    <>
      <ChatWindow box extra={<button type="button" className={`chat-btn ${batch ? "on" : ""}`} aria-expanded={batch} data-testid="cc-batch"
        title={t("cmd.hint")} onClick={() => setBatch(!batch)}>{t(batch ? "quick.back" : "quick.more")}</button>} />
      {batch && <CommandBar variant="order" hotkey={false} />}
    </>
  );
}

export default function DashboardPage({ online = true }: { online?: boolean }) {
  const { t } = useI18n();
  const { data, error } = useQuery({ queryKey: ["dashboard"], queryFn: () => api<Dashboard>("/dashboard"), ...LIVE });
  const { data: attn } = useQuery({ queryKey: ["attention"], queryFn: () => api<{ items: AttentionItem[] }>("/attention"), refetchInterval: 30_000 });
  if (error) return <Alert type="error" message={(error as Error).message} />;
  if (!data) return null;
  return (
    <PanelSizeProvider>
    <EditingRoot>
      <MissedBanner />
      <Header items={attn?.items} online={online} onHold={!!data.on_hold} failed={data.task_states?.failed ?? 0} scheduled={data.scheduled} t={t} />
      {data.on_hold && <Alert type="warning" showIcon className="cc-hold-banner" data-testid="cc-hold-banner" message={t("cc.holdBanner")} />}
      <GettingStarted data={data} />
      {/* ADR-228: say something, then what waits for you and what is running, then the numbers and the rest. */}
      <OrderBox t={t} />
      <ApprovalsPanel t={t} />
      <Kpis data={data} t={t} />
      <div className="cc-grid">
        <div className="cc-stack cc-c8">
          <TaskFlow t={t} />
          <LiveRuns t={t} />
          <Pipeline data={data} t={t} />
          <Fleet data={data} t={t} />
          <Usage data={data} t={t} />
        </div>
        <div className="cc-stack cc-c4">
          <AttentionPanel items={attn?.items} t={t} />
          <DigestPanel t={t} />
          <LearningPanel t={t} />
          <EventStream t={t} />
        </div>
      </div>
      <div className="cc-foot"><span>{t("cc.foot")}</span><span>AIOPS/CC v1</span></div>
    </EditingRoot>
    </PanelSizeProvider>
  );
}
