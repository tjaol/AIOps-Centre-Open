import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Select, Tooltip } from "antd";
import { useState } from "react";
import { api, post } from "../api/client";
import type { Conversation, ConversationMessage } from "../api/types";
import { useI18n } from "../locales/i18n";

/** ADR-224: the chat agent works in the conversation itself, like Claude Code desktop — a permission mode under
 * the input box (Shift+Tab cycles it), a card for each risky step (允许 / 本对话总是允许 / 拒绝), what changed
 * under each answer, the changes file by file in the workbench with undo per file, and 一键交付 into a task. */

type T = ReturnType<typeof useI18n>["t"];
export const CHAT_MODES = ["ask", "plan", "manual", "accept_edits", "auto"] as const;
export type ChatMode = (typeof CHAT_MODES)[number];
const MODE_KEY = "aiops.chat.mode";

export const isMode = (v: unknown): v is ChatMode => typeof v === "string" && (CHAT_MODES as readonly string[]).includes(v);
export const isWork = (m: string | undefined) => m === "manual" || m === "accept_edits" || m === "auto";
/** The next mode for Shift+Tab (wraps around). */
export function nextMode(m: string): ChatMode {
  const i = CHAT_MODES.indexOf(isMode(m) ? m : "ask");
  return CHAT_MODES[(i + 1) % CHAT_MODES.length];
}
/** The mode a new chat starts in: the last one picked here, else 自动改文件 (the worktree is the chat's own:
 * nothing reaches the project before 交付 and the review). */
export function savedMode(): ChatMode {
  try { const v = localStorage.getItem(MODE_KEY); return isMode(v) ? v : "accept_edits"; } catch { return "accept_edits"; }
}
export function saveMode(m: ChatMode) { try { localStorage.setItem(MODE_KEY, m); } catch { /* private mode */ } }

export function ModePicker({ mode, onChange, compact, disabled }: { mode: string; onChange: (m: ChatMode) => void; compact: boolean; disabled?: boolean }) {
  const { t } = useI18n();
  const m = isMode(mode) ? mode : "ask";
  return (
    <Tooltip title={disabled ? t("chat.mode.needProject") : `${t(`chat.mode.${m}.hint` as Parameters<T>[0])} · Shift+Tab`}>
      <span className={`chat-mode m-${m}`} data-testid="chat-mode" data-mode={m}>
        <Select size="small" variant="borderless" popupMatchSelectWidth={false} value={m} disabled={disabled}
          onChange={(v: ChatMode) => onChange(v)} className="chat-model-sel" data-testid="chat-mode-pick"
          options={CHAT_MODES.map((k) => ({ value: k, label: compact ? t(`chat.mode.${k}` as Parameters<T>[0])
            : <span className="chat-mode-opt"><b>{t(`chat.mode.${k}` as Parameters<T>[0])}</b><small>{t(`chat.mode.${k}.hint` as Parameters<T>[0])}</small></span> }))}
          labelRender={() => <span><i className="chat-mode-dot" />{t(`chat.mode.${m}` as Parameters<T>[0])}</span>} />
      </span>
    </Tooltip>
  );
}

// --------------------------------------------------------------------------- the 允许 / 拒绝 card

export type Ask = { request_id: string; tool: string; input: Record<string, unknown> | string; reason: string; risk: string;
  person_only: string; key: string; until?: string };

export function askOf(m: ConversationMessage): Ask | null {
  const live = m.data?.live as { ask?: Ask } | undefined;
  return m.status === "running" && live?.ask?.request_id ? live.ask : null;
}

/** What the step does, in one line: the command, or the file it writes. */
export function askWhat(a: Ask): string {
  const i = a.input;
  if (typeof i === "string") return i;
  for (const k of ["command", "file_path", "path", "url", "pattern"]) if (i && typeof i[k] === "string") return String(i[k]);
  return JSON.stringify(i ?? {}).slice(0, 300);
}

/** "Bash:npm test" → "npm test"; a tool name stays as it is. */
export const keyLabel = (key: string) => (key.startsWith("Bash:") ? key.slice(5) : key);

