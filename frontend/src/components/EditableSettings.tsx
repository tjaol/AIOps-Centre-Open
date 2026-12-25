import { dayTime } from "../features/time";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Form, Input, InputNumber, Popconfirm, Select, Space, Switch, Tag, Typography } from "antd";
import { api, patch, post } from "../api/client";
import { PhoneFold } from "./PhoneFold";
import { useI18n } from "../locales/i18n";

export interface EditableValue<T> {
  value: T; default: T; source: "env" | "saved"; updated_at: string | null; updated_by: string | null;
}
export interface Editable {
  log_retention_days: EditableValue<number>;
  agent_network_allowlist: EditableValue<string[]>;
  project_max_active_runs: EditableValue<number>;
  global_max_active_runs: EditableValue<number>;
  task_token_budget: EditableValue<number>;
  task_cost_budget_usd: EditableValue<number>;
  task_auto_retries: EditableValue<number>;
  digest_push_at?: EditableValue<string>;
  digest_timezone?: EditableValue<string>;
  digest_weekly_monday?: EditableValue<boolean>;
  push_quiet_hours?: EditableValue<string>;
  // ADR-129: moved here from .env-only.
  require_plan_approval?: EditableValue<boolean>;
  run_timeout_seconds?: EditableValue<number>;
  tool_approval_timeout_seconds?: EditableValue<number>;
  daily_token_limit_claude_code?: EditableValue<number>;
  daily_token_limit_codex?: EditableValue<number>;
  daily_cost_limit_usd?: EditableValue<number>;
  // ADR-130 / ADR-131: which approvals wait for a person, and an agent that may decide in their place.
  approval_policy?: EditableValue<string>;
  major_breakdown?: EditableValue<boolean>;
  major_changed_files?: EditableValue<number>;
  major_changed_lines?: EditableValue<number>;
  major_deleted_files?: EditableValue<number>;
  approval_delegate_agent?: EditableValue<string>;
  auto_extra_review_cycles?: EditableValue<number>;
  escalation_extra_cycles?: EditableValue<number>;
  // ADR-265..267: a sketch before bigger work, the first version, answers pushed to the phone
  align_first?: EditableValue<boolean>;
  align_wait_minutes?: EditableValue<number>;
  midway_preview?: EditableValue<boolean>;
  push_answer_after_seconds?: EditableValue<number>;
  idle_sleep?: EditableValue<string>;   // ADR-254, on a card of its own (IdleSleep.tsx)
}
type MoreKey = "require_plan_approval" | "run_timeout_seconds" | "tool_approval_timeout_seconds"
  | "daily_token_limit_claude_code" | "daily_token_limit_codex" | "daily_cost_limit_usd"
  | "approval_policy" | "major_breakdown" | "major_changed_files" | "major_changed_lines" | "major_deleted_files"
  | "approval_delegate_agent" | "auto_extra_review_cycles" | "escalation_extra_cycles"
  | "align_first" | "align_wait_minutes" | "midway_preview" | "push_answer_after_seconds";
const MORE: MoreKey[] = ["require_plan_approval", "run_timeout_seconds", "tool_approval_timeout_seconds",
  "daily_token_limit_claude_code", "daily_token_limit_codex", "daily_cost_limit_usd",
  "approval_policy", "major_breakdown", "major_changed_files", "major_changed_lines", "major_deleted_files",
  "approval_delegate_agent", "auto_extra_review_cycles", "escalation_extra_cycles",
  "align_first", "align_wait_minutes", "midway_preview", "push_answer_after_seconds"];
const moreValues = (d: Editable) => Object.fromEntries(MORE.filter((k) => d[k]).map((k) => [k, d[k]!.value])) as Partial<Record<MoreKey, number | boolean | string>>;
interface AgentLite { id: string; display_name: string; enabled: boolean; adapter: string }
const ZONES = ["Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Tokyo", "Asia/Singapore", "Europe/London", "Europe/Paris", "America/New_York", "America/Los_Angeles", "UTC"];
interface Cleanup { days: number; tasks: number; events: number; artifacts: number; skipped?: string }

