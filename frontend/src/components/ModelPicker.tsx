import { dayTime } from "../features/time";
import { useEffect, useState, type ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { App, AutoComplete, Button, Tooltip, Typography } from "antd";
import { api } from "../api/client";
import { useI18n } from "../locales/i18n";

/** ADR-215: the models an agent's own account lists, offered wherever a model is picked, plus "auto". */
export interface AccountModel {
  value: string; name: string; description: string; resolved: string; efforts: string[]; is_default: boolean;
  legacy: boolean; level: number; level_guess: number; level_set: boolean; price_in: number | null; price_out: number | null;
  /** ADR-216: "" / trying / passed / failed for a model that appeared after the first read. */
  trial?: string;
  /** ADR-263: why this account does not get the model: "credits" (costs extra on its plan) or "refused" (it said no). */
  blocked?: "" | "credits" | "refused";
}
export interface AccountModels {
  agent_id: string; provider_id: string; source: "account" | "builtin"; models: AccountModel[];
  fetched_at: string | null; error: string;
  /** ADR-263: the account's plan ("Pro", "Max"), "" when the account does not say. */
  plan?: string;
  /** ADR-263: the plan the owner said ("pro"), "" = as the account reports it. */
  plan_set?: string;
}

/** ADR-263: the plan and the models this account may not use, in one line; "" when there is nothing to say. */
export function planNote(account: AccountModels | undefined, lang: "zh" | "en") {
  const L = PICK_TEXT[lang];
  const no = (account?.models ?? []).filter((m) => m.blocked && m.value !== "default").map((m) => m.value);
  return [account?.plan ? L.plan.replace("{p}", account.plan) : "",
    no.length ? L.cannot.replace("{m}", no.join(lang === "zh" ? "、" : ", ")) : ""].filter(Boolean).join(" · ");
}

export const AUTO = "auto";

export const PICK_TEXT = {
  zh: {
    auto: "自动选择 · 平台按任务挑够用又最省的",
    autoShort: "自动选择",
    fromAccount: "账号的模型，{t} 读取",
    builtin: "内置的建议（还没读过这个账号的模型）",
    read: "读取账号的模型",
    reading: "正在问账号…",
    readOk: "读到 {n} 个模型",
    readFail: "没读到：{e}",
    needReal: "换成真实适配器后才能读取账号的模型",
    type: "也可以直接输入模型名",
    plan: "套餐 {p}",
    cannot: "这个账号用不了 {m}，平台不会派给它",
    blocked: { credits: "套餐里没有，要另外付费", refused: "账号拒绝过，暂不使用" },
  },
  en: {
    auto: "Auto · the platform picks the cheapest model that is enough",
    autoShort: "Auto",
    fromAccount: "From the account, read {t}",
    builtin: "Built-in suggestions (this account's models were never read)",
    read: "Read the account's models",
    reading: "Asking the account…",
    readOk: "{n} models read",
    readFail: "Could not read: {e}",
    needReal: "Switch to the real adapter to read the account's models",
    type: "Any model name can be typed",
    plan: "Plan {p}",
    cannot: "this account cannot use {m}; the platform leaves it out",
    blocked: { credits: "not in the plan, costs extra", refused: "refused by the account, left out for now" },
  },
};

const short = (iso: string) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : dayTime(d);
};

/** Options for an AutoComplete: "auto" first, then the account's models with what the account says about them. */
export function accountOptions(account: AccountModels | undefined, lang: "zh" | "en"): { value: string; label: ReactNode; disabled?: boolean }[] {
  const L = PICK_TEXT[lang];
  return [
    { value: AUTO, label: <span data-testid="opt-auto">✨ {L.auto}</span> },
    ...(account?.models ?? []).map((m) => ({
      value: m.value,
      disabled: Boolean(m.blocked),
      label: (
        <span className="mp-opt" data-model={m.value}>
          <b>{m.value}</b>
          {m.blocked ? <Typography.Text type="danger" style={{ fontSize: 12 }}> · {L.blocked[m.blocked]}</Typography.Text> : null}
          {m.description && m.description !== m.value
            ? <Typography.Text type="secondary" style={{ fontSize: 12 }}> · {m.description}</Typography.Text> : null}
        </span>),
    })),
  ];
}

export function accountNote(account: AccountModels | undefined, lang: "zh" | "en") {
  const L = PICK_TEXT[lang];
  if (!account) return "";
  if (account.error && account.source === "builtin") return `${L.builtin}；${L.readFail.replace("{e}", account.error)}`;
  if (account.source === "builtin") return L.builtin;
  return L.fromAccount.replace("{t}", account.fetched_at ? short(account.fetched_at) : "?")
    + (account.error ? `；${L.readFail.replace("{e}", account.error)}` : "");
}

export function useReadAccountModels(agentId: string) {
  const { lang } = useI18n();
  const L = PICK_TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api<AccountModels>(`/agents/${agentId}/models/refresh`, { method: "POST" }),
    onSuccess: (r) => {
      if (r.error) message.warning(L.readFail.replace("{e}", r.error), 8);
      else message.success(L.readOk.replace("{n}", String(r.models.length)));
      qc.invalidateQueries({ queryKey: ["agent-models"] });
      qc.invalidateQueries({ queryKey: ["model-auto"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
}

/** Agent centre card: the model as a list read from the agent's account (was a free-text box). */
export function AgentModelField({ agentId, value, real, disabled, placeholder, account, onSave }: {
  agentId: string; value: string; real: boolean; disabled?: boolean; placeholder: string;
  account?: AccountModels; onSave: (model: string) => void;
}) {
  const { lang } = useI18n();
  const L = PICK_TEXT[lang];
  const read = useReadAccountModels(agentId);
  const [text, setText] = useState(value);
  // The whole list shows when the box is opened; it narrows only once something is typed.
  const [typed, setTyped] = useState(false);
  useEffect(() => { setText(value); setTyped(false); }, [value]);
  const commit = (v: string) => { setTyped(false); if (v.trim() !== value) onSave(v.trim()); };
  return (
    <div className="mp-field" data-testid={`model-field-${agentId}`} data-source={account?.source ?? ""}>
      <div className="mp-line">
        <AutoComplete size="small" value={text} disabled={disabled} allowClear placeholder={placeholder}
          options={accountOptions(account, lang)} popupMatchSelectWidth={false} style={{ flex: 1, minWidth: 0 }}
          onSearch={() => setTyped(true)} onChange={(v) => setText(String(v ?? ""))}
          onSelect={(v) => commit(String(v))} onClear={() => commit("")}
          // Leaving the box with a typed name saves it; leaving it empty (Esc empties it) changes nothing:
          // only the clear button goes back to the default.
          onBlur={() => { if (text.trim()) commit(text); else { setText(value); setTyped(false); } }}
          filterOption={(input, o) => !typed || String(o?.value ?? "").includes(input.trim())}
          data-testid={`model-${agentId}`} aria-label={placeholder} />
        <Tooltip title={real ? L.read : L.needReal}>
          <Button size="small" disabled={disabled || !real} loading={read.isPending} onClick={() => read.mutate()}
            data-testid={`model-read-${agentId}`} aria-label={L.read}>↻</Button>
        </Tooltip>
      </div>
      <Typography.Text type="secondary" className="mp-note" data-testid={`model-note-${agentId}`}>
        {read.isPending ? L.reading : [planNote(account, lang), accountNote(account, lang)].filter(Boolean).join(" · ")}
      </Typography.Text>
    </div>);
}
