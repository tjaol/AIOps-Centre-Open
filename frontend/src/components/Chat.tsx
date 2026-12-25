import { hhmm } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Dropdown, Grid, Select, Tooltip } from "antd";
import { useEffect, useMemo, useRef, useState, type DragEvent, type KeyboardEvent, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api, ApiError, getToken, patch, post } from "../api/client";
import type { Agent, Conversation, ConversationMessage, Project, Task } from "../api/types";
import { stateLabel } from "../features/labels";
import { touchFirst } from "../features/phone";
import { useRole } from "../features/useRole";
import { away, systemNote } from "../features/popup";
import { keepDone } from "../features/missed";
import { noteToast } from "../features/noteToast";
import { useI18n } from "../locales/i18n";
import { isThinking, liveText } from "./AnswerPanel";
import { parseCommand, resolveAgent, useFillHeight } from "./CommandBar";
import { MarkdownView } from "./Deliverables";
import { cardOf, ChatCard, RelayPicker, type RelayPlan } from "./ChatCards";
import { PageLinks } from "./PageLinks";
import { VideoLinks, videoWait } from "./VideoLinks";
import { useWorkbench, Workbench } from "./Workbench";
import { askOf, ChangesCard, ModePicker, nextMode, PermissionCard, saveMode, savedMode, type ChatMode } from "./ChatWork";
import { FileChip, filesOf, ModelPicker, saveView, savedView, ToolRows, uploadFile, useDebounced, type Upload, type ViewMode } from "./ChatParts";

/** ADR-222: 「指令与回答」 as a chat window, like Claude Code: one agent per conversation that remembers it, the
 * answer appearing as it is written, Enter sends, `/` commands instead of a row of settings, tasks as one card
 * each that updates in place, and the platform's progress lines folded away. */

type T = ReturnType<typeof useI18n>["t"];
const ACTIVE_KEY = "aiops.ask.active";
const PROJECT_KEY = "aiops.cmd.project";
const DRAFT_KEY = "aiops.chat.draft";
const WB_KEY = "aiops.chat.workbench";

const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
function remember(key: string, value: string) { try { localStorage.setItem(key, value); } catch { /* private mode */ } }
function recall(key: string): string { try { return localStorage.getItem(key) ?? ""; } catch { return ""; } }

// --------------------------------------------------------------------------- slash commands

export interface SlashCommand { name: string; hint: string; needsText?: boolean }
export const SLASH = ["任务", "并行", "顺序", "目标", "审核", "换", "项目", "停", "新"] as const;
export type SlashName = (typeof SLASH)[number];
/** The commands that need an open conversation: the overview's box (ADR-228) does not offer them. */
const IN_CHAT: readonly SlashName[] = ["审核", "停", "新"];

/** ADR-225: every conversation has its own address, /answers/12; /answers/new is an empty one. */
export const chatPath = (id: number | "new") => `/answers/${id}`;
export function chatRoute(pathname: string): number | "new" | null {
  const m = pathname.match(/^\/answers\/(\d+|new)\/?$/);
  return !m ? null : m[1] === "new" ? "new" : Number(m[1]);
}

/** "/并行 a\nb" → { cmd: "并行", rest: "a\nb" }; text that does not start with a known command → null. */
export function parseSlash(text: string): { cmd: SlashName; rest: string } | null {
  const m = text.match(/^\/(\S+)(?:[ \t]+|\n|$)([\s\S]*)$/);
  if (!m) return null;
  const name = m[1] as SlashName;
  return (SLASH as readonly string[]).includes(name) ? { cmd: name, rest: m[2].trim() } : null;
}

/** The commands matching what is typed after "/" (the menu over the input box). */
export function slashMatches(text: string): SlashName[] {
  const m = text.match(/^\/(\S*)$/);
  if (!m) return [];
  return SLASH.filter((c) => c.startsWith(m[1]));
}

/** Progress of a task as a bar, from its state. */
export function taskProgress(state: string): number {
  return ({ draft: 5, ready: 8, queued: 12, running: 40, awaiting_tool_approval: 40, rework: 55, reviewing: 70,
    awaiting_approval: 88, completed: 100 } as Record<string, number>)[state] ?? 30;
}

/** "今天" / "昨天" / "更早" for the conversation list. */
export function dayGroup(iso: string, now = new Date()): "today" | "yesterday" | "earlier" {
  const d = new Date(iso);
  const start = new Date(now); start.setHours(0, 0, 0, 0);
  if (d >= start) return "today";
  start.setDate(start.getDate() - 1);
  return d >= start ? "yesterday" : "earlier";
}

/** The steps an answer took, counted for the folded line: "读了 3 个文件 · 搜索 2 次". */
export function stepSummary(steps: { tool: string }[], t: T): string {
  const n = (tools: string[]) => steps.filter((s) => tools.includes(s.tool)).length;
  const read = n(["Read", "NotebookRead"]), search = n(["Grep", "Glob", "WebSearch"]), web = n(["WebFetch"]);
  const other = steps.length - read - search - web;
  return [read && t("chat.steps.read").replace("{n}", String(read)), search && t("chat.steps.search").replace("{n}", String(search)),
    web && t("chat.steps.web").replace("{n}", String(web)), other && t("chat.steps.other").replace("{n}", String(other))]
    .filter(Boolean).join(" · ");
}

// --------------------------------------------------------------------------- data

/** The open conversation, pushed by the server as it changes (ADR-222 stream); polling when the stream is not
 * there (an older backend, a proxy that buffers). */
