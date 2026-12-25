import { hhmm } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { VideoLinks, videoWait } from "./VideoLinks";
import { App, Button } from "antd";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, post } from "../api/client";
import type { Conversation, ConversationMessage } from "../api/types";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import { MarkdownView } from "./Deliverables";

/** ADR-138 / ADR-141: the agents' answers live inside the command panel. These pieces are the conversation
 * list (left) and the thread (right); the command box below the thread sends new orders and follow-ups. */
export const OPEN_EVENT = "aiops:conversation";
const ACTIVE_KEY = "aiops.ask.active";

export function openConversation(id: number) {
  try { localStorage.setItem(ACTIVE_KEY, String(id)); } catch { /* private mode */ }
  window.dispatchEvent(new CustomEvent(OPEN_EVENT, { detail: id }));
}

function savedActive(): number | null {
  try { return Number(localStorage.getItem(ACTIVE_KEY)) || null; } catch { return null; }
}

type T = ReturnType<typeof useI18n>["t"];
const STATE_KEY: Record<string, string> = { failed: "cc.sFailed", blocked: "cc.sBlocked", paused: "cc.sPaused", cancelled: "cc.sCancelled",
  rework: "cc.st.reviewing", awaiting_tool_approval: "cc.st.running" };
export const stateText = (state: string, t: T) => t((STATE_KEY[state] ?? `cc.st.${state}`) as Parameters<T>[0]).replace(/^cc\.st\./, "");


/** Whether the owner still waits for one of the agents (the thread then refreshes every 2 seconds). */
export const isThinking = (m: Pick<ConversationMessage, "status">) => m.status === "pending" || m.status === "running";

/** ADR-222: what the agent has written so far, while it is still writing. */
export const liveText = (m: Pick<ConversationMessage, "data">) => {
  const live = m.data?.live as { text?: unknown } | undefined;
  return typeof live?.text === "string" ? live.text : "";
};

/** The recent conversations, the one shown, and switching between them. */
export function useConversations() {
  const qc = useQueryClient();
  const [active, setActiveState] = useState<number | null>(savedActive);
  const { data: raw } = useQuery({
    queryKey: ["conversations"], queryFn: () => api<Conversation[]>("/conversations?limit=12"),
    refetchInterval: (q) => (Array.isArray(q.state.data) && q.state.data.some((c) => c.thinking) ? 2500 : 10_000),
  });
  const list = Array.isArray(raw) ? raw : [];
  const current = list.some((c) => c.id === active) ? active : list[0]?.id ?? null;
  const { data: convRaw } = useQuery({
    queryKey: ["conversation", current], enabled: current != null,
    queryFn: () => api<Conversation>(`/conversations/${current}`),
    refetchInterval: (q) => (q.state.data?.thinking ? 700 : 8000),   // ADR-222: the answer grows as it is written
  });
  const conv = convRaw && Array.isArray(convRaw.messages) && convRaw.id === current ? convRaw : undefined;
  const setActive = (id: number) => {
    setActiveState(id);
    try { localStorage.setItem(ACTIVE_KEY, String(id)); } catch { /* private mode */ }
  };
  useEffect(() => {
    const on = (e: Event) => { setActiveState(Number((e as CustomEvent).detail)); void qc.invalidateQueries({ queryKey: ["conversations"] }); };
    window.addEventListener(OPEN_EVENT, on);
    return () => window.removeEventListener(OPEN_EVENT, on);
  }, [qc]);
  const show = (c: Conversation) => {
    qc.setQueryData(["conversation", c.id], c);
    void qc.invalidateQueries({ queryKey: ["conversations"] });
  };
  return { list, current, conv, setActive, show };
}

