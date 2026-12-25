import { dayTime } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { VideoLinks } from "./VideoLinks";
import { App, Button, Dropdown, Select, Switch, Tooltip } from "antd";
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, post } from "../api/client";
import type { Agent, Conversation, Project, Task } from "../api/types";
import { ConversationList, ConversationThread, openConversation, useConversations } from "./AnswerPanel";
import { useMainDeveloper } from "./MainDeveloper";
import { useI18n } from "../locales/i18n";
import { useResizable } from "../features/panelSize";

export type CommandMode = "parallel" | "sequential" | "single" | "goal" | "ask";

export interface CommandSpec { title: string; description: string; acceptance_criteria: string[]; agent?: string; priority?: number }

/** "@A", "@B", "@codex" … at the start or end of a line picks that line's developer (ADR-076). */
export const AGENT_ALIASES: Record<string, string> = { a: "claude-01", b: "claude-02", codex: "codex-01", local: "local-01", acp: "acp-01" };
const AT = /^@([\w.-]+)\s+|\s+@([\w.-]+)$/;

export function resolveAgent(alias: string, agents: Pick<Agent, "id" | "display_name">[]): string | null {
  const key = alias.toLowerCase();
  const id = AGENT_ALIASES[key] ?? key;
  if (agents.some((a) => a.id === id)) return id;
  const byName = agents.find((a) => (a.display_name || "").toLowerCase().replace(/\s+/g, "") === key);
  return byName?.id ?? null;
}

const clip = (s: string, n = 120) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

/** Turns the typed command into task specs.
 * parallel: every non-empty line is its own task (they run at the same time on different agents).
 * sequential: every line is its own task, each starting by itself when the one before is merged (ADR-071).
 * single / goal: the first line is the title, lines starting with "-", "*" or "•" are acceptance
 * criteria, everything is kept as the description. */
export function parseCommand(text: string, mode: CommandMode): CommandSpec[] {
  const lines = text.split("\n").map((l) => l.trim()).filter(Boolean);
  if (lines.length === 0 || mode === "ask") return [];
  if (mode === "parallel" || mode === "sequential") {
    return lines.map((l) => {
      let line = l.replace(/^(\d+[.、)]|[-*•])\s*/, "");
      // "!!" = urgent (priority 1), "!" = high (2), anywhere before the text (ADR-084).
      const bang = line.match(/^([!！]{1,2})\s*/);
      if (bang) line = line.slice(bang[0].length);
      const m = line.match(AT);
      if (m) line = line.replace(AT, "").trim();
      const again = bang ? null : line.match(/^([!！]{1,2})\s*/);
      if (again) line = line.slice(again[0].length);
      const marks = (bang ?? again)?.[1].length ?? 0;
      return { title: clip(line), description: line, acceptance_criteria: [], ...(m ? { agent: m[1] ?? m[2] } : {}),
               ...(marks ? { priority: marks === 2 ? 1 : 2 } : {}) };
    }).filter((s) => s.title);
  }
  const bullets = lines.filter((l) => /^[-*•]\s+/.test(l)).map((l) => l.replace(/^[-*•]\s+/, ""));
  const first = lines.find((l) => !/^[-*•]\s+/.test(l)) ?? bullets[0];
  return [{ title: clip(first), description: text.trim(), acceptance_criteria: bullets }];
}

const QUESTION_START = /^(为什么|为啥|怎么|怎样|如何|什么|啥|是否|是不是|能不能|能否|可不可以|可以.{0,12}吗|有没有|哪|谁|多少|几|请问|请解释|解释一下|说说|告诉我|why|how|what|which|who|when|where|is|are|can|could|does|do|did|should|would|will)(\b|[\s\u4e00-\u9fff])/i;

/** ADR-138: a short text that reads as a question is only answered by the agents, no task is created
 * (the owner can switch it back to a task). Several lines, @agent or !! marks always mean orders. */
