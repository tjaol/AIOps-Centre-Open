import { useQuery } from "@tanstack/react-query";
import { Select } from "antd";
import { useEffect, useState } from "react";
import { api, getToken } from "../api/client";
import type { ConversationMessage } from "../api/types";
import { useI18n } from "../locales/i18n";

/** ADR-223: the pieces that make the chat feel like Claude Code desktop — a row per tool call with what it gave
 * back, the files given to the chat, and the model / effort picker under the input box. */

type T = ReturnType<typeof useI18n>["t"];
export type Step = { tool: string; detail: string; id?: string; out?: string; error?: boolean };
export type Upload = { token: string; name: string; size: number; type: string };

export function useDebounced<V>(value: V, ms: number): V {
  const [v, setV] = useState(value);
  useEffect(() => { const h = setTimeout(() => setV(value), ms); return () => clearTimeout(h); }, [value, ms]);
  return v;
}

// --------------------------------------------------------------------------- tool rows

const VIEW_KEY = "aiops.chat.view";
export type ViewMode = "normal" | "verbose";
export function savedView(): ViewMode { try { return localStorage.getItem(VIEW_KEY) === "verbose" ? "verbose" : "normal"; } catch { return "normal"; } }
export function saveView(v: ViewMode) { try { localStorage.setItem(VIEW_KEY, v); } catch { /* private mode */ } }

export function stepsOf(m: ConversationMessage): Step[] {
  const live = (m.data?.live as { steps?: unknown } | undefined)?.steps;
  const steps = Array.isArray(m.data?.steps) ? m.data.steps : Array.isArray(live) ? live : [];
  return steps as Step[];
}

/** "Read" → the verb Claude Code shows; anything else as it is. */
export function toolLabel(tool: string): string {
  return ({ Read: "Read", Grep: "Search", Glob: "Find", WebFetch: "Fetch", WebSearch: "Web Search", Bash: "Bash",
    Edit: "Update", MultiEdit: "Update", Write: "Write", TodoWrite: "Update Todos", Task: "Task" } as Record<string, string>)[tool] ?? tool;
}

/** The one-line result under a finished tool ("Read 42 lines", "Found 3 files", the first line otherwise). */
export function outSummary(step: Step, t: T): string {
  const out = step.out ?? "";
  if (step.error) return out.split("\n")[0].slice(0, 120) || t("chat.tool.failed");
  if (!out) return "";
  const lines = out.replace(/\n+$/, "").split("\n").length;
  if (step.tool === "Read") return t("chat.tool.lines").replace("{n}", String(lines));
  if (step.tool === "Grep" || step.tool === "Glob") return t("chat.tool.found").replace("{n}", String(lines));
  return out.split("\n")[0].slice(0, 120) + (lines > 1 ? ` … +${lines - 1}` : "");
}

function ToolRow({ step, running, verbose }: { step: Step; running: boolean; verbose: boolean }) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const show = verbose || open;
  const state = step.error ? "bad" : running ? "run" : "ok";
  return (
    <div className={`chat-tool ${state}`} data-testid="chat-tool">
      <button type="button" className="chat-tool-h" onClick={() => setOpen(!open)} aria-expanded={show} disabled={!step.out}>
        <span className="chat-tool-dot" /><b>{toolLabel(step.tool)}</b><span className="chat-tool-arg">({step.detail})</span>
      </button>
      {!show && step.out !== undefined && <div className="chat-tool-sum">⎿ {outSummary(step, t)}</div>}
      {show && step.out ? <pre className="chat-tool-out" data-testid="chat-tool-out">{step.out}</pre> : null}
    </div>
  );
}

/** Each tool the agent used, one row each like Claude Code; long runs of tools fold in the middle. */
export function ToolRows({ m, thinking, verbose }: { m: ConversationMessage; thinking: boolean; verbose: boolean }) {
  const { t } = useI18n();
  const steps = stepsOf(m);
  const [all, setAll] = useState(false);
  if (steps.length === 0) return null;
  const fold = !verbose && !all && steps.length > 6;
  const shown = fold ? [...steps.slice(0, 2), null, ...steps.slice(-3)] : steps;
  return (
    <div className="chat-tools-list" data-testid="chat-steps">
      {shown.map((s, i) => s === null
        ? <button key="more" type="button" className="chat-tool-more" onClick={() => setAll(true)} data-testid="chat-tools-more">
            {t("chat.tool.more").replace("{n}", String(steps.length - 5))}</button>
        : <ToolRow key={s.id ?? i} step={s} verbose={verbose}
            running={thinking && s.out === undefined && !s.error && i === shown.length - 1} />)}
    </div>
  );
}

// --------------------------------------------------------------------------- files

