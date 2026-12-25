import { useQuery } from "@tanstack/react-query";
import { Card, Space, Steps, Tag, Typography } from "antd";
import { api } from "../api/client";
import type { Retro, Review, Run, Task, TaskExplain } from "../api/types";
import { usePhone } from "../features/phone";
import { useI18n } from "../locales/i18n";
import { RetroView } from "./RetroView";
import { isEnglish, OriginalText, StopExplain } from "./StopExplain";

type StepStatus = "wait" | "process" | "finish" | "error";
type T = ReturnType<typeof useI18n>["t"];

/** Where a task is on its way to the goal (ADR-140): develop → review → (con side) → approval → delivered. */
export function goalSteps(task: Task, runs: Run[], reviews: Review[]): { key: string; status: StepStatus }[] {
  const s = task.state;
  const done = s === "completed";
  const failed = s === "failed" || s === "blocked";
  const dev = runs.some((r) => ["developer", "fixer"].includes(r.role) && r.status === "succeeded");
  const reviewed = reviews.some((r) => r.stance !== "con" && r.verdict === "pass");
  const challenge = Boolean(task.metadata_json?.challenge) || reviews.some((r) => r.stance === "con");
  const conPassed = reviews.some((r) => r.stance === "con" && r.verdict === "pass");
  const at = (cond: boolean, active: boolean): StepStatus => (cond ? "finish" : active ? (failed ? "error" : "process") : "wait");
  const steps = [
    { key: "develop", status: at(dev && !["running", "rework", "queued"].includes(s), ["queued", "running", "rework", "awaiting_tool_approval"].includes(s) || (!dev && failed)) },
    { key: "review", status: at(reviewed || done, s === "reviewing" && !reviewed) },
  ];
  if (challenge) steps.push({ key: "challenge", status: at(conPassed || done, s === "reviewing" && reviewed) });
  // ADR-197: once approved, a task still in awaiting_approval waits for the local CI agent or the merge, not a person.
  const approved = s === "awaiting_approval" && (task.waiting_on === "local_ci" || task.waiting_on === "merge");
  steps.push({ key: "approval", status: at(done || approved, s === "awaiting_approval" && !approved) });
  if (approved && task.waiting_on === "local_ci") steps.push({ key: "ci", status: "process" });
  steps.push({ key: "done", status: done ? "finish" : approved && task.waiting_on === "merge" ? "process" : "wait" });
  return steps;
}

function conclusion(reviews: Review[], t: T) {
  const last = [...reviews].sort((a, b) => a.id - b.id)[reviews.length - 1];
  if (!last) return null;
  const blocking = (r: Review) => r.findings.filter((f) => ["critical", "major"].includes(f.severity));
  const raised = new Set(reviews.filter((r) => r.verdict !== "pass").flatMap((r) => blocking(r).map((f) => f.summary)));
  const open = new Set(last.verdict === "pass" ? [] : blocking(last).map((f) => f.summary));
  const fixed = [...raised].filter((x) => !open.has(x)).length;
  return { last, open: open.size, fixed, label: t(`out.verdict.${last.verdict}` as Parameters<T>[0]) };
}

/** The task page's first answer: is the goal reached, what did the review conclude, what was learned.
 *  The review rounds and the pro / con discussion stay one click away (the Reviews tab). */
