import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, AutoComplete, Button, InputNumber, Popconfirm, Select, Tag, Typography } from "antd";
import { api, patch } from "../api/client";
import type { Agent } from "../api/types";
import { useI18n } from "../locales/i18n";
import { type CatalogEntry, useAgentModels } from "./AgentModels";

/** ADR-164: the main developer (主力开发 Agent) and the model it uses for development work. */
export interface MainDev { agent: string; model: string; share: number; source: "" | "platform" | "project"; available: boolean | null; why: string;
  recent?: { main: number; total: number } }

/** ADR-212 / 218: the settings that hand the platform's main developer to `target` ("" = nobody, automatic).
 *  The share stays; the old model is kept only for the same kind of account (never "opus" to Codex). */
export function handOverBody(target: Agent | null, main: MainDev | undefined, agents: Agent[]) {
  if (!target) return { preferred_developer: "", preferred_developer_model: "", preferred_developer_share: 100 };
  const old = main?.source === "platform" ? main.agent : "";
  const before = agents.find((a) => a.id === old)?.provider_id;
  return { preferred_developer: target.id, preferred_developer_model: before && before === target.provider_id ? main?.model ?? "" : "",
    preferred_developer_share: old ? main?.share ?? 100 : 100 };
}

/** ADR-218: on each agent's card, one click (and a confirm) makes it the main developer, or stops it being one. */
export function MainDevSwitch({ agent, agents, admin }: { agent: Agent; agents: Agent[]; admin: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data: main } = useMainDeveloper();
  const old = main?.source === "platform" ? main.agent : "";
  const isMain = !!old && old === agent.id;
  const go = useMutation({
    mutationFn: () => patch("/settings", handOverBody(isMain ? null : agent, main, agents)),
    onSuccess: () => {
      message.success(isMain ? t("main.cleared") : t("main.handedTo").replace("{agent}", agent.id));
      for (const key of ["main-developer", "settings", "agent-models"]) qc.invalidateQueries({ queryKey: [key] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  if (!isMain && !agent.capabilities.includes("develop")) return null;
  const title = isMain ? t("main.clearConfirm").replace("{agent}", agent.id)
    : old ? t("main.handConfirm").replace("{old}", old).replace("{agent}", agent.id) : t("main.setConfirm").replace("{agent}", agent.id);
  const note = !isMain && !agent.enabled ? t("main.setDisabledNote") : "";
  const tag = isMain
    ? <Tag color="gold" style={{ marginInlineEnd: 0, cursor: admin ? "pointer" : undefined }} data-testid={`main-tag-${agent.id}`}
           title={admin ? t("main.clickToClear") : undefined}>★ {t("main.title")}{main?.model ? ` · ${main.model}` : ""}</Tag>
    : <Button size="small" type="dashed" disabled={!admin} loading={go.isPending} data-testid={`make-main-${agent.id}`}>☆ {t("main.make")}</Button>;
  if (!admin) return isMain ? tag : null;
  return (
    <Popconfirm title={title} description={note ? <div style={{ maxWidth: 300 }}>{note}</div> : undefined}
                onConfirm={() => go.mutate()} okButtonProps={{ "data-testid": `main-confirm-${agent.id}` } as never}>
      {tag}
    </Popconfirm>);
}

/** ADR-171: how much of the development work goes to the main developer, typed by the owner (1-100 %). */
export function ShareInput({ value, onChange, disabled, testid }: {
  value?: number; onChange?: (v: number) => void; disabled?: boolean; testid?: string;
}) {
  const { t } = useI18n();
  return (
    <InputNumber size="small" min={1} max={100} precision={0} value={value} disabled={disabled} data-testid={testid}
                 addonBefore={t("main.shareLabel")} addonAfter="%" style={{ width: 130, flex: "0 0 auto" }}
                 onChange={(v) => { if (typeof v === "number" && v >= 1 && v <= 100) onChange?.(Math.round(v)); }} />);
}

export const useMainDeveloper = (projectId?: number | null) => useQuery({
  queryKey: ["main-developer", projectId ?? 0],
  queryFn: () => api<MainDev>(`/agents/main-developer${projectId ? `?project_id=${projectId}` : ""}`),
  refetchInterval: 60_000,
});

/** Model names the CLI accepts as-is; anything else can still be typed. The list comes from the server (ADR-200,
 *  one place to keep current); until it has loaded, Claude Code's short aliases (always the newest of that family). */
export function modelOptions(provider: string | undefined, catalog?: Record<string, CatalogEntry>) {
  if (provider && catalog?.[provider]) return catalog[provider].models.map((m) => ({ value: m.value }));
  const list = provider === "claude_code" ? ["opus", "sonnet", "haiku", "fable"] : [];
  return list.map((value) => ({ value }));
}

export function ModelInput({ value, onChange, provider, testid, onBlur }: {
  value: string; onChange: (v: string) => void; provider?: string; testid?: string; onBlur?: () => void;
}) {
  const { t } = useI18n();
  const catalog = useAgentModels().data?.catalog;
  return (
    <AutoComplete size="small" value={value} onChange={(v) => onChange(String(v ?? ""))} onBlur={onBlur}
                  options={modelOptions(provider, catalog)} placeholder={t("main.modelOwn")} allowClear
                  filterOption={(input, o) => String(o?.value ?? "").includes(input.trim())}
                  style={{ minWidth: 150, flex: "0 1 240px" }} data-testid={testid} />);
}

/** One line on the Agents page: pick the main developer and its model; shows whether it can take work now. */
export function MainDeveloperBar({ agents, admin }: { agents: Agent[]; admin: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data } = useMainDeveloper();
  const platform = data?.source === "platform" ? data : null;
  const [agent, setAgent] = useState<string | null>(null);
  const [model, setModel] = useState<string | null>(null);
  const [share, setShare] = useState<number | null>(null);
  const curAgent = agent ?? platform?.agent ?? "";
  const curModel = model ?? platform?.model ?? "";
  const curShare = share ?? platform?.share ?? 100;
  const dirty = curAgent !== (platform?.agent ?? "") || curModel !== (platform?.model ?? "") || curShare !== (platform?.share ?? 100);
  const save = useMutation({
    mutationFn: () => patch("/settings", { preferred_developer: curAgent, preferred_developer_model: curAgent ? curModel.trim() : "",
      preferred_developer_share: curAgent ? curShare : 100 }),
    onSuccess: () => {
      message.success(t("settings.saved"));
      setAgent(null); setModel(null); setShare(null);
      qc.invalidateQueries({ queryKey: ["main-developer"] });
      qc.invalidateQueries({ queryKey: ["settings"] });
      qc.invalidateQueries({ queryKey: ["agent-models"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  const devs = agents.filter((a) => a.capabilities.includes("develop") && (a.enabled || a.id === curAgent));
  const provider = agents.find((a) => a.id === curAgent)?.provider_id;
  return (
    <div className="ag-main" data-testid="main-developer">
      <span className="ag-main-title">{t("main.title")}</span>
      <Select size="small" value={curAgent} onChange={(v) => setAgent(v)} disabled={!admin} data-testid="main-dev-agent"
              popupMatchSelectWidth={false} style={{ minWidth: 150, flex: "0 1 220px" }}
              options={[{ label: t("main.none"), value: "" }, ...devs.map((a) => ({ label: `${a.id}${a.enabled ? "" : ` · ${t("main.off")}`}`, value: a.id }))]} />
      {curAgent && <ShareInput value={curShare} onChange={setShare} disabled={!admin} testid="main-dev-share" />}
      {curAgent && <ModelInput value={curModel} onChange={(v) => setModel(v)} provider={provider} testid="main-dev-model" />}
      {dirty && admin && <Button size="small" type="primary" loading={save.isPending} onClick={() => save.mutate()} data-testid="main-dev-save">{t("main.save")}</Button>}
      {!dirty && platform?.agent && (platform.available
        ? <><Tag color="green" style={{ marginInlineEnd: 0 }}>{t("main.ok")}</Tag>
            {platform.share < 100 && platform.recent?.total ? <Typography.Text type="secondary" style={{ fontSize: 12 }} data-testid="main-dev-recent">
              {t("main.recent").replace("{m}", String(platform.recent.main)).replace("{n}", String(platform.recent.total))}</Typography.Text> : null}</>
        : <Typography.Text type="warning" style={{ fontSize: 12 }} data-testid="main-dev-why">⚠ {t("main.fallback").replace("{why}", platform.why)}</Typography.Text>)}
      <Typography.Text type="secondary" className="ag-main-hint">{t("main.hint")}</Typography.Text>
    </div>);
}
