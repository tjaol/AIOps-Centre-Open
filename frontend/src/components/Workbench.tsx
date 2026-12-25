import { hhmm } from "../features/time";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { components } from "../api/schema.gen";
import type { Conversation } from "../api/types";
import { ChatChanges, isWork, useChatDiff, type ChatDiffData } from "./ChatWork";
import { eventLabel, roleLabel, stateLabel, verdictLabel } from "../features/labels";
import { useI18n } from "../locales/i18n";

/** ADR-222 step 3: the workbench beside a chat. Everything the conversation set going, in five tabs:
 * 进度 (what happened, newest at the bottom), 任务 (each task, who works on it, why it stopped), 终端 (the
 * terminals its tasks opened on the owner's machines, with the end of the screen), 改动 (files changed) and
 * 资料 (what the answers were based on). Beside the chat on a wide screen, a bottom drawer on a phone. */

export type WorkbenchData = components["schemas"]["WorkbenchOut"];
type Item = components["schemas"]["WorkbenchItem"];
type T = ReturnType<typeof useI18n>["t"];
export const WB_TABS = ["progress", "tasks", "terminals", "changes", "sources"] as const;
export type WbTab = (typeof WB_TABS)[number];

const str = (v: unknown) => (v == null ? "" : String(v));

export function useWorkbench(convId: number | null, live: boolean) {
  return useQuery({
    queryKey: ["workbench", convId],
    queryFn: () => api<WorkbenchData>(`/conversations/${convId}/workbench`),
    enabled: convId != null,
    refetchInterval: (q) => (live || q.state.data?.active ? 3000 : 20_000),
  });
}

/** How many things a tab holds (shown as its badge). */
export function tabCount(d: WorkbenchData | undefined, tab: WbTab): number {
  if (!d) return 0;
  if (tab === "progress") return d.timeline.length;
  if (tab === "tasks") return d.tasks.length;
  if (tab === "terminals") return d.terminals.length;
  if (tab === "changes") return d.changes.reduce((n, c) => n + c.files.length, 0);
  return d.sources.topics.length + d.sources.read.length + d.sources.videos.length;
}

/** One line of 进度, in words. */
export function describe(x: Item, t: T): string {
  const d = x.detail ?? {};
  switch (x.type) {
    case "note": return str(d.text);
    case "task.created": return t("wb.ev.created");
    case "task.state_changed":
      return `${stateLabel(t, str(d.from))} → ${stateLabel(t, str(d.to))}${d.reason ? `：${str(d.reason)}` : ""}`;
    case "run.started": return t("wb.ev.runStarted").replace("{role}", roleLabel(t, str(d.role)));
    case "run.finished": return t("wb.ev.runFinished").replace("{role}", roleLabel(t, str(d.role))).replace("{status}", str(d.status));
    case "run.failed": return t("wb.ev.runFailed");
    case "run.tool_call": return `${str(d.tool)} ${str(d.arg)}`.trim();
    case "run.file_changed": return `${t("wb.ev.file")} ${str(d.path)}`;
    case "run.tests_finished": return d.passed === false ? t("wb.ev.testsFail") : t("wb.ev.testsOk");
    case "run.commit": return t("wb.ev.commit");
    case "review.result": case "review.verdict":
      return `${t("wb.ev.review")} ${verdictLabel(t, str(d.verdict))}${d.summary ? `：${str(d.summary)}` : ""}`;
    case "task.note": return str(d.text);
    default: return t("wb.ev.other").replace("{type}", eventLabel(t, x.type));
  }
}

const kindOf = (x: Item) => (x.type === "note" ? "note" : x.type === "run.tool_call" ? "tool"
  : x.type.startsWith("review.") ? "review" : x.type === "task.state_changed" ? "state" : "ev");

