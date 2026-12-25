import { hhmm } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type React from "react";
import { App, Button, Card, Input, InputNumber, Select, Space, Switch, Table, Tag, Typography } from "antd";
import { api, patch } from "../api/client";
import type { Agent, Dashboard } from "../api/types";
import { AgentTag, labeled } from "../components/common";
import { AddAgentButton, EditAgentButton } from "../components/AgentManage";
import { MainDeveloperBar, MainDevSwitch } from "../components/MainDeveloper";
import { useAgentModels } from "../components/AgentModels";
import { AgentModelField } from "../components/ModelPicker";
import { ModelAuto } from "../components/ModelAuto";
import { PhoneFold } from "../components/PhoneFold";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import { healthLabel } from "../features/labels";
import { QuotaBadge } from "../components/QuotaBadge";
import "./agents.css";
import "../components/modelAuto.css";

/** Providers whose account can be asked for its models (ADR-215). */
const MODEL_LISTS: Record<string, true> = { claude_code: true, codex: true };
const REAL_ADAPTER: Record<string, string> = { claude_code: "claude_code", codex: "codex", local: "local_llm", acp: "acp" };

export function healthColor(health: string) {
  return health === "healthy" ? "green" : health === "unhealthy" ? "red" : health === "degraded" ? "orange" : "default";
}

export interface AgentStat {
  agent_id: string; runs: number; succeeded: number; failed: number; cancelled: number; running: number;
  mock_runs: number; degraded_runs: number; reviews_given: Record<string, number>;
  changes_requested_received: number; input_tokens: number; output_tokens: number;
  success_rate: number | null; first_review_pass_rate: number | null; median_run_seconds: number | null;
}

export const pct = (x: number | null) => (x === null ? "—" : `${Math.round(x * 100)}%`);
export const secs = (x: number | null) => (x === null ? "—" : x < 90 ? `${Math.round(x)}s` : `${Math.round(x / 60)}m`);

function AgentStats() {
  const { t } = useI18n();
  const [days, setDays] = useState(30);
  const { data } = useQuery({ queryKey: ["agent-stats", days], queryFn: () => api<{ agents: AgentStat[] }>(`/stats/agents?days=${days}`) });
  return (
    <Card title={t("stats.title")} style={{ marginTop: 16 }} extra={
      <Space>{t("stats.days")}
        <Select size="small" value={days} onChange={setDays} data-testid="stats-days"
                options={[7, 30, 90, 365].map((d) => ({ label: String(d), value: d }))} /></Space>}>
      <Typography.Paragraph type="secondary">{t("stats.hint")}</Typography.Paragraph>
      <Table rowKey="agent_id" dataSource={data?.agents ?? []} pagination={false} className="rt" size="small" columns={labeled<AgentStat>([
        { title: "Agent", dataIndex: "agent_id" },
        { title: t("stats.runs"), render: (_, s) => <span>{s.runs}{s.mock_runs ? <Typography.Text type="secondary"> ({t("stats.mock")} {s.mock_runs})</Typography.Text> : null}</span> },
        { title: t("stats.success"), dataIndex: "success_rate", render: pct },
        { title: t("stats.firstPass"), dataIndex: "first_review_pass_rate", render: pct },
        { title: t("stats.rework"), dataIndex: "changes_requested_received" },
        { title: t("stats.reviews"), render: (_, s) => Object.values(s.reviews_given).reduce((a, b) => a + b, 0) },
        { title: t("stats.median"), dataIndex: "median_run_seconds", render: secs },
        { title: t("stats.tokens"), render: (_, s) => s.input_tokens || s.output_tokens ? `${s.input_tokens.toLocaleString()} / ${s.output_tokens.toLocaleString()}` : "—" },
      ])} />
    </Card>
  );
}

function Field({ label, wide, children }: { label: string; wide?: boolean; children: React.ReactNode }) {
  return (
    <div className={wide ? "ag-field ag-field-wide" : "ag-field"}>
      <span className="ag-label">{label}</span>
      {children}
    </div>);
}

