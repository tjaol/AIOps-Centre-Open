import { hhmm } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Button, Checkbox, Grid, Input, Modal, Popconfirm, Segmented, Select } from "antd";
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, del, post } from "../api/client";
import type { Brainstorm, BrainstormMachine, BrainstormSetup, ConversationMessage, MachineJob, Project } from "../api/types";
import { stateText } from "../components/AnswerPanel";
import { useFillHeight } from "../components/CommandBar";
import { MarkdownView } from "../components/Deliverables";
import { PageLinks } from "../components/PageLinks";
import { VideoLinks, videoWait } from "../components/VideoLinks";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import "../command.css";
import "./brainstorm.css";

/** 头脑风暴 (ADR-198): throw in a small question, a few agents discuss it in turns (free or pro / con), and a
 * summary comes back to the owner. No project, no task board, no approval, no CI. */
const ACTIVE_KEY = "aiops.bs.active";
type T = ReturnType<typeof useI18n>["t"];
const fill = (s: string, vars: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));
const thinking = (m: Pick<ConversationMessage, "status">) => m.status === "pending" || m.status === "running" || m.status === "machine";
const kTokens = (n: number) => (n >= 10_000 ? `${(n / 10_000).toFixed(1)} 万` : String(n));

function savedActive(): number | null {
  try { return Number(localStorage.getItem(ACTIVE_KEY)) || null; } catch { return null; }
}

function sideLabel(b: Brainstorm, agentId: string | null, t: T): string {
  const side = agentId ? b.options.sides?.[agentId] : undefined;
  if (side) return side === "pro" ? t("bs.pro") : t("bs.con");
  return "";
}

/** ADR-203: tick the machines a discussion's agents may connect to (admin only: the list is empty otherwise). */
function MachinePicker({ machines, ids, onIds, allow, onAllow }: {
  machines: BrainstormMachine[]; ids: number[]; onIds: (ids: number[]) => void; allow: boolean; onAllow: (v: boolean) => void;
}) {
  const { t } = useI18n();
  const label = (s: string) => (s === "online" ? t("bs.mOnline") : s === "offline" ? t("bs.mOffline") : t("bs.mUnknown"));
  return (
    <div className="bs-machines" data-testid="bs-machines">
      <div className="bs-agents">
        {machines.map((m) => {
          const on = ids.includes(m.id);
          return (
            <button type="button" key={m.id} className={`bs-agent ${on ? "on" : ""}`} aria-pressed={on} data-testid={`bs-machine-${m.id}`}
                    title={m.last_error || undefined} onClick={() => onIds(on ? ids.filter((x) => x !== m.id) : [...ids, m.id])}>
              <span className={`cc-dot ${m.status === "online" ? "good" : m.status === "offline" ? "crit" : ""}`} />
              {m.name}<span className="bs-dim">{m.gpu ? ` ${m.gpu}` : ""} · {label(m.status)}</span>
            </button>
          );
        })}
      </div>
      <Checkbox checked={allow} disabled={ids.length === 0} onChange={(e) => onAllow(e.target.checked)} data-testid="bs-allow-changes">
        <span className="bs-hint">{t("bs.allowChanges")}</span>
      </Checkbox>
    </div>
  );
}

