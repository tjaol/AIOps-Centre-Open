import { useQuery } from "@tanstack/react-query";
import { Alert, Empty, Segmented, Select, Space, Typography } from "antd";
import { useState } from "react";
import { api } from "../api/client";
import type { Agent, Review } from "../api/types";
import { ReviewCard } from "../components/ReviewCard";
import { useI18n } from "../locales/i18n";

/** Review Centre (spec §11.7): every independent review across projects, newest first. */
export default function Reviews() {
  const { t } = useI18n();
  const [verdict, setVerdict] = useState<string>("");
  const [reviewer, setReviewer] = useState<string>("");
  const agents = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  const params = new URLSearchParams();
  if (verdict) params.set("verdict", verdict);
  if (reviewer) params.set("reviewer_agent_id", reviewer);
  const { data, error } = useQuery({ queryKey: ["reviews", "all", verdict, reviewer], queryFn: () => api<Review[]>(`/reviews?${params}`) });
  if (error) return <Alert type="error" message={(error as Error).message} />;
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Typography.Title level={4} className="aiops-ptitle" style={{ margin: 0 }}>{t("nav.reviews")}</Typography.Title>
      <Space wrap>
        <Segmented value={verdict} onChange={(v) => setVerdict(String(v))} options={[
          { label: t("review.all"), value: "" },
          { label: t("vd.changes_requested"), value: "changes_requested" },
          { label: t("vd.pass"), value: "pass" },
        ]} />
        <Select allowClear placeholder={t("review.reviewer")} style={{ minWidth: 160 }} value={reviewer || undefined}
          onChange={(v) => setReviewer(v ?? "")}
          options={(agents.data ?? []).map((a) => ({ value: a.id, label: a.id }))} />
      </Space>
      {data && data.length === 0 && <Empty description={t("empty")} />}
      {(data ?? []).map((r) => <ReviewCard key={r.id} review={r} showTask />)}
    </Space>
  );
}
