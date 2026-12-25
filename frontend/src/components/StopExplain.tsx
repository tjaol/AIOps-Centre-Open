import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Input, InputNumber, Modal, Popconfirm, Space, Typography } from "antd";
import { Link, useNavigate } from "react-router-dom";
import { post } from "../api/client";
import type { BudgetOffer, RaiseBudgetResult, Task, TaskExplain } from "../api/types";
import { useI18n } from "../locales/i18n";

type T = ReturnType<typeof useI18n>["t"];

/** Mostly Latin letters, hardly any Chinese: same rule as the backend's `explain.is_english`. */
export function isEnglish(text: string): boolean {
  const letters = (text.match(/[A-Za-z]/g) ?? []).length;
  const cjk = (text.match(/[一-鿿]/g) ?? []).length;
  return letters >= 20 && cjk * 4 < letters / 4;
}

/** An agent's own words in English, folded under the Chinese (ADR-179). */
export function OriginalText({ text, label }: { text: string; label: string }) {
  if (!text.trim()) return null;
  return (
    <details data-testid="stop-original" style={{ marginTop: 4 }}>
      <summary style={{ cursor: "pointer", opacity: 0.7, fontSize: 12 }}>{label}</summary>
      <div style={{ whiteSpace: "pre-wrap", opacity: 0.8, fontSize: 12, maxHeight: 220, overflow: "auto", paddingLeft: 12 }}>{text}</div>
    </details>
  );
}

