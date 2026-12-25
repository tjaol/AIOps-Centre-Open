import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Alert, App, Button, Card, Descriptions, Space, Tag, Typography } from "antd";
import { api, download } from "../api/client";
import { useI18n } from "../locales/i18n";
import { EditableSettings, type Editable } from "../components/EditableSettings";
import { AutoUpgrade } from "../components/AutoUpgrade";
import { IdleSleepCard } from "../components/IdleSleep";
import { SafeRebuildCard } from "../components/SafeRebuild";
import { AgentModels } from "../components/AgentModels";
import { PhoneFold } from "../components/PhoneFold";
import { useRole } from "../features/useRole";

interface SettingsView {
  settings: Record<string, string | number | boolean>;
  editable: Editable;
  credentials: Record<string, boolean>;
  admin_token_is_default: boolean;
  observer_enabled: boolean;
  edit_hint: string;
}

const GROUPS: [Parameters<ReturnType<typeof useI18n>["t"]>[0], string[]][] = [
  // ADR-129: plan approval, timeouts and daily limits are now edited above; only what needs .env stays here.
  ["settings.agents", ["real_agent_fallback"]],
  ["settings.tests", ["test_sandbox", "test_timeout_seconds", "test_memory_mb", "test_max_file_mb"]],
  ["settings.platform", ["job_lease_seconds", "job_max_attempts", "max_artifact_bytes", "workspace_root", "enable_demo"]],
];

const SECTIONS: [string, Parameters<ReturnType<typeof useI18n>["t"]>[0]][] = [
  ["models", "ux.sec.models"], ["rules", "ux.sec.rules"], ["upgrade", "ux.sec.upgrade"], ["logs", "ux.sec.logs"],
  ["env", "ux.sec.env"], ["creds", "ux.sec.creds"],
];

/** Settings (spec §11.9). Two values are editable here (ADR-025); the rest come from .env and are changed there. */
export default function Settings() {
  const { t } = useI18n();
  const role = useRole();
  const { data, error } = useQuery({ queryKey: ["settings"], queryFn: () => api<SettingsView>("/settings") });
  if (error) return <Alert type="error" message={(error as Error).message} />;
  if (!data) return null;
  const show = (k: string, v: string | number | boolean) =>
    (k.startsWith("daily_") && Number(v) === 0) ? <Tag>{t("dash.noLimit")}</Tag> : String(v);
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Typography.Title level={4} className="aiops-ptitle" style={{ margin: 0 }}>{t("nav.settings")}</Typography.Title>
      {data.admin_token_is_default && <Alert type="error" showIcon message={t("settings.defaultToken")} />}
      <Alert type="info" showIcon message={<Link to="/phone" data-testid="settings-phone">📱 {t("phone.title")} →</Link>} description={t("phone.intro")} />
      {role === "admin" && <Alert type="info" showIcon message={<Link to="/browser-extension" data-testid="settings-extension">{t("ext.title")} →</Link>} description={t("ext.intro")} />}
      {/* ADR-213: the page is several screens long; these jump to a section instead of scrolling to look for it. */}
      <Space wrap size={6} className="aiops-jump" data-testid="settings-jump">
        <Typography.Text type="secondary">{t("ux.jump")}</Typography.Text>
        {SECTIONS.map(([id, key]) => (
          <Button key={id} size="small" data-testid={`jump-${id}`}
                  onClick={() => document.getElementById(`set-${id}`)?.scrollIntoView({ behavior: "smooth", block: "start" })}>{t(key)}</Button>))}
      </Space>
      <div id="set-models" className="aiops-sec"><PhoneFold id="set-models" label={t("ux.sec.models")}><AgentModels readOnly={role !== "admin"} /></PhoneFold></div>
      <div id="set-rules" className="aiops-sec"><PhoneFold id="set-rules" label={t("ux.sec.rules")}><Space direction="vertical" style={{ width: "100%" }}><IdleSleepCard value={data.editable.idle_sleep} readOnly={role !== "admin"} /><EditableSettings data={data.editable} readOnly={role !== "admin"} /></Space></PhoneFold></div>
      <div id="set-upgrade" className="aiops-sec"><PhoneFold id="set-upgrade" label={t("ux.sec.upgrade")}><Space direction="vertical" style={{ width: "100%" }}><SafeRebuildCard /><AutoUpgrade readOnly={role !== "admin"} /></Space></PhoneFold></div>
      <div id="set-logs" className="aiops-sec"><PhoneFold id="set-logs" label={t("ux.sec.logs")}><LogExport admin={role === "admin"} /></PhoneFold></div>
      <PhoneFold id="set-env" label={t("ux.sec.env")}><Space direction="vertical" style={{ width: "100%", display: "flex" }}>
      <Alert id="set-env" className="aiops-sec" type="info" showIcon message={t("settings.readonly")} description={<code>{data.edit_hint}</code>} />
      {data.settings.real_agent_fallback === "mock" && <Alert type="warning" showIcon message={t("settings.fallbackMock")} />}
      {GROUPS.map(([title, keys]) => (
        <Card key={title} size="small" title={t(title)}>
          <Descriptions size="small" column={1} bordered items={keys.map((k) => ({
            key: k, label: <code>{k.toUpperCase()}</code>, children: show(k, data.settings[k]),
          }))} />
        </Card>
      ))}
      </Space></PhoneFold>
      <PhoneFold id="set-creds" label={t("ux.sec.creds")}><Space direction="vertical" style={{ width: "100%", display: "flex" }}>
      <Card id="set-creds" className="aiops-sec" size="small" title={t("settings.credentials")}>
        <Descriptions size="small" column={1} bordered items={Object.entries(data.credentials).map(([k, set]) => ({
          key: k, label: <code>{k}</code>,
          children: <Tag color={set ? "green" : "default"}>{set ? t("settings.set") : t("settings.notSet")}</Tag>,
        }))} />
        <Typography.Paragraph type="secondary" style={{ marginTop: 8, marginBottom: 0 }}>{t("settings.credHint")}</Typography.Paragraph>
      </Card>
      <Card size="small" title={t("settings.observer")}>
        <Tag color={data.observer_enabled ? "green" : "default"}>
          {data.observer_enabled ? t("settings.observerOn") : t("settings.observerOff")}
        </Tag>
      </Card>
      </Space></PhoneFold>
    </Space>
  );
}

/** Spec §6: the event log (and, for admins, the audit log) as JSONL, secrets masked (ADR-051). */
function LogExport({ admin }: { admin: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const get = (name: string, path: string) => download(name, { path }).catch((e: Error) => message.error(e.message));
  return (
    <Card size="small" title={t("settings.logExport")} data-testid="log-export">
      <Typography.Paragraph type="secondary">{t("settings.logExportHint")}</Typography.Paragraph>
      <Space wrap>
        <Button onClick={() => get("events.jsonl", "/events/export.jsonl")} data-testid="export-events">{t("settings.exportEvents")}</Button>
        {admin && <Button onClick={() => get("audit.jsonl", "/audit/export.jsonl")} data-testid="export-audit">{t("settings.exportAudit")}</Button>}
      </Space>
    </Card>
  );
}
