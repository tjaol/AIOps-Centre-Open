import { dayTime } from "../features/time";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Space, Tag, Typography } from "antd";
import { api, post } from "../api/client";
import { useI18n } from "../locales/i18n";
import { LogView } from "./LogView";

export interface RebuildEntry {
  at: string; ok: boolean; stage: string; message: string; rolled_back: boolean; db_restored: boolean;
  waited_s: number; downtime_s: number; duration_s: number; log: string;
}
export interface DrainView {
  active: boolean; since: string | null; until: string | null; stage: string | null; reason: string | null;
  waiting: { kind: string; id: number; text: string }[]; queued_jobs: number; history: RebuildEntry[];
}

const TEXT = {
  zh: {
    banner: "平台准备安全重建", waitingOn: "在等这些做完：", quietNow: "已经空闲，马上重建（通常不到一分钟）。",
    queued: "新的任务和提问会排队，重建完自动开始。", queuedN: "排队中 {n} 个。", cancel: "取消等待",
    cancelled: "已取消：新的工作现在开始，这次不重建。",
    stages: { waiting: "等空闲", backup: "备份数据库", building: "构建新版本（旧版本照常用）", switching: "切换中，页面可能断开一会儿",
              checking: "自查新版本", rollback: "自查没过，正在退回上一版" } as Record<string, string>,
    title: "安全重建",
    how: "平台在跑业务时，在安装文件夹里双击“安全重建.cmd”：它先拉取最新代码（不用自己 git pull），再等正在做的事做完（新的工作排队），再备份数据库、先建好新版本再切换，切换后自查；没通过就自动退回上一版（只有这次改了数据库结构时才恢复重建前的数据库，恢复前另存一份）。",
    history: "最近的重建", ok: "成功", failed: "失败", rolledBack: "已退回上一版", dbRestored: "数据库已恢复", notBack: "没能退回",
    notRebuilt: "没有重建", downtime: "停机 {s} 秒", waited: "等了 {m} 分钟", log: "日志", none: "还没有用安全重建重建过。",
  },
  en: {
    banner: "The platform is getting ready for a safe rebuild", waitingOn: "Waiting for: ",
    quietNow: "Quiet now; rebuilding (usually under a minute).",
    queued: "New tasks and questions queue up and start after the rebuild.", queuedN: "{n} queued.", cancel: "Cancel waiting",
    cancelled: "Cancelled: new work starts now, no rebuild this time.",
    stages: { waiting: "waiting", backup: "backing up the database", building: "building the new version (the old one keeps serving)",
              switching: "switching, the page may drop for a moment", checking: "checking the new version",
              rollback: "check failed, going back to the previous version" } as Record<string, string>,
    title: "Safe rebuild",
    how: "While the platform is in use, double-click 安全重建.cmd in the install folder: it pulls the latest code (no git pull needed), waits for running work to finish (new work queues), backs up the database, builds the new version before switching, checks it, and goes back to the previous version if the check fails (the database is restored only when this rebuild changed its structure, after saving a copy).",
    history: "Recent rebuilds", ok: "done", failed: "failed", rolledBack: "rolled back", dbRestored: "database restored", notBack: "not rolled back",
    notRebuilt: "not rebuilt", downtime: "down {s} s", waited: "waited {m} min", log: "Log", none: "No safe rebuild yet.",
  },
};

const useDrain = (interval: number) =>
  useQuery({ queryKey: ["drain"], queryFn: () => api<DrainView>("/system/drain"), refetchInterval: interval, retry: false });

/** ADR-206: on top of every page while the platform waits for a quiet moment to rebuild. */
export function DrainBanner({ admin }: { admin: boolean }) {
  const { lang } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const { data } = useDrain(15_000);
  const stop = useMutation({
    mutationFn: () => post<DrainView>("/system/drain/stop"),
    onSuccess: (v) => { qc.setQueryData(["drain"], v); message.success(L.cancelled); },
    onError: (e: Error) => message.error(e.message),
  });
  if (!data?.active) return null;
  const stage = data.stage && data.stage !== "waiting" ? L.stages[data.stage] ?? data.stage : null;
  const items = data.waiting;
  return (
    <Alert type="warning" showIcon banner className={`aiops-modebar${open ? " open" : ""}`} onClick={() => setOpen(true)}
      data-testid="drain-banner"
      message={<>
        <b>{L.banner}</b>{stage ? `：${stage}` : ""}。
        {!stage && (items.length
          ? <span data-testid="drain-waiting">{L.waitingOn}{items.map((w) => w.text).join("；")}。</span>
          : L.quietNow)}
        {L.queued}{data.queued_jobs > 0 ? L.queuedN.replace("{n}", String(data.queued_jobs)) : ""}
      </>}
      action={admin && (!data.stage || data.stage === "waiting")
        ? <Button size="small" loading={stop.isPending} onClick={(e) => { e.stopPropagation(); stop.mutate(); }}
            data-testid="drain-cancel">{L.cancel}</Button>
        : undefined} />
  );
}

const when = (iso: string) => dayTime(iso);

/** ADR-206: how to rebuild without interrupting work, and what the last rebuilds did. */
export function SafeRebuildCard() {
  const { lang } = useI18n();
  const L = TEXT[lang];
  const { data } = useDrain(60_000);
  if (!data) return null;
  return (
    <Card size="small" title={L.title} data-testid="safe-rebuild">
      <Space direction="vertical" size={6} style={{ width: "100%" }}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.how}</Typography.Text>
        {data.history.length === 0 && <Typography.Text type="secondary">{L.none}</Typography.Text>}
        {data.history.length > 0 && <div style={{ fontSize: 12 }}>{L.history}</div>}
        {data.history.map((h) => (
          <div key={h.at} style={{ fontSize: 12 }} data-testid="safe-rebuild-entry">
            {when(h.at)}{" "}
            {h.ok ? <Tag color="green">{L.ok}</Tag>
              : h.stage === "waiting" || h.stage === "build" || h.stage === "backup" ? <Tag>{L.notRebuilt}</Tag>
              : <Tag color="red">{L.failed}</Tag>}
            {!h.ok && h.rolled_back && <Tag color="orange">{L.rolledBack}</Tag>}
            {h.db_restored && <Tag color="orange">{L.dbRestored}</Tag>}
            {!h.ok && h.stage === "rollback" && <Tag color="red">{L.notBack}</Tag>}
            {h.downtime_s > 0 && <span>{L.downtime.replace("{s}", String(Math.round(h.downtime_s)))} · </span>}
            {h.waited_s >= 60 && <span>{L.waited.replace("{m}", String(Math.round(h.waited_s / 60)))} · </span>}
            {h.message && <span>{h.message}</span>}
            {h.log && <details><summary>{L.log}</summary><LogView text={h.log} fontSize={11} maxHeight={260} /></details>}
          </div>
        ))}
      </Space>
    </Card>
  );
}