function useConversation(id: number | null) {
  const qc = useQueryClient();
  const [streaming, setStreaming] = useState(false);
  const query = useQuery({
    queryKey: ["conversation", id], enabled: id != null,
    queryFn: () => api<Conversation>(`/conversations/${id}`),
    retry: (n, e) => !(e instanceof ApiError && e.status === 404) && n < 3,
    refetchInterval: (q) => (streaming ? false : q.state.data?.thinking ? 1000 : 8000),
  });
  useEffect(() => {
    if (id == null || typeof ReadableStream === "undefined") return;
    let stop = false;
    let ctrl: AbortController | null = null;
    let wait = 1000;
    const run = async () => {
      while (!stop) {
        ctrl = new AbortController();
        try {
          const res = await fetch(`/api/v1/conversations/${id}/stream`, { headers: { Authorization: `Bearer ${getToken()}` }, signal: ctrl.signal });
          if (!res.ok || !res.body || !(res.headers.get("content-type") ?? "").includes("text/event-stream")) { setStreaming(false); return; }
          setStreaming(true);
          wait = 1000;
          const reader = res.body.getReader();
          const dec = new TextDecoder();
          let buf = "";
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += dec.decode(value, { stream: true });
            let cut;
            while ((cut = buf.indexOf("\n\n")) >= 0) {
              const block = buf.slice(0, cut);
              buf = buf.slice(cut + 2);
              const data = block.split("\n").filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
              if (!data) continue;
              try {
                const conv = JSON.parse(data) as Conversation;
                if (conv && conv.id === id) {
                  qc.setQueryData(["conversation", id], conv);
                  void qc.invalidateQueries({ queryKey: ["chat-list"] });
                }
              } catch { /* a cut message: the next one is whole */ }
            }
          }
        } catch { if (stop) return; }
        setStreaming(false);
        await new Promise((r) => setTimeout(r, wait));
        wait = Math.min(wait * 2, 10_000);
      }
    };
    void run();
    return () => { stop = true; ctrl?.abort(); };
  }, [id, qc]);
  const conv = query.data && query.data.id === id && Array.isArray(query.data.messages) ? query.data : undefined;
  return { conv, gone: query.error instanceof ApiError && query.error.status === 404 };
}

// --------------------------------------------------------------------------- pieces

function TaskCard({ task, onPause, asks }: { task: { id: number; title: string; state: string }; onPause: (id: number) => void; asks?: boolean }) {
  const { t } = useI18n();
  const running = ["queued", "running", "reviewing", "rework", "awaiting_tool_approval"].includes(task.state);
  const bad = ["failed", "blocked", "cancelled", "paused"].includes(task.state);
  return (
    <div className={`chat-task ${bad ? "bad" : task.state === "completed" ? "ok" : ""}`} data-testid={`chat-task-${task.id}`} data-state={task.state}>
      <div className="chat-task-row"><b>#{task.id} {clip(task.title, 60)}</b>
        <span className={`chat-st st-${task.state}`} title={task.state}>{asks ? t("wait.confirm") : stateLabel(t, task.state)}</span></div>
      <div className="chat-bar"><i style={{ width: `${taskProgress(task.state)}%` }} /></div>
      <div className="chat-task-row chat-task-acts">
        {running && <button type="button" className="chat-btn" onClick={() => onPause(task.id)} data-testid={`chat-task-pause-${task.id}`}>{t("chat.pause")}</button>}
        <Link className="chat-btn" to={`/tasks/${task.id}`}>{t("chat.openTask")}</Link>
      </div>
    </div>
  );
}

type Item = { kind: "msg"; m: ConversationMessage } | { kind: "notes"; notes: ConversationMessage[] } | { kind: "tasks"; ids: number[]; m: ConversationMessage };

/** Platform notes in a row become one folded line; the note that announces new tasks becomes their cards. */
export function arrange(messages: ConversationMessage[]): Item[] {
  const out: Item[] = [];
  const shown = new Set<number>();
  for (const m of messages) {
    if (m.author === "platform" && m.kind !== "error" && m.kind !== "card") {
      const ids = (Array.isArray(m.data?.task_ids) ? (m.data.task_ids as number[]) : []).filter((x) => !shown.has(x));
      if (ids.length) { ids.forEach((x) => shown.add(x)); out.push({ kind: "tasks", ids, m }); continue; }
      const last = out[out.length - 1];
      if (last?.kind === "notes") last.notes.push(m); else out.push({ kind: "notes", notes: [m] });
      continue;
    }
    out.push({ kind: "msg", m });
  }
  return out;
}