/** "加条件继续做" (ADR-179): the owner's extra conditions; a stopped task goes on, an ended one is redone as a new task. */
export function ContinueModal({ task, open, onClose }: { task: Task; open: boolean; onClose: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const nav = useNavigate();
  const [text, setText] = useState("");
  const ended = ["cancelled", "completed"].includes(task.state);
  const send = useMutation({
    mutationFn: () => post<Task>(`/tasks/${task.id}/continue`, { text }),
    onSuccess: (n) => {
      setText(""); onClose(); qc.invalidateQueries();
      if (n.id !== task.id) { message.success(t("stop.sentNew").replace("{id}", String(n.id))); nav(`/tasks/${n.id}`); }
      else message.success(t("stop.sent"));
    },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <Modal open={open} onCancel={onClose} title={t("stop.modalTitle").replace("{id}", String(task.id))} okText={t("stop.send")}
           onOk={() => send.mutate()} okButtonProps={{ disabled: !text.trim(), loading: send.isPending, "data-testid": "continue-send" } as never} destroyOnHidden>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>{t(ended ? "stop.modalHintClone" : "stop.modalHint")}</Typography.Paragraph>
      <Input.TextArea data-testid="continue-text" value={text} maxLength={2000} autoSize={{ minRows: 3, maxRows: 10 }} style={{ resize: "vertical" }}
                      placeholder={t("stop.placeholder")} onChange={(e) => setText(e.target.value)} />
    </Modal>
  );
}

const fmt = (n: number) => n.toLocaleString("en-US");
const fill = (text: string, vars: Record<string, string | number>) =>
  Object.entries(vars).reduce((acc, [k, v]) => acc.replace(`{${k}}`, typeof v === "number" ? fmt(v) : v), text);

/** 「加预算重试」 (ADR-196): raise the incubated project's budget that stopped the task and retry it, in one step. */
export function RaiseBudgetModal({ task, offer, open, onClose }: { task: Task; offer: BudgetOffer; open: boolean; onClose: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [value, setValue] = useState<number | null>(offer.suggested);
  const low = value === null || value <= offer.used;
  const send = useMutation({
    mutationFn: () => post<RaiseBudgetResult>(`/tasks/${task.id}/raise-budget`, { token_budget: value }),
    onSuccess: (r) => {
      onClose(); qc.invalidateQueries();
      message.success(fill(t(r.held_by_total ? "stop.rbHeld" : "stop.rbDone"), { budget: r.budget }));
    },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <Modal open={open} onCancel={onClose} title={fill(t("stop.rbTitle"), { name: offer.project_name })} okText={t("stop.rbOk")}
           onOk={() => send.mutate()} okButtonProps={{ disabled: low, loading: send.isPending, "data-testid": "raise-budget-send" } as never} destroyOnHidden>
      <div data-testid="raise-budget-now" style={{ marginBottom: 8 }}>{fill(t("stop.rbNow"), { used: offer.used, budget: offer.budget })}</div>
      <Space size={8} align="center" wrap>
        <Typography.Text type="secondary">{t("stop.rbNew")}</Typography.Text>
        <InputNumber data-testid="raise-budget-value" value={value} min={0} max={1_000_000_000} step={100_000} style={{ width: 180 }}
                     formatter={(v) => (v === undefined ? "" : fmt(Number(v)))}
                     parser={(v) => Number((v ?? "").replace(/[^\d]/g, ""))} onChange={(v) => setValue(typeof v === "number" ? v : null)} />
      </Space>
      {low
        ? <Typography.Paragraph type="danger" data-testid="raise-budget-low" style={{ margin: "6px 0 0" }}>{fill(t("stop.rbLow"), { used: offer.used })}</Typography.Paragraph>
        : <Typography.Paragraph type="secondary" style={{ margin: "6px 0 0", fontSize: 12 }}>{t("stop.rbHint")}</Typography.Paragraph>}
      {offer.total_over && <Alert type="warning" showIcon data-testid="raise-budget-total" style={{ marginTop: 8 }}
        message={fill(t("stop.rbTotal"), { share: String(offer.total_share), used: offer.total_used_24h, cap: offer.total_cap })} />}
    </Modal>
  );
}

function ActionButtons({ task, ex, t }: { task: Task; ex: TaskExplain; t: T }) {
  const qc = useQueryClient();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const [raising, setRaising] = useState(false);
  const act = useMutation({
    mutationFn: (a: "retry" | "cancel") => post<Task>(`/tasks/${task.id}/${a}`),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <Space wrap size={6} style={{ marginTop: 8 }} data-testid="stop-actions">
      {ex.actions.map((a, i) => {
        // 「加预算重试」 is the way out when offered; it stands where the card's buttons end (the owner's spot) but is the main one.
        const primary = ex.actions.includes("raise_budget") && ex.budget ? a === "raise_budget" : i === 0;
        if (a === "raise_budget") {
          return ex.budget ? <Button key={a} size="small" type="primary" data-testid="stop-raise-budget" onClick={() => setRaising(true)}>{t("stop.raiseBudget")}</Button> : null;
        }
        if (a === "continue" || a === "clone") {
          return <Button key={a} size="small" type={primary ? "primary" : "default"} data-testid="stop-continue" onClick={() => setOpen(true)}>{t(a === "clone" ? "stop.clone" : "stop.continue")}</Button>;
        }
        if (a === "retry") {
          return <Button key={a} size="small" type={primary ? "primary" : "default"} data-testid="stop-retry" loading={act.isPending && act.variables === "retry"} onClick={() => act.mutate("retry")}>{t("stop.retry")}</Button>;
        }
        if (a === "cancel") {
          return <Popconfirm key={a} title={t("stop.cancelConfirm")} okButtonProps={{ danger: true }} onConfirm={() => act.mutate("cancel")}>
            <Button size="small" danger type="text" data-testid="stop-cancel">{t("stop.cancel")}</Button></Popconfirm>;
        }
        const to = a === "agents" ? "/agents" : a === "machines" ? "/machines" : "/incubator";
        return <Link key={a} to={to}><Button size="small" type={primary ? "primary" : "default"}>{t(a === "agents" ? "stop.agents" : a === "machines" ? "stop.machines" : "stop.incubator")}</Button></Link>;
      })}
      <ContinueModal task={task} open={open} onClose={() => setOpen(false)} />
      {ex.budget && raising && <RaiseBudgetModal task={task} offer={ex.budget} open={raising} onClose={() => setRaising(false)} />}
    </Space>
  );
}

/** ADR-179: on the conclusion card of a task that stopped, what happened and what to do, in Chinese, with the buttons. */
export function StopExplain({ task, ex }: { task: Task; ex: TaskExplain }) {
  const { t } = useI18n();
  if (!ex.headline) return null;
  const tone = ex.state === "cancelled" ? "rgba(140,150,170,0.5)" : "rgba(248,81,73,0.55)";
  return (
    <div data-testid="stop-explain" style={{ borderLeft: `3px solid ${tone}`, background: "rgba(248,81,73,0.06)", padding: "8px 10px", borderRadius: 6 }}>
      <Typography.Text strong>{t("stop.title")}：{ex.headline}</Typography.Text>
      <div style={{ marginTop: 4 }} data-testid="stop-cause"><Typography.Text type="secondary">{t("stop.cause")}：</Typography.Text>{ex.cause}</div>
      <div style={{ marginTop: 2 }} data-testid="stop-fix"><Typography.Text type="secondary">{t("stop.fix")}：</Typography.Text>{ex.fix}</div>
      {ex.conditions.length > 0 && <div style={{ marginTop: 4 }} data-testid="stop-conditions"><Typography.Text type="secondary">{t("stop.conditions")}：</Typography.Text>
        {ex.conditions.map((c) => <div key={c} style={{ paddingLeft: 12 }}>• {c}</div>)}</div>}
      {ex.original && ex.original_is_english && <OriginalText text={ex.original} label={t("stop.original")} />}
      <ActionButtons task={task} ex={ex} t={t} />
    </div>
  );
}