/** The two settings the admin can change in the browser (ADR-025, ADR-027) plus the log clean-up. */
export function EditableSettings({ data, readOnly }: { data: Editable; readOnly: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [days, setDays] = useState<number>(data.log_retention_days.value);
  const [domains, setDomains] = useState<string[]>(data.agent_network_allowlist.value);
  const [projectCap, setProjectCap] = useState<number>(data.project_max_active_runs.value);
  const [globalCap, setGlobalCap] = useState<number>(data.global_max_active_runs.value);
  const [tokenBudget, setTokenBudget] = useState<number>(data.task_token_budget.value);
  const [costBudget, setCostBudget] = useState<number>(data.task_cost_budget_usd.value);
  const [retries, setRetries] = useState<number>(data.task_auto_retries.value);
  const [pushAt, setPushAt] = useState<string>(data.digest_push_at?.value ?? "");
  const [zone, setZone] = useState<string>(data.digest_timezone?.value ?? "UTC");
  const [weekly, setWeekly] = useState<boolean>(data.digest_weekly_monday?.value ?? false);
  const [quiet, setQuiet] = useState<string>(data.push_quiet_hours?.value ?? "");
  const [more, setMore] = useState(moreValues(data));
  const setOne = (k: MoreKey, v: number | boolean | string) => setMore((m) => ({ ...m, [k]: v }));
  const agents = useQuery({ queryKey: ["agents"], queryFn: () => api<AgentLite[]>("/agents"), enabled: Boolean(data.approval_delegate_agent) });
  const [preview, setPreview] = useState<Cleanup | null>(null);
  // Put every field back to what is saved (also run when the saved values arrive or change).
  const reset = () => {
    setDays(data.log_retention_days.value);
    setDomains(data.agent_network_allowlist.value);
    setProjectCap(data.project_max_active_runs.value);
    setGlobalCap(data.global_max_active_runs.value);
    setTokenBudget(data.task_token_budget.value);
    setCostBudget(data.task_cost_budget_usd.value);
    setRetries(data.task_auto_retries.value);
    setPushAt(data.digest_push_at?.value ?? "");
    setZone(data.digest_timezone?.value ?? "UTC");
    setWeekly(data.digest_weekly_monday?.value ?? false);
    setQuiet(data.push_quiet_hours?.value ?? "");
    setMore(moreValues(data));
  };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(reset, [data]);

  const save = useMutation({
    mutationFn: (changes: Record<string, unknown>) => patch("/settings", changes),
    onSuccess: () => { message.success(t("settings.saved")); qc.invalidateQueries({ queryKey: ["settings"] }); },
    onError: (e: Error) => message.error(e.message),
  });
  const cleanup = useMutation({
    mutationFn: (dryRun: boolean) => post<Cleanup>(`/maintenance/log-cleanup?dry_run=${dryRun}`),
    onSuccess: (r, dryRun) => {
      setPreview(dryRun ? r : null);
      if (!dryRun) message.success(describe(r));
    },
    onError: (e: Error) => message.error(e.message),
  });
  const describe = (r: Cleanup) => r.skipped ? t("settings.cleanupForever")
    : t("settings.cleanupResult").replace("{tasks}", String(r.tasks)).replace("{events}", String(r.events))
      .replace("{artifacts}", String(r.artifacts));
  const source = (v: EditableValue<unknown>) => (
    <Tag color={v.source === "saved" ? "blue" : "default"}>
      {v.source === "saved" ? `${t("settings.sourceSaved")} · ${dayTime(v.updated_at)}` : t("settings.sourceEnv")}
    </Tag>
  );
  const dirty = days !== data.log_retention_days.value
    || JSON.stringify(domains) !== JSON.stringify(data.agent_network_allowlist.value)
    || projectCap !== data.project_max_active_runs.value || globalCap !== data.global_max_active_runs.value
    || tokenBudget !== data.task_token_budget.value || costBudget !== data.task_cost_budget_usd.value
    || retries !== data.task_auto_retries.value
    || pushAt !== (data.digest_push_at?.value ?? "") || zone !== (data.digest_timezone?.value ?? "UTC")
    || weekly !== (data.digest_weekly_monday?.value ?? false)
    || quiet !== (data.push_quiet_hours?.value ?? "")
    || JSON.stringify(more) !== JSON.stringify(moreValues(data));
  // Closing or reloading the tab with unsaved changes asks first (the browser's own question).
  useEffect(() => {
    if (!dirty) return undefined;
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
  const badQuiet = quiet.trim() !== "" && !/^([01]?\d|2[0-3]):[0-5]\d\s*-\s*([01]?\d|2[0-3]):[0-5]\d$/.test(quiet.trim());
  const badTime = pushAt.trim() !== "" && !/^([01]?\d|2[0-3]):[0-5]\d$/.test(pushAt.trim());
  const allEnv = (Object.values(data) as (EditableValue<unknown> | undefined)[]).every((v) => !v || v.source === "env");

  return (
    <Card size="small" title={t("settings.editable")} data-testid="editable-settings">
      <Typography.Paragraph type="secondary">{t("settings.editableHint")}</Typography.Paragraph>
      <Form layout="vertical" disabled={readOnly}>
        <PhoneFold id="set-basics" label={t("ph.basics")}>
        <Form.Item label={<Space>{t("settings.retention")}{source(data.log_retention_days)}</Space>}
                   extra={t("settings.retentionHelp")}>
          <InputNumber min={0} max={3650} value={days} onChange={(v) => setDays(Number(v ?? 0))}
                       data-testid="retention-days" style={{ width: 160 }} />
        </Form.Item>
        <Form.Item label={<Space>{t("settings.allowlist")}{source(data.agent_network_allowlist)}</Space>}
                   extra={t("settings.allowlistHelp")}>
          <Select mode="tags" value={domains} onChange={setDomains} tokenSeparators={[",", " "]}
                  data-testid="allowlist" open={false} suffixIcon={null} />
        </Form.Item>
        <Space wrap align="start">
          <Form.Item label={<Space>{t("settings.projectCap")}{source(data.project_max_active_runs)}</Space>}>
            <InputNumber min={0} max={50} value={projectCap} onChange={(v) => setProjectCap(Number(v ?? 0))}
                         data-testid="project-cap" style={{ width: 160 }} />
          </Form.Item>
          <Form.Item label={<Space>{t("settings.globalCap")}{source(data.global_max_active_runs)}</Space>}>
            <InputNumber min={0} max={50} value={globalCap} onChange={(v) => setGlobalCap(Number(v ?? 0))}
                         data-testid="global-cap" style={{ width: 160 }} />
          </Form.Item>
        </Space>
        <Typography.Paragraph type="secondary" style={{ marginTop: -16 }}>{t("settings.capHelp")}</Typography.Paragraph>
        </PhoneFold>
        <PhoneFold id="set-budgets" label={t("ph.budgets")}>
        <Space wrap align="start">
          <Form.Item label={<Space>{t("settings.taskTokenBudget")}{source(data.task_token_budget)}</Space>}>
            <InputNumber min={0} max={1_000_000_000} step={100_000} value={tokenBudget}
                         onChange={(v) => setTokenBudget(Number(v ?? 0))} data-testid="task-token-budget" style={{ width: 200 }} />
          </Form.Item>
          <Form.Item label={<Space>{t("settings.taskCostBudget")}{source(data.task_cost_budget_usd)}</Space>}>
            <InputNumber min={0} max={100000} step={1} value={costBudget}
                         onChange={(v) => setCostBudget(Number(v ?? 0))} data-testid="task-cost-budget" style={{ width: 160 }} />
          </Form.Item>
        </Space>
        <Typography.Paragraph type="secondary" style={{ marginTop: -16 }}>{t("settings.budgetHelp")}</Typography.Paragraph>
        <Form.Item label={<Space>{t("settings.autoRetries")}{source(data.task_auto_retries)}</Space>} extra={t("settings.autoRetriesHelp")}>
          <InputNumber min={0} max={5} value={retries} onChange={(v) => setRetries(Number(v ?? 0))}
                       data-testid="auto-retries" style={{ width: 160 }} />
        </Form.Item>
        </PhoneFold>
        {data.digest_push_at && data.digest_timezone && <PhoneFold id="set-push" label={t("ph.push")}><Space wrap align="start">
          <Form.Item label={<Space>{t("settings.digestAt")}{source(data.digest_push_at)}</Space>} extra={t("settings.digestAtHelp")}
                     validateStatus={badTime ? "error" : undefined}>
            <Input value={pushAt} placeholder="08:00" onChange={(e) => setPushAt(e.target.value)} data-testid="digest-push-at" style={{ width: 120 }} />
          </Form.Item>
          <Form.Item label={<Space>{t("settings.digestZone")}{source(data.digest_timezone)}</Space>}>
            <Select showSearch value={zone} onChange={setZone} data-testid="digest-timezone" style={{ width: 200 }}
                    options={[...new Set([zone, ...ZONES])].map((z) => ({ label: z, value: z }))} />
          </Form.Item>
          {data.digest_weekly_monday && <Form.Item label={<Space>{t("settings.digestWeekly")}{source(data.digest_weekly_monday)}</Space>}>
            <Switch checked={weekly} onChange={setWeekly} data-testid="digest-weekly" />
          </Form.Item>}
          {data.push_quiet_hours && <Form.Item label={<Space>{t("settings.quietHours")}{source(data.push_quiet_hours)}</Space>} extra={t("settings.quietHoursHelp")}
                     validateStatus={badQuiet ? "error" : undefined}>
            <Input value={quiet} placeholder="23:00-07:30" onChange={(e) => setQuiet(e.target.value)} data-testid="push-quiet-hours" style={{ width: 160 }} />
          </Form.Item>}
        </Space></PhoneFold>}
        {data.approval_policy && data.approval_delegate_agent && <PhoneFold id="set-approvals" label={t("ph.approvals")}><div data-testid="approval-rules">
          <Typography.Text strong>{t("settings.approvalRules")}</Typography.Text>
          <Typography.Paragraph type="secondary">{t("settings.approvalRulesHelp")}</Typography.Paragraph>
          <Space wrap align="start">
            <Form.Item label={<Space>{t("settings.approvalPolicy")}{source(data.approval_policy)}</Space>}>
              <Select value={String(more.approval_policy)} onChange={(v) => setOne("approval_policy", v)} data-testid="approval-policy"
                      style={{ width: 260 }} options={[{ value: "none", label: t("settings.policyNone") }, { value: "major_only", label: t("settings.policyMajorOnly") },
                                                       { value: "all", label: t("settings.policyAll") }]} />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.delegate")}{source(data.approval_delegate_agent)}</Space>} extra={t("settings.delegateHelp")}>
              <Select value={String(more.approval_delegate_agent ?? "")} onChange={(v) => setOne("approval_delegate_agent", v)}
                      data-testid="approval-delegate" style={{ width: 260 }}
                      options={[{ value: "auto", label: t("settings.delegateAuto") }, { value: "", label: t("settings.delegateMe") },
                        ...(agents.data ?? []).filter((a) => a.enabled || a.id === more.approval_delegate_agent)
                          .map((a) => ({ value: a.id, label: `${a.display_name} (${a.id}${a.adapter === "mock" ? " · MOCK" : ""})` }))]} />
            </Form.Item>
          </Space>
          {data.auto_extra_review_cycles && data.escalation_extra_cycles && <Space wrap align="start">
            <Form.Item label={<Space>{t("settings.autoExtraCycles")}{source(data.auto_extra_review_cycles)}</Space>}>
              <InputNumber min={0} max={10} value={Number(more.auto_extra_review_cycles)} data-testid="auto-extra-cycles"
                           onChange={(v) => setOne("auto_extra_review_cycles", Number(v ?? 0))} style={{ width: 140 }} />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.escalationCycles")}{source(data.escalation_extra_cycles)}</Space>}>
              <InputNumber min={1} max={10} value={Number(more.escalation_extra_cycles)} data-testid="escalation-cycles"
                           onChange={(v) => setOne("escalation_extra_cycles", Number(v ?? 1))} style={{ width: 140 }} />
            </Form.Item>
          </Space>}
          {more.approval_policy === "major_only" && <>
            <Space wrap align="start">
              <Form.Item label={<Space>{t("settings.majorBreakdown")}{source(data.major_breakdown!)}</Space>}>
                <Switch checked={Boolean(more.major_breakdown)} onChange={(v) => setOne("major_breakdown", v)} data-testid="major-breakdown" />
              </Form.Item>
              <Form.Item label={<Space>{t("settings.majorFiles")}{source(data.major_changed_files!)}</Space>}>
                <InputNumber min={0} max={10000} value={Number(more.major_changed_files)} data-testid="major-files"
                             onChange={(v) => setOne("major_changed_files", Number(v ?? 0))} style={{ width: 140 }} />
              </Form.Item>
              <Form.Item label={<Space>{t("settings.majorLines")}{source(data.major_changed_lines!)}</Space>}>
                <InputNumber min={0} max={1000000} step={100} value={Number(more.major_changed_lines)} data-testid="major-lines"
                             onChange={(v) => setOne("major_changed_lines", Number(v ?? 0))} style={{ width: 140 }} />
              </Form.Item>
              <Form.Item label={<Space>{t("settings.majorDeleted")}{source(data.major_deleted_files!)}</Space>}>
                <InputNumber min={0} max={10000} value={Number(more.major_deleted_files)} data-testid="major-deleted"
                             onChange={(v) => setOne("major_deleted_files", Number(v ?? 0))} style={{ width: 140 }} />
              </Form.Item>
            </Space>
            <Typography.Paragraph type="secondary" style={{ marginTop: -16 }}>{t("settings.majorHelp")}</Typography.Paragraph>
          </>}
        </div></PhoneFold>}
        {data.align_first && data.align_wait_minutes && data.midway_preview && data.push_answer_after_seconds && <PhoneFold id="set-together" label={t("settings.together")}><div data-testid="together-rules">
          <Typography.Text strong>{t("settings.together")}</Typography.Text>
          <Typography.Paragraph type="secondary">{t("settings.togetherHelp")}</Typography.Paragraph>
          <Space wrap align="start">
            <Form.Item label={<Space>{t("settings.alignFirst")}{source(data.align_first)}</Space>}>
              <Switch checked={Boolean(more.align_first)} onChange={(v) => setOne("align_first", v)} data-testid="align-first" />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.alignWait")}{source(data.align_wait_minutes)}</Space>}>
              <InputNumber min={0} max={1440} step={5} value={Number(more.align_wait_minutes)} data-testid="align-wait" disabled={readOnly || !more.align_first}
                           onChange={(v) => setOne("align_wait_minutes", Number(v ?? 0))} style={{ width: 120 }} />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.midwayPreview")}{source(data.midway_preview)}</Space>}>
              <Switch checked={Boolean(more.midway_preview)} onChange={(v) => setOne("midway_preview", v)} data-testid="midway-preview" />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.pushAnswer")}{source(data.push_answer_after_seconds)}</Space>}>
              <InputNumber min={0} max={3600} step={10} value={Number(more.push_answer_after_seconds)} data-testid="push-answer"
                           onChange={(v) => setOne("push_answer_after_seconds", Number(v ?? 0))} style={{ width: 120 }} />
            </Form.Item>
          </Space>
        </div></PhoneFold>}
        {data.run_timeout_seconds && <PhoneFold id="set-limits" label={t("ph.limits")}>
          <Form.Item label={<Space>{t("settings.planApproval")}{source(data.require_plan_approval!)}</Space>} extra={t("settings.planApprovalHelp")}>
            <Switch checked={Boolean(more.require_plan_approval)} onChange={(v) => setOne("require_plan_approval", v)} data-testid="plan-approval" />
          </Form.Item>
          <Space wrap align="start">
            <Form.Item label={<Space>{t("settings.runTimeout")}{source(data.run_timeout_seconds)}</Space>}>
              <InputNumber min={60} max={86400} step={300} value={Number(more.run_timeout_seconds)} data-testid="run-timeout"
                           onChange={(v) => setOne("run_timeout_seconds", Number(v ?? 60))} style={{ width: 160 }} />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.toolTimeout")}{source(data.tool_approval_timeout_seconds!)}</Space>}>
              <InputNumber min={30} max={86400} step={60} value={Number(more.tool_approval_timeout_seconds)} data-testid="tool-timeout"
                           onChange={(v) => setOne("tool_approval_timeout_seconds", Number(v ?? 30))} style={{ width: 160 }} />
            </Form.Item>
          </Space>
          <Typography.Paragraph type="secondary" style={{ marginTop: -16 }}>{t("settings.timeoutHelp")}</Typography.Paragraph>
          <Space wrap align="start">
            <Form.Item label={<Space>{t("settings.dailyClaude")}{source(data.daily_token_limit_claude_code!)}</Space>}>
              <InputNumber min={0} max={1_000_000_000} step={100_000} value={Number(more.daily_token_limit_claude_code)} data-testid="daily-claude"
                           onChange={(v) => setOne("daily_token_limit_claude_code", Number(v ?? 0))} style={{ width: 200 }} />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.dailyCodex")}{source(data.daily_token_limit_codex!)}</Space>}>
              <InputNumber min={0} max={1_000_000_000} step={100_000} value={Number(more.daily_token_limit_codex)} data-testid="daily-codex"
                           onChange={(v) => setOne("daily_token_limit_codex", Number(v ?? 0))} style={{ width: 200 }} />
            </Form.Item>
            <Form.Item label={<Space>{t("settings.dailyCost")}{source(data.daily_cost_limit_usd!)}</Space>}>
              <InputNumber min={0} max={100000} step={1} value={Number(more.daily_cost_limit_usd)} data-testid="daily-cost"
                           onChange={(v) => setOne("daily_cost_limit_usd", Number(v ?? 0))} style={{ width: 160 }} />
            </Form.Item>
          </Space>
          <Typography.Paragraph type="secondary" style={{ marginTop: -16 }}>{t("settings.dailyHelp")}</Typography.Paragraph>
        </PhoneFold>}
        {/* ADR-213: the form is several screens long and has one save button, so the button stays in view while
            something is unsaved, and says so. */}
        <Space wrap className={dirty ? "aiops-savebar dirty" : "aiops-savebar"} data-testid="settings-savebar">
          {dirty && <Tag color="gold" data-testid="settings-unsaved">{t("ux.unsaved")}</Tag>}
          <Button type="primary" disabled={!dirty || badTime || badQuiet} loading={save.isPending} data-testid="settings-save"
                  onClick={() => save.mutate({ log_retention_days: days, agent_network_allowlist: domains,
                    project_max_active_runs: projectCap, global_max_active_runs: globalCap,
                    task_token_budget: tokenBudget, task_cost_budget_usd: costBudget, task_auto_retries: retries,
                    ...(data.digest_push_at ? { digest_push_at: pushAt.trim(), digest_timezone: zone } : {}),
                    ...(data.digest_weekly_monday ? { digest_weekly_monday: weekly } : {}),
                    ...(data.push_quiet_hours ? { push_quiet_hours: quiet.trim() } : {}), ...more })}>
            {t("save")}
          </Button>
          {dirty && <Button data-testid="settings-discard" onClick={reset}>{t("ux.discard")}</Button>}
          {/* One click used to throw away every saved value at once: now it asks first. */}
          <Popconfirm title={t("ux.resetConfirm")} description={t("ux.resetHint")} okButtonProps={{ danger: true }} disabled={readOnly || allEnv}
                      onConfirm={() => save.mutate(Object.fromEntries(Object.keys(data).map((k) => [k, null])))}>
            <Button disabled={readOnly || allEnv} data-testid="settings-reset">{t("settings.resetDefault")}</Button>
          </Popconfirm>
        </Space>
      </Form>
      <Space direction="vertical" style={{ width: "100%", marginTop: 16 }}>
        <Typography.Text strong>{t("settings.cleanup")}</Typography.Text>
        <Space wrap>
          <Button disabled={readOnly} loading={cleanup.isPending && cleanup.variables === true} data-testid="cleanup-preview-btn"
                  onClick={() => cleanup.mutate(true)}>{t("settings.cleanupPreview")}</Button>
          <Popconfirm title={t("settings.cleanupConfirm")} onConfirm={() => cleanup.mutate(false)}
                      disabled={readOnly || !preview || Boolean(preview.skipped) || preview.events + preview.artifacts === 0}>
            <Button danger disabled={readOnly || !preview || Boolean(preview.skipped) || preview.events + preview.artifacts === 0}>
              {t("settings.cleanupRun")}
            </Button>
          </Popconfirm>
        </Space>
        {preview && <Alert type="info" showIcon message={describe(preview)} data-testid="cleanup-preview" />}
      </Space>
    </Card>
  );
}