function Progress({ d, t }: { d: WorkbenchData; t: T }) {
  const [all, setAll] = useState(false);
  const tools = d.timeline.filter((x) => x.type === "run.tool_call").length;
  const rows = all ? d.timeline : d.timeline.filter((x) => x.type !== "run.tool_call");
  if (d.timeline.length === 0) return <div className="wb-empty">{t("wb.empty.progress")}</div>;
  return (
    <div className="wb-list" data-testid="wb-progress">
      {tools > 0 && <button type="button" className="wb-link" onClick={() => setAll(!all)} data-testid="wb-tools">
        {all ? t("wb.hideTools") : t("wb.showTools").replace("{n}", String(tools))}</button>}
      {rows.map((x, i) => (
        <div key={i} className={`wb-ev ${kindOf(x)}`}>
          <span className="wb-at">{hhmm(x.at)}</span>
          {x.task_id ? <Link className="wb-tid" to={`/tasks/${x.task_id}`}>#{x.task_id}</Link> : <span className="wb-tid" />}
          <span className="wb-tx">{describe(x, t)}</span>
        </div>
      ))}
    </div>
  );
}

function Tasks({ d, t }: { d: WorkbenchData; t: T }) {
  if (d.tasks.length === 0) return <div className="wb-empty">{t("wb.empty.tasks")}</div>;
  return (
    <div className="wb-list" data-testid="wb-tasks">
      {d.tasks.map((x) => (
        <div key={x.id} className="wb-card">
          <div className="wb-row"><Link to={`/tasks/${x.id}`}><b>#{x.id} {x.title}</b></Link>
            <span className={`chat-st st-${x.state}`}>{stateLabel(t, x.state)}</span></div>
          <div className="wb-sub">{[x.agents?.developer && `${t("wb.dev")} ${x.agents.developer}`,
            x.agents?.reviewer && `${t("wb.rev")} ${x.agents.reviewer}`].filter(Boolean).join(" · ") || t("wb.noAgent")}</div>
          {x.explain?.headline ? <div className="wb-why"><b>{x.explain.headline}</b>
            {x.explain.cause && <div>{t("wb.cause")}{x.explain.cause}</div>}
            {x.explain.fix && <div>{t("wb.fix")}{x.explain.fix}</div>}</div>
            : x.reason ? <div className="wb-sub">{x.reason}</div> : null}
          {x.machines.map((m, i) => <div key={i} className="wb-sub">⌁ {str(m.machine)} · {str(m.state)}{m.last_command ? ` · $ ${str(m.last_command)}` : ""}</div>)}
        </div>
      ))}
    </div>
  );
}

function Terminals({ d, t }: { d: WorkbenchData; t: T }) {
  if (d.terminals.length === 0) return <div className="wb-empty">{t("wb.empty.terminals")}</div>;
  return (
    <div className="wb-list" data-testid="wb-terminals">
      {d.terminals.map((x) => (
        <div key={x.id} className="wb-card">
          <div className="wb-row"><b className="wb-machine">{x.machine_name}</b>
            <span className="wb-sub">#{x.task_id} · {x.status === "open" ? t("wb.open") : t("wb.closed")} · {x.controller === "agent" ? t("wb.agentDrives") : t("wb.ownerDrives")}</span>
            <Link className="chat-btn" to={`/terminals/${x.id}`}>{t("wb.openTerm")}</Link></div>
          {x.screen && <pre className="wb-screen">{x.screen.split("\n").slice(-18).join("\n")}</pre>}
        </div>
      ))}
    </div>
  );
}

function Changes({ d, t, conv, diff }: { d: WorkbenchData; t: T; conv?: Conversation; diff?: ChatDiffData }) {
  if (d.changes.length === 0 && !(conv && diff)) return <div className="wb-empty">{t("wb.empty.changes")}</div>;
  return (
    <div className="wb-list" data-testid="wb-changes">
      {conv && diff && <ChatChanges conv={conv} d={diff} t={t} />}
      {d.changes.map((c) => (
        <div key={c.task_id} className="wb-card">
          <div className="wb-row"><Link to={`/tasks/${c.task_id}`}><b>#{c.task_id} {c.title}</b></Link>
            {c.commit && <code className="wb-sub">{c.commit}</code>}</div>
          {c.files.map((f) => (
            <div key={f.path} className="wb-file"><span className="wb-path">{f.path}</span>
              {f.added != null && <span className="wb-add">+{f.added}</span>}
              {f.removed != null && <span className="wb-del">−{f.removed}</span>}</div>
          ))}
        </div>
      ))}
    </div>
  );
}

function Sources({ d, t }: { d: WorkbenchData; t: T }) {
  const { topics, read, videos } = d.sources;
  if (!topics.length && !read.length && !videos.length) return <div className="wb-empty">{t("wb.empty.sources")}</div>;
  return (
    <div className="wb-list" data-testid="wb-sources">
      {topics.length > 0 && <div className="wb-card"><div className="wb-h">{t("wb.platformData")}</div>
        <div className="wb-sub">{topics.map((x) => t(`ans.topic.${x}` as Parameters<T>[0])).join("、")}</div></div>}
      {read.length > 0 && <div className="wb-card"><div className="wb-h">{t("wb.read")}</div>
        {read.map((x) => <div key={x} className="wb-path">{x}</div>)}</div>}
      {videos.length > 0 && <div className="wb-card"><div className="wb-h">{t("wb.videos")}</div>
        {videos.map((x) => <div key={x} className="wb-path">{x}</div>)}</div>}
    </div>
  );
}

export function Workbench({ convId, live, onClose, mobile, conv, focus }: {
  convId: number | null; live: boolean; onClose: () => void; mobile: boolean;
  /** ADR-224: the open chat (its worktree's changes show under 改动) and a request to show a tab. */
  conv?: Conversation; focus?: { tab: WbTab; n: number };
}) {
  const { t } = useI18n();
  const { data } = useWorkbench(convId, live);
  const worked = !!conv && (isWork(conv.mode) || conv.mode === "plan" || (conv.delivered ?? []).length > 0);
  const { data: diff } = useChatDiff(convId, worked, live);
  const [tab, setTab] = useState<WbTab>("progress");
  useEffect(() => { if (focus?.n) setTab(focus.tab); }, [focus?.n]);   // eslint-disable-line react-hooks/exhaustive-deps
  const body = !convId ? <div className="wb-empty">{t("wb.empty.none")}</div>
    : !data ? <div className="wb-empty">…</div>
    : tab === "progress" ? <Progress d={data} t={t} />
    : tab === "tasks" ? <Tasks d={data} t={t} />
    : tab === "terminals" ? <Terminals d={data} t={t} />
    : tab === "changes" ? <Changes d={data} t={t} conv={conv} diff={diff} />
    : <Sources d={data} t={t} />;
  return (
    <aside className={`wb ${mobile ? "wb-m" : ""}`} data-testid="workbench" aria-label={t("wb.title")}>
      <div className="wb-head">
        <b>{t("wb.title")}</b>{data?.active && <span className="cc-dot live" />}
        <span className="chat-sp" />
        <button type="button" className="chat-icon" onClick={onClose} aria-label={t("wb.close")} data-testid="wb-close">×</button>
      </div>
      <div className="wb-tabs" role="tablist">
        {WB_TABS.map((k) => {
          const n = tabCount(data, k) + (k === "changes" ? diff?.files.length ?? 0 : 0);
          return <button key={k} type="button" role="tab" aria-selected={tab === k} className={tab === k ? "on" : ""}
            onClick={() => setTab(k)} data-testid={`wb-tab-${k}`}>{t(`wb.tab.${k}` as Parameters<T>[0])}{n > 0 && <i>{n}</i>}</button>;
        })}
      </div>
      <div className="wb-body">{body}</div>
    </aside>
  );
}
