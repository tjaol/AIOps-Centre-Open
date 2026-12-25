import { useState } from "react";
import { usePhone } from "../features/phone";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Descriptions, Input, Space, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import { api, post } from "../api/client";
import type { Approval, TaskEvent } from "../api/types";
import { autoSummary } from "../features/autoEvents";
import { fmtTime, shortSha } from "./common";
import { useI18n } from "../locales/i18n";
import { approvalStatusLabel, reasonText, roleLabel } from "../features/labels";

/** "2 files changed, 19 insertions(+)" → { files: 2, add: 19, del: 0 } (git's own last line). */
export function diffTotals(stat: unknown): { files: number; add: number; del: number } | null {
  const s = String(stat ?? "");
  const files = s.match(/(\d+) files? changed/);
  return files ? { files: Number(files[1]), add: Number(s.match(/(\d+) insertions?\(\+\)/)?.[1] ?? 0), del: Number(s.match(/(\d+) deletions?\(-\)/)?.[1] ?? 0) } : null;
}

interface Subtask { title: string; description: string; acceptance_criteria: string[]; depends_on: number[] }

export function ApprovalCard({ approval }: { approval: Approval }) {
  const { t, lang } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [reason, setReason] = useState("");
  // ADR-230: a phone shows what the decision rests on in a few lines; the rest is one tap away. Sending back and
  // rejecting ask for the reason after the tap, which also stops a slip of the thumb.
  const phone = usePhone();
  const [open, setOpen] = useState(false);
  const [asking, setAsking] = useState<"rework" | "reject" | null>(null);
  const decide = useMutation({
    mutationFn: (d: "approve" | "reject" | "rework") =>
      d === "approve"
        ? post(`/approvals/${approval.id}/approve`, { target_hash: approval.target_hash, reason })
        : post(`/approvals/${approval.id}/reject`, { reason, rework: d === "rework" }),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => { message.error(e.message); qc.invalidateQueries(); },
  });
  const ask = (d: "rework" | "reject") => { if (phone) setAsking(d); else decide.mutate(d); };
  const snap = approval.snapshot as Record<string, unknown>;
  const pending = approval.status === "pending";
  // ADR-119: what the platform did by itself on this task, so the approver knows (retries, hand-overs, waits).
  const events = useQuery({ queryKey: ["task-events", approval.task_id], enabled: pending && approval.category === "final",
                            queryFn: () => api<TaskEvent[]>(`/tasks/${approval.task_id}/events`) });
  const auto = autoSummary(events.data ?? []);
  const tool = approval.category === "tool";
  const simulated = (snap.simulated_runs as { run_id: number; agent_id: string; role: string; degraded_reason: string }[] | undefined) ?? [];
  const plan = approval.category === "plan";
  const breakdown = approval.category === "breakdown";
  const brief = !tool && !plan && !breakdown;   // final delivery, or rounds used up: facts first, the rest folded on a phone
  const totals = brief ? diffTotals(snap.diff_stat) : null;
  const label = tool ? t("approval.tool") : plan ? t("approval.plan") : breakdown ? t("approval.breakdown")
    : approval.category === "final" ? t("approval.final") : t("approval.escalation");
  const color = tool ? "magenta" : plan ? "blue" : breakdown ? "cyan" : approval.category === "final" ? "gold" : "volcano";
  const subtasks = (snap.subtasks as Subtask[] | undefined) ?? [];
  type Who = { agent_id: string; provider: string; adapter: string };
  const who = (w?: Who) => (w ? `${w.agent_id} · ${w.provider} · ${w.adapter === "mock" ? "MOCK" : w.adapter}` : "—");
  return (
    <Card size="small" data-testid={`approval-${approval.id}`} className={`ap${brief ? " ap-brief" : ""}${open ? " open" : ""}`}
          title={<Space wrap><Tag color={color}>{label}</Tag>
            <Link to={`/tasks/${approval.task_id}`}>#{approval.task_id} {approval.task_title}</Link></Space>}
          extra={<Tag className={pending ? "ap-pending" : undefined} color={approval.status === "pending" ? "gold" : approval.status === "approved" ? "green" : approval.status === "rejected" ? "red" : undefined}
                      title={approval.status} data-status={approval.status}>{approvalStatusLabel(t, approval.status)}</Tag>}>
      {brief && <div className="ap-facts" data-testid="approval-facts">
        {snap.tests_passed !== undefined && <span className={snap.tests_passed ? "ok" : "bad"}>{t(snap.tests_passed ? "ux.testsPassed" : "ux.testsFailed")}</span>}
        {totals && <span>{t("ph.files").replace("{n}", String(totals.files))} <b className="ok">+{totals.add}</b> <b className="bad">−{totals.del}</b></span>}
        {simulated.length > 0 && <span className="warn">{t("ph.simulated")}</span>}
        <span>{fmtTime(approval.created_at)}</span>
        {Boolean(snap.reason) && <p>{reasonText(String(snap.reason), lang)}</p>}
      </div>}
      {auto && <Alert className="ap-more" type="info" showIcon style={{ marginBottom: 8 }} data-testid="approval-auto"
                      message={t("approval.auto").replace("{retried}", String(auto.retried)).replace("{moved}", String(auto.moved))
                        .replace("{waited}", String(auto.waited))} />}
      {(() => {
        // ADR-130: why this one is a major version (or why the platform approved it by itself).
        const policy = snap.policy as { major: boolean; reasons: string[] } | undefined;
        if (!policy || (!pending && policy.major)) return null;
        return <Alert className="ap-more" type={policy.major ? "warning" : "success"} showIcon style={{ marginBottom: 8 }} data-testid="approval-policy"
                      message={policy.major ? t("approval.policyMajor") : t("approval.policyMinor")}
                      description={policy.reasons.join("；")} />;
      })()}
      {(() => {
        // ADR-153: the delivery's own documents say it never ran for real.
        const unv = (snap.unverified as { file: string; text: string }[] | undefined) ?? [];
        if (!unv.length) return null;
        return <Alert type="error" showIcon style={{ marginBottom: 8 }} data-testid="unverified-warning"
                      message={t("approval.unverified")}
                      description={unv.slice(0, 5).map((u, i) => <div key={i}>{u.file}: {u.text}</div>)} />;
      })()}
      {simulated.length > 0 && (
        <Alert className="ap-more" type="warning" showIcon style={{ marginBottom: 8 }} data-testid="simulated-warning"
               message={t("approval.simulated")}
               description={simulated.map((r) => `run #${r.run_id} ${roleLabel(t, r.role)} ${r.agent_id}${r.degraded_reason ? ` — ${r.degraded_reason}` : ""}`).join("; ")} />
      )}
      {(() => {
        // ADR-062: the pro/con review and the gap checklist the con side raised.
        const ch = snap.challenge as { agent_id?: string; skipped?: string; gaps?: { severity: string; file: string; summary: string; status: string; cycle: number }[] } | undefined;
        if (!ch) return null;
        return (
          <Alert className={ch.skipped || (ch.gaps ?? []).some((g) => g.status !== "closed") ? undefined : "ap-more"} type={ch.skipped ? "warning" : (ch.gaps ?? []).some((g) => g.status === "open") ? "info" : "success"} showIcon
                 style={{ marginBottom: 8 }} data-testid="challenge-summary"
                 message={ch.skipped ? `${t("challenge.skipped")}: ${ch.skipped}` : `${t("challenge.passed")} · ${ch.agent_id ?? ""}`}
                 description={(ch.gaps ?? []).length === 0 ? (ch.skipped ? null : t("challenge.noGaps")) : (
                   // ADR-140: one line of conclusion; the item-by-item checklist only when asked for.
                   <details data-testid="gap-checklist"><summary style={{ cursor: "pointer" }}>{t("gap.summary")
                     .replace("{all}", String(ch.gaps!.length)).replace("{closed}", String(ch.gaps!.filter((g) => g.status === "closed").length))
                     .replace("{open}", String(ch.gaps!.filter((g) => g.status !== "closed").length))}</summary>
                     {(ch.gaps ?? []).map((g, i) => (
                     <div key={i}>{g.status === "closed" ? "✅" : "⚠️"} {g.status === "closed" ? t("challenge.closed") : t("challenge.open")}
                       {" · "}[{g.severity}] {g.file || "-"}: {g.summary} <span style={{ opacity: 0.6 }}>({t("task.cycle")} {g.cycle})</span></div>))}</details>)} />
        );
      })()}
      {breakdown ? (
        <div data-testid="breakdown-details">
          {(snap.planner as Who | undefined)?.adapter === "mock" && (
            <Alert type="warning" showIcon style={{ marginBottom: 8 }} message={t("approval.simulated")} />
          )}
          <Descriptions size="small" column={1} items={[
            { key: "pl", label: t("goal.planner"), children: who(snap.planner as Who) },
            { key: "su", label: t("approval.summary"), children: <span style={{ whiteSpace: "pre-wrap" }}>{String(snap.summary ?? "")}</span> },
          ]} />
          <ol style={{ margin: "8px 0 0", paddingLeft: 22 }}>
            {subtasks.map((st, i) => (
              <li key={i} style={{ marginBottom: 8 }}>
                <Typography.Text strong>{st.title}</Typography.Text>
                {st.depends_on.length > 0 && <Tag style={{ marginLeft: 8 }}>{t("goal.after")} {st.depends_on.map((d) => d + 1).join(", ")}</Tag>}
                {st.description && <div style={{ whiteSpace: "pre-wrap", opacity: 0.85 }}>{st.description}</div>}
                {st.acceptance_criteria.length > 0 && (
                  <ul style={{ margin: 0, paddingLeft: 18, opacity: 0.85 }}>{st.acceptance_criteria.map((c, j) => <li key={j}>{c}</li>)}</ul>
                )}
              </li>
            ))}
          </ol>
        </div>
      ) : plan ? (
        <Descriptions size="small" column={1} data-testid="plan-details" items={[
          { key: "ti", label: t("task.title"), children: String(snap.title ?? "") },
          ...(snap.description ? [{ key: "de", label: t("task.description"), children: <span style={{ whiteSpace: "pre-wrap" }}>{String(snap.description)}</span> }] : []),
          { key: "ac", label: t("task.acceptance"), children: <ul style={{ margin: 0, paddingLeft: 18 }}>{((snap.acceptance_criteria as string[]) ?? []).map((c) => <li key={c}>{c}</li>)}</ul> },
          { key: "dv", label: t("task.developer"), children: who(snap.developer as Who) },
          { key: "rv", label: t("task.reviewer"), children: who(snap.reviewer as Who) },
          { key: "cy", label: t("task.maxCycles"), children: String(snap.max_review_cycles ?? "") },
          { key: "dp", label: t("task.dependsOn"), children: ((snap.depends_on as number[]) ?? []).map((d) => `#${d}`).join(" ") || "—" },
          { key: "co", label: t("approval.estimatedCost"), children: snap.estimated_cost == null ? t("unknown") : String(snap.estimated_cost) },
          { key: "at", label: t("ap.created"), children: fmtTime(approval.created_at) },
          ...(approval.decided_at ? [{ key: "dec", label: t("ap.decided"), children: `${fmtTime(approval.decided_at)} ${approval.decided_by ?? ""} ${approval.decision_reason}` }] : []),
        ]} />
      ) : tool ? (
        <Descriptions size="small" column={1} items={[
          { key: "tool", label: t("approval.toolName"), children: <Space><code>{String(snap.tool)}</code><Tag color={snap.risk === "high" ? "red" : "orange"}>{t("approval.risk")}: {String(snap.risk)}</Tag></Space> },
          { key: "in", label: t("approval.toolInput"), children: <pre data-testid="tool-input" style={{ margin: 0, fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
            {typeof (snap.input as Record<string, unknown>)?.command === "string" ? String((snap.input as Record<string, unknown>).command) : JSON.stringify(snap.input, null, 2)}</pre> },
          { key: "cwd", label: t("ap.cwd"), children: <code>{String(snap.cwd ?? "")}</code> },
          { key: "why", label: t("task.reason"), children: reasonText(String(snap.reason ?? ""), lang) },
          { key: "who", label: "Agent", children: `${String(snap.agent_id ?? "")} · ${roleLabel(t, String(snap.role ?? ""))} · run #${String(snap.run_id ?? "")}` },
          { key: "h", label: t("ap.hash"), children: <code>{approval.target_hash.slice(0, 16)}…</code> },
          { key: "at", label: t("ap.created"), children: fmtTime(approval.created_at) },
          ...(approval.decided_at ? [{ key: "dec", label: t("ap.decided"), children: `${fmtTime(approval.decided_at)} ${approval.decided_by ?? ""} ${approval.decision_reason}` }] : []),
        ]} />
      ) : (
      <Descriptions className="ap-more" size="small" column={1} items={[
        { key: "c", label: t("ap.commit"), children: <code>{shortSha(snap.commit_sha as string)}</code> },
        { key: "h", label: t("ap.hash"), children: <code>{approval.target_hash.slice(0, 16)}…</code> },
        { key: "t", label: t("task.tests"), children: snap.tests_passed === undefined ? "—" : snap.tests_passed ? t("ap.passed") : t("ap.failed") },
        ...(snap.reason ? [{ key: "r", label: t("task.reason"), children: reasonText(String(snap.reason), lang) }] : []),
        ...(snap.diff_stat ? [{ key: "d", label: t("ap.diff"), children: <pre style={{ margin: 0, fontSize: 12, whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxWidth: "100%" }}>{String(snap.diff_stat)}</pre> }] : []),
        { key: "at", label: t("ap.created"), children: fmtTime(approval.created_at) },
        ...(approval.decided_at ? [{ key: "dec", label: t("ap.decided"), children: `${fmtTime(approval.decided_at)} ${approval.decided_by ?? ""} ${approval.decision_reason}` }] : []),
      ]} />
      )}
      {brief && <button type="button" className="ap-toggle" aria-expanded={open} onClick={() => setOpen(!open)} data-testid="approval-details">
        {t("ph.details")} <i aria-hidden="true">›</i></button>}
      {pending && (
        <Space direction="vertical" className="ap-act" style={{ width: "100%", marginTop: 8 }}>
          {approval.category === "escalation" && <Typography.Text type="secondary">{t("approval.escalationHint")}</Typography.Text>}
          {tool && <Typography.Text type="secondary">{t("approval.toolHint")}</Typography.Text>}
          {plan && <Typography.Text type="secondary">{t("approval.planHint")}</Typography.Text>}
          {breakdown && <Typography.Text type="secondary">{t("approval.breakdownHint")}</Typography.Text>}
          {(!phone || asking) && <Input placeholder={t(!phone ? "approval.reason" : breakdown && asking === "rework" ? "approval.reason" : "ph.reasonOpt")} value={reason}
            onChange={(e) => setReason(e.target.value)} data-testid="approval-reason" />}
          {phone && asking ? (
          <Space wrap className="aiops-decide">
            <Button onClick={() => setAsking(null)}>{t("ph.back")}</Button>
            <Button danger={asking === "reject"} type="primary" loading={decide.isPending} disabled={breakdown && asking === "rework" && !reason.trim()}
              onClick={() => decide.mutate(asking)} data-testid="approval-sure">{t(asking === "reject" ? "ph.sureReject" : "ph.sureRework")}</Button>
          </Space>) : (
          <Space wrap className="aiops-decide">
            <Button type="primary" loading={decide.isPending} onClick={() => decide.mutate("approve")}>
              {tool ? t("approval.allowTool") : breakdown ? `${t("approval.createTasks")} (${subtasks.length})` : t("approval.approve")}
            </Button>
            {approval.category === "final" && <Button loading={decide.isPending} onClick={() => ask("rework")}>{t("approval.rework")}</Button>}
            {breakdown && <Button loading={decide.isPending} disabled={!phone && !reason.trim()} onClick={() => ask("rework")}>{t("approval.replan")}</Button>}
            <Button danger loading={decide.isPending} onClick={() => ask("reject")}>
              {tool ? t("approval.denyTool") : plan ? t("approval.rejectPlan") : breakdown ? t("approval.discard") : t("approval.reject")}
            </Button>
          </Space>)}
        </Space>
      )}
    </Card>
  );
}