export function PermissionCard({ conv, m }: { conv: Pick<Conversation, "id">; m: ConversationMessage }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const a = askOf(m);
  const answer = useMutation({
    mutationFn: (b: { allow: boolean; always?: boolean }) => post<Conversation>(`/conversations/${conv.id}/permission`,
      { msg_id: m.id, request_id: a?.request_id, ...b }),
    onSuccess: (c) => qc.setQueryData(["conversation", c.id], c),
    onError: (e: Error) => message.error(e.message, 6),
    onSettled: () => qc.invalidateQueries({ queryKey: ["waiting"] }),   // ADR-225: gone from the inbox and the badge
  });
  if (!a) return null;
  const file = a.tool !== "Bash" && typeof a.input === "object" && a.input && typeof a.input.file_path === "string";
  return (
    <div className={`chat-perm risk-${a.risk}`} data-testid="chat-perm" role="alertdialog" aria-label={t("chat.perm.title")}>
      <div className="chat-perm-h"><b>{t("chat.perm.title")}</b>
        <Tooltip title={a.reason || undefined}><span className="chat-perm-tool">{a.tool}</span></Tooltip>
        <span className="chat-perm-why">{t(a.tool === "Bash" ? "chat.perm.cmd" : file ? "chat.perm.file" : "chat.perm.tool").replace("{x}", a.tool)}</span></div>
      <pre className="chat-perm-what" data-testid="chat-perm-what">{file ? "✎ " : "$ "}{askWhat(a)}</pre>
      {a.person_only && <div className="chat-perm-warn" data-testid="chat-perm-only">{t("chat.perm.only").replace("{x}", a.person_only)}</div>}
      <div className="chat-perm-acts">
        <button type="button" className="chat-send" disabled={answer.isPending}
          onClick={() => answer.mutate({ allow: true })} data-testid="chat-perm-allow">{t("chat.perm.allow")}</button>
        {a.key && !a.person_only && <button type="button" className="chat-btn" disabled={answer.isPending}
          onClick={() => answer.mutate({ allow: true, always: true })} data-testid="chat-perm-always">
          {t("chat.perm.always").replace("{x}", keyLabel(a.key))}</button>}
        <button type="button" className="chat-btn chat-perm-no" disabled={answer.isPending}
          onClick={() => answer.mutate({ allow: false })} data-testid="chat-perm-deny">{t("chat.perm.deny")}</button>
      </div>
    </div>
  );
}

// --------------------------------------------------------------------------- what changed

type ChangeSum = { files: { path: string; status?: string; added: number | null; removed: number | null }[]; added: number; removed: number };

export function changesOf(m: ConversationMessage): ChangeSum | null {
  const c = m.data?.changes as ChangeSum | undefined;
  return c && Array.isArray(c.files) ? c : null;
}

/** Under an answer that changed files: "改了 2 个文件 +12 −3 · 查看改动". */
export function ChangesCard({ m, onOpen }: { m: ConversationMessage; onOpen: () => void }) {
  const { t } = useI18n();
  const c = changesOf(m);
  if (!c || c.files.length === 0) return null;
  return (
    <button type="button" className="chat-changes" onClick={onOpen} data-testid="chat-changes">
      <span>{t("chat.changes.n").replace("{n}", String(c.files.length))}</span>
      <span className="wb-add">+{c.added}</span><span className="wb-del">−{c.removed}</span>
      <span className="chat-changes-files">{c.files.slice(0, 3).map((f) => f.path.split("/").pop()).join("、")}{c.files.length > 3 ? " …" : ""}</span>
      <b>{t("chat.changes.open")}</b>
    </button>
  );
}

// --------------------------------------------------------------------------- the diff in the workbench

export type ChatDiffData = { base: string; branch: string; added: number; removed: number; delivered: { task_id: number; commit: string }[];
  files: { path: string; status: string; added: number | null; removed: number | null; patch: string; cut: boolean }[] };

export function useChatDiff(convId: number | null, on: boolean, live: boolean) {
  return useQuery({
    queryKey: ["chat-diff", convId], enabled: convId != null && on, retry: false,
    queryFn: () => api<ChatDiffData>(`/conversations/${convId}/diff`),
    refetchInterval: live ? 3000 : false,
  });
}