export function looksLikeQuestion(text: string): boolean {
  const t = text.trim();
  const lines = t.split("\n").filter((l) => l.trim());
  if (!t || lines.length > 3 || t.length > 400 || /(^|\s)@[\w.-]+|^[!！]/m.test(t)) return false;
  // ADR-205: "两台机器这几天用得怎么样" asks without a question mark
  return /[?？]\s*$/.test(t) || /([吗呢么]|怎么样|咋样|如何|情况)\s*[。.]?$/.test(t) || QUESTION_START.test(t);
}

export type StartWhen = "now" | "h1" | "h3" | "tonight" | "morning";

/** The time a "start later" choice stands for (ADR-087), or null for now. Tonight after 23:00 means tomorrow's 23:00. */
export function startAtFor(when: StartWhen, now = new Date()): Date | null {
  const at = new Date(now);
  switch (when) {
    case "h1": return new Date(now.getTime() + 3600_000);
    case "h3": return new Date(now.getTime() + 3 * 3600_000);
    case "tonight": at.setHours(23, 0, 0, 0); if (at <= now) at.setDate(at.getDate() + 1); return at;
    case "morning": at.setDate(at.getDate() + 1); at.setHours(8, 0, 0, 0); return at;
    default: return null;
  }
}

/** Visible lines of the order box (ADR-142): roomy enough for the example text, growing with what is typed.
 * The box can also be dragged taller from its bottom-right corner; once dragged, that height stays. */
export function rowsFor(text: string, following: boolean, solo: boolean): number {
  const lines = text.split("\n").length;
  if (following) return Math.min(8, Math.max(2, lines));
  return Math.min(14, Math.max(solo ? 5 : 4, lines));
}

/** Keeps a block as tall as the window below its top edge (ADR-143), at least 480 px. */
export function useFillHeight(on: boolean, phone = false) {
  const node = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (!on) return;
    const fit = () => {
      const el = node.current;
      if (!el) return;
      const top = el.getBoundingClientRect().top + window.scrollY;
      // ADR-223: on a phone the bottom tab bar covers the end of the page
      const bar = phone ? (document.querySelector(".aiops-tabbar") as HTMLElement | null)?.offsetHeight ?? 0 : 0;
      el.style.height = `${Math.max(phone ? 360 : 480, window.innerHeight - top - (phone ? 8 : 16) - bar)}px`;
    };
    fit();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(fit) : null;
    if (ro && node.current?.parentElement) ro.observe(node.current.parentElement);
    window.addEventListener("resize", fit);
    return () => { window.removeEventListener("resize", fit); ro?.disconnect(); };
  }, [on, phone]);
  return (el: HTMLElement | null) => { node.current = el; };
}

const DONE = new Set(["completed", "cancelled", "failed"]);
const norm = (s: string) => s.trim().toLowerCase().replace(/\s+/g, " ");

/** Lines that repeat a task still under way in the same project (ADR-090): a warning, never a block. */
export function findDuplicates(specs: Pick<CommandSpec, "title">[], tasks: Pick<Task, "id" | "title" | "state" | "project_id">[],
                               projectId: number | null): { title: string; id: number }[] {
  const open = new Map(tasks.filter((x) => x.project_id === projectId && !DONE.has(x.state)).map((x) => [norm(x.title), x.id]));
  return specs.flatMap((sp) => { const id = open.get(norm(sp.title)); return id ? [{ title: sp.title, id }] : []; });
}

const PROJECT_KEY = "aiops.cmd.project";
const DRAFT_KEY = "aiops.cmd.draft";
const MODE_KEY = "aiops.cmd.mode";
function saved<T extends string>(key: string, fallback: T): T {
  try { return (localStorage.getItem(key) as T) || fallback; } catch { return fallback; }
}
function remember(key: string, value: string) {
  try { localStorage.setItem(key, value); } catch { /* private mode */ }
}

export interface HistoryItem { text: string; mode: CommandMode; at: number; pinned?: boolean }
const HISTORY_KEY = "aiops.cmd.history";
const HISTORY_MAX = 20;

