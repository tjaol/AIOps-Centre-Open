import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, AutoComplete, Button, Card, InputNumber, Select, Switch, Tag, Typography } from "antd";
import { api } from "../api/client";
import { useI18n } from "../locales/i18n";
import { accountOptions, planNote, type AccountModels } from "./ModelPicker";
import { QuotaBadge, type QuotaView } from "./QuotaBadge";
import "./agentModels.css";

/** ADR-200: each Claude Code / Codex agent's own model and thinking effort (思考强度). */
export interface CatalogEntry {
  models: { value: string; label: string }[]; efforts: string[]; default_model: string; default_effort: string;
}
export interface AgentModelRow {
  id: string; display_name: string; provider_id: string; adapter: string; enabled: boolean; model: string; effort: string;
  /** ADR-215: the models this agent's own account lists (or the built-in suggestions). */
  account?: AccountModels;
  /** ADR-220: the Claude account's plan quota; null for other agents. */
  quota?: QuotaView | null;
}
export interface AgentModelsView {
  catalog: Record<string, CatalogEntry>;
  main_developer: { agent: string; model: string };
  /** ADR-210: who takes over when an agent hits its limit. */
  limit_failover?: "any" | "same_provider" | "off";
  /** ADR-210: the agents the owner picked to take over, in order ([] = the platform picks). */
  limit_failover_agents?: string[];
  /** ADR-220: hand out work by each Claude account's real plan quota, and the reserve for light work only. */
  quota_dispatch?: boolean;
  quota_reserve_pct?: number;
  agents: AgentModelRow[];
}