/** A unified diff, coloured like Claude Code's (headers dropped). */
export function DiffLines({ patch }: { patch: string }) {
  const lines = patch.split("\n").filter((l) => !/^(diff --git|index |--- |\+\+\+ |new file mode|deleted file mode)/.test(l));
  return (
    <pre className="cw-diff" data-testid="cw-diff">{lines.map((l, i) => (
      <span key={i} className={l.startsWith("@@") ? "h" : l.startsWith("+") ? "a" : l.startsWith("-") ? "d" : ""}>{l || " "}{"\n"}</span>
    ))}</pre>
  );
}

export function ChatChanges({ conv, d, t }: { conv: Conversation; d: ChatDiffData; t: T }) {
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const [title, setTitle] = useState("");
  const busy = conv.thinking;
  const revert = useMutation({
    mutationFn: (path: string) => post<ChatDiffData>(`/conversations/${conv.id}/revert`, { path }),
    onSuccess: (r) => { qc.setQueryData(["chat-diff", conv.id], r); message.success(t("cw.reverted")); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const deliver = useMutation({
    mutationFn: () => post<Conversation>(`/conversations/${conv.id}/deliver`, { title: title.trim() }),
    onSuccess: (c) => { qc.setQueryData(["conversation", c.id], c); setTitle("");
      void qc.invalidateQueries({ queryKey: ["chat-diff", c.id] }); void qc.invalidateQueries({ queryKey: ["workbench", c.id] });
      message.success(t("cw.delivered")); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  return (
    <div className="wb-card cw" data-testid="cw-changes">
      <div className="wb-row"><b>{t("cw.title")}</b><code className="wb-sub">{d.branch}</code>
        {d.files.length > 0 && <><span className="wb-add">+{d.added}</span><span className="wb-del">−{d.removed}</span></>}</div>
      {d.files.length === 0 && <div className="wb-sub">{d.delivered.length ? t("cw.allDelivered") : t("cw.none")}</div>}
      {d.files.map((f) => (
        <div key={f.path} className="cw-file" data-testid="cw-file">
          <div className="wb-file">
            <button type="button" className="cw-name" onClick={() => setOpen({ ...open, [f.path]: !open[f.path] })} aria-expanded={!!open[f.path]}>
              <span className={`cw-st ${f.status}`}>{f.status === "added" ? "A" : f.status === "deleted" ? "D" : "M"}</span>
              <span className="wb-path">{f.path}</span></button>
            {f.added != null && <span className="wb-add">+{f.added}</span>}
            {f.removed != null && <span className="wb-del">−{f.removed}</span>}
            <Tooltip title={t("cw.revertHint")}><button type="button" className="chat-btn cw-undo" disabled={busy || revert.isPending}
              onClick={() => revert.mutate(f.path)} data-testid="cw-revert">{t("cw.revert")}</button></Tooltip>
          </div>
          {open[f.path] && <DiffLines patch={f.patch} />}
          {open[f.path] && f.cut && <div className="wb-sub">{t("cw.cut")}</div>}
        </div>
      ))}
      {d.files.length > 0 && <div className="cw-deliver">
        <input className="chat-search" value={title} onChange={(e) => setTitle(e.target.value)} placeholder={conv.title}
          data-testid="cw-title" aria-label={t("cw.taskTitle")} />
        <Tooltip title={t("cw.deliverHint")}><button type="button" className="chat-send" disabled={busy || deliver.isPending}
          onClick={() => deliver.mutate()} data-testid="cw-deliver">{t("cw.deliver")}</button></Tooltip>
      </div>}
      {d.delivered.length > 0 && <div className="wb-sub">{t("cw.deliveredAs")}{d.delivered.map((x) => `#${x.task_id}`).join("、")}</div>}
      {(conv.allow ?? []).length > 0 && <AllowList conv={conv} t={t} />}
    </div>
  );
}

function AllowList({ conv, t }: { conv: Conversation; t: T }) {
  const qc = useQueryClient();
  const forget = useMutation({ mutationFn: (key: string) => post<Conversation>(`/conversations/${conv.id}/allow/forget`, { key }),
    onSuccess: (c) => qc.setQueryData(["conversation", c.id], c) });
  return (
    <div className="cw-allow" data-testid="cw-allow"><span className="wb-sub">{t("cw.always")}</span>
      {(conv.allow ?? []).map((k) => <span key={k} className="cw-rule"><code>{keyLabel(k)}</code>
        <button type="button" className="chat-file-x" onClick={() => forget.mutate(k)} aria-label={t("cw.forget")}>×</button></span>)}
    </div>
  );
}
