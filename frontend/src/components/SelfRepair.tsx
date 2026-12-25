import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, List, Space, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import { api, post } from "../api/client";
import type { components } from "../api/schema.gen";
import { dayTime } from "../features/time";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import type { Dict } from "../locales/zh";

type View = components["schemas"]["SelfRepairOut"];
type Item = View["items"][number];

const COLOR: Record<string, string> = { fixing: "processing", pull: "blue", fixed: "success", stuck: "error", again: "warning", unfixed: "warning",
  waiting: "warning", no_project: "warning" };
const fill = (s: string, v: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(v[k] ?? ""));

/** ADR-253: the errors the platform found in itself and how far each one is, with the check after the last update. */
export function SelfRepair() {
  const { t } = useI18n();
  const admin = useRole() === "admin";
  const qc = useQueryClient();
  const { message } = App.useApp();
  const { data } = useQuery({ queryKey: ["self-repair"], queryFn: () => api<View>("/self-repair"), refetchInterval: 30_000 });
  const act = useMutation({
    mutationFn: ({ item, what }: { item: Item; what: "fix" | "ignore" | "unignore" }) => what === "fix"
      ? post(`/self-repair/${item.signature}/fix`) : post(`/self-repair/${item.signature}/ignore`, { on: what === "ignore" }),
    onSettled: () => qc.invalidateQueries({ queryKey: ["self-repair"] }), onError: (e: Error) => message.error(e.message) });
  if (!data) return null;
  const r = data.release;
  const word = (prefix: string, key: string) => t(`${prefix}.${key}` as keyof Dict);
  return (
    <Card size="small" title={t("sr.title")} data-testid="self-repair"
          extra={<Typography.Text type="secondary" style={{ fontSize: 12 }}>{fill(t("sr.today"), { n: data.made_today, max: data.daily_max })}</Typography.Text>}>
      <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>{t("sr.hint")}</Typography.Paragraph>
      {!data.on && <Alert type="info" showIcon message={t("sr.off")} style={{ marginBottom: 8 }} />}
      {data.on && data.project_id === null && <Alert type="warning" showIcon message={t("sr.noProject")} style={{ marginBottom: 8 }}
        action={<Link to="/projects">{t("nav.projects")} ›</Link>} />}
      <div data-testid="release-check">{!r ? t("sr.noCheck")
        : r.failed.length === 0 ? `✓ ${fill(t("sr.checkOk"), { at: dayTime(r.at), n: r.checked })}`
        : <>✗ {fill(t("sr.checkBad"), { at: dayTime(r.at), n: r.checked, bad: r.failed.length })} {r.failed.map((f) => <Tag key={f.path}>{f.path}</Tag>)}</>}</div>
      {data.cpu?.[0] && <div data-testid="cpu-spike">{fill(t("sr.cpu"), { at: dayTime(data.cpu[0].at), n: data.cpu[0].percent,
        what: data.cpu[0].processes.map((p) => p.name).join(" / ") || "?" })}</div>}
      <List size="small" dataSource={data.items} locale={{ emptyText: t("sr.none") }} renderItem={(i) => (
        <List.Item style={{ display: "block", padding: "8px 0" }} data-status={i.status}>
          <Space size={6} wrap>
            <Tag color={COLOR[i.status]} title={i.status}>{word("sr.s", i.status)}</Tag>
            <span>{word("sr.from", i.source)}</span>
            <Typography.Text code style={{ wordBreak: "break-all" }}>{i.where}</Typography.Text>
            <Typography.Text type="secondary">{fill(t("sr.times"), { n: i.count, at: dayTime(i.last_seen) })}</Typography.Text>
            {i.fix_task_id !== null && <Link to={`/tasks/${i.fix_task_id}`}>#{i.fix_task_id}</Link>}
            {i.pull_request_url && <a href={i.pull_request_url} target="_blank" rel="noreferrer">PR</a>}
            {admin && i.status !== "fixing" && i.status !== "pull" && data.project_id !== null &&
              <Button size="small" loading={act.isPending} onClick={() => act.mutate({ item: i, what: "fix" })}>{t("sr.fix")}</Button>}
            {admin && i.status !== "fixing" && <Button size="small" type="text" onClick={() => act.mutate({ item: i, what: i.status === "ignored" ? "unignore" : "ignore" })}>
              {t(i.status === "ignored" ? "sr.unignore" : "sr.ignore")}</Button>}
          </Space>
          <Typography.Text type="secondary" style={{ display: "block", fontSize: 12, wordBreak: "break-word" }}>{i.error}</Typography.Text>
        </List.Item>)} />
    </Card>
  );
}
