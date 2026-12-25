import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Button, Empty, Form, Input, InputNumber, Modal, Progress, Radio, Select, Space, Switch, Tag, Tooltip, Typography } from "antd";
import { api, patch, post } from "../api/client";
import type { CostBoard, IncubatedProject, IncubatorQuota, MonthlyReview, RehearsalStats } from "../api/types";
import { useI18n } from "../locales/i18n";
import { MarkdownView } from "./Deliverables";

export function fmtTokens(n: number) {
  return n >= 1_000_000 ? `${(n / 1_000_000).toFixed(n % 1_000_000 ? 1 : 0)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n);
}

/** ADR-190: the incubator's total share of the platform's 24-hour quota, in the page header. */
export function QuotaLine({ q }: { q?: IncubatorQuota | null }) {
  const { t } = useI18n();
  if (!q) return null;
  const how = t(`incq.how.${q.how}` as never).replace("{share}", String(q.share)).replace("{quota}", fmtTokens(q.platform_quota));
  if (!q.cap) return <Tooltip title={how}><Typography.Text type="secondary" data-testid="inc-quota">{t("incq.label")} ∞</Typography.Text></Tooltip>;
  const pct = Math.min(100, Math.round((q.used_24h / q.cap) * 100));
  return (
    <Tooltip title={<>{how}{q.over ? <><br />{t("incq.over")}</> : null}</>}>
      <span className="aiops-inc-quota" data-testid="inc-quota">
        <span>{t("incq.label")} {fmtTokens(q.used_24h)} / {fmtTokens(q.cap)}</span>
        <Progress percent={pct} size="small" showInfo={false} status={q.over ? "exception" : "normal"} style={{ width: 70, margin: 0 }} />
      </span>
    </Tooltip>
  );
}

/** ADR-182: graduation conditions, proposal and the owner's OK, inside a graduating / graduated project's card. */
export function GraduationPanel({ p, admin, onChanged }: { p: IncubatedProject; admin: boolean; onChanged: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const g = p.graduation;
  if (!g) return null;
  const act = async (fn: () => Promise<unknown>, ok: string) => {
    try { await fn(); message.success(ok); onChanged(); } catch (e) { message.error((e as Error).message, 8); }
  };
  const approve = () => {
    let reason = "";
    Modal.confirm({
      title: t("grad.approveTitle").replace("{name}", p.name),
      content: <>
        <Typography.Paragraph style={{ fontSize: 13 }}>{t("grad.approveHow")}</Typography.Paragraph>
        {!g.ready && <Typography.Paragraph type="warning" style={{ fontSize: 13 }}>{t("grad.notReady")}{g.missing.join("；")}</Typography.Paragraph>}
        <Input placeholder={t("grad.note")} onChange={(e) => { reason = e.target.value; }} data-testid="grad-note" />
      </>,
      okText: g.ready ? t("grad.approve") : t("grad.approveAnyway"),
      onOk: () => act(() => post(`/incubator/projects/${p.project_id}/graduation/approve`, { reason, force: !g.ready }), t("grad.approved")),
    });
  };
  const graduated = p.stage === "graduated";
  return (
    <div className="aiops-grad" data-testid={`grad-${p.project_id}`}>
      <div className="aiops-grad-head">
        <b>{t("grad.title")}</b>
        {g.ready ? <Tag color="green">{t("grad.ready")}</Tag> : <Tag>{t("grad.notYet")}</Tag>}
        {g.module_name && <Tag color="purple">{t("grad.as")}{g.module_name}</Tag>}
      </div>
      {g.criteria.map((c) => (
        <div key={c.key} className="aiops-grad-row" data-testid={`grad-${c.key}`}>
          <span className={c.ok ? "ok" : "no"}>{c.ok ? "✓" : "✗"}</span> <b>{c.label}</b> <Typography.Text type="secondary">{c.detail}</Typography.Text>
        </div>))}
      <Space size={[6, 4]} wrap style={{ marginTop: 4 }}>
        {g.proposal_task ? <Link to={`/tasks/${g.proposal_task}`} data-testid="grad-proposal-task">{t("grad.proposalTask")} #{g.proposal_task}</Link> : null}
        {g.merge_task ? <Link to={`/tasks/${g.merge_task}`} data-testid="grad-merge-task">{t("grad.mergeTask")} #{g.merge_task}{g.merge_state ? ` · ${g.merge_state}` : ""}</Link> : null}
        {admin && !graduated && <>
          {!g.proposal_task && <Button size="small" data-testid="grad-propose"
            onClick={() => void act(() => post(`/incubator/projects/${p.project_id}/graduation/proposal`), t("grad.proposing"))}>{t("grad.propose")}</Button>}
          <Tooltip title={t("grad.wantsHint")}><Space size={4} style={{ fontSize: 12 }}>
            <Switch size="small" checked={g.owner_wants} data-testid="grad-wants"
              onChange={(v) => void act(() => post(`/incubator/projects/${p.project_id}/graduation/wants`, { wants: v }), "OK")} />{t("grad.wants")}</Space></Tooltip>
          <Select size="small" value={p.module ?? ""} style={{ width: 130 }} data-testid="grad-module"
            onChange={(v) => void act(() => post(`/incubator/projects/${p.project_id}/module`, { module: v }), "OK")}
            options={[{ value: "", label: t("grad.noModule") }, { value: "rehearsal", label: t("reh.name") }]} />
          {!g.merge_task || ["cancelled", "failed"].includes(g.merge_state) ? <Button size="small" type={g.ready ? "primary" : "default"}
            onClick={approve} data-testid="grad-approve">{t("grad.approve")}</Button> : null}
        </>}
      </Space>
    </div>
  );
}

/** ADR-190: bring a frozen / archived project back (a person only: it spends again). */
export function ReviveButton({ p, onChanged }: { p: IncubatedProject; onChanged: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const [form] = Form.useForm();
  return <>
    <Button size="small" onClick={() => setOpen(true)} data-testid={`inc-revive-${p.project_id}`}>{t("inc.revive")}</Button>
    <Modal open={open} title={`${t("inc.revive")} · ${p.name}`} onCancel={() => setOpen(false)} okButtonProps={{ "data-testid": "inc-revive-ok" } as never}
      onOk={() => form.validateFields().then(async (v) => {
        try {
          await post(`/incubator/projects/${p.project_id}/revive`, { stage: v.stage, reason: v.reason ?? "", ...(v.token_budget != null ? { token_budget: v.token_budget } : {}) });
          message.success(t("inc.revived")); setOpen(false); onChanged();
        } catch (e) { message.error((e as Error).message, 8); }
      })}>
      <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>{t("inc.reviveHint")}</Typography.Paragraph>
      <Form form={form} layout="vertical" initialValues={{ stage: "trial" }}>
        <Form.Item name="stage" label={t("inc.reviveTo")}>
          <Radio.Group options={[{ value: "trial", label: t("inc.stage.trial") }, { value: "building", label: t("inc.stage.building") }]} />
        </Form.Item>
        <Form.Item name="token_budget" label={t("inc.budget")} extra={`${t("inc.budgetNow")} ${fmtTokens(p.tokens_used)} / ${p.token_budget ? fmtTokens(p.token_budget) : "∞"}`}>
          <InputNumber min={0} step={500_000} style={{ width: 200 }} />
        </Form.Item>
        <Form.Item name="reason" label={t("inc.reason")}><Input /></Form.Item>
      </Form>
    </Modal>
  </>;
}

/** ADR-190: 成本看板. */
export function CostBoardView() {
  const { t } = useI18n();
  const { data } = useQuery({ queryKey: ["inc-costs"], queryFn: () => api<CostBoard>("/incubator/costs") });
  if (!data) return null;
  return (
    <div data-testid="inc-costs">
      <Space size={14} wrap style={{ fontSize: 12, marginBottom: 8 }}>
        <span>{t("cost.total")} <b>{fmtTokens(data.total_tokens)}</b></span>
        <span>{t("cost.30d")} <b>{fmtTokens(data.total_tokens_30d)}</b></span>
        <span>{t("cost.usd")} <b>${data.total_cost_usd.toFixed(2)}</b></span>
        <QuotaLine q={data.quota} />
      </Space>
      {data.projects.length ? <div className="aiops-cost-list">
        <div className="aiops-cost-row head"><span>{t("nav.projects")}</span><span>Token</span><span>{t("cost.30dShort")}</span><span>{t("inc.latest")}</span><span>{t("cost.perPoint")}</span></div>
        {data.projects.map((r) => (
          <div key={r.project_id} className="aiops-cost-row" data-testid={`cost-${r.project_id}`}>
            <span><b>{r.name}</b> <Tag style={{ marginInlineEnd: 0 }}>{t(`inc.stage.${r.stage}` as never)}</Tag></span>
            <span>{fmtTokens(r.tokens)}{r.token_budget ? ` / ${fmtTokens(r.token_budget)}` : ""}{r.cost_usd ? ` · $${r.cost_usd.toFixed(2)}` : ""}</span>
            <span>{fmtTokens(r.tokens_30d)}</span>
            <span>{r.latest_score ?? "—"}</span>
            <span>{r.tokens_per_point != null ? fmtTokens(r.tokens_per_point) : "—"}</span>
          </div>))}
      </div> : <Empty description={t("inc.empty")} />}
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginTop: 6 }}>{t("cost.hint")}</Typography.Paragraph>
    </div>
  );
}

function thisMonth() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

/** ADR-190: 月度回顾. */
export function MonthlyView({ initial }: { initial?: string | null }) {
  const { t } = useI18n();
  const [month, setMonth] = useState(initial || thisMonth());
  const { data, error } = useQuery({ queryKey: ["inc-monthly", month], queryFn: () => api<MonthlyReview>(`/incubator/monthly?month=${month}`) });
  const download = () => {
    if (!data) return;
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([data.markdown], { type: "text/markdown;charset=utf-8" }));
    a.download = `孵化月报-${data.month}.md`;
    a.click();
  };
  return (
    <div data-testid="inc-monthly">
      <Space size={6} wrap style={{ marginBottom: 8 }}>
        <Input type="month" size="small" value={month} onChange={(e) => e.target.value && setMonth(e.target.value)} style={{ width: 150 }} data-testid="inc-month" />
        <Button size="small" onClick={download} disabled={!data}>{t("month.download")}</Button>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("month.hint")}</Typography.Text>
      </Space>
      {data ? <MarkdownView text={data.markdown} /> : error ? <Typography.Text type="danger">{(error as Error).message}</Typography.Text> : null}
    </div>
  );
}

/** ADR-183: 开工前预演 (the Rehearsal Desk method on platform tasks), shadow mode. */
export function RehearsalView({ admin }: { admin: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["inc-rehearsal"], queryFn: () => api<RehearsalStats>("/incubator/rehearsal") });
  if (!data) return null;
  const set = async (mode: string) => {
    try { await patch("/settings", { rehearsal_mode: mode }); message.success("OK"); void qc.invalidateQueries({ queryKey: ["inc-rehearsal"] }); }
    catch (e) { message.error((e as Error).message, 6); }
  };
  const rate = data.hit_rate == null ? "—" : `${Math.round(data.hit_rate * 100)}%`;
  return (
    <div data-testid="inc-rehearsal">
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 6 }}>{t("reh.intro")}</Typography.Paragraph>
      <Space size={12} wrap style={{ marginBottom: 8, fontSize: 12 }}>
        <Radio.Group size="small" value={data.mode} disabled={!admin} onChange={(e) => void set(e.target.value)} data-testid="reh-mode"
          options={[{ value: "off", label: t("reh.off") }, { value: "shadow", label: t("reh.shadow") }]} optionType="button" />
        <span>{t("reh.rehearsed")} <b>{data.rehearsed}</b></span>
        <span>{t("reh.hit")} <b data-testid="reh-rate">{rate}</b> ({data.predicted}/{data.problem_tasks})</span>
        <span>{t("reh.flagged")} {data.flagged_clean}/{data.clean_tasks}</span>
        <span>{t("reh.cost")} {data.extra_cost_pct.toFixed(1)}%</span>
      </Space>
      {data.problem_tasks < data.min_samples && <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
        {t("reh.samples").replace("{n}", String(data.min_samples))}</Typography.Paragraph>}
      {data.recent.length ? data.recent.map((r) => (
        <div key={r.task_id} className="aiops-reh-row">
          <Link to={`/tasks/${r.task_id}`}>#{r.task_id} {r.title}</Link>
          {r.outcome && <Tag style={{ marginInlineStart: 6 }} color={r.outcome === "clean" ? "green" : r.hit ? "gold" : "red"}>{t(`reh.out.${r.outcome}${r.outcome === "problem" ? (r.hit ? "Hit" : "Miss") : ""}` as never)}</Tag>}
          {r.risks.length ? r.risks.map((x, i) => <div key={i} className={`aiops-reh-risk ${x.kind}`}>{x.kind === "premise" ? "◇" : "□"} {x.text}</div>)
            : <Typography.Text type="secondary" style={{ fontSize: 12 }}> {r.size === "small" ? t("reh.small") : t("reh.none")}</Typography.Text>}
        </div>)) : <Empty description={t("reh.empty")} />}
    </div>
  );
}