/** The new-discussion form: topic, agents, mode, rounds, machines. */
function NewDiscussion({ onStarted, initialTopic = "" }: { onStarted: (b: Brainstorm) => void; initialTopic?: string }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const { data: setup } = useQuery({ queryKey: ["brainstorm-setup"], queryFn: () => api<BrainstormSetup>("/brainstorms/setup") });
  const [topic, setTopic] = useState(initialTopic);   // ADR-209: 拿去头脑风暴 on the 视频 page
  const [picked, setPicked] = useState<string[] | null>(null);
  const [mode, setMode] = useState<"free" | "debate">("free");
  const [rounds, setRounds] = useState<number | null>(null);
  const machines = Array.isArray(setup?.machines) ? setup.machines : [];
  const [pickedMachines, setPickedMachines] = useState<number[] | null>(null);
  const [allowChanges, setAllowChanges] = useState(false);
  // default: every machine that is not known to be unreachable
  const machineIds = pickedMachines ?? machines.filter((m) => m.status !== "offline").map((m) => m.id);
  const agents = setup?.agents ?? [];
  const ids = picked ?? setup?.default_agent_ids ?? [];
  const n = rounds ?? setup?.default_rounds ?? 2;
  const max = setup?.max_participants ?? 4;
  const problem = ids.length === 0 ? t("bs.needAgent") : mode === "debate" && ids.length < 2 ? t("bs.needTwo") : "";
  const start = useMutation({
    mutationFn: () => post<Brainstorm>("/brainstorms", { topic, agent_ids: ids, mode, rounds: n,
      ...(machineIds.length ? { machine_ids: machineIds, allow_changes: allowChanges } : {}) }),
    onSuccess: (b) => { setTopic(""); onStarted(b); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const toggle = (id: string) => {
    if (ids.includes(id)) setPicked(ids.filter((x) => x !== id));
    else if (ids.length >= max) message.warning(fill(t("bs.maxAgents"), { n: max }));
    else setPicked([...ids, id]);
  };
  const go = () => { if (topic.trim() && !problem) start.mutate(); };
  return (
    <div className="bs-new" data-testid="bs-new">
      <p className="bs-intro">{t("bs.intro")}</p>
      <label className="bs-label" htmlFor="bs-topic">{t("bs.topic")}</label>
      <Input.TextArea id="bs-topic" value={topic} onChange={(e) => setTopic(e.target.value)} autoSize={{ minRows: 3, maxRows: 10 }}
        placeholder={t("bs.topicPh")} data-testid="bs-topic" className="bs-resizable"
        onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); go(); } }} />
      <VideoLinks text={topic} draft />
      <div className="bs-row">
        <span className="bs-label">{t("bs.agents")}</span>
        {setup && agents.length === 0 && <Link to="/agents">{t("bs.noAgents")}</Link>}
        <div className="bs-agents">
          {agents.map((a) => {
            const at = ids.indexOf(a.id);
            return (
              <button type="button" key={a.id} className={`bs-agent ${at >= 0 ? "on" : ""}`} onClick={() => toggle(a.id)}
                      data-testid={`bs-agent-${a.id}`} aria-pressed={at >= 0}>
                {a.name}{a.adapter === "mock" ? <span className="cc-badge mock">MOCK</span> : null}
                {at >= 0 && mode === "debate" && <span className={`bs-side ${at % 2 === 0 ? "pro" : "con"}`}>{at % 2 === 0 ? t("bs.pro") : t("bs.con")}</span>}
              </button>
            );
          })}
        </div>
      </div>
      <div className="bs-row">
        <span className="bs-label">{t("bs.mode")}</span>
        <Segmented size="small" value={mode} onChange={(v) => setMode(v as "free" | "debate")} data-testid="bs-mode"
          options={[{ label: t("bs.free"), value: "free" }, { label: t("bs.debate"), value: "debate" }]} />
        <span className="bs-label">{t("bs.rounds")}</span>
        <Segmented size="small" value={n} onChange={(v) => setRounds(Number(v))} data-testid="bs-rounds"
          options={Array.from({ length: setup?.max_rounds ?? 3 }, (_, i) => ({ label: String(i + 1), value: i + 1 }))} />
      </div>
      {mode === "debate" && <div className="bs-hint">{t("bs.debateHint")}</div>}
      {machines.length > 0 && (
        <div className="bs-row">
          <span className="bs-label" title={t("bs.machinesHint")}>{t("bs.machines")}</span>
          <MachinePicker machines={machines} ids={machineIds} onIds={setPickedMachines} allow={allowChanges} onAllow={setAllowChanges} />
        </div>
      )}
      <div className="bs-row">
        <Button type="primary" onClick={go} loading={start.isPending} disabled={!topic.trim() || !!problem} data-testid="bs-start">{t("bs.start")}</Button>
        <span className="bs-hint">{problem || fill(t("bs.estimate"), { n: ids.length * n })}</span>
      </div>
    </div>
  );
}