export async function uploadFile(file: File): Promise<Upload> {
  const body = new FormData();
  body.append("file", file, file.name || "pasted.png");
  return api<Upload>("/conversations/uploads", { method: "POST", body });
}

export const isImage = (u: { type: string; name: string }) => u.type.startsWith("image/") || /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(u.name);
export const sizeText = (n: number) => (n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${Math.round(n / 1024)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`);

/** An upload's picture, fetched with the login (an <img src> cannot send it). */
function useBlobUrl(token: string, enabled: boolean): string {
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (!enabled) return;
    let gone = false;
    let made = "";
    fetch(`/api/v1/conversations/uploads/${token}`, { headers: { Authorization: `Bearer ${getToken()}` } })
      .then((r) => (r.ok ? r.blob() : null))
      .then((b) => { if (b && !gone && typeof URL.createObjectURL === "function") { made = URL.createObjectURL(b); setUrl(made); } })
      .catch(() => undefined);
    return () => { gone = true; if (made) URL.revokeObjectURL(made); };
  }, [token, enabled]);
  return url;
}

export function FileChip({ u, onRemove, busy }: { u: Upload; onRemove?: () => void; busy?: boolean }) {
  const img = isImage(u);
  const url = useBlobUrl(u.token, img && !busy && !!u.token);
  const open = async () => {
    const r = await fetch(`/api/v1/conversations/uploads/${u.token}`, { headers: { Authorization: `Bearer ${getToken()}` } });
    if (!r.ok) return;
    const href = URL.createObjectURL(await r.blob());
    window.open(href, "_blank", "noopener");
    setTimeout(() => URL.revokeObjectURL(href), 60_000);
  };
  return (
    <span className={`chat-file ${img ? "img" : ""} ${busy ? "busy" : ""}`} data-testid="chat-file" title={`${u.name} · ${sizeText(u.size)}`}>
      {img && url ? <img src={url} alt={u.name} onClick={open} /> : <button type="button" className="chat-file-n" onClick={open} disabled={busy}>📄 {u.name}</button>}
      {onRemove && <button type="button" className="chat-file-x" onClick={onRemove} aria-label="remove" data-testid="chat-file-x">×</button>}
    </span>
  );
}

export function filesOf(m: ConversationMessage): Upload[] {
  return (Array.isArray(m.data?.attachments) ? m.data.attachments : []) as Upload[];
}

// --------------------------------------------------------------------------- model and effort

interface ModelsView {
  catalog: Record<string, { efforts?: string[] }>;
  agents: { id: string; provider_id: string; model: string; effort: string;
    account: { models: { value: string; name: string; description: string; efforts: string[]; legacy: boolean; blocked?: string }[] } }[];
}

/** The model and thinking effort for this chat, under the input box (as in Claude Code). "" = the agent's own. */
export function ModelPicker({ agentId, model, effort, onChange, compact }: {
  agentId: string | null; model: string; effort: string; compact: boolean;
  onChange: (v: { model?: string; effort?: string }) => void;
}) {
  const { t } = useI18n();
  const { data } = useQuery({ queryKey: ["agent-models"], queryFn: () => api<ModelsView>("/agents/models"), staleTime: 60_000 });
  const row = data?.agents?.find((a) => a.id === agentId);
  if (!row) return null;
  const models = row.account.models.filter((m) => (!m.legacy && !m.blocked) || m.value === model);
  const picked = models.find((m) => m.value === (model || row.model));
  const efforts = (picked?.efforts?.length ? picked.efforts : data?.catalog?.[row.provider_id]?.efforts) ?? [];
  const own = (v: string) => t("chat.model.own").replace("{v}", v || t("chat.model.default"));
  return (
    <span className="chat-model" data-testid="chat-model">
      <Select size="small" variant="borderless" popupMatchSelectWidth={false} value={model} data-testid="chat-model-pick"
        onChange={(v: string) => onChange({ model: v })} className="chat-model-sel"
        options={[{ value: "", label: own(row.model) }, ...models.map((m) => ({ value: m.value, label: compact ? m.name : `${m.name}${m.description ? ` · ${m.description.slice(0, 40)}` : ""}` }))]}
        labelRender={(o) => <span>{o.value ? models.find((m) => m.value === o.value)?.name ?? String(o.value) : own(row.model)}</span>} />
      {efforts.length > 0 && !compact && <Select size="small" variant="borderless" popupMatchSelectWidth={false} value={effort} data-testid="chat-effort-pick"
        onChange={(v: string) => onChange({ effort: v })} className="chat-model-sel"
        options={[{ value: "", label: t("chat.effort.own").replace("{v}", row.effort || t("chat.model.default")) },
          ...efforts.map((e) => ({ value: e, label: t("chat.effort.level").replace("{v}", e) }))]} />}
    </span>
  );
}