export default function Agents() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data = [] } = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  // ADR-102: the same load / limit facts as the overview's fleet, next to each agent's settings.
  const { data: dash } = useQuery({ queryKey: ["dashboard"], queryFn: () => api<Dashboard>("/dashboard"), refetchInterval: 30_000 });
  const admin = useRole() === "admin";
  const live = new Map((dash?.agents ?? []).map((a) => [a.id, a]));
  const models = useAgentModels();
  const update = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Partial<Agent> }) => patch(`/agents/${id}`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["agents"] });
      qc.invalidateQueries({ queryKey: ["agent-models"] });
      qc.invalidateQueries({ queryKey: ["model-auto"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  const health = useMutation({
    mutationFn: (id: string) => api<{ status: string; detail: string; fallback: string | null }>(`/agents/${id}/health?fresh=true`),
    onSuccess: (r) => {
      (r.status === "healthy" ? message.success : message.warning)(`${r.status}: ${r.detail}${r.fallback ? ` — ${t("agent.fallbackNote")}` : ""}`, 8);
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <>
    <Card className="aiops-flat" title={t("nav.agents")} extra={<AddAgentButton disabled={!admin} />}>
      <MainDeveloperBar agents={data} admin={admin} />
      <Typography.Paragraph type="secondary">{t("agent.realHint")}</Typography.Paragraph>
      {/* One block per agent instead of a 17-column table: fields wrap to the width, so nothing needs a
          horizontal scrollbar and the "check" button sits in each agent's header, always in view. */}
      <div className="ag-list">
        {data.map((a) => {
          const d = live.get(a.id);
          // local_llm: the OpenAI-compatible endpoint; acp: the command that starts the agent (no shell).
          // claude_code: which .env variable holds this account's token (ADR-061, A / B window).
          const key = a.adapter === "local_llm" ? "base_url" : a.adapter === "acp" ? "command"
            : a.provider_id === "claude_code" ? "credential_env" : null;
          const raw = key ? a.config_json?.[key] : undefined;
          const current = Array.isArray(raw) ? raw.join(" ") : String(raw ?? "");
          return (
            <div key={a.id} className="ag-item" data-testid={`agent-row-${a.id}`}>
              <div className="ag-head">
                <AgentTag id={a.id} adapter={a.adapter} />
                {/* ADR-218: the gold tag, or "☆ 设为主力" on the others: one click hands the main developer over. */}
                <MainDevSwitch agent={a} agents={data} admin={admin} />
                {/* ADR-129: name, capabilities and delete live in one small dialog per agent. */}
                <Space size={4}><Typography.Text>{a.display_name}</Typography.Text><EditAgentButton agent={a} disabled={!admin} /></Space>
                <Typography.Text type="secondary" className="aiops-wide" style={{ fontSize: 12 }}>{t("agent.provider")} {a.provider_id}</Typography.Text>
                <Tag color={healthColor(a.health)} style={{ marginInlineEnd: 0 }} title={a.health}>{healthLabel(t, a.health)}</Tag>
                {a.version ? <Typography.Text type="secondary" className="aiops-wide" style={{ fontSize: 12 }}>{a.version}</Typography.Text> : null}
                <Typography.Text type="secondary" style={{ fontSize: 12 }} data-testid={`agent-load-${a.id}`}>
                  {t("agent.active")} <b>{a.active_runs}</b>
                  {d ? <> · {t("cc.backlog")} <b>{d.backlog ?? 0}</b>
                    {d.tokens_24h ? <> · 24h {d.tokens_24h.toLocaleString()}{d.token_limit ? ` / ${d.token_limit.toLocaleString()}` : ""}</> : null}
                  </> : null}
                </Typography.Text>
                <QuotaBadge q={d?.quota} testId={`agent-quota-${a.id}`} agentId={a.id} />
                {d?.limited_until && <Tag color="orange" style={{ marginInlineEnd: 0 }}>⏸ {t("cc.limitedUntil").replace("{t}", hhmm(d.limited_until))}</Tag>}
                <span className="ag-head-right">
                  <Space size={4}><Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("agent.enabled")}</Typography.Text>
                    <Switch size="small" checked={a.enabled} onChange={(c) => update.mutate({ id: a.id, body: { enabled: c } })} /></Space>
                  <Button size="small" type="primary" ghost data-testid={`check-${a.id}`}
                          loading={health.isPending && health.variables === a.id} onClick={() => health.mutate(a.id)}>{t("agent.check")}</Button>
                </span>
              </div>
              <PhoneFold id={`agent-${a.id}`} label={t("ph.agentSet")}>
              <div className="ag-fields">
                <Field label={t("agent.adapter")}>
                  <Select size="small" value={a.adapter} style={{ width: "100%" }} data-testid={`adapter-${a.id}`}
                          onChange={(v) => update.mutate({ id: a.id, body: { adapter: v } })}
                          options={[{ label: "MOCK", value: "mock" },
                            ...(REAL_ADAPTER[a.provider_id] ? [{ label: `${t("agent.real")} · ${REAL_ADAPTER[a.provider_id]}`, value: REAL_ADAPTER[a.provider_id] }] : [])]} />
                </Field>
                {a.adapter !== "mock" && (
                  <Field label={t("agent.model")} wide={a.provider_id in MODEL_LISTS}>
                    {a.provider_id in MODEL_LISTS ? (
                      /* ADR-215: the list comes from this agent's own account; "auto" lets the platform pick. */
                      <AgentModelField agentId={a.id} value={String(a.config_json?.model ?? "")} disabled={!admin}
                        real={a.adapter === a.provider_id} placeholder={t("agent.modelDefault")}
                        account={models.data?.agents.find((m) => m.id === a.id)?.account}
                        onSave={(model) => {
                          const next = { ...a.config_json };
                          if (model) next.model = model; else delete next.model;
                          update.mutate({ id: a.id, body: { config_json: next } });
                        }} />
                    ) : (
                    <Input size="small" placeholder={t("agent.modelDefault")} defaultValue={String(a.config_json?.model ?? "")}
                           onBlur={(e) => {
                             const model = e.target.value.trim();
                             if (model === String(a.config_json?.model ?? "")) return;
                             const next = { ...a.config_json };
                             if (model) next.model = model; else delete next.model;
                             update.mutate({ id: a.id, body: { config_json: next } });
                           }} />)}
                  </Field>)}
                {key && (
                  <Field label={t(key === "base_url" ? "agent.baseUrlOnly" : key === "command" ? "agent.command" : "agent.credentialEnv")} wide>
                    <Input size="small" data-testid={`${key === "base_url" ? "base-url" : key === "command" ? "acp-command" : "credential-env"}-${a.id}`}
                           placeholder={key === "base_url" ? "http://host.docker.internal:11434/v1" : key === "command" ? "npx -y some-agent --acp" : "CLAUDE_CODE_OAUTH_TOKEN"}
                           defaultValue={current}
                           onBlur={(e) => {
                             const value = e.target.value.trim();
                             if (value === current) return;
                             const next = { ...a.config_json };
                             if (value) next[key] = value; else delete next[key];
                             update.mutate({ id: a.id, body: { config_json: next } });
                           }} />
                  </Field>)}
                <Field label={t("agent.dailyLimit")}>
                  {/* ADR-063: this account's own 24h cap (Claude A / Ultra and B / Pro apart). 0 or empty = none. */}
                  <InputNumber size="small" min={0} step={100000} style={{ width: "100%" }} data-testid={`daily-limit-${a.id}`}
                               placeholder="0" defaultValue={Number(a.config_json?.daily_token_limit ?? 0) || undefined}
                               onBlur={(e) => {
                                 const n = Math.max(0, Math.round(Number(e.target.value.replace(/,/g, "")) || 0));
                                 if (n === (Number(a.config_json?.daily_token_limit ?? 0) || 0)) return;
                                 const next = { ...a.config_json };
                                 if (n) next.daily_token_limit = n; else delete next.daily_token_limit;
                                 update.mutate({ id: a.id, body: { config_json: next } });
                               }} />
                </Field>
                <Field label={t("agent.workHours")}>
                  {/* ADR-108: e.g. 22:00-08:00 keeps the account free for you during the day. Empty = any time. */}
                  <Input size="small" placeholder={t("agent.anyTime")} data-testid={`work-hours-${a.id}`}
                         defaultValue={String(a.config_json?.work_hours ?? "")}
                         onBlur={(e) => {
                           const v = e.target.value.trim();
                           if (v === String(a.config_json?.work_hours ?? "")) return;
                           const next = { ...a.config_json };
                           if (v) next.work_hours = v; else delete next.work_hours;
                           update.mutate({ id: a.id, body: { config_json: next } });
                         }} />
                </Field>
                <Field label={t("agent.concurrency")}>
                  <InputNumber size="small" min={1} max={20} value={a.max_concurrency} style={{ width: "100%" }}
                               onChange={(n) => n && update.mutate({ id: a.id, body: { max_concurrency: n } })} />
                </Field>
              </div>
              <div className="ag-foot">
                <Space size={2} wrap>
                  <Typography.Text type="secondary" style={{ fontSize: 12, marginInlineEnd: 4 }}>{t("agent.capabilities")}</Typography.Text>
                  {a.capabilities.map((x) => <Tag key={x} style={{ fontSize: 11, lineHeight: "18px", paddingInline: 5 }}>{x}</Tag>)}
                </Space>
                {a.health_detail ? (
                  <Typography.Paragraph type="secondary" style={{ fontSize: 12, margin: 0 }}
                                        ellipsis={{ rows: 1, expandable: true, symbol: t("agent.more") }}>
                    {t("agent.detail")}：{a.health_detail}
                  </Typography.Paragraph>) : null}
              </div>
              </PhoneFold>
            </div>);
        })}
      </div>
    </Card>
    <PhoneFold id="agents-auto" label={t("ph.modelAuto")}><ModelAuto readOnly={!admin} /></PhoneFold>
    <PhoneFold id="agents-stats" label={t("stats.title")}><AgentStats /></PhoneFold>
    </>
  );
}