/** Most recent first, the same text only once (re-sending moves it to the top). */
export function pushHistory(list: HistoryItem[], item: HistoryItem, max = HISTORY_MAX): HistoryItem[] {
  const same = list.find((h) => h.text.trim() === item.text.trim());
  const rest = list.filter((h) => h !== same);
  return sortHistory([{ ...item, pinned: item.pinned ?? same?.pinned }, ...rest], max);
}

/** Pinned orders ("templates", ADR-080) first and never pushed out; then the newest unpinned ones. */
export function sortHistory(list: HistoryItem[], max = HISTORY_MAX): HistoryItem[] {
  const pinned = list.filter((h) => h.pinned);
  return [...pinned, ...list.filter((h) => !h.pinned).slice(0, Math.max(0, max - pinned.length))];
}

export function togglePin(list: HistoryItem[], index: number): HistoryItem[] {
  return sortHistory(list.map((h, i) => (i === index ? { ...h, pinned: !h.pinned } : h)), Math.max(HISTORY_MAX, list.length));
}
export function loadHistory(): HistoryItem[] {
  try {
    const v = JSON.parse(localStorage.getItem(HISTORY_KEY) ?? "[]");
    return Array.isArray(v) ? v.filter((h) => typeof h?.text === "string" && h.text.trim()) : [];
  } catch { return []; }
}

/** "Give an order" box on the command centre (ADR-061): one sentence becomes a task (or one task per
 * line, run in parallel, or a goal the planner breaks down), assigned and started right away.
 * ADR-142: "order" is the order box alone, at the top of the overview; "console" (default) is the order box
 * plus the agents' answers (ADR-141). ADR-143: the console is its own page ("指令与回答"); `fill` makes it
 * as tall as the window there. */