function Message({ m, onToTask, busy, verbose, queued, conv, onChanges, onRunPlan, last, agents }: {
  m: ConversationMessage; onToTask: (title: string) => void; busy: boolean; verbose: boolean; queued: boolean;
  conv?: Conversation; onChanges?: () => void; onRunPlan?: () => void; last?: boolean; agents: Agent[];
}) {
  const { t } = useI18n();
  if (m.author === "owner") {
    const files = filesOf(m);
    return (
      <div className="chat-me" data-testid="chat-owner">
        {files.length > 0 && <div className="chat-me-files">{files.map((u) => <FileChip key={u.token} u={u} />)}</div>}
        {!(files.length && m.text === "（见附件）") && <div className="chat-me-b">{m.text}</div>}
        <PageLinks m={m} />
        <VideoLinks text={m.text} />
        {m.data?.steered ? <span className="chat-steered" data-testid="chat-steered">{t("chat.steered")}</span> : null}
      </div>
    );
  }
  if (cardOf(m) && conv) return <ChatCard m={m} conv={conv} agents={agents} />;   // ADR-265..267
  if (m.author === "platform") {   // an error note
    return <div className="chat-note bad" data-testid="chat-error">{m.text}</div>;
  }
  const role = m.kind === "conclusion" ? t("ans.conclusion") : m.role === "reviewer" ? t("ans.reviewer") : "";
  const suggested = typeof m.data?.suggested_task === "string" ? m.data.suggested_task : "";
  const topics = Array.isArray(m.data?.platform_topics) ? (m.data.platform_topics as string[]) : [];
  const live = liveText(m);
  return (
    <div className={`chat-ag ${m.role} ${m.kind}`} data-testid={`chat-agent-${m.id}`} data-status={m.status}>
      <div className="chat-who">{role && <span className={`chat-role ${m.kind === "conclusion" ? "conclusion" : m.role}`}>{role}</span>}
        <b>{m.agent_name || m.agent_id}</b>{m.data?.adapter === "mock" ? <span className="cc-badge mock">MOCK</span> : null}
        {!isThinking(m) && <time>{hhmm(m.updated_at)}</time>}
        {typeof m.data?.model === "string" && !isThinking(m) ? <span className="chat-mdl" data-testid="chat-answer-model">{m.data.model}</span> : null}
        {m.data?.stopped ? <span className="chat-tag" data-testid="chat-stopped">{t("chat.stopped")}</span> : null}</div>
      <ToolRows m={m} thinking={isThinking(m)} verbose={verbose} />
      {conv && <PermissionCard conv={conv} m={m} />}
      {isThinking(m) && live ? <div className="chat-body" data-testid="chat-live"><MarkdownView text={live} /><span className="cc-ans-cursor" /></div>
        : isThinking(m) && askOf(m) ? <span className="cc-ans-typing" data-testid="chat-waiting-you">{t("chat.perm.waiting")}</span>
        : isThinking(m) && queued ? <span className="cc-ans-typing" data-testid="chat-queued">{t("chat.queued")}</span>
        : isThinking(m) ? <span className="cc-ans-typing" data-testid="chat-thinking">{videoWait(m.data) || t("ans.thinking")}<i /><i /><i /></span>
        : m.status === "failed" ? <div className="chat-note bad">{m.text}</div>
        : m.status === "skipped" ? <div className="chat-note">{m.text}</div>
        : <div className="chat-body"><MarkdownView text={m.text} /></div>}
      {!isThinking(m) && onChanges && <ChangesCard m={m} onOpen={onChanges} />}
      {!isThinking(m) && last && m.data?.chat_mode === "plan" && m.status === "done" && onRunPlan && conv?.mode === "plan" &&
        <button type="button" className="chat-btn chat-go" disabled={busy} onClick={onRunPlan} data-testid="chat-run-plan">▶ {t("chat.runPlan")}</button>}
      {topics.length > 0 && !isThinking(m) && <div className="chat-src">{t("ans.sources")}{topics.map((x) => t(`ans.topic.${x}` as Parameters<T>[0])).join("、")}</div>}
      {suggested && !isThinking(m) && <button type="button" className="chat-btn chat-go" disabled={busy} onClick={() => onToTask(suggested)}
        data-testid="chat-to-task">▶ {t("chat.makeTask")}：{clip(suggested, 50)}</button>}
    </div>
  );
}