function Bubble({ m }: { m: ConversationMessage }) {
  const { t } = useI18n();
  if (m.author === "owner") {
    return <div className="cc-ans-msg owner" data-testid="ans-owner">
      <div className="cc-ans-who"><span className="cc-ans-role owner">{t("ans.you")}</span><time>{hhmm(m.created_at)}</time></div>
      <div className="cc-ans-bubble">{m.text}<VideoLinks text={m.text} /></div></div>;
  }
  if (m.author === "platform") {
    return <div className={`cc-ans-note ${m.kind === "error" ? "bad" : ""}`} data-testid="ans-note">
      <time>{hhmm(m.created_at)}</time><span>{m.text}</span>
      {m.task_id ? <Link to={`/tasks/${m.task_id}`} className="cc-ans-tasklink">#{m.task_id}</Link> : null}</div>;
  }
  const role = m.kind === "conclusion" ? t("ans.conclusion") : m.role === "reviewer" ? t("ans.reviewer") : t("ans.developer");
  const plan = Array.isArray(m.data?.plan) ? (m.data.plan as string[]) : [];
  // ADR-205: which platform data the answer was given in detail (算力, 项目 …), so the owner can judge it
  const topics = Array.isArray(m.data?.platform_topics) ? (m.data.platform_topics as string[]) : [];
  return (
    <div className={`cc-ans-msg agent ${m.role} ${m.kind} ${m.status}`} data-testid={`ans-${m.role || "agent"}`}>
      <div className="cc-ans-who"><span className={`cc-ans-role ${m.kind === "conclusion" ? "conclusion" : m.role}`}>{role}</span>
        <b>{m.agent_name || m.agent_id}</b>{m.data?.adapter === "mock" ? <span className="cc-badge mock">MOCK</span> : null}
        {!isThinking(m) && <time>{hhmm(m.updated_at)}</time>}</div>
      <div className="cc-ans-bubble">
        {isThinking(m) && liveText(m) ? <div data-testid="ans-live"><MarkdownView text={liveText(m)} /><span className="cc-ans-cursor" /></div>
          : isThinking(m) ? <span className="cc-ans-typing" data-testid="ans-thinking">{videoWait(m.data) || t("ans.thinking")}<i /><i /><i /></span>
          : m.status === "failed" ? <span className="cc-ans-bad">{m.text}</span>
          : <>
              <MarkdownView text={m.text} />
              {plan.length > 0 && <ol className="cc-ans-plan" data-testid="ans-plan">{plan.map((p, i) => <li key={i}>{p}</li>)}</ol>}
              {topics.length > 0 && <div className="cc-ans-src" data-testid="ans-sources">
                {t("ans.sources")}{topics.map((x) => t(`ans.topic.${x}` as Parameters<typeof t>[0])).join("、")}</div>}
            </>}
      </div>
    </div>
  );
}

export function ConversationList({ list, current, onPick, onNew }: {
  list: Conversation[]; current: number | null; onPick: (id: number) => void; onNew: () => void;
}) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const admin = useRole() === "admin";
  // ADR-177: an idea round on demand (works with auto incubation off: the owner asked for it).
  const ideas = useMutation({
    mutationFn: () => post<{ conversation_id: number }>("/incubator/ideas/round"),
    onSuccess: (r) => { message.success(t("ans.makeIdeasDone")); void qc.invalidateQueries({ queryKey: ["conversations"] }); openConversation(r.conversation_id); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  return (
    <nav className="cc-ans-list" aria-label={t("ans.recent")} data-testid="ans-list">
      <div className="cc-ans-new-row">
        <button type="button" className="cc-ans-new" onClick={onNew} data-testid="ans-new">＋ {t("ans.newOrder")}</button>
        {admin && <button type="button" className="cc-ans-new cc-ans-ideas" disabled={ideas.isPending}
          onClick={() => ideas.mutate()} data-testid="ans-make-ideas">🌱 {t("ans.makeIdeas")}</button>}
      </div>
      {list.map((c) => (
        <button type="button" key={c.id} className={`cc-ans-item ${c.id === current ? "on" : ""}`} data-testid={`ans-conv-${c.id}`}
                onClick={() => onPick(c.id)}>
          <span className={`cc-dot ${c.thinking ? "live" : c.kind === "question" ? "" : "ok"}`} />
          <span className="cc-ans-item-t">{c.title}</span>
          <small>{c.kind === "incubator_round" ? t("ans.kindIdeas") : c.kind === "question" ? t("ans.kindQuestion") : `${t("ans.kindTask")} ${c.tasks.map((x) => `#${x.id}`).join(" ")}`} · {hhmm(c.updated_at)}</small>
        </button>
      ))}
    </nav>
  );
}

/** The selected conversation: its tasks, the messages (scrolled to the newest) and "make it a task". */
export function ConversationThread({ conv, onChange }: { conv: Conversation | undefined; onChange: (c: Conversation) => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const thread = useRef<HTMLDivElement>(null);
  const count = conv?.messages.length ?? 0;
  const lastStatus = conv?.messages[count - 1]?.status;
  useEffect(() => {
    const el = thread.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [conv?.id, count, lastStatus]);
  const toTask = useMutation({
    mutationFn: (title: string) => post<Conversation>(`/conversations/${conv?.id}/to-task`, { title }),
    onSuccess: (c) => { onChange(c); void qc.invalidateQueries({ queryKey: ["tasks"] }); message.success(t("ans.taskMade")); },
    onError: (e: Error) => message.error(e.message),
  });
  const suggested = [...(conv?.messages ?? [])].reverse()
    .map((m) => (typeof m.data?.suggested_task === "string" ? m.data.suggested_task : "")).find(Boolean);
  return (
    <>
      {conv && conv.tasks.length > 0 && <div className="cc-ans-tasks" data-testid="ans-tasks">
        {conv.tasks.map((x) => <Link key={x.id} to={`/tasks/${x.id}`} className={`cc-chip st-${x.state}`} title={x.title}>
          #{x.id} {x.title.slice(0, 32)}{x.title.length > 32 ? "…" : ""} · {stateText(x.state, t)}</Link>)}
      </div>}
      <div className="cc-ans-thread" ref={thread} data-testid="ans-thread" aria-live="polite">
        {conv ? conv.messages.map((m) => <Bubble key={m.id} m={m} />)
          : <div className="cc-ans-empty" data-testid="ans-empty">{t("ans.empty")}</div>}
      </div>
      {suggested && conv?.kind === "question" && (
        <div className="cc-ans-suggest" data-testid="ans-suggest">💡 {suggested}
          <Button size="small" type="primary" ghost loading={toTask.isPending} onClick={() => toTask.mutate(suggested)}
                  data-testid="ans-to-task">{t("ans.toTask")}</Button></div>
      )}
    </>
  );
}