export function CommandBar({ variant = "console", hotkey = true, fill = false }:
  { variant?: "order" | "console"; hotkey?: boolean; fill?: boolean } = {}) {
  const solo = variant === "order";
  const tid = solo ? "cc-order" : "cc-command";
  const draftKey = solo ? `${DRAFT_KEY}.top` : DRAFT_KEY;
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data: projects = [] } = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects") });
  const { data: agents = [] } = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  const { data: recent = [] } = useQuery({ queryKey: ["tasks", "recent"], queryFn: () => api<Task[]>("/tasks?limit=300") });
  // The unsent order survives a reload or a closed tab (ADR-097); cleared once it is sent.
  const [text, setTextState] = useState<string>(() => saved<string>(draftKey, ""));
  const setText = (v: string) => { setTextState(v); remember(draftKey, v); };
  const box = useRef<HTMLTextAreaElement>(null);
  // "/" anywhere on the page (outside another input) jumps to the order box, like a search field (ADR-095).
  useEffect(() => {
    if (!hotkey) return;
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey || el?.closest("input, textarea, select, [contenteditable=true]")) return;
      e.preventDefault();
      box.current?.focus();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [hotkey]);
  const [mode, setMode] = useState<CommandMode>(() => saved(MODE_KEY, "parallel"));
  const [projectPick, setProject] = useState<number | null>(() => Number(saved(PROJECT_KEY, "0")) || null);
  const [developer, setDeveloper] = useState("");
  const [reviewer, setReviewer] = useState("");
  const [start, setStart] = useState(true);
  const [when, setWhen] = useState<StartWhen>("now");
  const [challenge, setChallenge] = useState(() => saved("aiops.cmd.challenge", "1") === "1");
  const [last, setLast] = useState<Task[]>([]);
  // ADR-138: null = decide from the words (looksLikeQuestion); true / false = the owner's choice.
  const [askOverride, setAskOverride] = useState<boolean | null>(null);
  // ADR-141: the order box and the agents' answers are one panel. "follow" = the box asks the shown
  // conversation a follow-up instead of giving a new order.
  const convs = useConversations();
  const [follow, setFollow] = useState(false);
  const following = !solo && follow && convs.conv != null;
  const [answered, setAnswered] = useState<number | null>(null);
  const [history, setHistory] = useState<HistoryItem[]>(loadHistory);
  const saveHistory = (next: HistoryItem[]) => {
    setHistory(next);
    try { localStorage.setItem(HISTORY_KEY, JSON.stringify(next)); } catch { /* private mode */ }
  };
  const recall = (h: HistoryItem) => { setText(h.text); setMode(h.mode); remember(MODE_KEY, h.mode); };
  const projectId = projects.some((p) => p.id === projectPick) ? projectPick : projects[0]?.id ?? null;
  const detected = mode !== "goal" && mode !== "ask" && looksLikeQuestion(text);
  const asking = mode === "ask" || (mode !== "goal" && (askOverride ?? detected));
  const specs = asking ? [] : parseCommand(text, mode);
  // Per-line developer (ADR-076): unknown or disabled names stop the send, so nothing goes to the wrong agent.
  const lineAgent = (spec: CommandSpec) => (spec.agent ? resolveAgent(spec.agent, agents.filter((a) => a.enabled)) : null);
  const dupes = findDuplicates(specs, recent, projectId);
  const unknown = specs.filter((sp) => sp.agent && !lineAgent(sp)).map((sp) => `@${sp.agent}`);
  const active = agents.filter((a) => a.enabled);
  const devAgent = active.find((a) => a.id === developer);
  const mainDev = useMainDeveloper(projectId);   // ADR-164: "auto" names the main developer when one is set

  const send = useMutation({
    mutationFn: async (): Promise<{ created: Task[]; conv: Conversation | null }> => {
      if (following && convs.conv) {
        return { created: [], conv: await post<Conversation>(`/conversations/${convs.conv.id}/messages`, { text }) };
      }
      if (!projectId) throw new Error(t("cmd.noProject"));
      const pair = { developer_agent_id: developer || null, reviewer_agent_id: reviewer || null };
      if (asking) {   // ADR-138: a question is only answered, no task
        const conv = await post<Conversation>("/conversations", { project_id: projectId, text, ...pair });
        return { created: [], conv };
      }
      const at = start ? startAtFor(when) : null;
      // One request, one transaction (ADR-070): either every line becomes a task, or none does.
      const created = await post<Task[]>("/tasks/batch", {
        start, chain: mode === "sequential", ...(at ? { start_at: at.toISOString() } : {}),
        tasks: specs.map(({ agent: _alias, ...spec }) => ({
          project_id: projectId, ...spec, submit: true,
          developer_agent_id: mode === "goal" ? null : lineAgent({ ...spec, agent: _alias }) || developer || null,
          // A line with its own developer gets an automatic (cross-provider) reviewer.
          reviewer_agent_id: mode === "goal" || _alias ? null : reviewer || null,
          metadata_json: { source: "command", ...(mode === "goal" ? { kind: "goal", ...(start ? { auto_start: true } : {}) } : {}), ...(challenge ? { challenge: true } : {}) },
        })),
      });
      // ADR-138: the agents also answer the order in words, in the answer area. The tasks exist either way.
      const conv = await post<Conversation>("/conversations", { project_id: projectId, text, task_ids: created.map((x) => x.id), ...pair })
        .catch(() => null);
      return { created, conv };
    },
    onSuccess: ({ created, conv }) => {
      if (following) {   // a follow-up: show it at once, keep the box on this conversation
        if (conv) convs.show(conv);
        setText("");
        return;
      }
      setLast(created);
      setAskOverride(null);
      if (conv) openConversation(conv.id);
      setAnswered(solo && conv ? conv.id : null);
      const next = pushHistory(history, { text, mode, at: Date.now() });
      saveHistory(next);
      setText("");
      setWhen("now");
      message.success(created.length ? t("cmd.sent").replace("{n}", String(created.length)) : t("cmd.asked"));
      qc.invalidateQueries();
    },
    onError: (e: Error) => { message.error(e.message); qc.invalidateQueries(); },
  });

  const agentOption = (a: Agent) => ({
    label: `${a.display_name || a.id}${a.adapter === "mock" ? " · MOCK" : ""}`, value: a.id,
  });
  // The command box can always be dragged bigger from its bottom-right corner (ADR-127).
  // On its own page the console fills the window instead (ADR-143), so it has no drag handle.
  const rz = useResizable(fill ? undefined : tid, { always: true, label: t("cc.resizeHandle") });
  const navigate = useNavigate();
  const fillRef = useFillHeight(fill);
  const canSend = following ? !!text.trim() && !send.isPending
    : (asking ? !!text.trim() : specs.length > 0) && !!projectId && !send.isPending && unknown.length === 0;
  const pick = (id: number) => { convs.setActive(id); };
  const newOrder = () => { setFollow(false); box.current?.focus(); };
  const submit = () => { if (canSend) send.mutate(); };
  // ADR-143: the answers have their own page; ADR-225: and each conversation its own address.
  const toAnswers = () => navigate(answered ? `/answers/${answered}` : "/answers");

  return (
    <section ref={(el) => { rz.ref(el); fillRef(el); }} className={`cc-panel cc-command ${solo ? "cc-order" : ""} ${fill ? "cc-fill" : ""} ${rz.className}`}
             style={rz.style} data-testid={tid}>
      <div className="cc-ph"><span className="cc-bar" /><h3>{t(solo ? "cmd.orderTitle" : "cmd.title")}</h3><span className="cc-en">{solo ? "COMMAND" : "COMMAND · ANSWERS"}</span>
        {!solo && convs.conv && (convs.conv.developer_name || convs.conv.reviewer_name) ? <span className="cc-extra" data-testid="ans-pair">
          {t("ans.developer")} <b>{convs.conv.developer_name || "—"}</b> · {t("ans.reviewer")} <b>{convs.conv.reviewer_name || "—"}</b></span>
          : <span className="cc-extra">{t("cmd.hint")}</span>}</div>
      <div className={solo ? "cc-order-body" : "cc-console"}>
      {!solo && <ConversationList list={convs.list} current={convs.current} onPick={pick} onNew={newOrder} />}
      <div className={solo ? "cc-order-main" : "cc-console-main"}>
      {!solo && <ConversationThread conv={convs.conv} onChange={convs.show} />}
      {!solo && convs.conv && (
        <div className="cc-cmd-target" role="tablist" data-testid={`${tid}-target`}>
          <button type="button" role="tab" aria-selected={!following} className={`cc-chip ${!following ? "on" : ""}`}
                  onClick={() => setFollow(false)} data-testid="cc-target-new">{t("cmd.targetNew")}</button>
          <button type="button" role="tab" aria-selected={following} className={`cc-chip ${following ? "on" : ""}`}
                  onClick={() => setFollow(true)} data-testid="cc-target-follow" title={convs.conv.title}>
            {t("cmd.targetFollow")}：{clip(convs.conv.title, 24)}</button>
        </div>
      )}
      <div className="cc-cmd-row">
        <span className="cc-prompt cc-num">&gt;_</span>
        <textarea ref={box} className="cc-cmd-input" data-testid={`${tid}-input`} rows={rowsFor(text, following, solo)}
                  title={t("cmd.dragHint")}
                  value={text} onChange={(e) => setText(e.target.value)} placeholder={following ? t("ans.placeholder") : t(`cmd.placeholder.${mode}`)}
                  onKeyDown={(e) => {
                    // Arrow-up in an empty box brings back the last order, like a shell.
                    if (e.key === "ArrowUp" && !text && history[0] && !following) { e.preventDefault(); recall(history[0]); return; }
                    if (e.key === "Escape") { e.currentTarget.blur(); return; }
                    // A follow-up is a chat line: Enter sends, Shift+Enter breaks the line. Orders keep Ctrl+Enter.
                    if (e.key === "Enter" && following && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); submit(); return; }
                    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submit(); } }} />
        <Button type="primary" size="large" className="cc-cmd-send" data-testid={`${tid}-submit`} disabled={!canSend}
                loading={send.isPending} onClick={submit}>
          {following ? t("ans.send") : asking ? t("cmd.sendAsk") : specs.length > 1 ? t("cmd.sendN").replace("{n}", String(specs.length)) : t("cmd.send")}
          <span className="cc-kbd">{following ? "↵" : "⌘/Ctrl ↵"}</span>
        </Button>
      </div>
      <VideoLinks text={text} draft />
      {!following && <>
      <div className="cc-cmd-opts">
        <Select size="small" value={mode} data-testid={`${tid}-mode`} popupMatchSelectWidth={false} style={{ minWidth: 150 }}
                onChange={(v: CommandMode) => { setMode(v); remember(MODE_KEY, String(v)); }}
                options={(["parallel", "sequential", "single", "goal", "ask"] as const).map((m) => ({ label: t(`cmd.mode.${m}`), value: m }))} />
        <Select size="small" style={{ minWidth: 150 }} value={projectId ?? undefined} placeholder={t("cmd.project")}
                onChange={(v: number) => { setProject(v); remember(PROJECT_KEY, String(v)); }}
                options={projects.map((p) => ({ label: p.name, value: p.id }))} data-testid={`${tid}-project`} />
        {mode !== "goal" && <>
          <Select size="small" style={{ minWidth: 170 }} value={developer} onChange={setDeveloper} data-testid={`${tid}-developer`}
                  options={[{ label: mainDev.data?.agent ? t("main.auto").replace("{agent}", mainDev.data.agent) : t("cmd.devAuto"), value: "" }, ...active.filter((a) => a.capabilities.includes("develop")).map(agentOption)]} />
          <Select size="small" style={{ minWidth: 170 }} value={reviewer} onChange={setReviewer} data-testid={`${tid}-reviewer`}
                  options={[{ label: t("cmd.revAuto"), value: "" },
                    ...active.filter((a) => a.capabilities.includes("review") && (!devAgent || a.provider_id !== devAgent.provider_id)).map(agentOption)]} />
        </>}
        <Dropdown disabled={history.length === 0} trigger={["click"]}
                  menu={{ items: history.map((h, i) => ({ key: String(i),
                    label: <span data-testid="cc-history-item">
                      <span role="button" tabIndex={0} className={`cc-pin ${h.pinned ? "on" : ""}`} title={t(h.pinned ? "cmd.unpin" : "cmd.pin")}
                            data-testid={`cc-pin-${i}`}
                            onClick={(e) => { e.stopPropagation(); saveHistory(togglePin(history, i)); }}>{h.pinned ? "★" : "☆"}</span>{" "}
                      {clip(h.text.replace(/\n/g, " / "), 60)} <small style={{ opacity: 0.6 }}>· {t(`cmd.mode.${h.mode}`)}</small></span> })),
                    onClick: ({ key }) => recall(history[Number(key)]) }}>
          <Button size="small" data-testid="cc-history">{t("cmd.history")} ({history.length}){history.some((h) => h.pinned) ? ` · ★${history.filter((h) => h.pinned).length}` : ""}</Button>
        </Dropdown>
        <Tooltip title={t("cmd.challengeHint")}><span className="cc-cmd-switch"><Switch size="small" checked={challenge} data-testid={`${tid}-challenge`}
          onChange={(v) => { setChallenge(v); remember("aiops.cmd.challenge", v ? "1" : "0"); }} /> {t("cmd.challenge")}</span></Tooltip>
        {/* ADR-228: one list says when; it used to be a switch and a list that both read 立即开始 */}
        <Tooltip title={start ? t("cmd.when.hint") : t("cmd.startHint")}><Select size="small" style={{ minWidth: 110 }} value={start ? when : "hold"}
          onChange={(v: StartWhen | "hold") => { setStart(v !== "hold"); if (v !== "hold") setWhen(v); }} data-testid={`${tid}-when`}
          options={(["now", "h1", "h3", "tonight", "morning", "hold"] as const).map((w) => ({ label: t(`cmd.when.${w}`), value: w }))} /></Tooltip>
        {unknown.length > 0 && <span className="cc-cmd-preview cc-cmd-bad" data-testid={`${tid}-unknown`}>
          {t("cmd.unknownAgent").replace("{names}", unknown.join(" "))}</span>}
        {dupes.length > 0 && <span className="cc-cmd-preview cc-cmd-bad" data-testid={`${tid}-dupes`}>
          {t("cmd.duplicate").replace("{list}", dupes.map((d) => `#${d.id}`).join(" "))}</span>}
        {mode !== "ask" && mode !== "goal" && (detected || askOverride !== null) && text.trim() && (
          <span className="cc-cmd-preview cc-cmd-ask" data-testid={`${tid}-ask`}>
            {asking ? t("cmd.askDetected") : t("cmd.previewParallel").replace("{n}", String(parseCommand(text, mode).length))}
            <button type="button" className="cc-chip" data-testid={`${tid}-ask-toggle`}
                    onClick={() => setAskOverride(!asking)}>{asking ? t("cmd.askAsTask") : t("cmd.askAsQuestion")}</button>
          </span>)}
        {mode === "ask" && text.trim() && <span className="cc-cmd-preview" data-testid={`${tid}-preview`}>{t("cmd.previewAsk")}</span>}
        {specs.length > 0 && !(detected || askOverride !== null) && <span className="cc-cmd-preview" data-testid={`${tid}-preview`}>
          {mode === "parallel" ? t("cmd.previewParallel").replace("{n}", String(specs.length))
            : mode === "sequential" ? t("cmd.previewSequential").replace("{n}", String(specs.length))
            : mode === "goal" ? t(start ? "cmd.previewGoalAuto" : "cmd.previewGoal") : t("cmd.previewSingle").replace("{n}", String(specs[0].acceptance_criteria.length))}
          {start && when !== "now" && t("cmd.when.preview").replace("{time}", dayTime(startAtFor(when)))}
        </span>}
      </div>
      {!text && history.some((h) => h.pinned) && (
        // ADR-115: pinned orders one click away while the box is empty.
        <div className="cc-cmd-last" data-testid="cc-pinned">★ {history.filter((h) => h.pinned).slice(0, 6).map((h, i) => (
          <button type="button" key={i} className="cc-chip" onClick={() => recall(h)} title={h.text}>{clip(h.text.replace(/\n/g, " / "), 36)}</button>))}
        </div>
      )}
      {(mode === "parallel" || mode === "sequential") && specs.some((sp) => sp.agent || sp.priority) && (
        // ADR-106: how each line was read (who develops it, how urgent), before anything is sent.
        <ol className="cc-cmd-lines" data-testid={`${tid}-lines`}>
          {specs.map((sp, i) => (
            <li key={i}>
              {sp.priority ? <b className={`cc-prio p${sp.priority}`}>{sp.priority === 1 ? t("cmd.urgent") : t("cmd.high")}</b> : null}
              {sp.agent ? <span className={`cc-chip ${lineAgent(sp) ? "" : "danger"}`}>{lineAgent(sp) ?? `@${sp.agent}?`}</span> : <span className="cc-chip">{developer || t("cmd.devAuto")}</span>}
              {" "}{clip(sp.title, 80)}
            </li>))}
        </ol>
      )}
      {(last.length > 0 || answered != null) && (
        <div className="cc-cmd-last">{last.length > 0 && <>{t("cmd.last")} {last.map((x) => <Link key={x.id} to={`/tasks/${x.id}`} className="cc-chip">#{x.id} {clip(x.title, 40)}</Link>)}</>}
          {answered != null && <button type="button" className="cc-chip cc-chip-go" data-testid="cc-order-answers" onClick={toAnswers}>{t("cmd.seeAnswers")} →</button>}</div>
      )}
      </>}
      </div>
      </div>
      {rz.handle}
    </section>
  );
}