export function OutcomeCard({ task, runs, reviews, onDetails }: { task: Task; runs: Run[]; reviews: Review[]; onDetails?: () => void }) {
  const { t } = useI18n();
  const phone = usePhone();
  const ended = ["completed", "failed", "cancelled"].includes(task.state);
  const retro = useQuery({ queryKey: ["retro", task.id, task.state], enabled: ended, refetchInterval: (q) => (q.state.data?.reflection_status === "pending" ? 10_000 : false),
                           queryFn: () => api<Retro | null>(`/tasks/${task.id}/retro`) });
  // ADR-179: why it stopped and what to do, in Chinese; for a delivered task only the arbiter's decision, if any.
  const stopped = ["blocked", "failed", "cancelled", "completed"].includes(task.state);
  const explain = useQuery({ queryKey: ["explain", task.id, task.state, task.version], enabled: stopped,
                             queryFn: () => api<TaskExplain | null>(`/tasks/${task.id}/explain`) });
  const ex = explain.data ?? null;
  if (task.metadata_json?.kind === "goal") return null;
  const ordered = [...reviews].sort((a, b) => a.id - b.id);
  const c = conclusion(ordered, t);
  const steps = goalSteps(task, runs, reviews);
  const current = Math.max(0, steps.findIndex((x) => x.status === "process" || x.status === "error"));
  return (
    <Card size="small" title={<span>{t("out.title")} · #{task.id} {task.title}</span>} data-testid="outcome-card">
      <Steps size="small" responsive={false} labelPlacement={phone ? "vertical" : "horizontal"} className="aiops-goal-steps" current={task.state === "completed" ? steps.length - 1 : current} style={{ marginBottom: 12 }}
             data-testid="goal-steps" items={steps.map((x) => ({ title: t(`out.s.${x.key}` as Parameters<T>[0]), status: x.status }))} />
      <Space direction="vertical" style={{ width: "100%" }}>
        {/* ADR-179: a stopped task answers "why, and what now" first, in Chinese, with the buttons. */}
        {ex && <StopExplain task={task} ex={ex} />}
        {c ? (
          <div data-testid="outcome-verdict">
            <Space wrap size={6}>
              <Tag color={c.last.verdict === "pass" ? "success" : c.last.verdict === "blocked" ? "error" : "warning"}>{c.label}</Tag>
              {ex?.arbiter && <Tag color={ex.arbiter.decision === "pass" ? "success" : "warning"} data-testid="outcome-arbiter">{ex.arbiter.label}</Tag>}
              {stopped && <Tag color={task.state === "completed" ? "success" : task.state === "cancelled" ? "default" : "error"} data-testid="outcome-final">
                {t("stop.final").replace("{state}", t(`stop.st.${task.state}` as Parameters<T>[0]))}</Tag>}
              <Typography.Text type="secondary">{t("out.rounds").replace("{n}", String(c.last.cycle))}</Typography.Text>
              {c.fixed > 0 && <Tag color="green">{t("out.fixed").replace("{n}", String(c.fixed))}</Tag>}
              {c.open > 0 && <Tag color="orange">{t("out.open").replace("{n}", String(c.open))}</Tag>}
              {onDetails && <Typography.Link onClick={onDetails} data-testid="outcome-details">{t("out.details")}</Typography.Link>}
            </Space>
            {isEnglish(c.last.summary)
              ? (ex?.original !== c.last.summary && <OriginalText text={c.last.summary} label={t("stop.reviewOriginal")} />)
              : <Typography.Paragraph ellipsis={{ rows: 2, expandable: true, symbol: "…" }} style={{ margin: "6px 0 0" }}>{c.last.summary}</Typography.Paragraph>}
            {ex?.arbiter && <div style={{ marginTop: 4 }} data-testid="outcome-arbiter-said">
              {ex.arbiter.said && !ex.arbiter.original_is_english
                ? <Typography.Paragraph ellipsis={{ rows: 2, expandable: true, symbol: "…" }} style={{ margin: 0 }}>{ex.arbiter.label}：{ex.arbiter.said}</Typography.Paragraph>
                : <OriginalText text={ex.arbiter.original} label={`${ex.arbiter.label} · ${t("stop.original")}`} />}
            </div>}
          </div>
        ) : <Typography.Text type="secondary">{t("out.noReview")}</Typography.Text>}
        {retro.data && <div style={{ borderTop: "1px solid rgba(86,196,255,0.14)", paddingTop: 10 }}>
          <Typography.Text strong>{t("out.retro")}</Typography.Text>
          <div style={{ marginTop: 6 }}><RetroView retro={retro.data} /></div>
        </div>}
      </Space>
    </Card>
  );
}