const TEXT = {
  zh: {
    title: "Agent 模型与思考强度",
    hint: "每个 Agent 跑的所有工作（开发、评审、规划、回答、头脑风暴）都用这里的模型和思考强度；不选就是原来的默认。保存后下一次运行就生效，不用重建。",
    order: "模型优先级：任务里指定的 > 主力开发的模型（只在它做开发时） > 这里的设置 > 账号默认。",
    plan: "套餐", planUnset: "没填", planAuto: "自动", plans: { free: "免费", pro: "Pro", max: "Max", ultra: "Ultra", team: "Team", enterprise: "Enterprise", api: "API 按量" } as Record<string, string>,
    planHint: "套餐：Claude 用令牌登录时不报套餐，平台先看 Agent 名字里写的，例如 (Pro)，也可以在这里改；免费和 Pro 不会派到要另外付费的模型。没填也不会卡住：账号拒绝哪个模型，平台就记下来并当场换一个。",
    model: "模型", effort: "思考强度", dflt: "默认", effortAuto: "自动（平台按任务挑）", save: "保存", off: "已停用", mock: "Mock",
    showOff: "显示已停用的 {n} 个", hideOff: "收起已停用的",
    mainWins: "做开发时用主力模型 {m}",
    custom: "模型列表来自各 Agent 自己的账号（在 Agent 中心点 ↻ 读取），也可以直接输入列表里没有的名字；选“自动选择”由平台按任务挑。",
    efforts: { low: "低 low", medium: "中 medium", high: "高 high", xhigh: "很高 xhigh", max: "最高 max" } as Record<string, string>,
    effortHint: "越高想得越深，也越慢、越费额度。模型不支持的档位会自动用它支持的最高一档。",
    failover: "额度满时",
    failoverOpts: { any: "自动换任何有额度的 Agent 接着做（可换到 Codex，用它自己的模型）", same_provider: "只换同一家的另一个账号",
      off: "停下，等额度恢复" } as Record<string, string>,
    pick: "接手的 Agent", pickAuto: "自动挑（不选）", pickHint: "按选的先后顺序换，可跨 Claude / Codex",
    failoverHint: "运行中报额度用完、或开始前超过 24 小时上限时生效；换过去的 Agent 用它自己的模型和思考强度，评审仍是另一家。",
    smart: "按真实额度派活", reserve: "留底", reserveTail: "% 以下不接开发",
    smartHint: "平台读每个 Claude 账号 5 小时和 7 天的真实剩余额度：新活给剩得多的账号；剩的低于留底的只做评审、回答这类轻活；额度刷新后马上又能用。",
  },
  en: {
    title: "Agent model and thinking effort",
    hint: "Every run of an agent (development, review, planning, answers, brainstorm) uses this model and effort; empty keeps the default. Applies from its next run, no rebuild.",
    order: "Model order: the task's own > the main developer's model (its development runs only) > this setting > the account default.",
    plan: "Plan", planUnset: "not set", planAuto: "auto", plans: { free: "Free", pro: "Pro", max: "Max", ultra: "Ultra", team: "Team", enterprise: "Enterprise", api: "API usage" } as Record<string, string>,
    planHint: "Plan: a Claude login by token does not report it, so the platform reads it from the agent's name, such as (Pro), or you pick it here; Free and Pro never get a model that costs extra. Left empty nothing gets stuck: a model the account refuses is noted and replaced in the same run.",
    model: "Model", effort: "Effort", dflt: "Default", effortAuto: "auto (picked per run)", save: "Save", off: "disabled", mock: "Mock",
    showOff: "Show {n} disabled", hideOff: "Hide disabled",
    mainWins: "Development runs use the main developer model {m}",
    custom: "The list comes from each agent's own account (↻ in the Agent centre); any other model id can be typed; \"auto\" lets the platform pick per task.",
    efforts: { low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" } as Record<string, string>,
    effortHint: "Higher thinks deeper but is slower and uses more quota. A level the model lacks falls back to its highest supported one.",
    failover: "When a limit is hit",
    failoverOpts: { any: "Hand over to any agent with quota (may be Codex, with its own model)", same_provider: "Only the other account of the same provider",
      off: "Stop and wait for the limit" } as Record<string, string>,
    pick: "Takes over", pickAuto: "Platform picks (none chosen)", pickHint: "Tried in the order picked, any provider",
    failoverHint: "Applies when a run reports its limit, or an agent is over its 24h cap at start; the new agent uses its own model and effort, review stays cross-provider.",
    smart: "Hand out work by real quota", reserve: "Reserve", reserveTail: "% — below it no development",
    smartHint: "The platform reads each Claude account's real 5-hour and 7-day quota: new work goes to the one with more left; under the reserve an account only does light work (review, answers); it is used again as soon as its window resets.",
  },
};

export const useAgentModels = () => useQuery({
  queryKey: ["agent-models"], queryFn: () => api<AgentModelsView>("/agents/models"),
});

function Row({ a, cat, mainModel, readOnly }: { a: AgentModelRow; cat?: CatalogEntry; mainModel: string; readOnly: boolean }) {
  const { lang, t } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [model, setModel] = useState<string | null>(null);
  const [effort, setEffort] = useState<string | null>(null);
  const curModel = model ?? a.model;
  const curEffort = effort ?? a.effort;
  const dirty = curModel.trim() !== a.model || curEffort !== a.effort;
  const save = useMutation({
    mutationFn: () => api(`/agents/${a.id}/model`, { method: "PUT", json: { model: curModel.trim(), effort: curEffort } }),
    onSuccess: () => {
      message.success(t("settings.saved"));
      setModel(null); setEffort(null);
      qc.invalidateQueries({ queryKey: ["agent-models"] });
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  const savePlan = useMutation({
    mutationFn: (plan: string) => api(`/agents/${a.id}/plan`, { method: "PUT", json: { plan } }),
    onSuccess: () => {
      message.success(t("settings.saved"));
      qc.invalidateQueries({ queryKey: ["agent-models"] });
      qc.invalidateQueries({ queryKey: ["model-auto"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  // Claude's plan is already in its own box: only what it cannot use is worth a line there.
  const plan = planNote(a.account && a.provider_id === "claude_code" ? { ...a.account, plan: "" } : a.account, lang);
  return (
    <div className="am-row" data-testid={`am-${a.id}`}>
      <span className="am-name">
        <b>{a.display_name}</b> <Typography.Text type="secondary">{a.id}</Typography.Text>
        {!a.enabled && <Tag style={{ marginInlineStart: 6 }}>{L.off}</Tag>}
        {a.enabled && a.adapter === "mock" && <Tag color="orange" style={{ marginInlineStart: 6 }}>{L.mock}</Tag>}
      </span>
      {a.enabled && a.quota ? <QuotaBadge q={a.quota} testId={`am-quota-${a.id}`} agentId={a.id} /> : null}
      <AutoComplete size="small" value={curModel} onChange={(v) => setModel(String(v ?? ""))} disabled={readOnly}
        options={a.account ? accountOptions(a.account, lang) : cat?.models ?? []} allowClear placeholder={`${L.model}：${cat?.default_model ?? L.dflt}`}
        filterOption={(input, o) => String(o?.value ?? "").includes(input.trim())} popupMatchSelectWidth={false}
        className="am-model" data-testid={`am-model-${a.id}`} aria-label={L.model} />
      <Select size="small" value={curEffort} onChange={(v) => setEffort(v)} disabled={readOnly}
        popupMatchSelectWidth={false} className="am-effort" data-testid={`am-effort-${a.id}`} aria-label={L.effort}
        options={[{ value: "", label: `${L.effort}：${L.dflt}` },
          ...(a.account ? [{ value: "auto", label: `${L.effort}：${L.effortAuto}` }] : []),
          ...(cat?.efforts ?? []).map((e) => ({ value: e, label: `${L.effort}：${L.efforts[e] ?? e}` }))]} />
      {a.provider_id === "claude_code" && a.account && <Select size="small" value={a.account.plan_set ?? ""} disabled={readOnly}
        loading={savePlan.isPending} onChange={(v: string) => savePlan.mutate(v)} popupMatchSelectWidth={false}
        className="am-effort" data-testid={`am-plan-set-${a.id}`} aria-label={L.plan}
        options={["", "free", "pro", "max", "ultra", "team", "enterprise", "api"].map((v) => ({ value: v,
          label: `${L.plan}：${v ? L.plans[v] : a.account?.plan && !a.account.plan_set ? `${L.planAuto}（${a.account.plan}）` : L.planUnset}` }))} />}
      {dirty && !readOnly && <Button size="small" type="primary" loading={save.isPending} onClick={() => save.mutate()}
        data-testid={`am-save-${a.id}`}>{L.save}</Button>}
      {plan && <Typography.Text type="secondary" className="am-note" data-testid={`am-plan-${a.id}`}>
        {plan}</Typography.Text>}
      {mainModel && <Typography.Text type="secondary" className="am-note" data-testid={`am-main-${a.id}`}>
        {L.mainWins.replace("{m}", mainModel)}</Typography.Text>}
    </div>);
}

function Failover({ value, picked, agents, readOnly, smart, reservePct }:
  { value: string; picked: string[]; agents: AgentModelRow[]; readOnly: boolean; smart: boolean; reservePct: number }) {
  const { lang, t } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const save = useMutation({
    mutationFn: (json: Record<string, unknown>) => api("/settings", { method: "PATCH", json }),
    onSuccess: () => { message.success(t("settings.saved")); qc.invalidateQueries({ queryKey: ["agent-models"] }); },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <div className="am-failover" data-testid="am-failover">
      <b>{L.failover}</b>
      <Select size="small" value={value} disabled={readOnly} loading={save.isPending}
        onChange={(v) => save.mutate({ limit_failover: v })}
        popupMatchSelectWidth={false} className="am-failover-select" data-testid="am-failover-select" aria-label={L.failover}
        options={["any", "same_provider", "off"].map((v) => ({ value: v, label: L.failoverOpts[v] }))} />
      <b>{L.smart}</b>
      <Switch size="small" checked={smart} disabled={readOnly} loading={save.isPending} data-testid="am-smart"
        onChange={(c) => save.mutate({ quota_dispatch: c })} aria-label={L.smart} />
      {smart && <span className="am-reserve">{L.reserve}
        <InputNumber size="small" min={0} max={50} value={reservePct} disabled={readOnly} style={{ width: 64 }}
          data-testid="am-reserve" aria-label={L.reserve}
          onChange={(v) => { if (typeof v === "number" && v !== reservePct) save.mutate({ quota_reserve_pct: v }); }} />
        {L.reserveTail}</span>}
      {value !== "off" && <>
        <b>{L.pick}</b>
        <Select size="small" mode="multiple" value={picked} disabled={readOnly} allowClear placeholder={L.pickAuto}
          onChange={(v: string[]) => save.mutate({ limit_failover_agents: v })} title={L.pickHint}
          className="am-pick-select" data-testid="am-pick-select" aria-label={L.pick} popupMatchSelectWidth={false}
          options={agents.filter((a) => a.enabled || picked.includes(a.id))
            .map((a) => ({ value: a.id, label: `${a.display_name} · ${a.id}` }))} />
      </>}
    </div>);
}

/** Settings page card: one compact line per agent. */
export function AgentModels({ readOnly }: { readOnly: boolean }) {
  const { lang } = useI18n();
  const L = TEXT[lang];
  const { data } = useAgentModels();
  const [showOff, setShowOff] = useState(false);
  if (!data) return null;
  const on = data.agents.filter((a) => a.enabled);
  const off = data.agents.filter((a) => !a.enabled);
  const main = data.main_developer;
  return (
    <Card size="small" title={L.title} data-testid="agent-models">
      <Failover value={data.limit_failover ?? "any"} picked={data.limit_failover_agents ?? []} agents={data.agents}
        readOnly={readOnly} smart={data.quota_dispatch ?? true} reservePct={data.quota_reserve_pct ?? 10} />
      <div className="am-list">
        {[...on, ...(showOff ? off : [])].map((a) => (
          <Row key={a.id} a={a} cat={data.catalog[a.provider_id]} readOnly={readOnly}
               mainModel={main.agent === a.id ? main.model : ""} />))}
      </div>
      {off.length > 0 && <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setShowOff(!showOff)}
        data-testid="am-show-off">{showOff ? L.hideOff : L.showOff.replace("{n}", String(off.length))}</Button>}
      <Typography.Paragraph type="secondary" className="am-hint">
        {L.hint}<br />{L.order}<br />{L.effortHint} {L.custom}<br />{L.planHint}<br />{L.failover}：{L.failoverHint} {L.pick}：{L.pickHint}。<br />{L.smart}：{L.smartHint}
      </Typography.Paragraph>
    </Card>);
}
