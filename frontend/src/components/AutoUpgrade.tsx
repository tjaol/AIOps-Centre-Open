import { dayTime } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Card, Space, Switch, Tag, Typography } from "antd";
import { api, patch } from "../api/client";
import { useI18n } from "../locales/i18n";
import { LogView } from "./LogView";

export interface UpgradeEntry {
  at: string; ok: boolean; from: string; to: string; stage: string; message: string;
  rolled_back: boolean; duration_s: number; log: string;
}
export interface UpgradeView {
  enabled: boolean; installed: boolean; online: boolean; last_seen: string | null; host: string | null;
  head: string | null; target: string | null; behind: number; dirty: boolean;
  last_answer: { go: boolean; reason: string; at: string } | null;
  in_progress: { from: string; to: string; at: string } | null;
  history: UpgradeEntry[]; failed_targets: string[]; busy: number;
}

const TEXT = {
  zh: {
    title: "自动升级", switch: "合并后自动升级这台电脑上的平台",
    hint: "打开后，你合并到 main 的新版本会在没有 Agent 任务运行时自动装上：先备份数据库，再拉代码、重建、自检；没通过就退回原来的代码和数据库，并推送到手机。",
    notInstalled: "电脑上的升级程序还没安装：在安装文件夹里双击“自动升级.cmd”（只需一次，之后每 10 分钟在后台检查，不开窗口）。",
    online: "升级程序在运行", offline: "升级程序超过 30 分钟没联系了（电脑关机或计划任务被停了）",
    version: "电脑上的版本", latest: "最新", behind: "落后 {n} 个提交", upToDate: "已是最新", dirty: "有本地改动，不会自动覆盖",
    last: "上次检查", history: "升级记录", ok: "成功", failed: "失败", rolledBack: "已退回", notBack: "没能退回",
    log: "详细日志", seconds: "秒",
  },
  en: {
    title: "Automatic upgrade", switch: "Upgrade the platform on this PC after a merge",
    hint: "When on, a new version merged to main is installed while no agent task is running: database backup, pull, rebuild, self-check; if it fails, the old code and database come back and you get a push.",
    notInstalled: "The upgrade program is not installed on the PC yet: double-click 自动升级.cmd in the install folder once (it then checks every 10 minutes in the background).",
    online: "Upgrade program running", offline: "The upgrade program has not checked in for over 30 minutes (PC off or task stopped)",
    version: "Version on the PC", latest: "latest", behind: "{n} commits behind", upToDate: "up to date", dirty: "local changes, will not be overwritten",
    last: "Last check", history: "Upgrades", ok: "done", failed: "failed", rolledBack: "rolled back", notBack: "not rolled back",
    log: "Log", seconds: "s",
  },
};

const short = (sha: string | null | undefined) => (sha ?? "").slice(0, 8) || "—";
const when = (iso: string | null | undefined) => (iso ? dayTime(iso) : "—");

/** ADR-186: the switch and what the PC's upgrade program last did. */
export function AutoUpgrade({ readOnly }: { readOnly: boolean }) {
  const { lang } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["upgrade"], queryFn: () => api<UpgradeView>("/system/upgrade"), refetchInterval: 60_000 });
  const toggle = useMutation({
    mutationFn: (v: boolean) => patch("/settings", { auto_upgrade_enabled: v }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["upgrade"] }); qc.invalidateQueries({ queryKey: ["settings"] }); },
    onError: (e: Error) => message.error(e.message),
  });
  if (!data) return null;
  return (
    <Card size="small" title={L.title} data-testid="auto-upgrade">
      <Space direction="vertical" size={6} style={{ width: "100%" }}>
        <Space wrap>
          <Switch checked={data.enabled} disabled={readOnly} loading={toggle.isPending}
            onChange={(v) => toggle.mutate(v)} data-testid="auto-upgrade-switch" />
          <span>{L.switch}</span>
        </Space>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.hint}</Typography.Text>
        {!data.installed
          ? <Typography.Text type="warning" data-testid="auto-upgrade-install">{L.notInstalled}</Typography.Text>
          : <>
            <div>
              <Tag color={data.online ? "green" : "orange"}>{data.online ? L.online : L.offline}</Tag>
              {data.host && <Typography.Text type="secondary">{data.host} · {when(data.last_seen)}</Typography.Text>}
            </div>
            <div>
              {L.version} <code>{short(data.head)}</code>
              {data.behind > 0
                ? <> · {L.latest} <code>{short(data.target)}</code> · <Tag>{L.behind.replace("{n}", String(data.behind))}</Tag></>
                : <> · <Tag color="green">{L.upToDate}</Tag></>}
              {data.dirty && <Tag color="orange">{L.dirty}</Tag>}
            </div>
            {data.last_answer && <div style={{ fontSize: 12 }}>{L.last}：{data.last_answer.reason}</div>}
          </>}
        {data.history.length > 0 && (
          <div data-testid="auto-upgrade-history">
            <Typography.Text strong style={{ fontSize: 13 }}>{L.history}</Typography.Text>
            {data.history.slice(0, 5).map((h) => (
              <div key={h.at} style={{ fontSize: 12, marginTop: 2 }}>
                <Tag color={h.ok ? "green" : "red"}>{h.ok ? L.ok : L.failed}</Tag>
                <code>{short(h.from)} → {short(h.to)}</code> · {when(h.at)} · {Math.round(h.duration_s)}{L.seconds}
                {!h.ok && <> · {h.message} · <Tag color={h.rolled_back ? "blue" : "red"}>{h.rolled_back ? L.rolledBack : L.notBack}</Tag></>}
                {h.log && (
                  <details><summary style={{ cursor: "pointer", opacity: 0.7 }}>{L.log}</summary>
                    <LogView text={h.log} fontSize={11} maxHeight={200} />
                  </details>
                )}
              </div>
            ))}
          </div>
        )}
      </Space>
    </Card>
  );
}