/** ADR-203: what an agent is doing / did on a machine for this turn, with a link to the terminal. */
function MachineWork({ m, onChange }: { m: ConversationMessage; onChange?: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const jobs = (Array.isArray(m.data?.machine_work) ? m.data.machine_work : []) as MachineJob[];
  const decide = useMutation({
    mutationFn: ({ sid, step, allow }: { sid: number; step: number; allow: boolean }) =>
      post(`/terminals/${sid}/steps/${step}/${allow ? "allow" : "deny"}`),
    onSuccess: () => onChange?.(),
    onError: (e: Error) => message.error(e.message, 6),
  });
  if (jobs.length === 0) return null;
  const waiting = m.status === "machine";
  return (
    <div className="bs-mwork" data-testid="bs-mwork">
      {waiting && m.data?.machine_intro ? <div className="bs-mintro">{String(m.data.machine_intro)}</div> : null}
      {jobs.map((j, i) => {
        const ran = (j.steps ?? []).filter((s) => s.command && !s.not_run);
        const state = j.state === "queued" ? t("bs.mQueued")
          : j.state === "running" ? (j.confirm ? fill(t("bs.mWaitConfirm"), { why: j.danger ?? "" })
            : j.agent_state === "paused" ? t("bs.mPaused") : fill(t("bs.mRunning"), { n: j.steps_done ?? 0 }))
          : j.state === "done" ? t("bs.mDone") : j.state === "failed" ? t("bs.mFailed") : t("bs.mStopped");
        const link = j.sid ? <Link to={`/terminals/${j.sid}`} className="bs-mlink" data-testid="bs-mterm">{t("bs.openTerminal")} ›</Link> : null;
        if (j.state === "running" || j.state === "queued") {
          return (
            <div key={i} className={`bs-mjob live ${j.confirm ? "confirm" : ""}`} data-testid="bs-mjob">
              <b className="aiops-machine-name">{j.machine}</b><span className="bs-dim"> · {state}</span> {link}
              {j.last_command ? <code className="bs-mcmd aiops-cmd"><span className="aiops-cmd-sym">$</span> {j.last_command}</code> : null}
              {j.confirm && j.sid ? <span className="bs-mbtns">
                <Button size="small" type="primary" danger onClick={() => decide.mutate({ sid: j.sid!, step: j.confirm!, allow: true })}>{t("bs.allow")}</Button>
                <Button size="small" onClick={() => decide.mutate({ sid: j.sid!, step: j.confirm!, allow: false })}>{t("bs.deny")}</Button>
              </span> : null}
            </div>
          );
        }
        return (
          <details key={i} className="bs-mjob" data-testid="bs-mjob">
            <summary><b>{fill(t("bs.mDid"), { m: j.machine, n: ran.length })}</b><span className="bs-dim"> · {state}{j.note ? `：${j.note}` : ""}</span> {link}</summary>
            <div className="bs-dim">{j.goal}</div>
            {(j.steps ?? []).map((s, k) => (
              <div key={k} className="bs-mstep">
                {s.say && <span>{s.say}</span>}
                {s.command && <code className="bs-mcmd aiops-cmd"><span className="aiops-cmd-sym">$</span> {s.command}{s.not_run ? `（没运行：${s.not_run}）` : ""}</code>}
              </div>
            ))}
          </details>
        );
      })}
    </div>
  );
}

function Turn({ m, b, onChange }: { m: ConversationMessage; b: Brainstorm; onChange?: () => void }) {
  const { t } = useI18n();
  if (m.author === "owner") {
    return <div className="cc-ans-msg owner" data-testid="bs-owner">
      <div className="cc-ans-who"><span className="cc-ans-role owner">{t("ans.you")}</span><time>{hhmm(m.created_at)}</time></div>
      <div className="cc-ans-bubble">{m.text}<PageLinks m={m} /><VideoLinks text={m.text} /></div></div>;
  }
  if (m.author === "platform") {
    return <div className={`cc-ans-note ${m.kind === "error" ? "bad" : ""}`} data-testid="bs-note">
      <time>{hhmm(m.created_at)}</time><span>{m.text}</span>
      {m.task_id ? <Link to={`/tasks/${m.task_id}`} className="cc-ans-tasklink">#{m.task_id}</Link> : null}</div>;
  }
  const summary = m.role === "summarizer";
  const side = summary ? "" : sideLabel(b, m.agent_id, t);
  const isJudge = summary && b.options.mode === "debate" && !(b.options.participants ?? []).includes(m.agent_id ?? "");
  const round = Number(m.data?.round) || 0;
  return (
    <div className={`cc-ans-msg agent bs-turn ${summary ? "bs-summary" : ""} ${side ? `bs-${b.options.sides?.[m.agent_id ?? ""]}` : ""} ${m.status}`}
         data-testid={summary ? "bs-summary" : "bs-turn"}>
      <div className="cc-ans-who">
        {summary ? <span className="cc-ans-role conclusion">{t("bs.summary")}</span>
          : side ? <span className={`bs-side ${b.options.sides?.[m.agent_id ?? ""]}`}>{side}</span> : null}
        <b>{m.agent_name || m.agent_id}</b>{isJudge && <span className="bs-dim">{t("bs.judge")}</span>}
        {round > 0 && <span className="bs-dim">{fill(t("bs.round"), { n: round })}</span>}
        {m.data?.adapter === "mock" ? <span className="cc-badge mock">MOCK</span> : null}
        {!thinking(m) && <time>{hhmm(m.updated_at)}</time>}
      </div>
      <div className="cc-ans-bubble">
        <MachineWork m={m} onChange={onChange} />
        {m.status === "machine" ? null
          : thinking(m) ? <span className="cc-ans-typing" data-testid="bs-thinking">{videoWait(m.data) || (m.status === "running" ? t("bs.waiting") : t("ans.thinking"))}<i /><i /><i /></span>
          : m.status === "failed" ? <span className="cc-ans-bad">{m.text}</span>
          : <MarkdownView text={m.text} />}
      </div>
    </div>
  );
}

/** One discussion: who takes part, the turns, the summary, follow-ups and what to do with it. */
function Discussion({ b, onChange, onDeleted }: { b: Brainstorm; onChange: (b: Brainstorm) => void; onDeleted: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const [more, setMore] = useState(1);
  const [taskOpen, setTaskOpen] = useState(false);
  const [projectOpen, setProjectOpen] = useState(false);
  const thread = useRef<HTMLDivElement>(null);
  const count = b.messages.length;
  const lastStatus = b.messages[count - 1]?.status;
  useEffect(() => { const el = thread.current; if (el) el.scrollTop = el.scrollHeight; }, [b.id, count, lastStatus]);
  const act = (path: string, ok?: string) => ({
    mutationFn: () => post<Brainstorm>(`/brainstorms/${b.id}/${path}`),
    onSuccess: (r: Brainstorm) => { onChange(r); if (ok) message.success(ok); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const summarize = useMutation(act("summarize"));
  const stop = useMutation(act("stop"));
  const send = useMutation({
    mutationFn: () => post<Brainstorm>(`/brainstorms/${b.id}/messages`, { text, rounds: more }),
    onSuccess: (r) => { setText(""); onChange(r); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const toIdea = useMutation({
    mutationFn: () => post<{ idea_id: number }>(`/brainstorms/${b.id}/to-idea`, {}),
    onSuccess: () => { message.success(t("bs.ideaMade")); void qc.invalidateQueries({ queryKey: ["brainstorm", b.id] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const remove = useMutation({ mutationFn: () => del(`/brainstorms/${b.id}`), onSuccess: onDeleted,
    onError: (e: Error) => message.error(e.message, 6) });
  const role = useRole();
  const names = b.options.names ?? {};
  const busy = b.thinking;
  const summarized = b.messages.some((m) => m.role === "summarizer" && m.status === "done");
  return (
    <div className="bs-discussion" data-testid="bs-discussion">
      <div className="bs-head">
        <div className="bs-title" title={b.title}>{b.title}</div>
        <div className="bs-meta">
          <span className="bs-chip">{b.options.mode === "debate" ? t("bs.debate") : t("bs.free")}</span>
          {(b.options.participants ?? []).map((id) => (
            <span key={id} className="bs-chip">{names[id] ?? id}{b.options.sides?.[id] &&
              <span className={`bs-side ${b.options.sides[id]}`}>{b.options.sides[id] === "pro" ? t("bs.pro") : t("bs.con")}</span>}</span>
          ))}
          <span className="bs-dim cc-num" data-testid="bs-progress">{fill(t("bs.progress"), { done: b.turns_done, total: b.turns_total })}
            {b.tokens > 0 && ` · ${fill(t("bs.tokens"), { n: kTokens(b.tokens) })}`}</span>
          <MachinesChip b={b} onChange={onChange} />
          {b.tasks.map((x) => <Link key={x.id} to={`/tasks/${x.id}`} className={`cc-chip st-${x.state}`}>#{x.id} · {stateText(x.state, t)}</Link>)}
        </div>
      </div>
      <div className="cc-ans-thread bs-thread" ref={thread} data-testid="bs-thread" aria-live="polite">
        {b.messages.map((m) => <Turn key={m.id} m={m} b={b} onChange={() => void qc.invalidateQueries({ queryKey: ["brainstorm", b.id] })} />)}
      </div>
      <div className="bs-actions">
        {busy && <Button size="small" onClick={() => summarize.mutate()} loading={summarize.isPending} data-testid="bs-summarize">{t("bs.summarizeNow")}</Button>}
        {busy && <Button size="small" onClick={() => stop.mutate()} loading={stop.isPending} data-testid="bs-stop">{t("bs.stop")}</Button>}
        {summarized && <Button size="small" onClick={() => setTaskOpen(true)} data-testid="bs-to-task">{t("bs.toTask")}</Button>}
        {b.options.project_made ? <Link to={b.options.project_made.path} data-testid="bs-project-made">✓ {b.options.project_made.name}</Link>
          : summarized && role === "admin" && <Button size="small" onClick={() => setProjectOpen(true)} data-testid="bs-to-project">{t("bs.toProject")}</Button>}
        {summarized && !b.options.idea_id && <Button size="small" onClick={() => toIdea.mutate()} loading={toIdea.isPending} data-testid="bs-to-idea">{t("bs.toIdea")}</Button>}
        <Popconfirm title={t("bs.deleteConfirm")} onConfirm={() => remove.mutate()}>
          <Button size="small" type="text" danger data-testid="bs-delete">{t("bs.delete")}</Button>
        </Popconfirm>
      </div>
      <div className="bs-follow">
        <Input.TextArea value={text} onChange={(e) => setText(e.target.value)} autoSize={{ minRows: 2, maxRows: 8 }} className="bs-resizable"
          placeholder={t("bs.followPh")} data-testid="bs-follow"
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); if (text.trim()) send.mutate(); } }} />
        <div className="bs-follow-side">
          <Select size="small" value={more} onChange={setMore} popupMatchSelectWidth={false} data-testid="bs-more"
            options={[1, 2].map((n) => ({ value: n, label: `${t("bs.followRounds")} ${fill(t("bs.roundsN"), { n })}` }))} />
          <Button type="primary" size="small" onClick={() => send.mutate()} disabled={!text.trim()} loading={send.isPending} data-testid="bs-send">{t("bs.send")}</Button>
        </div>
      </div>
      {projectOpen && <ToProject b={b} onClose={() => setProjectOpen(false)} onDone={() => setProjectOpen(false)} />}
      {taskOpen && <ToTask b={b} onClose={() => setTaskOpen(false)} onDone={(r) => { setTaskOpen(false); onChange(r); }} />}
    </div>
  );
}

/** ADR-203: which machines this discussion may use; change it any time (admin only). */
function MachinesChip({ b, onChange }: { b: Brainstorm; onChange: (b: Brainstorm) => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const { data: setup } = useQuery({ queryKey: ["brainstorm-setup"], queryFn: () => api<BrainstormSetup>("/brainstorms/setup") });
  const machines = Array.isArray(setup?.machines) ? setup.machines : [];
  const current = b.options.machines ?? [];
  const [ids, setIds] = useState<number[]>(current);
  const [allow, setAllow] = useState(!!b.options.allow_changes);
  const save = useMutation({
    mutationFn: () => api<Brainstorm>(`/brainstorms/${b.id}/machines`, { method: "PUT", json: { machine_ids: ids, allow_changes: allow } }),
    onSuccess: (r) => { setOpen(false); onChange(r); message.success(t("bs.saved")); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  if (machines.length === 0 && current.length === 0) return null;
  const names = current.map((id) => b.options.machine_names?.[String(id)] ?? `#${id}`);
  return (
    <>
      <button type="button" className={`bs-chip bs-mchip ${current.length ? "on" : ""}`} data-testid="bs-machines-chip"
              onClick={() => { setIds(current); setAllow(!!b.options.allow_changes); setOpen(true); }}>
        {current.length ? `${t("bs.machines")}：${names.join("、")} · ${b.options.allow_changes ? t("bs.canChange") : t("bs.lookOnly")}` : t("bs.addMachines")}
      </button>
      {open && (
        <Modal open title={t("bs.machines")} onCancel={() => setOpen(false)} onOk={() => save.mutate()} okButtonProps={{ loading: save.isPending }}>
          <p className="bs-hint">{t("bs.machinesHint")}</p>
          <MachinePicker machines={machines} ids={ids} onIds={setIds} allow={allow} onAllow={setAllow} />
        </Modal>
      )}
    </>
  );
}

function ToTask({ b, onClose, onDone }: { b: Brainstorm; onClose: () => void; onDone: (b: Brainstorm) => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const summary = [...b.messages].reverse().find((m) => m.role === "summarizer" && m.status === "done");
  const [title, setTitle] = useState(String(summary?.data?.suggested_task || b.title).slice(0, 300));
  const { data: projects } = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects"), enabled: b.project_id == null });
  const [projectId, setProjectId] = useState<number | null>(b.project_id);
  const make = useMutation({
    mutationFn: () => post<Brainstorm>(`/conversations/${b.id}/to-task`, { title, project_id: projectId }),
    onSuccess: async () => {
      message.success(t("bs.taskMade"));
      void qc.invalidateQueries({ queryKey: ["tasks"] });
      onDone(await api<Brainstorm>(`/brainstorms/${b.id}`));
    },
    onError: (e: Error) => message.error(e.message, 6),
  });
  return (
    <Modal open title={t("bs.toTask")} onCancel={onClose} onOk={() => make.mutate()} okButtonProps={{ disabled: !title.trim() || projectId == null, loading: make.isPending }}>
      <div className="bs-modal">
        <label className="bs-label">{t("bs.taskTitle")}</label>
        <Input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={300} data-testid="bs-task-title" />
        {b.project_id == null && <>
          <label className="bs-label">{t("bs.pickProject")}</label>
          <Select value={projectId ?? undefined} onChange={setProjectId} data-testid="bs-task-project" style={{ width: "100%" }}
            options={(Array.isArray(projects) ? projects : []).map((p) => ({ value: p.id, label: p.name }))} />
        </>}
      </div>
    </Modal>
  );
}

/** ADR-231: found a new project on the discussion; its summary is the handoff. */
function ToProject({ b, onClose, onDone }: { b: Brainstorm; onClose: () => void; onDone: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const summary = [...b.messages].reverse().find((m) => m.role === "summarizer" && m.status === "done");
  const [name, setName] = useState(String(summary?.data?.suggested_task || b.title).slice(0, 120));
  const [wish, setWish] = useState("");
  const [start, setStart] = useState(true);
  const make = useMutation({
    mutationFn: () => post(`/brainstorms/${b.id}/to-project`, { name, wish, start }),
    onSuccess: () => { message.success(t("bs.projectMade")); void qc.invalidateQueries(); onDone(); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  return (
    <Modal open title={t("bs.toProject")} onCancel={onClose} onOk={() => make.mutate()} okButtonProps={{ disabled: !name.trim(), loading: make.isPending }}>
      <div className="bs-modal">
        <label className="bs-label" htmlFor="bs-project-name">{t("bs.projectName")}</label>
        <Input id="bs-project-name" value={name} onChange={(e) => setName(e.target.value)} maxLength={120} data-testid="bs-project-name" />
        <Input.TextArea value={wish} onChange={(e) => setWish(e.target.value)} maxLength={4000} autoSize={{ minRows: 2, maxRows: 8 }} placeholder={t("bs.projectWish")} />
        <Checkbox checked={start} onChange={(e) => setStart(e.target.checked)}>{t("bs.projectStart")}</Checkbox>
      </div>
    </Modal>
  );
}

export default function BrainstormPage() {
  const { t } = useI18n();
  const qc = useQueryClient();
  const narrow = Grid.useBreakpoint().md === false;
  const fillRef = useFillHeight(!narrow);
  const [params, setParams] = useSearchParams();
  const topicParam = params.get("topic") ?? "";
  const linked = Number(params.get("id")) || null;   // ADR-225: a discussion has its own link too, /brainstorm?id=12
  const [active, setActiveState] = useState<number | null>(() => (topicParam ? null : linked ?? savedActive()));
  const setActive = (id: number | null) => {
    setActiveState(id);
    try { if (id) localStorage.setItem(ACTIVE_KEY, String(id)); else localStorage.removeItem(ACTIVE_KEY); } catch { /* private mode */ }
    if (!topicParam) setParams(id ? { id: String(id) } : {}, { replace: true });
  };
  useEffect(() => { if (linked) setActiveState(linked); }, [linked]);
  const { data: raw } = useQuery({
    queryKey: ["brainstorms"], queryFn: () => api<Brainstorm[]>("/brainstorms?limit=30"),
    refetchInterval: (q) => (Array.isArray(q.state.data) && q.state.data.some((c) => c.thinking) ? 2500 : 10_000),
  });
  const list = Array.isArray(raw) ? raw : [];
  const current = active != null && list.some((c) => c.id === active) ? active : null;
  const { data: convRaw } = useQuery({
    queryKey: ["brainstorm", current], enabled: current != null,
    queryFn: () => api<Brainstorm>(`/brainstorms/${current}`),
    refetchInterval: (q) => (q.state.data?.thinking ? 2000 : 8000),
  });
  const conv = convRaw && Array.isArray(convRaw.messages) && convRaw.id === current ? convRaw : undefined;
  const show = (b: Brainstorm) => {
    qc.setQueryData(["brainstorm", b.id], b);
    void qc.invalidateQueries({ queryKey: ["brainstorms"] });
    setActive(b.id);
  };
  const item = (c: Brainstorm) => (
    <button type="button" key={c.id} className={`cc-ans-item ${c.id === current ? "on" : ""}`} data-testid={`bs-item-${c.id}`} onClick={() => setActive(c.id)}>
      <span className={`cc-dot ${c.thinking ? "live" : "ok"}`} />
      <span className="cc-ans-item-t">{c.title}</span>
      <small>{c.options.mode === "debate" ? t("bs.debate") : t("bs.free")} · {(c.options.participants ?? []).map((id) => c.options.names?.[id] ?? id).join("、")} · {hhmm(c.updated_at)}</small>
    </button>
  );
  return (
    <div className="cc bs-page" data-testid="brainstorm-page">
      <div ref={fillRef} className={`cc-panel bs-panel ${narrow ? "narrow" : ""}`}>
        {narrow ? (
          <div className="bs-mlist">
            <Button size="small" type={current == null ? "primary" : "default"} onClick={() => setActive(null)} data-testid="bs-new-btn">＋ {t("bs.new")}</Button>
            {list.length > 0 && <Select size="small" className="bs-mselect" value={current ?? undefined} placeholder={t("bs.list")} onChange={(v) => setActive(v)}
              options={list.map((c) => ({ value: c.id, label: `${c.thinking ? "● " : ""}${c.title}` }))} data-testid="bs-mselect" />}
          </div>
        ) : (
          <nav className="cc-ans-list bs-list" aria-label={t("bs.list")} data-testid="bs-list">
            <div className="cc-ans-new-row">
              <button type="button" className="cc-ans-new" onClick={() => setActive(null)} data-testid="bs-new-btn">＋ {t("bs.new")}</button>
            </div>
            {list.map(item)}
            {list.length === 0 && <div className="bs-hint">{t("bs.empty")}</div>}
          </nav>
        )}
        <section className="bs-main">
          {current == null ? <NewDiscussion onStarted={show} initialTopic={topicParam} key={topicParam} />
            : conv ? <Discussion b={conv} onChange={show} onDeleted={() => { setActive(null); void qc.invalidateQueries({ queryKey: ["brainstorms"] }); }} />
            : <div className="bs-hint">{t("ans.thinking")}…</div>}
        </section>
      </div>
    </div>
  );
}
