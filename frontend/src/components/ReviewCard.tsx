import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Card, Space, Table, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { Review, ReviewChanges } from "../api/types";
import { DiffView } from "./DiffView";
import { useI18n } from "../locales/i18n";
import { AgentTag, SeverityTag, VerdictTag, fmtTime, labeled, shortSha } from "./common";

/** One independent review: verdict, who reviewed whom, the reviewed commit and the findings with file/line evidence. */
export function ReviewCard({ review: r, showTask = false }: { review: Review; showTask?: boolean }) {
  const { t } = useI18n();
  const [showChanges, setShowChanges] = useState(false);
  // ADR-140: the conclusion first; the finding-by-finding detail is one click away.
  const [showFindings, setShowFindings] = useState(false);
  return (
    <Card size="small" data-testid={`review-${r.id}`} title={<Space wrap>
      {showTask && <Link to={`/tasks/${r.task_id}`}>#{r.task_id} {r.task_title ?? ""}</Link>}
      <span>{t("task.cycle")} {r.cycle}</span><VerdictTag verdict={r.verdict} />
      <Tag color={r.stance === "con" ? "magenta" : "blue"} data-testid="review-stance">{t(r.stance === "con" ? "review.con" : "review.pro")}</Tag>
      <AgentTag id={r.reviewer_agent_id} /> {t("review.reviews")} <AgentTag id={r.developer_agent_id} />
      <span className="aiops-wide">{t("review.commit")} <code>{shortSha(r.reviewed_commit_sha)}</code></span>
      <Tag color={r.tests_passed ? "green" : "red"}>{t(r.tests_passed ? "ux.testsPassed" : "ux.testsFailed")}</Tag>
      {showTask && <Typography.Text type="secondary">{fmtTime(r.created_at)}</Typography.Text>}
    </Space>}>
      <Typography.Paragraph ellipsis={{ rows: 2, expandable: true, symbol: "…" }} style={{ marginBottom: 4 }}>{r.summary}</Typography.Paragraph>
      {r.findings.length > 0 && <Button size="small" type="link" style={{ paddingLeft: 0 }} data-testid={`review-findings-${r.id}`}
              onClick={() => setShowFindings((v) => !v)}>
        {showFindings ? t("rv.hide") : t("rv.findings").replace("{n}", String(r.findings.length))}
        {!showFindings && r.findings.some((f) => ["critical", "major"].includes(f.severity)) && <Tag color="orange" style={{ marginLeft: 6 }}>
          {t("ux.majorPlus").replace("{n}", String(r.findings.filter((f) => ["critical", "major"].includes(f.severity)).length))}</Tag>}
      </Button>}
      {showFindings && r.findings.length > 0 && <Table size="small" rowKey="id" pagination={false} dataSource={r.findings} locale={{ emptyText: "—" }} className="rt" columns={labeled<(typeof r.findings)[number]>([
        { title: t("ux.col.severity"), dataIndex: "severity", render: (s: string) => <SeverityTag severity={s} /> },
        { title: t("ux.col.file"), render: (_, f) => `${f.file}${f.line ? `:${f.line}` : ""}` },
        { title: t("ux.col.summary"), dataIndex: "summary" },
        { title: t("ux.col.evidence"), dataIndex: "evidence", render: (e: string) => (e ? <Typography.Text code style={{ whiteSpace: "pre-wrap" }}>{e}</Typography.Text> : "—") },
        { title: t("ux.col.suggestion"), dataIndex: "suggestion" },
      ])} />}
      <Button size="small" type="link" style={{ paddingLeft: 0 }} data-testid={`review-changes-${r.id}`}
              onClick={() => setShowChanges((v) => !v)}>
        {showChanges ? t("review.hideChanges") : r.cycle > 1 ? t("review.changesSincePrev") : t("review.changesAll")}
      </Button>
      {showChanges && <ReviewChangesView reviewId={r.id} />}
    </Card>
  );
}

/** The diff between the previous reviewed commit and this one: what the rework actually changed. */
function ReviewChangesView({ reviewId }: { reviewId: number }) {
  const { t } = useI18n();
  const q = useQuery({ queryKey: ["review-changes", reviewId], queryFn: () => api<ReviewChanges>(`/reviews/${reviewId}/changes`) });
  if (q.error) return <Alert type="error" message={(q.error as Error).message} />;
  if (!q.data) return null;
  const c = q.data;
  return (
    <div>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
        <code>{shortSha(c.from_sha)}</code> → <code>{shortSha(c.to_sha)}</code>
        {c.previous_review_id ? ` · ${t("review.sinceReview")} #${c.previous_review_id}` : ` · ${t("review.sinceBase")}`}
        {c.truncated && ` · ${t("review.truncated")}`}
      </Typography.Paragraph>
      {c.diff ? <DiffView diff={c.diff} /> : <Typography.Text type="secondary">{t("review.noChanges")}</Typography.Text>}
    </div>
  );
}
