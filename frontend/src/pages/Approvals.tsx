import { useEffect, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Empty, Input, Segmented, Space, Typography } from "antd";
import { api, post } from "../api/client";
import type { Approval } from "../api/types";
import { ApprovalCard } from "../components/ApprovalCard";
import { WaitingCard } from "../components/WaitingCard";
import { useWaiting } from "../features/useWaiting";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";

export default function Approvals() {
  const { t } = useI18n();
  const { message, modal } = App.useApp();
  const qc = useQueryClient();
  const role = useRole();
  const [status, setStatus] = useState("pending");
  const [busy, setBusy] = useState(false);
  const { items } = useWaiting();   // ADR-225: chat steps and terminal commands wait here too
  const { data = [], isSuccess } = useQuery({
    queryKey: ["approvals", status],
    queryFn: () => api<Approval[]>(`/approvals${status ? `?status=${status}` : ""}`),
  });
  const pending = data.filter((a) => a.status === "pending");
  // ADR-225: a push opens its very card (?focus=<approval id>); one decided meanwhile says so instead of an empty page.
  const [params, setParams] = useSearchParams();
  const focus = Number(params.get("focus")) || null;
  const found = focus != null && data.some((a) => a.id === focus);
  const visit = useLocation().key;   // the same link clicked again scrolls to it again
  const target = useRef<HTMLDivElement>(null);
  useEffect(() => { if (found) target.current?.scrollIntoView?.({ block: "center" }); }, [found, focus, visit]);
  const showAll = () => { setStatus(""); };

  // ADR-129: decide every pending approval at once. One request each, in order; one that refuses
  // (e.g. it changed since it was shown) is named and the rest go on, like the board's bulk actions.
  const bulk = (decision: "approve" | "reject") => {
    let reason = "";
    const label = t(decision === "approve" ? "approval.approve" : "approval.reject");
    modal.confirm({
      title: t("approval.bulkConfirm").replace("{n}", String(pending.length)).replace("{action}", label),
      content: <Space direction="vertical" style={{ width: "100%" }}>
        <Typography.Text type="secondary">{t("approval.bulkHint")}</Typography.Text>
        <Input placeholder={t("approval.bulkReason")} onChange={(e) => { reason = e.target.value; }} data-testid="bulk-reason" />
      </Space>,
      okButtonProps: decision === "reject" ? { danger: true } : undefined,
      onOk: async () => {
        setBusy(true);
        const failed: string[] = [];
        for (const a of pending) {
          try {
            await (decision === "approve"
              ? post(`/approvals/${a.id}/approve`, { target_hash: a.target_hash, reason })
              : post(`/approvals/${a.id}/reject`, { reason, rework: false }));
          } catch (e) { failed.push(`#${a.id} ${(e as Error).message}`); }
        }
        setBusy(false);
        qc.invalidateQueries();
        if (failed.length) message.warning(failed.join("；"), 8);
        else message.success(t("approval.bulkDone").replace("{n}", String(pending.length)));
      },
    });
  };

  return (
    <Card className="aiops-flat" title={t("nav.approvals")} extra={
      <Space wrap>
        {pending.length >= 2 && role !== "observer" && <>
          <Button size="small" disabled={busy} onClick={() => bulk("approve")} data-testid="bulk-approve">
            {t("approval.bulkApprove").replace("{n}", String(pending.length))}</Button>
          <Button size="small" danger disabled={busy} onClick={() => bulk("reject")} data-testid="bulk-reject">
            {t("approval.bulkReject").replace("{n}", String(pending.length))}</Button>
        </>}
        <Segmented value={status} onChange={(v) => setStatus(String(v))}
                   options={[{ label: t("ap.pending"), value: "pending" }, { label: t("all"), value: "" }]} />
      </Space>}>
      {focus != null && isSuccess && !found && status === "pending" && (
        <Alert type="info" showIcon closable style={{ marginBottom: 12 }} data-testid="approval-gone" message={t("wait.gone")}
               onClose={() => setParams({}, { replace: true })} action={<Button size="small" onClick={showAll}>{t("wait.showAll")}</Button>} />)}
      {items.length > 0 && <div className="cc cc-waits" style={{ marginBottom: data.length ? 12 : 0 }} data-testid="waiting-list">
        {items.map((w) => <WaitingCard key={w.key} item={w} />)}</div>}
      {data.length === 0 ? (items.length ? null : <Empty description={t("wait.none")} />) : (
        <Space direction="vertical" style={{ width: "100%" }}>
          {data.map((a) => <div key={a.id} ref={a.id === focus ? target : undefined} className={a.id === focus ? "aiops-focus" : undefined}><ApprovalCard approval={a} /></div>)}
        </Space>
      )}
    </Card>
  );
}
