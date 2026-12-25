import { useQuery } from "@tanstack/react-query";
import { Card, List, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { failureHint } from "../features/failureHint";
import { useI18n, type Lang } from "../locales/i18n";
import type { Dict } from "../locales/zh";

export interface AttentionItem {
  kind: string; severity: "error" | "warning";
  task_id?: number; run_id?: number; agent_id?: string; approval_id?: number;
  [key: string]: unknown;
}

/** Fills {name} placeholders from the item's fields. */
export function fill(template: string, item: AttentionItem): string {
  return template.replace(/\{(\w+)\}/g, (_, k: string) => (item[k] === undefined || item[k] === null ? "" : String(item[k])));
}

/** The words after the alert's own line (ADR-180): for a stopped task, the card's Chinese "why" and "what to do"
 *  (ADR-179), never git's or an agent's English; in English, or when the server has no card, the recorded reason. */
export function attnDetail(item: AttentionItem, lang: Lang, t: (k: keyof Dict) => string): { reason: string; hint: string } {
  const raw = typeof item.reason === "string" ? item.reason : "";
  const headline = typeof item.headline === "string" ? item.headline : "";
  if (lang === "zh" && headline) {
    return { reason: ` — ${headline}`, hint: typeof item.fix === "string" ? item.fix : "" };
  }
  const h = raw ? failureHint(raw) : null;
  // ADR-197: an alert with its own fix and no recorded reason (本机 CI 不在线) shows that fix.
  const fix = lang === "zh" && !raw && typeof item.fix === "string" ? item.fix : "";
  return { reason: raw ? ` — ${raw}` : "", hint: h ? t(h) : fix };
}

function link(item: AttentionItem) {
  if (item.kind === "old_approval") return "/approvals";
  if (item.kind === "ci_agent_offline" || item.kind === "ci_agent_never") return "/projects";
  if (item.kind === "platform_error") return "/insights";
  if (item.run_id) return `/runs/${item.run_id}`;
  if (item.task_id) return `/tasks/${item.task_id}`;
  if (item.agent_id) return "/agents";
  return null;
}

/** "Needs attention" on the dashboard (ADR-045). Nothing shown but a calm line when all is well. */
export function Attention() {
  const { t, lang } = useI18n();
  const { data } = useQuery({ queryKey: ["attention"], queryFn: () => api<{ items: AttentionItem[] }>("/attention"), refetchInterval: 30_000 });
  const items = data?.items ?? [];
  if (!data) return null;
  return (
    <Card size="small" style={{ marginBottom: 16 }} data-testid="attention"
          title={<span>{t("attn.title")} {items.length > 0 && <Tag color={items.some((i) => i.severity === "error") ? "red" : "orange"}>{items.length}</Tag>}</span>}>
      {items.length === 0
        ? <Typography.Text type="secondary">{t("attn.none")}</Typography.Text>
        : <List size="small" dataSource={items} renderItem={(item) => {
            const to = link(item);
            const key = `attn.${item.kind}` as Parameters<typeof t>[0];
            const text = fill(t(key), item);
            const { reason, hint } = attnDetail(item, lang, t);
            return (
              <List.Item>
                <Tag color={item.severity === "error" ? "red" : "orange"}>{t(item.severity === "error" ? "attn.error" : "attn.warning")}</Tag>
                <span style={{ flex: 1 }}>{to ? <Link to={to}>{text}</Link> : text}
                  <Typography.Text type="secondary">{reason}</Typography.Text>
                  {hint && <div><Typography.Text type="secondary">{hint}</Typography.Text></div>}
                  {typeof item.waiting === "string" && item.waiting && <div><Typography.Text type="secondary">{fill(t("attn.waitingOn"), item)}</Typography.Text></div>}</span>
              </List.Item>
            );
          }} />}
    </Card>
  );
}