function Notes({ notes }: { notes: ConversationMessage[] }) {
  const { t } = useI18n();
  const last = notes[notes.length - 1];
  return (
    <details className="chat-notes" data-testid="chat-notes">
      <summary><time>{hhmm(last.created_at)}</time> {clip(last.text, 80)}{notes.length > 1 ? <em> · {t("chat.moreNotes").replace("{n}", String(notes.length))}</em> : null}</summary>
      <ol>{notes.map((n) => <li key={n.id}><time>{hhmm(n.created_at)}</time> {n.text}{n.task_id ? <> <Link to={`/tasks/${n.task_id}`}>#{n.task_id}</Link></> : null}</li>)}</ol>
    </details>
  );
}

// --------------------------------------------------------------------------- the page

/** `box` (ADR-228) is only the input box, for the overview: what it sends opens as a conversation of its own.
 * `extra` goes next to its project and agent. */
export function ChatWindow({ box: boxOnly = false, extra }: { box?: boolean; extra?: ReactNode } = {}) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const mobile = Grid.useBreakpoint().md === false;
  const admin = useRole() === "admin";
  const fillRef = useFillHeight(!boxOnly, mobile);
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const { data: projectsRaw } = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects") });
  const { data: agentsRaw } = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  const projects = Array.isArray(projectsRaw) ? projectsRaw : [];
  const agents = Array.isArray(agentsRaw) ? agentsRaw : [];
  const [showArchived, setShowArchived] = useState(false);   // ADR-223: the 已归档 view of the list
  const { data: listRaw } = useQuery({
    queryKey: ["chat-list", showArchived], enabled: !boxOnly, queryFn: () => api<Conversation[]>(`/conversations?limit=60&archived=${showArchived}`),
    refetchInterval: (q) => (Array.isArray(q.state.data) && q.state.data.some((c) => c.thinking) ? 3000 : 15_000),
  });
  const list = useMemo(() => (Array.isArray(listRaw) ? listRaw : []), [listRaw]);
  // ADR-225: the address says which conversation is open, so a link, a notification, Back and a reload all open the
  // same one. /answers alone opens the last one looked at.
  const route = chatRoute(pathname);
  const last = Number(recall(ACTIVE_KEY)) || null;
  const current = boxOnly || route === "new" ? null : route ?? (list.some((c) => c.id === last) ? last : (listRaw ? list[0]?.id ?? null : last));
  const { conv, gone } = useConversation(current);
  const setActive = (id: number | null) => {
    setListOpen(false);
    if (id != null) remember(ACTIVE_KEY, String(id));
    navigate(chatPath(id ?? "new"), { replace: route === "new" });
  };
  useEffect(() => {
    if (typeof route === "number") remember(ACTIVE_KEY, String(route));
    else if (!boxOnly && route == null && listRaw && current != null) navigate(chatPath(current), { replace: true });
  }, [route, boxOnly, listRaw, current, navigate]);
  useEffect(() => {   // a link to a conversation that is not there (any more)
    if (!gone || boxOnly) return;
    void message.warning(t("chat.gone").replace("{id}", String(current)));
    remember(ACTIVE_KEY, "");
    navigate("/answers", { replace: true });
  }, [gone]);   // eslint-disable-line react-hooks/exhaustive-deps

  const [wbWide, setWbWide] = useState(() => recall(WB_KEY) !== "0");   // wide screens: open unless closed
  const [wbPhone, setWbPhone] = useState(false);                          // phones: a drawer, opened on demand
  const wbOpen = mobile ? wbPhone : wbWide;
  const toggleWb = (open: boolean) => { if (mobile) setWbPhone(open); else { setWbWide(open); remember(WB_KEY, open ? "1" : "0"); } };
  const { data: wbData } = useWorkbench(current, !!conv?.thinking);
  const [search, setSearch] = useState("");
  const [listOpen, setListOpen] = useState(false);
  const [text, setTextState] = useState(() => recall(boxOnly ? `${DRAFT_KEY}.top` : DRAFT_KEY));
  const setText = (v: string) => { setTextState(v); remember(boxOnly ? `${DRAFT_KEY}.top` : DRAFT_KEY, v); };
  const [pick, setPick] = useState(0);
  const box = useRef<HTMLTextAreaElement>(null);
  const thread = useRef<HTMLDivElement>(null);
  const [newProject, setNewProject] = useState<number | null>(() => Number(recall(PROJECT_KEY)) || null);
  const [newAgent, setNewAgent] = useState("");
  const projectId = conv?.project_id ?? (projects.some((p) => p.id === newProject) ? newProject : projects[0]?.id ?? null);
  const developers = agents.filter((a) => a.enabled && a.capabilities.includes("develop"));
  const thinking = !!conv?.thinking;
  const [view, setViewState] = useState<ViewMode>(savedView);   // ADR-223: Ctrl+O shows every tool's output
  const toggleView = () => { const v: ViewMode = view === "verbose" ? "normal" : "verbose"; setViewState(v); saveView(v); };
  useEffect(() => {
    const on = (e: globalThis.KeyboardEvent) => { if (!boxOnly && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "o") { e.preventDefault(); toggleView(); } };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  });
  const [newPick, setNewPick] = useState<{ model?: string; effort?: string }>({});   // before the first message
  const [editing, setEditing] = useState<string | null>(null);                      // renaming the title
  // ADR-224: the permission mode (a new chat starts in the last one picked; without a project only 只问)
  const [newMode, setNewMode] = useState<ChatMode>(savedMode);
  const mode = conv ? conv.mode ?? "ask" : projectId ? newMode : "ask";
  const [relay, setRelay] = useState<RelayPlan | null>(null);   // ADR-267: for the next message only
  const [wbFocus, setWbFocus] = useState<{ tab: "changes"; n: number }>({ tab: "changes", n: 0 });

  // the newest message in view, also while it grows
  const msgs = conv?.messages ?? [];
  const lastLen = msgs.length ? liveText(msgs[msgs.length - 1]).length + msgs[msgs.length - 1].text.length : 0;
  useEffect(() => {
    const el = thread.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < 160;
    if (near || lastLen === 0) el.scrollTop = el.scrollHeight;
  }, [conv?.id, msgs.length, lastLen]);
  useEffect(() => {   // opening a chat shows its end, also after pictures and long answers have laid out
    const down = () => { const el = thread.current; if (el) el.scrollTop = el.scrollHeight; };
    const timers = [50, 300, 800].map((ms) => setTimeout(down, ms));
    return () => timers.forEach(clearTimeout);
  }, [conv?.id]);
  useEffect(() => { if (!mobile && !boxOnly) box.current?.focus(); }, [current, mobile, boxOnly]);
  useEffect(() => {   // ADR-095: "/" anywhere on the overview jumps to the box, like a search field
    if (!boxOnly) return;
    const on = (e: globalThis.KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey || el?.closest("input, textarea, select, [contenteditable=true]")) return;
      e.preventDefault();
      box.current?.focus();
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [boxOnly]);

  useEffect(() => {   // on a phone a long sentence wraps: the box grows with it, not only with new lines
    const el = box.current;
    if (!mobile || !el) return;
    el.style.height = "auto";
    if (text) el.style.height = `${Math.min(el.scrollHeight, 168)}px`;
  }, [text, mobile]);

  const show = (c: Conversation) => { qc.setQueryData(["conversation", c.id], c); void qc.invalidateQueries({ queryKey: ["chat-list"] }); };
  const done = (c: Conversation) => { show(c); setActive(c.id); setText(""); };
  const fail = (e: Error) => message.error(e.message, 6);

  // ADR-223: files dragged, pasted or picked; each uploads at once and is sent with the next message
  const [files, setFiles] = useState<{ key: string; name: string; u: Upload | null }[]>([]);
  const uploading = files.some((f) => !f.u);
  const tokens = files.flatMap((f) => (f.u ? [f.u.token] : []));
  const addFiles = (list: FileList | File[] | null) => {
    for (const f of Array.from(list ?? []).slice(0, 10)) {
      const key = `${Date.now()}-${Math.random()}`;
      setFiles((prev) => [...prev, { key, name: f.name, u: null }]);
      uploadFile(f).then((u) => setFiles((prev) => prev.map((x) => (x.key === key ? { ...x, u } : x))))
        .catch((e: Error) => { setFiles((prev) => prev.filter((x) => x.key !== key)); fail(e); });
    }
  };
  const picker = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);

  // ADR-223: "@" offers the project's files
  const [caret, setCaret] = useState(0);
  const mention = !text.startsWith("/") && projectId ? text.slice(0, caret).match(/(^|\s)@([^\s@]*)$/) : null;
  const mentionQ = useDebounced(mention ? mention[2] : null, 150);
  const { data: fileHits = [] } = useQuery({
    queryKey: ["chat-files", projectId, mentionQ], enabled: mentionQ != null && !!projectId,
    queryFn: () => api<string[]>(`/conversations/files?project_id=${projectId}&q=${encodeURIComponent(mentionQ ?? "")}`),
    staleTime: 30_000,
  });
  const fileMenu = mention && mentionQ != null ? fileHits.slice(0, 8) : [];
  const insertFile = (path: string) => {
    if (!mention) return;
    const start = caret - mention[2].length - 1;
    const next = `${text.slice(0, start)}@${path} ${text.slice(caret)}`;
    setText(next);
    const at = start + path.length + 2;
    setCaret(at);
    requestAnimationFrame(() => { box.current?.focus(); box.current?.setSelectionRange(at, at); });
  };

  const linkTasks = async (specs: ReturnType<typeof parseCommand>, extra: { chain?: boolean; goal?: boolean }, convId: number | null) => {
    if (!projectId) throw new Error(t("cmd.noProject"));
    return post<Task[]>("/tasks/batch", {
      start: true, chain: !!extra.chain,
      tasks: specs.map(({ agent: alias, ...spec }) => ({
        project_id: projectId, ...spec, submit: true,
        developer_agent_id: extra.goal ? null : (alias ? resolveAgent(alias, agents.filter((a) => a.enabled)) : null) || conv?.developer_agent_id || newAgent || null,
        reviewer_agent_id: null,
        metadata_json: { source: "chat", ...(convId ? { conversation_id: convId } : {}), ...(extra.goal ? { kind: "goal", auto_start: true } : {}) },
      })),
    });
  };

  const send = useMutation({
    mutationFn: async (raw: string): Promise<Conversation | null> => {
      const slash = parseSlash(raw);
      const id = conv?.id ?? null;
      if (slash) {
        const { cmd, rest } = slash;
        if (cmd === "新") { setActive(null); setText(""); return null; }
        if (cmd === "停") { if (!id) return null; return post<Conversation>(`/conversations/${id}/stop`); }
        if (cmd === "审核") { if (!id) throw new Error(t("chat.needConv")); return post<Conversation>(`/conversations/${id}/review`); }
        if (cmd === "换") {
          const agent = rest ? resolveAgent(rest.replace(/^@/, ""), agents.filter((a) => a.enabled)) : null;
          if (!agent) throw new Error(t("chat.whichAgent"));
          if (!id) { setNewAgent(agent); setText(""); return null; }
          return patch<Conversation>(`/conversations/${id}`, { developer_agent_id: agent });
        }
        if (cmd === "项目") {
          const p = projects.find((x) => x.name === rest || String(x.id) === rest);
          if (!p) throw new Error(t("chat.whichProject"));
          if (!id) { setNewProject(p.id); remember(PROJECT_KEY, String(p.id)); setText(""); return null; }
          return patch<Conversation>(`/conversations/${id}`, { project_id: p.id });
        }
        if (cmd === "任务" && id && !rest) return post<Conversation>(`/conversations/${id}/to-task`, { title: "" });
        if (cmd === "任务" && id) return post<Conversation>(`/conversations/${id}/to-task`, { title: rest.split("\n")[0], start: true });
        const mode = cmd === "目标" ? "goal" : cmd === "任务" ? "single" : cmd === "顺序" ? "sequential" : "parallel";
        const specs = parseCommand(rest, mode);
        if (!specs.length) throw new Error(t("chat.needText"));
        const created = await linkTasks(specs, { chain: cmd === "顺序", goal: cmd === "目标" }, id);
        if (id) return post<Conversation>(`/conversations/${id}/messages`, { text: raw, attachments: tokens });
        return post<Conversation>("/conversations", { project_id: projectId, text: rest, task_ids: created.map((x) => x.id), developer_agent_id: newAgent || null, attachments: tokens, ...newPick, mode: newMode });
      }
      const arranged = relay && projectId ? { relay } : {};
      if (id) return post<Conversation>(`/conversations/${id}/messages`, { text: raw, attachments: tokens, ...arranged });
      if (!projectId) throw new Error(t("cmd.noProject"));
      return post<Conversation>("/conversations", { project_id: projectId, text: raw, developer_agent_id: newAgent || null, attachments: tokens, ...newPick, mode: newMode, ...arranged });
    },
    onSuccess: (c) => { if (c) { done(c); setFiles([]); setNewPick({}); setRelay(null);
      setTimeout(() => { const el = thread.current; if (el) el.scrollTop = el.scrollHeight; }, 60); } },   // what was just said is in view
    onError: fail,
  });
  const stopNow = useMutation({ mutationFn: () => post<Conversation>(`/conversations/${conv?.id}/stop`), onSuccess: show, onError: fail });
  const toTask = useMutation({ mutationFn: (title: string) => post<Conversation>(`/conversations/${conv?.id}/to-task`, { title }),
    onSuccess: (c) => { show(c); message.success(t("ans.taskMade")); }, onError: fail });
  const pause = useMutation({ mutationFn: (id: number) => post<Task>(`/tasks/${id}/pause`),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ["conversation", conv?.id] }); }, onError: fail });
  const change = useMutation({ mutationFn: (body: Record<string, unknown>) => patch<Conversation>(`/conversations/${conv?.id}`, body), onSuccess: show, onError: fail });
  const archive = useMutation({   // ADR-223
    mutationFn: ({ id, archived }: { id: number; archived: boolean }) => patch<Conversation>(`/conversations/${id}`, { archived }),
    onSuccess: (c) => { void qc.invalidateQueries({ queryKey: ["chat-list"] }); qc.setQueryData(["conversation", c.id], c);
      if (c.archived && c.id === current) { remember(ACTIVE_KEY, ""); navigate("/answers", { replace: true }); }
      message.success(c.archived ? t("chat.archived") : t("chat.unarchived")); }, onError: fail });
  const setMode = (m: ChatMode) => {
    saveMode(m);
    if (conv) { if (m !== conv.mode) change.mutate({ mode: m }); } else setNewMode(m);
  };
  const openChanges = () => { toggleWb(true); setWbFocus((f) => ({ tab: "changes", n: f.n + 1 })); };
  const runPlan = useMutation({   // ADR-224: 按这个计划做 — the same chat goes on in 自动改文件
    mutationFn: async () => {
      await patch<Conversation>(`/conversations/${conv?.id}`, { mode: "accept_edits" });
      saveMode("accept_edits");
      return post<Conversation>(`/conversations/${conv?.id}/messages`, { text: t("chat.runPlanText") });
    },
    onSuccess: show, onError: fail,
  });
  useEffect(() => {   // the 改动 view reads the worktree again once an answer is finished
    if (!thinking && current != null) void qc.invalidateQueries({ queryKey: ["chat-diff", current] });
  }, [thinking, current, qc]);
  const rename = (title: string) => { const v = title.trim(); setEditing(null); if (conv && v && v !== conv.title) change.mutate({ title: v }); };

  // ADR-223: tell the owner when an answer is ready and they are looking elsewhere (like Claude Code desktop)
  const wasThinking = useRef(new Map<number, boolean>());
  useEffect(() => {
    for (const c of list) {
      const before = wasThinking.current.get(c.id);
      wasThinking.current.set(c.id, c.thinking);
      if (before && !c.thinking && (c.id !== current || away())) {
        const body = clip(c.last || c.title, 80);
        const title = t("chat.doneNote").replace("{title}", clip(c.title, 30));
        noteToast(message, { key: `chat-${c.id}`, type: "info", go: t("missed.go"), testId: "chat-done-note", text: title, open: () => setActive(c.id) });
        keepDone({ kind: "done", title: t("missed.answer"), body: clip(c.title, 60), url: chatPath(c.id) });
        if (away()) void systemNote({ title, body, tag: `chat-${c.id}`, url: chatPath(c.id) }, () => setActive(c.id));
      }
    }
  }, [list]);   // eslint-disable-line react-hooks/exhaustive-deps
  const ideas = useMutation({ mutationFn: () => post<{ conversation_id: number }>("/incubator/ideas/round"),
    onSuccess: (r) => { message.success(t("ans.makeIdeasDone")); setActive(r.conversation_id); }, onError: fail });

  const matches = slashMatches(text).filter((c) => !boxOnly || !IN_CHAT.includes(c));
  const submit = () => { const v = text.trim(); if ((v || tokens.length) && !send.isPending && !uploading) send.mutate(v); };
  const complete = (name: SlashName) => { setText(`/${name} `); setPick(0); box.current?.focus(); };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing) return;
    if (fileMenu.length) {   // ADR-223: the "@" file list
      if (e.key === "ArrowDown") { e.preventDefault(); setPick((pick + 1) % fileMenu.length); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); setPick((pick - 1 + fileMenu.length) % fileMenu.length); return; }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) { e.preventDefault(); insertFile(fileMenu[pick % fileMenu.length]); setPick(0); return; }
      if (e.key === "Escape") { e.preventDefault(); setCaret(0); return; }
    }
    if (matches.length) {
      if (e.key === "ArrowDown") { e.preventDefault(); setPick((pick + 1) % matches.length); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); setPick((pick - 1 + matches.length) % matches.length); return; }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey && text !== `/${matches[pick % matches.length]}`)) {
        e.preventDefault(); complete(matches[pick % matches.length]); return;
      }
    }
    if (e.key === "Tab" && e.shiftKey) { e.preventDefault(); if (projectId) setMode(nextMode(mode)); return; }   // ADR-224
    if (e.key === "Escape") { if (thinking && conv) stopNow.mutate(); else e.currentTarget.blur(); return; }
    if (e.key === "ArrowUp" && !text) {   // the last thing you said, like a shell
      const mine = [...msgs].reverse().find((m) => m.author === "owner");
      if (mine) { e.preventDefault(); setText(mine.text); }
      return;
    }
    // ADR-230: with an on-screen keyboard Enter is a new line (there is no Shift+Enter); the button sends.
    if (e.key === "Enter" && !e.shiftKey && (e.ctrlKey || e.metaKey || !touchFirst())) { e.preventDefault(); submit(); }
  };

  const q = search.trim().toLowerCase();
  const filtered = q ? list.filter((c) => (c.title + " " + c.last).toLowerCase().includes(q)) : list;
  const groups: [string, Conversation[]][] = (["today", "yesterday", "earlier"] as const)
    .map((g) => [t(`chat.day.${g}` as Parameters<T>[0]), filtered.filter((c) => dayGroup(c.updated_at) === g)] as [string, Conversation[]])
    .filter(([, cs]) => cs.length);
  const agentName = (id: string | null) => agents.find((a) => a.id === id)?.display_name || id || "";
  const rows = arrange(msgs);
  const taskById = new Map((conv?.tasks ?? []).map((x) => [x.id, x]));
  const asking = new Set(msgs.map(cardOf).filter((c) => c?.type === "align" && c.state === "open").map((c) => c!.task_id));
  const lastAnswer = [...msgs].reverse().find((m) => m.author === "agent")?.id;
  const rows2: ReactNode[] = rows.map((r, i) => r.kind === "msg"
    ? <Message key={r.m.id} m={r.m} onToTask={(title) => toTask.mutate(title)} busy={toTask.isPending || runPlan.isPending} verbose={view === "verbose"}
        conv={conv} onChanges={openChanges} onRunPlan={() => runPlan.mutate()} last={r.m.id === lastAnswer} agents={agents}
        queued={r.m.status === "pending" && msgs.some((x) => x.id < r.m.id && x.author === "agent" && x.status === "running")} />
    : r.kind === "notes" ? <Notes key={`n${i}`} notes={r.notes} />
    : <div key={`t${r.m.id}`} className="chat-tasks">{r.ids.map((id) => taskById.get(id)).filter(Boolean)
        .map((x) => <TaskCard key={x!.id} task={x!} asks={asking.has(x!.id)} onPause={(id) => pause.mutate(id)} />)}</div>);

  const listPane = (
    <nav className="chat-list" aria-label={t("ans.recent")} data-testid="chat-list">
      <div className="chat-list-top">
        <button type="button" className="chat-new" onClick={() => setActive(null)} data-testid="chat-new">＋ {t("chat.new")}</button>
        {admin && <Tooltip title={t("ans.makeIdeas")}><button type="button" className="chat-new chat-ideas" disabled={ideas.isPending}
          onClick={() => ideas.mutate()} data-testid="ans-make-ideas">🌱</button></Tooltip>}
      </div>
      <input className="chat-search" placeholder={t("chat.search")} value={search} onChange={(e) => setSearch(e.target.value)} data-testid="chat-search" />
      <div className="chat-list-items">
        {groups.map(([label, cs]) => <div key={label}><div className="chat-grp">{label}</div>
          {cs.map((c) => {
            const menu = { items: [{ key: "rename", label: t("chat.rename") }, { key: "archive", label: c.archived ? t("chat.unarchive") : t("chat.archive") }],
              onClick: ({ key }: { key: string }) => { if (key === "rename") { setActive(c.id); setEditing(c.title); } else archive.mutate({ id: c.id, archived: !c.archived }); } };
            return (
              <Dropdown key={c.id} menu={menu} trigger={["contextMenu"]}>
                <div className={`chat-item ${c.id === current ? "on" : ""}`} role="button" tabIndex={0} onClick={() => setActive(c.id)}
                  onKeyDown={(e) => { if (e.key === "Enter") setActive(c.id); }} data-testid={`chat-conv-${c.id}`}>
                  <span className="chat-item-t"><span className={`cc-dot ${c.thinking ? "live" : "ok"}`} />{c.title}</span>
                  <small>{c.developer_name || "—"} · {c.kind === "incubator_round" ? t("ans.kindIdeas") : c.tasks.length ? c.tasks.map((x) => `#${x.id}`).join(" ") : t("ans.kindQuestion")} · {hhmm(c.updated_at)}</small>
                  <Dropdown menu={menu} trigger={["click"]}>
                    <button type="button" className="chat-item-more" onClick={(e) => e.stopPropagation()} aria-label={t("chat.more")} data-testid={`chat-conv-more-${c.id}`}>⋯</button>
                  </Dropdown>
                </div>
              </Dropdown>);
          })}</div>)}
        {list.length === 0 && <div className="chat-empty-list">{showArchived ? t("chat.noArchived") : t("chat.noConv")}</div>}
      </div>
      <button type="button" className={`chat-arch ${showArchived ? "on" : ""}`} onClick={() => setShowArchived(!showArchived)} data-testid="chat-show-archived">
        {showArchived ? `← ${t("chat.backToList")}` : `🗄 ${t("chat.archivedList")}`}</button>
    </nav>
  );

  const pickers = (
    <>
      <Select size="small" variant="borderless" className="chat-pill" popupMatchSelectWidth={false} value={projectId ?? undefined}
        placeholder={t("cmd.project")} data-testid="chat-project"
        onChange={(v: number) => { if (conv) change.mutate({ project_id: v }); else { setNewProject(v); remember(PROJECT_KEY, String(v)); } }}
        options={projects.map((p) => ({ label: p.name, value: p.id }))} />
      <Select size="small" variant="borderless" className="chat-pill" popupMatchSelectWidth={false} data-testid="chat-agent"
        value={conv ? conv.developer_agent_id ?? "" : newAgent}
        onChange={(v: string) => { if (conv) { if (v) change.mutate({ developer_agent_id: v }); } else setNewAgent(v); }}
        options={[...(conv ? [] : [{ label: t("chat.agentAuto"), value: "" }]), ...developers.map((a) => ({ label: a.display_name || a.id, value: a.id }))]} />
    </>
  );

  const compose = (
    <div className={`chat-compose ${dragging ? "drag" : ""}`}>
      <div className="chat-box">
        {matches.length > 0 && (
          <div className="chat-slash" role="listbox" data-testid="chat-slash">
            {matches.map((c, i) => <div key={c} role="option" aria-selected={i === pick % matches.length}
              className={i === pick % matches.length ? "on" : ""} onMouseDown={(e) => { e.preventDefault(); complete(c); }}>
              <code>/{c}</code><span>{t(`chat.cmd.${c}` as Parameters<T>[0])}</span></div>)}
          </div>
        )}
        {fileMenu.length > 0 && (
          <div className="chat-slash" role="listbox" data-testid="chat-at">
            {fileMenu.map((f, i) => <div key={f} role="option" aria-selected={i === pick % fileMenu.length}
              className={i === pick % fileMenu.length ? "on" : ""} onMouseDown={(e) => { e.preventDefault(); insertFile(f); setPick(0); }}>
              <code>@</code><span className="chat-at-path">{f}</span></div>)}
          </div>
        )}
        {files.length > 0 && <div className="chat-files" data-testid="chat-files">
          {files.map((f) => <FileChip key={f.key} u={f.u ?? { token: "", name: f.name, size: 0, type: "" }} busy={!f.u}
            onRemove={() => setFiles((prev) => prev.filter((x) => x.key !== f.key))} />)}</div>}
        <textarea ref={box} className="chat-input" data-testid="chat-input" value={text} rows={Math.min(10, Math.max(mobile && !boxOnly ? 1 : 2, text.split("\n").length))}
          placeholder={conv ? t("chat.placeholder") : boxOnly && !mobile ? t("quick.hint") : t("chat.placeholderNew")} onKeyDown={onKey}
          onChange={(e) => { setText(e.target.value); setCaret(e.target.selectionStart ?? e.target.value.length); setPick(0); }}
          onSelect={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
          onPaste={(e) => { if (e.clipboardData.files.length) { e.preventDefault(); addFiles(e.clipboardData.files); } }} />
        <VideoLinks text={text} draft />
        <div className="chat-tools">
          <Tooltip title={t("chat.attach")}><button type="button" className="chat-btn chat-plus" onClick={() => picker.current?.click()} data-testid="chat-attach">＋</button></Tooltip>
          <input ref={picker} type="file" multiple hidden data-testid="chat-attach-input" onChange={(e) => { addFiles(e.target.files); e.target.value = ""; }} />
          <button type="button" className="chat-btn chat-cmds" onClick={() => { setText(text.startsWith("/") ? text : `/${text}`); box.current?.focus(); }} data-testid="chat-slash-btn">/{mobile ? "" : ` ${t("chat.commands")}`}</button>
          {!mobile && <button type="button" className="chat-btn" onClick={() => { const v = `${text}${text && !text.endsWith(" ") ? " " : ""}@`; setText(v); setCaret(v.length); box.current?.focus(); }} data-testid="chat-at-btn">@ {t("chat.files")}</button>}
          <ModePicker mode={mode} onChange={setMode} compact={mobile} disabled={!projectId} />
          <RelayPicker agents={agents} compact={mobile} value={relay} onChange={setRelay} disabled={!projectId || conv?.kind === "incubator_round"} />
          <ModelPicker agentId={conv ? conv.developer_agent_id : newAgent || null} compact={mobile}
            model={conv ? conv.model ?? "" : newPick.model ?? ""} effort={conv ? conv.effort ?? "" : newPick.effort ?? ""}
            onChange={(v) => { if (conv) change.mutate(v); else setNewPick((p) => ({ ...p, ...v })); }} />
          <span className="chat-sp" />
          {thinking && <button type="button" className="chat-send stop" onClick={() => stopNow.mutate()} data-testid="chat-stop">■ {t("chat.stop")}</button>}
          {(!thinking || text.trim() || tokens.length > 0) && <button type="button" className="chat-send" data-testid="chat-send"
            disabled={(!text.trim() && !tokens.length) || send.isPending || uploading} onClick={submit}>{thinking ? t("chat.queue") : t("chat.send")}</button>}
        </div>
      </div>
      {!mobile && !boxOnly && <div className="chat-under">
        {conv && <span>{t("chat.with").replace("{agent}", agentName(conv.developer_agent_id) || "—")}</span>}
        {!mobile && <span className="chat-hint">{t("chat.keys")}</span>}
        <span className="chat-sp" />
        <button type="button" className={`chat-view ${view}`} onClick={toggleView} data-testid="chat-view">
          {view === "verbose" ? t("chat.view.verbose") : t("chat.view.normal")} · Ctrl+O</button>
      </div>}
    </div>
  );

  const dropFiles = {
    onDragOver: (e: DragEvent) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setDragging(true); } },
    onDragLeave: (e: DragEvent) => { if (e.currentTarget === e.target) setDragging(false); },
    onDrop: (e: DragEvent) => { if (e.dataTransfer.files.length) { e.preventDefault(); setDragging(false); addFiles(e.dataTransfer.files); } },
  };

  if (boxOnly) return (
    <section className={`chat chat-only ${mobile ? "chat-m" : ""}`} data-testid="chat-box" {...dropFiles}>
      {compose}
      <div className="chat-only-foot">{pickers}<span className="chat-sp" />{extra}</div>
    </section>
  );

  return (
    <section ref={fillRef} className={`chat ${mobile ? "chat-m" : ""} ${wbOpen && !mobile ? "chat-wb" : ""}`} data-testid="chat"
      {...dropFiles}>
      {dragging && <div className="chat-drop" data-testid="chat-drop">{t("chat.dropHere")}</div>}
      {(!mobile || listOpen) && listPane}
      {mobile && listOpen && <div className="chat-scrim" onClick={() => setListOpen(false)} />}
      <div className="chat-main">
        <header className="chat-head">
          {mobile && <button type="button" className="chat-icon" onClick={() => setListOpen(true)} aria-label={t("ans.recent")} data-testid="chat-menu">☰</button>}
          {conv && editing != null
            ? <input className="chat-title-edit" autoFocus value={editing} onChange={(e) => setEditing(e.target.value)} data-testid="chat-title-edit"
                onBlur={() => rename(editing)} onKeyDown={(e) => { if (e.key === "Enter") rename(editing); if (e.key === "Escape") setEditing(null); }} />
            : <span className="chat-title" data-testid="chat-title" title={conv ? t("chat.renameHint") : undefined}
                onDoubleClick={() => conv && setEditing(conv.title)}>{conv ? conv.title : t("chat.new")}</span>}
          {mobile && <button type="button" className="chat-icon" onClick={() => setActive(null)} aria-label={t("chat.new")}>＋</button>}
          {pickers}
          {conv && conv.reviewer_name && !mobile && <span className="chat-sub">{t("ans.reviewer")} {conv.reviewer_name}</span>}
          <span className="chat-sp" />
          {conv && !mobile && <button type="button" className="chat-btn" onClick={() => send.mutate("/审核")} disabled={thinking || send.isPending} data-testid="chat-review">{t("chat.review")}</button>}
          {(!wbOpen || mobile) && <button type="button" className="chat-btn chat-wb-open" onClick={() => toggleWb(true)} data-testid="chat-wb-btn">
            {t("wb.title")}{wbData?.active && <span className="cc-dot live" />}</button>}
        </header>
        <div className="chat-thread" ref={thread} aria-live="polite" data-testid="chat-thread">
          <div className="chat-col">
            {conv ? rows2 : <div className="chat-hello" data-testid="chat-hello">
              <b>{t("chat.helloTitle")}</b><p>{t("chat.hello")}</p>
              <ul>{(["任务", "并行", "审核", "换"] as const).map((c) => <li key={c}><code>/{c}</code> {t(`chat.cmd.${c}` as Parameters<T>[0])}</li>)}</ul></div>}
          </div>
        </div>
        {compose}
      </div>
      {mobile && wbOpen && <div className="chat-scrim" onClick={() => toggleWb(false)} />}
      {wbOpen && <Workbench convId={current} live={thinking} mobile={mobile} onClose={() => toggleWb(false)} conv={conv} focus={wbFocus} />}
    </section>
  );
}
